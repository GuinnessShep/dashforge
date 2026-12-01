"""Runtime orchestration: harvest + validation + periodic export."""
from __future__ import annotations

import asyncio
import logging
import signal
import time
from typing import Iterable

from .config import Settings
from .db import Database
from .exporter import Exporter
from .github_client import GitHubPool
from .harvester import Harvester
from .proxies import ProxyPool
from .util import Stats, human_seconds
from .validator import Validator

log = logging.getLogger("dashforge.forge")


class Forge:
    def __init__(self, settings: Settings, *, stats: Stats | None = None):
        self.settings = settings
        self.stats = stats or Stats()
        self.db = Database(settings.db_path)
        self.proxies = ProxyPool(settings, self.stats)
        self.pool = GitHubPool(settings, self.stats)
        self.validator = Validator(settings, self.db, self.proxies, self.stats)
        self.harvester = Harvester(settings, self.db, self.pool, self.stats)
        self.exporter = Exporter(settings, self.db)
        self.stop_event = asyncio.Event()
        self._tasks: list[asyncio.Task] = []
        self.run_id: int | None = None

    # ------------------------------------------------------------- lifecycle
    async def start(self) -> None:
        self.db.reset_stale(20)
        await self.pool.__aenter__()
        if self.settings.github_tokens:
            info = await self.pool.bootstrap()
            ok = sum(1 for i in info if i.get("status") == "ok")
            log.info("GitHub pool: %s/%s tokens ready", ok, len(info))
            for i in info:
                if i.get("status") != "ok":
                    log.warning("token %s -> %s", i.get("label"), i.get("status"))
        else:
            log.warning("no GitHub tokens configured; harvesting disabled")

        if self.settings.proxies and self.settings.proxy_cfg.get("enabled", True):
            await self.proxies.check_all()
            healthy = len(self.proxies.healthy())
            log.info("proxy pool: %s/%s healthy", healthy, len(self.proxies.proxies))

    async def close(self) -> None:
        await self.validator.aclose()
        await self.pool.__aexit__(None, None, None)
        self.db.close()

    def request_stop(self, *_) -> None:
        self.stop_event.set()
        self.harvester.stop()

    # -------------------------------------------------------------- workers
    async def _validate_worker(self, name: str) -> None:
        while not self.stop_event.is_set():
            row = self.db.claim_key()
            if row is None:
                try:
                    await asyncio.wait_for(self.stop_event.wait(), timeout=1.5)
                except asyncio.TimeoutError:
                    pass
                continue
            try:
                await self.validator.validate_key(row)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log.exception("validation error for %s: %s", row["key"][:8], exc)
                try:
                    self.db.finish_key(
                        row["key"],
                        "error",
                        error_code=type(exc).__name__,
                        next_check=self.validator._next_check("error"),
                    )
                except Exception:
                    pass

    async def _export_loop(self, interval: int = 300) -> None:
        while not self.stop_event.is_set():
            try:
                await asyncio.wait_for(self.stop_event.wait(), timeout=interval)
            except asyncio.TimeoutError:
                pass
            if self.stop_event.is_set():
                break
            try:
                self.exporter.export_all(
                    tokens=self.pool.snapshot(),
                    proxies=self.proxies.summary(),
                    run_stats=self.stats.snapshot(),
                )
            except Exception as exc:
                log.exception("export failed: %s", exc)

    async def _status_loop(self, interval: int = 60) -> None:
        while not self.stop_event.is_set():
            try:
                await asyncio.wait_for(self.stop_event.wait(), timeout=interval)
            except asyncio.TimeoutError:
                pass
            if self.stop_event.is_set():
                break
            counts = self.db.status_counts()
            snap = self.stats.snapshot()
            log.info(
                "status keys=%s working=%s new=%s | files=%s new=%s checks=%s ok=%s | up=%s",
                sum(counts.values()),
                counts.get("working", 0),
                counts.get("new", 0),
                snap.get("files_fetched", 0),
                snap.get("keys_new", 0),
                snap.get("checks", 0),
                snap.get("checks_ok", 0),
                human_seconds(snap.get("uptime_seconds", 0)),
            )

    async def _proxy_loop(self, interval: int = 900) -> None:
        while not self.stop_event.is_set():
            try:
                await asyncio.wait_for(self.stop_event.wait(), timeout=interval)
            except asyncio.TimeoutError:
                pass
            if self.stop_event.is_set():
                break
            try:
                await self.proxies.check_all()
            except Exception:
                pass

    # ------------------------------------------------------------------ run
    async def run(self, seconds: int | None = None) -> dict:
        await self.start()
        self.run_id = self.db.run_start("run")
        started = time.time()
        workers = [
            asyncio.create_task(self._validate_worker(f"v{i}"), name=f"validate-{i}")
            for i in range(max(1, self.validator.workers))
        ]
        harvest_task = None
        if self.settings.github_tokens:
            harvest_task = asyncio.create_task(self.harvester.run(), name="harvest")
        side = [
            asyncio.create_task(self._export_loop(), name="export"),
            asyncio.create_task(self._status_loop(), name="status"),
        ]
        if self.settings.proxies:
            side.append(asyncio.create_task(self._proxy_loop(), name="proxies"))

        if seconds:
            async def timer():
                await asyncio.sleep(seconds)
                self.request_stop()

            side.append(asyncio.create_task(timer(), name="timer"))

        log.info(
            "forge started: workers=%s tokens=%s proxies=%s seconds=%s",
            self.validator.workers,
            len(self.settings.github_tokens),
            len(self.settings.proxies),
            seconds or "∞",
        )
        try:
            await self.stop_event.wait()
        except (KeyboardInterrupt, asyncio.CancelledError):
            self.request_stop()
        finally:
            self.harvester.stop()
            for t in [*workers, *side, *([harvest_task] if harvest_task else [])]:
                t.cancel()
            await asyncio.gather(
                *[t for t in [*workers, *side, *([harvest_task] if harvest_task else [])] if t],
                return_exceptions=True,
            )
            snap = self.stats.snapshot()
            snap["elapsed_seconds"] = int(time.time() - started)
            snap["db"] = self.db.stats()
            try:
                self.exporter.export_all(
                    tokens=self.pool.snapshot(),
                    proxies=self.proxies.summary(),
                    run_stats=snap,
                )
            except Exception as exc:
                log.exception("final export failed: %s", exc)
            if self.run_id:
                self.db.run_end(self.run_id, snap)
            await self.close()
            log.info("forge stopped: %s", snap)
        return self.stats.snapshot()

    # ------------------------------------------------------------- targeted
    async def validate_batch(self, limit: int) -> int:
        await self.start()
        done = 0
        while done < limit and not self.stop_event.is_set():
            row = self.db.claim_key()
            if row is None:
                break
            await self.validator.validate_key(row)
            done += 1
        self.exporter.export_all(
            tokens=self.pool.snapshot(),
            proxies=self.proxies.summary(),
            run_stats=self.stats.snapshot(),
        )
        await self.close()
        return done

    async def harvest_for(self, seconds: int) -> None:
        await self.start()
        task = asyncio.create_task(self.harvester.run(), name="harvest")
        try:
            await asyncio.wait_for(self.stop_event.wait(), timeout=seconds)
        except asyncio.TimeoutError:
            pass
        finally:
            self.harvester.stop()
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            self.exporter.export_all(
                tokens=self.pool.snapshot(),
                proxies=self.proxies.summary(),
                run_stats=self.stats.snapshot(),
            )
            await self.close()
