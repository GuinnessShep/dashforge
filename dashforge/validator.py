"""Flagship validation engine.

A key is only exported as WORKING after a real completion came back from one of
the strict flagship models (qwen4-max, kimi-k3.1-pro, glm-5.3).  Region probing
is sequential because a key is bound to exactly one region; model probes are
also sequential per key to avoid triggering account TPM limits.
"""
from __future__ import annotations

import asyncio
import json
import logging
import time
from pathlib import Path
from typing import Iterable

import httpx

from .classifier import Outcome, classify
from .config import ModelSpec, Region, Settings
from .db import Database
from .proxies import ProxyPool
from .util import after, atomic_write, iso, iso_ms, mask_key, sha

log = logging.getLogger("dashforge.validator")


class Validator:
    def __init__(self, settings: Settings, db: Database, proxies: ProxyPool, stats=None):
        self.settings = settings
        self.db = db
        self.proxies = proxies
        self.stats = stats
        self.workers = int(settings.validation_cfg.get("workers", 12))
        self.global_concurrency = int(settings.validation_cfg.get("global_concurrency", 40))
        self._sem = asyncio.Semaphore(self.global_concurrency)
        self.timeout = float(settings.validation_cfg.get("timeout", 45))
        self.connect_timeout = float(settings.validation_cfg.get("connect_timeout", 15))
        self.max_tokens = int(settings.validation_cfg.get("request_max_tokens", 8))
        self.prompt = settings.validation_cfg.get("probe_prompt", "Reply with exactly: FORGE_OK")
        self.temperature = float(settings.validation_cfg.get("probe_temperature", 0))
        self.accept_reasoning = bool(settings.validation_cfg.get("accept_reasoning_only", True))
        self._clients: dict[str | None, httpx.AsyncClient] = {}
        self._closed = False

    # ------------------------------------------------------------- clients
    def _client(self, proxy: str | None) -> httpx.AsyncClient:
        key = proxy
        c = self._clients.get(key)
        if c is None:
            kwargs = dict(
                timeout=httpx.Timeout(self.timeout, connect=self.connect_timeout),
                limits=httpx.Limits(max_connections=32, max_keepalive_connections=16),
                follow_redirects=True,
            )
            if proxy:
                kwargs["proxy"] = proxy
            c = httpx.AsyncClient(**kwargs)
            self._clients[key] = c
        return c

    async def aclose(self) -> None:
        if self._closed:
            return
        self._closed = True
        for c in self._clients.values():
            await c.aclose()
        self._clients.clear()

    # --------------------------------------------------------------- probe
    async def _call(
        self,
        key: str,
        region: Region,
        spec: ModelSpec,
        alias: str,
        route: str | None,
        *,
        max_tokens: int | None = None,
        drop_extra: bool = False,
    ) -> Outcome:
        body: dict = {
            "model": alias,
            "messages": [{"role": "user", "content": self.prompt}],
            "max_tokens": max_tokens or self.max_tokens,
            "temperature": self.temperature,
            "stream": False,
        }
        if not drop_extra:
            body.update(spec.extra)
        headers = {
            "Authorization": f"Bearer {key}",
            "Content-Type": "application/json",
            "User-Agent": "dashforge/1.0",
        }
        started = time.perf_counter()
        self.proxies.acquire(route)
        try:
            async with self._sem:
                resp = await self._client(route).post(region.chat_url, json=body, headers=headers)
            latency = int((time.perf_counter() - started) * 1000)
            outcome = classify(
                resp.status_code,
                {k.lower(): v for k, v in resp.headers.items()},
                resp.text,
                latency_ms=latency,
            )
            if outcome.category == "ip_blocked":
                self.proxies.report(route, False, latency, "ip_blocked")
            else:
                self.proxies.report(route, True, latency)
        except (httpx.HTTPError, asyncio.TimeoutError, OSError) as exc:
            latency = int((time.perf_counter() - started) * 1000)
            outcome = classify(
                None, None, "", latency_ms=latency, exception=f"{type(exc).__name__}: {exc}"
            )
            self.proxies.report(route, False, latency, type(exc).__name__)
        finally:
            self.proxies.release(route)
        outcome.region = region.name
        outcome.model = spec.id
        outcome.alias = alias
        outcome.proxy = route
        if self.stats:
            self.stats.inc("checks")
            if outcome.ok:
                self.stats.inc("checks_ok")
            elif outcome.category == "invalid_key":
                self.stats.inc("checks_invalid")
            elif outcome.category == "rate_limited":
                self.stats.inc("checks_rate_limited")
            elif outcome.category == "transient":
                self.stats.inc("checks_error")
        return outcome

    async def probe_model(
        self,
        key: str,
        region: Region,
        spec: ModelSpec,
        routes: list[str | None],
    ) -> Outcome:
        last: Outcome | None = None
        for alias in spec.alias_list:
            alias_missing = False
            for route in routes[:3]:
                out = await self._call(key, region, spec, alias, route)
                last = out

                if out.http_status is None or out.category == "ip_blocked":
                    # egress failure / IP restriction – try next route
                    continue

                if out.category == "model_missing":
                    alias_missing = True
                    break

                if out.category == "bad_request":
                    msg = (out.message or "").lower()
                    if "enable_thinking" in msg or "thinking" in msg:
                        retry = await self._call(key, region, spec, alias, route, drop_extra=True)
                        if retry.http_status is not None:
                            out = retry
                            last = out

                if out.category == "empty_output":
                    retry = await self._call(
                        key, region, spec, alias, route, max_tokens=256, drop_extra=True
                    )
                    if retry.ok or retry.category not in ("empty_output",):
                        out = retry
                        last = out

                return out

            if alias_missing:
                continue
        if last is None:
            last = Outcome(category="transient", code="no_route", message="no egress candidate")
            last.region = region.name
            last.model = spec.id
        return last

    # ---------------------------------------------------------- validation
    def _record(self, key: str, region: Region | None, out: Outcome) -> None:
        self.db.record_check(
            key,
            region.name if region else out.region,
            out.model,
            out.alias,
            region.chat_url if region else None,
            out.http_status,
            out.code,
            out.message,
            out.category,
            out.ok,
            out.content,
            out.usage,
            out.latency_ms,
            out.proxy,
            out.request_id,
        )

    def _next_check(self, status: str) -> str:
        cfg = self.settings.validation_cfg
        if status == "working":
            return after(hours=float(cfg.get("recheck_working_hours", 6)))
        if status in ("arrearage", "no_access", "exhausted", "auth_only"):
            return after(hours=float(cfg.get("recheck_auth_hours", 24)))
        if status == "dead":
            return after(days=float(cfg.get("recheck_dead_days", 7)))
        if status == "rate_limited":
            return after(minutes=float(cfg.get("retry_rate_limit_minutes", 15)))
        if status in ("transient", "ip_blocked", "error"):
            return after(minutes=float(cfg.get("retry_transient_minutes", 30)))
        return after(minutes=30)

    def _save_evidence(self, key: str, payload: dict) -> str:
        path = self.settings.evidence_dir / f"{sha(key, 32)}.json"
        atomic_write(path, json.dumps(payload, ensure_ascii=False, indent=1, default=str))
        return str(path.relative_to(self.settings.home)) if path.is_relative_to(self.settings.home) else str(path)

    async def validate_key(self, row) -> str:
        key = row["key"]
        kind = row["kind"]
        regions = self.settings.regions_for(kind) or self.settings.regions_for("standard")
        models = self.settings.flagships()
        primary = self.settings.primary_model

        routes = self.proxies.route_candidates(key, 3)
        results: dict[str, Outcome] = {}
        auth_region: Region | None = None
        auth_outcome: Outcome | None = None

        # ---- stage 1: find the key's home region and basic auth state
        for region in regions:
            out = await self.probe_model(key, region, primary, routes)
            results[primary.id] = out
            self._record(key, region, out)

            if out.category == "arrearage":
                # account-wide condition; no point in spending flagship calls
                self.db.finish_key(
                    key,
                    "arrearage",
                    region=region.name,
                    models={primary.id: _mini(out)},
                    error_code=out.code,
                    latency_ms=out.latency_ms,
                    next_check=self._next_check("arrearage"),
                )
                return "arrearage"

            if out.ok or out.auth_valid:
                auth_region = region
                auth_outcome = out
                break

        if auth_region is None or auth_outcome is None:
            categories = {o.category for o in results.values()}
            if categories and categories <= {"invalid_key"}:
                self.db.finish_key(
                    key,
                    "dead",
                    models={k: _mini(v) for k, v in results.items()},
                    error_code="invalid_api_key",
                    latency_ms=results[primary.id].latency_ms,
                    next_check=self._next_check("dead"),
                )
                self.db.record_check(
                    key, None, None, None, None, 401, "invalid_api_key", "invalid in all regions",
                    "invalid_key", False,
                )
                return "dead"
            status = "transient" if any(o.retryable for o in results.values()) else "error"
            self.db.finish_key(
                key,
                status,
                models={k: _mini(v) for k, v in results.items()},
                error_code=auth_outcome.code if auth_outcome else "no_auth",
                latency_ms=None,
                next_check=self._next_check(status),
            )
            return status

        # Rate limit on the very first flagship: keep the key and retry soon.
        if auth_outcome.category == "rate_limited":
            self.db.finish_key(
                key,
                "rate_limited",
                region=auth_region.name,
                models={k: _mini(v) for k, v in results.items()},
                error_code=auth_outcome.code,
                next_check=self._next_check("rate_limited"),
            )
            return "rate_limited"

        # ---- stage 2: test every strict flagship in the home region
        for spec in models:
            if spec.id in results:
                continue
            use_routes = routes
            if auth_outcome.proxy in routes:
                use_routes = [auth_outcome.proxy] + [r for r in routes if r != auth_outcome.proxy]
            out = await self.probe_model(key, auth_region, spec, use_routes)
            self._record(key, auth_region, out)
            if out.retryable and not out.ok and out.http_status is not None:
                await asyncio.sleep(1.2)
                retry = await self.probe_model(key, auth_region, spec, use_routes)
                self._record(key, auth_region, retry)
                if retry.ok or not retry.retryable:
                    out = retry
            results[spec.id] = out

        # ---- stage 3: verdict
        ok_specs = [m for m in models if results.get(m.id) and results[m.id].ok]
        if ok_specs:
            first = results[ok_specs[0].id]
            proof = {
                "key": key,
                "model": ok_specs[0].label,
                "model_id": first.alias,
                "region": auth_region.name,
                "region_id": auth_region.region_id,
                "endpoint": auth_region.chat_url,
                "http_status": first.http_status,
                "content": (first.content or "")[:500],
                "reasoning": (first.reasoning or "")[:500],
                "usage": first.usage,
                "request_id": first.request_id,
                "latency_ms": first.latency_ms,
                "proxy": _proxy_id(first.proxy),
                "checked_at": iso_ms(),
                "source": {"repo": row["repo"], "path": row["path"], "url": row["url"]},
                "matrix": {m.id: _mini(results[m.id]) for m in models if m.id in results},
            }
            evidence_path = self._save_evidence(key, proof)
            self.db.finish_key(
                key,
                "working",
                region=auth_region.name,
                best_model=ok_specs[0].id,
                models={m.id: _mini(results[m.id]) for m in models if m.id in results},
                error_code=None,
                latency_ms=first.latency_ms,
                next_check=self._next_check("working"),
                proof=proof,
            )
            self.db.kv_set("last_working_key", key)
            self.db.kv_set("last_working_at", iso())
            log.info(
                "WORKING %s via %s/%s in %sms proof=%s",
                mask_key(key),
                ok_specs[0].id,
                auth_region.name,
                first.latency_ms,
                evidence_path,
            )
            if self.stats:
                self.stats.inc("keys_working")
            return "working"

        categories = {o.category for o in results.values()}
        if "quota_exhausted" in categories:
            status = "exhausted"
        elif "arrearage" in categories:
            status = "arrearage"
        elif "no_model_access" in categories or "access_denied" in categories:
            status = "no_access"
        elif "rate_limited" in categories:
            status = "rate_limited"
        elif "ip_blocked" in categories:
            status = "ip_blocked"
        elif "empty_output" in categories:
            status = "auth_only"
        elif "transient" in categories:
            status = "transient"
        elif categories <= {"invalid_key"}:
            status = "dead"
        else:
            status = "error"

        self.db.finish_key(
            key,
            status,
            region=auth_region.name,
            models={m.id: _mini(results[m.id]) for m in models if m.id in results},
            error_code=next((results[m.id].code for m in models if m.id in results and results[m.id].code), None),
            latency_ms=results[primary.id].latency_ms,
            next_check=self._next_check(status),
        )
        if status == "dead" and self.stats:
            self.stats.inc("keys_dead")
        log.debug("key %s -> %s (%s)", mask_key(key), status, categories)
        return status


def _mini(out: Outcome) -> dict:
    return {
        "category": out.category,
        "ok": out.ok,
        "http": out.http_status,
        "code": out.code,
        "alias": out.alias,
        "latency_ms": out.latency_ms,
        "request_id": out.request_id,
        "usage": out.usage,
        "content": (out.content or "")[:200],
        "reasoning": (out.reasoning or "")[:200],
        "proxy": _proxy_id(out.proxy),
        "ts": iso(),
    }


def _proxy_id(proxy: str | None) -> str | None:
    if not proxy:
        return "direct"
    return proxy.rsplit("@", 1)[-1]
