"""Small shared helpers: time, hashing, masking, rate limiting, file IO."""
from __future__ import annotations

import asyncio
import hashlib
import math
import os
import random
import re
import tempfile
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Iterable, Sequence

ISO = "%Y-%m-%dT%H:%M:%SZ"


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def iso(dt: datetime | None = None) -> str:
    return (dt or utcnow()).strftime(ISO)


def iso_ms(dt: datetime | None = None) -> str:
    return (dt or utcnow()).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def parse_dt(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


def after(**kwargs) -> str:
    return iso(utcnow() + timedelta(**kwargs))


def sha(text: str, n: int = 16) -> str:
    return hashlib.sha256(text.encode("utf-8", "ignore")).hexdigest()[:n]


def mask_key(key: str) -> str:
    if len(key) <= 12:
        return key[:4] + "***"
    return f"{key[:7]}...{key[-4:]}"


def mask_token(token: str) -> str:
    return f"{token[:8]}...{token[-4:]}" if len(token) > 16 else "***"


def key_fingerprint(key: str) -> str:
    return hashlib.sha256(key.encode()).hexdigest()


def parse_retry_after(headers, text: str = "") -> float | None:
    """Return seconds to wait from Retry-After, X-RateLimit-Reset or message."""
    ra = headers.get("retry-after") if headers else None
    if ra:
        try:
            return max(0.0, float(ra))
        except ValueError:
            pass
    reset = headers.get("x-ratelimit-reset") if headers else None
    if reset:
        try:
            return max(0.0, float(reset) - time.time())
        except ValueError:
            pass
    if text:
        m = re.search(r"try again in\s+([0-9.]+)\s*s", text, re.I)
        if m:
            return max(0.0, float(m.group(1)))
        m = re.search(r"after\s+([0-9]+)\s+seconds", text, re.I)
        if m:
            return float(m.group(1))
    return None


def backoff(attempt: int, base: float = 0.8, cap: float = 30.0) -> float:
    return min(cap, base * (2 ** max(0, attempt)) + random.uniform(0, 0.4))


class AsyncSlidingWindow:
    """Async sliding-window limiter (e.g. 10 GitHub searches / 60 s)."""

    def __init__(self, limit: int, window: float):
        self.limit = max(1, limit)
        self.window = window
        self._times: list[float] = []
        self._lock = asyncio.Lock()

    async def acquire(self) -> None:
        while True:
            async with self._lock:
                now = time.monotonic()
                cutoff = now - self.window
                self._times = [t for t in self._times if t > cutoff]
                if len(self._times) < self.limit:
                    self._times.append(now)
                    return
                wait = self.window - (now - self._times[0]) + 0.03
            await asyncio.sleep(max(0.03, wait))

    def available_at(self) -> float:
        """Monotonic time when the next slot opens (0 = now)."""
        now = time.monotonic()
        cutoff = now - self.window
        times = [t for t in self._times if t > cutoff]
        if len(times) < self.limit:
            return 0.0
        return max(0.0, times[0] + self.window - now)


def chunked(seq: Sequence, size: int) -> Iterable[Sequence]:
    for i in range(0, len(seq), size):
        yield seq[i : i + size]


def safe_int(value, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def safe_float(value, default: float = 0.0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def ensure_dir(path: str | Path) -> Path:
    p = Path(path)
    p.mkdir(parents=True, exist_ok=True)
    return p


def atomic_write(path: str | Path, data: str | bytes) -> None:
    p = Path(path)
    ensure_dir(p.parent)
    mode = "wb" if isinstance(data, bytes) else "w"
    fd, tmp = tempfile.mkstemp(dir=str(p.parent), prefix=f".{p.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, mode, encoding=None if mode == "wb" else "utf-8") as fh:
            fh.write(data)
        os.replace(tmp, p)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def load_lines(path: str | Path) -> list[str]:
    p = Path(path)
    if not p.exists():
        return []
    out: list[str] = []
    for line in p.read_text(encoding="utf-8", errors="ignore").splitlines():
        line = line.strip()
        if line and not line.startswith("#"):
            out.append(line)
    return out


def split_env_list(value: str | None) -> list[str]:
    if not value:
        return []
    return [x.strip() for x in re.split(r"[\r\n,;]+", value) if x.strip()]


def human_seconds(seconds: float) -> str:
    seconds = max(0, int(seconds))
    if seconds < 60:
        return f"{seconds}s"
    if seconds < 3600:
        return f"{seconds // 60}m{seconds % 60:02d}s"
    return f"{seconds // 3600}h{(seconds % 3600) // 60:02d}m"


def percentile(values: Sequence[float], p: float) -> float:
    if not values:
        return 0.0
    values = sorted(values)
    k = (len(values) - 1) * (p / 100.0)
    f = math.floor(k)
    c = math.ceil(k)
    if f == c:
        return float(values[int(k)])
    return values[f] * (c - k) + values[c] * (k - f)


class Stats:
    """Thread/async-safe counters for a run."""

    def __init__(self) -> None:
        self.data: dict[str, int | float] = {
            "github_requests": 0,
            "search_requests": 0,
            "core_requests": 0,
            "files_fetched": 0,
            "commits_scanned": 0,
            "issues_scanned": 0,
            "keys_extracted": 0,
            "keys_new": 0,
            "keys_duplicate": 0,
            "checks": 0,
            "checks_ok": 0,
            "checks_invalid": 0,
            "checks_rate_limited": 0,
            "checks_error": 0,
            "keys_working": 0,
            "keys_dead": 0,
            "proxy_ok": 0,
            "proxy_bad": 0,
        }
        self.started = time.time()

    def inc(self, name: str, amount: int = 1) -> None:
        self.data[name] = self.data.get(name, 0) + amount

    def snapshot(self) -> dict:
        d = dict(self.data)
        d["uptime_seconds"] = int(time.time() - self.started)
        return d
