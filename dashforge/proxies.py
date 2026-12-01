"""Proxy pool with health scoring, sticky routing and direct fallback.

DashScope keys may be IP-whitelisted, so every key gets several egress
candidates (sticky proxy -> direct -> other proxies).  A failed route is
reported and the validator immediately fails over.
"""
from __future__ import annotations

import asyncio
import re
import time
from dataclasses import dataclass, field
from urllib.parse import unquote, urlparse

import httpx

from .config import Settings


def _safe_proxy_id(url: str) -> str:
    try:
        return url.rsplit("@", 1)[-1]
    except Exception:
        return url


@dataclass
class ProxyState:
    url: str
    host: str
    username: str | None = None
    password: str | None = None
    ok: bool = True
    score: float = 1.0
    inflight: int = 0
    checks: int = 0
    failures: int = 0
    latency_ms: int | None = None
    last_check: float = 0.0
    last_error: str | None = None

    @property
    def label(self) -> str:
        return _safe_proxy_id(self.url)


class ProxyPool:
    def __init__(self, settings: Settings, stats=None):
        self.settings = settings
        self.stats = stats
        self.enabled = bool(settings.proxy_cfg.get("enabled", True))
        self.max_inflight = int(settings.proxy_cfg.get("max_inflight", 12))
        self.timeout = float(settings.proxy_cfg.get("timeout", 12))
        self.proxies: list[ProxyState] = []
        for url in settings.proxies:
            self.proxies.append(self._parse(url))
        self._lock = asyncio.Lock()

    @staticmethod
    def _parse(url: str) -> ProxyState:
        p = urlparse(url if "://" in url else f"http://{url}")
        host = p.hostname or ""
        if p.port:
            host = f"{host}:{p.port}"
        return ProxyState(
            url=url,
            host=host,
            username=unquote(p.username) if p.username else None,
            password=unquote(p.password) if p.password else None,
        )

    # ------------------------------------------------------------- health
    async def check_all(self) -> list[ProxyState]:
        if not self.proxies:
            return []
        stats = self.stats

        async def check(st: ProxyState):
            st.checks += 1
            t0 = time.perf_counter()
            try:
                async with httpx.AsyncClient(proxy=st.url, timeout=self.timeout, follow_redirects=True) as c:
                    r = await c.get("https://api.ipify.org?format=json")
                ok = r.status_code == 200 and "ip" in r.text
                if not ok:
                    r = await c.get("https://ifconfig.me/ip", timeout=self.timeout)
                    ok = r.status_code == 200 and bool(r.text.strip())
            except Exception as exc:
                st.ok = False
                st.score = max(-10, st.score - 3)
                st.failures += 1
                st.last_error = f"{type(exc).__name__}"
                if stats:
                    stats.inc("proxy_bad")
                return
            latency = int((time.perf_counter() - t0) * 1000)
            st.latency_ms = latency
            st.last_check = time.time()
            if ok:
                st.ok = True
                st.score = min(10, st.score + 2)
                st.last_error = None
                if stats:
                    stats.inc("proxy_ok")
            else:
                st.ok = False
                st.score = max(-10, st.score - 2)
                st.failures += 1
                st.last_error = "bad-response"
                if stats:
                    stats.inc("proxy_bad")

        await asyncio.gather(*[check(p) for p in self.proxies])
        return self.proxies

    def healthy(self) -> list[ProxyState]:
        return [p for p in self.proxies if p.ok and p.score > -4 and p.inflight < self.max_inflight]

    # ------------------------------------------------------------- routing
    def route_candidates(self, key: str, count: int = 3) -> list[str | None]:
        """Return egress candidates.

        Direct is first for speed; roughly one key in six is routed through a
        sticky proxy first so the proxy pool is continuously exercised.  On an
        IP-restricted response the validator walks the remaining candidates.
        """
        healthy = self.healthy()
        if not self.enabled or not healthy:
            return [None]
        idx = (hash(key) & 0x7FFFFFFF) % len(healthy)
        ordered: list[str | None]
        if (hash(key) & 0x7) == 0:
            ordered = [healthy[idx].url, None]
        else:
            ordered = [None, healthy[idx].url]
        for step in range(1, len(healthy)):
            ordered.append(healthy[(idx + step) % len(healthy)].url)
        out: list[str | None] = []
        for item in ordered:
            if item not in out:
                out.append(item)
        return out[:max(1, count)]

    def acquire(self, proxy: str | None) -> None:
        if not proxy:
            return
        for p in self.proxies:
            if p.url == proxy:
                p.inflight += 1
                return

    def release(self, proxy: str | None) -> None:
        if not proxy:
            return
        for p in self.proxies:
            if p.url == proxy:
                p.inflight = max(0, p.inflight - 1)
                return

    def report(self, proxy: str | None, ok: bool, latency_ms: int | None = None, error: str | None = None) -> None:
        if not proxy:
            return
        for p in self.proxies:
            if p.url != proxy:
                continue
            if ok:
                p.score = min(10, p.score + 0.5)
                if latency_ms:
                    p.latency_ms = latency_ms
            else:
                p.score -= 2.5
                p.failures += 1
                p.last_error = error
                if p.score <= -4:
                    p.ok = False
            return

    def summary(self) -> list[dict]:
        return [
            {
                "proxy": p.label,
                "ok": p.ok,
                "score": round(p.score, 2),
                "latency_ms": p.latency_ms,
                "inflight": p.inflight,
                "failures": p.failures,
                "last_error": p.last_error,
            }
            for p in self.proxies
        ]
