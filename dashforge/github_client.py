"""GitHub API pool: token rotation, secondary-limit aware retries, sharded search.

Every token keeps its own 10 searches/minute window and reacts to GitHub's
"try again in Xs" secondary limits.  Requests are never retried on the same
cooling token; the pool naturally moves to another identity.
"""
from __future__ import annotations

import asyncio
import base64
import json
import random
import time
from dataclasses import dataclass, field
from typing import Any

import httpx

from .config import Settings
from .util import AsyncSlidingWindow, backoff, mask_token, parse_retry_after, safe_int

try:  # pragma: no cover - optional prometheus style logging
    from rich.console import Console

    _console = Console(stderr=True)
except Exception:  # pragma: no cover
    _console = None


class GitHubError(RuntimeError):
    pass


@dataclass
class TokenState:
    token: str
    login: str | None = None
    disabled: bool = False
    cooldown_until: float = 0.0  # monotonic
    inflight: int = 0
    failures: int = 0
    remaining: int | None = None
    reset_at: float = 0.0  # epoch seconds
    window: AsyncSlidingWindow | None = None
    total_requests: int = 0

    @property
    def label(self) -> str:
        return self.login or mask_token(self.token)


@dataclass
class GitHubStats:
    requests: int = 0
    search: int = 0
    core: int = 0
    errors: int = 0
    rate_limited: int = 0


class GitHubPool:
    def __init__(self, settings: Settings, stats=None):
        self.settings = settings
        self.stats = stats
        self.tokens: list[TokenState] = []
        self._sem = asyncio.Semaphore(int(settings.gh.get("core_concurrency", 24)))
        self._client: httpx.AsyncClient | None = None
        self._locks: dict[str, asyncio.Lock] = {}
        self.local = GitHubStats()
        per_min = int(settings.gh.get("search_per_min", 10))
        for tok in settings.github_tokens:
            st = TokenState(token=tok, window=AsyncSlidingWindow(per_min, 60.0))
            self.tokens.append(st)
        self.api = settings.gh.get("api", "https://api.github.com").rstrip("/")
        self.user_agent = settings.gh.get("user_agent", "dashforge/1.0")
        self.timeout = float(settings.gh.get("request_timeout", 35))

    # ------------------------------------------------------------- lifecycle
    async def __aenter__(self):
        self._client = httpx.AsyncClient(
            headers={
                "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": "2022-11-28",
                "User-Agent": self.user_agent,
            },
            timeout=httpx.Timeout(self.timeout, connect=15.0),
            follow_redirects=True,
            limits=httpx.Limits(max_connections=64, max_keepalive_connections=24),
        )
        return self

    async def __aexit__(self, *exc):
        if self._client:
            await self._client.aclose()

    # ---------------------------------------------------------------- tokens
    def _ready(self, st: TokenState, kind: str) -> bool:
        if st.disabled or st.cooldown_until > time.monotonic():
            return False
        if st.remaining is not None and st.remaining <= 3 and st.reset_at > time.time():
            return False
        if kind == "search" and st.window and st.window.available_at() > 0:
            return False
        return True

    async def _pick(self, kind: str) -> TokenState:
        if not self.tokens:
            raise GitHubError("no GitHub tokens configured")
        while True:
            now = time.monotonic()
            ready = [t for t in self.tokens if self._ready(t, kind)]
            if ready:
                ready.sort(key=lambda t: (t.inflight, t.total_requests))
                # add a little randomness among the least loaded
                floor = ready[0].inflight
                choices = [t for t in ready if t.inflight <= floor + 1]
                st = random.choice(choices)
                if kind == "search" and st.window:
                    await st.window.acquire()
                return st
            waits: list[float] = []
            for t in self.tokens:
                if t.disabled:
                    continue
                waits.append(max(0.0, t.cooldown_until - now))
                if kind == "search" and t.window:
                    waits.append(t.window.available_at())
                if t.reset_at > time.time() and t.remaining is not None and t.remaining <= 3:
                    waits.append(t.reset_at - time.time())
            wait = min([w for w in waits if w >= 0] or [5.0])
            await asyncio.sleep(min(max(0.1, wait), 12.0))

    def _update_limits(self, st: TokenState, resp: httpx.Response) -> None:
        rem = resp.headers.get("x-ratelimit-remaining")
        reset = resp.headers.get("x-ratelimit-reset")
        if rem is not None:
            st.remaining = safe_int(rem, st.remaining or 0)
        if reset is not None:
            st.reset_at = float(safe_int(reset, int(st.reset_at)))

    # --------------------------------------------------------------- request
    async def request(
        self,
        method: str,
        url: str,
        *,
        kind: str = "core",
        params: dict | None = None,
        json_body: Any = None,
        headers: dict | None = None,
        accept: str | None = None,
        retries: int = 6,
    ) -> httpx.Response:
        last_err: Exception | None = None
        for attempt in range(retries):
            st = await self._pick(kind)
            hdrs = dict(headers or {})
            hdrs["Authorization"] = f"token {st.token}"
            if accept:
                hdrs["Accept"] = accept
            st.inflight += 1
            try:
                async with self._sem:
                    resp = await self._client.request(
                        method, url, params=params, json=json_body, headers=hdrs
                    )
            except (httpx.HTTPError, asyncio.TimeoutError) as exc:
                st.failures += 1
                self.local.errors += 1
                last_err = exc
                await asyncio.sleep(backoff(attempt, 0.7, 12))
                continue
            finally:
                st.inflight -= 1
                st.total_requests += 1
                self.local.requests += 1
                if kind == "search":
                    self.local.search += 1
                else:
                    self.local.core += 1
                if self.stats:
                    self.stats.inc("github_requests")
                    self.stats.inc("search_requests" if kind == "search" else "core_requests")

            self._update_limits(st, resp)

            if resp.status_code in (200, 201, 202, 204, 304):
                return resp

            if resp.status_code == 401:
                st.disabled = True
                last_err = GitHubError(f"token {st.label} unauthorized")
                continue

            if resp.status_code in (403, 429):
                text = resp.text[:500]
                wait = parse_retry_after(resp.headers, text)
                if wait is None:
                    wait = 30.0
                st.cooldown_until = time.monotonic() + min(max(wait, 1.0), 900.0)
                self.local.rate_limited += 1
                if self.stats:
                    self.stats.inc("checks_rate_limited") if False else None
                # rotate immediately, retry the same call with another token
                continue

            if resp.status_code == 422:
                # invalid search query / validation failure – caller handles
                return resp

            if 500 <= resp.status_code < 600:
                st.failures += 1
                await asyncio.sleep(backoff(attempt, 1.0, 20))
                continue

            return resp

        if last_err:
            raise GitHubError(str(last_err))
        raise GitHubError(f"request failed after {retries} attempts: {method} {url}")

    # ------------------------------------------------------------- endpoints
    async def search_code(
        self,
        q: str,
        page: int = 1,
        per_page: int = 100,
        sort: str | None = None,
        order: str = "desc",
    ) -> dict:
        params: dict[str, Any] = {"q": q, "page": page, "per_page": min(100, per_page)}
        if sort:
            params["sort"] = sort
            params["order"] = order
        resp = await self.request(
            "GET",
            f"{self.api}/search/code",
            kind="search",
            params=params,
            accept="application/vnd.github.text-match+json",
        )
        if resp.status_code == 200:
            return resp.json()
        if resp.status_code == 422:
            return {"total_count": 0, "incomplete_results": True, "items": [], "error": resp.text[:300]}
        raise GitHubError(f"code search failed {resp.status_code}: {resp.text[:200]}")

    async def search_commits(self, q: str, page: int = 1, per_page: int = 100) -> dict:
        resp = await self.request(
            "GET",
            f"{self.api}/search/commits",
            kind="search",
            params={"q": q, "page": page, "per_page": min(100, per_page), "sort": "committer-date", "order": "desc"},
            accept="application/vnd.github+json",
        )
        if resp.status_code == 200:
            return resp.json()
        if resp.status_code == 422:
            return {"total_count": 0, "items": []}
        raise GitHubError(f"commit search failed {resp.status_code}: {resp.text[:200]}")

    async def search_issues(self, q: str, page: int = 1, per_page: int = 100) -> dict:
        resp = await self.request(
            "GET",
            f"{self.api}/search/issues",
            kind="search",
            params={"q": q, "page": page, "per_page": min(100, per_page), "sort": "created", "order": "desc"},
        )
        if resp.status_code == 200:
            return resp.json()
        if resp.status_code == 422:
            return {"total_count": 0, "items": []}
        raise GitHubError(f"issue search failed {resp.status_code}: {resp.text[:200]}")

    async def get_commit(self, repo: str, sha: str) -> dict | None:
        resp = await self.request("GET", f"{self.api}/repos/{repo}/commits/{sha}", kind="core")
        if resp.status_code == 200:
            return resp.json()
        return None

    async def get_json(self, url: str, kind: str = "core") -> dict | None:
        if url.startswith("/"):
            url = self.api + url
        resp = await self.request("GET", url, kind=kind)
        if resp.status_code == 200:
            try:
                return resp.json()
            except Exception:
                return None
        return None

    async def fetch_blob(self, item: dict, max_bytes: int = 900_000) -> str | None:
        """Fetch a code-search item's file content with a raw.githubusercontent fallback."""
        url = item.get("url")
        if not url:
            return None
        resp = await self.request("GET", url, kind="core")
        if resp.status_code == 200:
            try:
                data = resp.json()
            except Exception:
                data = None
            if isinstance(data, dict):
                content = data.get("content")
                encoding = data.get("encoding")
                if content and encoding == "base64":
                    try:
                        raw = base64.b64decode(content)
                        if len(raw) <= max_bytes:
                            return raw.decode("utf-8", "ignore")
                    except Exception:
                        pass
                download = data.get("download_url")
                if download:
                    return await self.fetch_raw(download, max_bytes)
        # fallback: raw.githubusercontent with ref from search URL
        ref = ""
        if url and "ref=" in url:
            ref = url.split("ref=", 1)[1].split("&", 1)[0]
        repo = (item.get("repository") or {}).get("full_name")
        path = item.get("path")
        if repo and path:
            raw_url = f"https://raw.githubusercontent.com/{repo}/{ref or 'HEAD'}/{path}"
            return await self.fetch_raw(raw_url, max_bytes)
        return None

    async def fetch_raw(self, url: str, max_bytes: int = 900_000) -> str | None:
        try:
            resp = await self._client.get(url, timeout=30, follow_redirects=True)
        except httpx.HTTPError:
            return None
        if resp.status_code != 200:
            return None
        content = resp.content
        if len(content) > max_bytes:
            content = content[:max_bytes]
            return content.decode("utf-8", "ignore")
        return content.decode("utf-8", "ignore")

    # --------------------------------------------------------------- bootstrap
    async def bootstrap(self) -> list[dict]:
        """Resolve logins and rate limits for every token (core endpoints only)."""
        if self._client is None:
            raise GitHubError("client not started")
        results: list[dict] = []

        async def one(st: TokenState):
            h = {
                "Authorization": f"token {st.token}",
                "Accept": "application/vnd.github+json",
                "User-Agent": self.user_agent,
            }
            info: dict[str, Any] = {"label": mask_token(st.token)}
            try:
                async with self._sem:
                    r = await self._client.get(f"{self.api}/user", headers=h, timeout=20)
                if r.status_code == 401:
                    st.disabled = True
                    info["status"] = "invalid"
                    return info
                if r.status_code == 200:
                    st.login = r.json().get("login")
                    info["login"] = st.login
                async with self._sem:
                    rl = await self._client.get(f"{self.api}/rate_limit", headers=h, timeout=20)
                if rl.status_code == 200:
                    d = rl.json().get("resources", {})
                    core = d.get("core", {})
                    search = d.get("search", {})
                    st.remaining = core.get("remaining")
                    st.reset_at = core.get("reset", 0)
                    st.window = AsyncSlidingWindow(
                        int(self.settings.gh.get("search_per_min", 10)), 60.0
                    )
                    info["core_remaining"] = core.get("remaining")
                    info["search_remaining"] = search.get("remaining")
                info["status"] = "ok"
            except Exception as exc:
                info["status"] = f"error:{type(exc).__name__}"
            return info

        for row in await asyncio.gather(*[one(t) for t in self.tokens]):
            results.append(row)
        return results

    def snapshot(self) -> list[dict]:
        return [
            {
                "label": t.label,
                "disabled": t.disabled,
                "cooldown_s": max(0, int(t.cooldown_until - time.monotonic())),
                "remaining": t.remaining,
                "inflight": t.inflight,
                "requests": t.total_requests,
            }
            for t in self.tokens
        ]
