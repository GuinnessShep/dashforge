"""SQLite storage: candidates, provenance, checks, query shards, run state."""
from __future__ import annotations

import json
import sqlite3
import threading
from pathlib import Path
from typing import Any, Iterable, Sequence

from .util import iso, after, utcnow


SCHEMA = """
PRAGMA journal_mode=WAL;
PRAGMA synchronous=NORMAL;
PRAGMA foreign_keys=ON;
PRAGMA busy_timeout=8000;

CREATE TABLE IF NOT EXISTS keys (
    key          TEXT PRIMARY KEY,
    kind         TEXT NOT NULL DEFAULT 'standard',
    status       TEXT NOT NULL DEFAULT 'new',
    region       TEXT,
    best_model   TEXT,
    models       TEXT,
    confidence   REAL NOT NULL DEFAULT 0,
    source       TEXT,
    repo         TEXT,
    path         TEXT,
    url          TEXT,
    context      TEXT,
    first_seen   TEXT NOT NULL,
    last_seen    TEXT NOT NULL,
    last_checked TEXT,
    next_check   TEXT,
    check_count  INTEGER NOT NULL DEFAULT 0,
    provenance   INTEGER NOT NULL DEFAULT 1,
    error_code   TEXT,
    latency_ms   INTEGER,
    first_working TEXT,
    working_count INTEGER NOT NULL DEFAULT 0,
    proof        TEXT
);
CREATE INDEX IF NOT EXISTS idx_keys_status ON keys(status, next_check);
CREATE INDEX IF NOT EXISTS idx_keys_working ON keys(status, first_working);
CREATE INDEX IF NOT EXISTS idx_keys_model ON keys(best_model);

CREATE TABLE IF NOT EXISTS sources (
    key     TEXT NOT NULL,
    repo    TEXT,
    path    TEXT,
    url     TEXT,
    query   TEXT,
    seen_at TEXT NOT NULL,
    PRIMARY KEY (key, repo, path)
);
CREATE INDEX IF NOT EXISTS idx_sources_key ON sources(key);

CREATE TABLE IF NOT EXISTS checks (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    key         TEXT NOT NULL,
    ts          TEXT NOT NULL,
    region      TEXT,
    model       TEXT,
    alias       TEXT,
    endpoint    TEXT,
    http_status INTEGER,
    code        TEXT,
    message     TEXT,
    category    TEXT,
    ok          INTEGER NOT NULL DEFAULT 0,
    content     TEXT,
    usage       TEXT,
    latency_ms  INTEGER,
    proxy       TEXT,
    request_id  TEXT
);
CREATE INDEX IF NOT EXISTS idx_checks_key ON checks(key, ts);
CREATE INDEX IF NOT EXISTS idx_checks_ok ON checks(ok, ts);

CREATE TABLE IF NOT EXISTS queries (
    id        INTEGER PRIMARY KEY AUTOINCREMENT,
    q         TEXT NOT NULL UNIQUE,
    kind      TEXT NOT NULL DEFAULT 'code',
    priority  INTEGER NOT NULL DEFAULT 50,
    page      INTEGER NOT NULL DEFAULT 1,
    total     INTEGER,
    done      INTEGER NOT NULL DEFAULT 0,
    found     INTEGER NOT NULL DEFAULT 0,
    parent    TEXT,
    depth     INTEGER NOT NULL DEFAULT 0,
    created   TEXT NOT NULL,
    last_run  TEXT,
    next_run  TEXT
);
CREATE INDEX IF NOT EXISTS idx_queries_pick ON queries(kind, done, next_run, priority);

CREATE TABLE IF NOT EXISTS commits (
    sha    TEXT PRIMARY KEY,
    repo   TEXT,
    ts     TEXT,
    found  INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS blobs (
    sha        TEXT PRIMARY KEY,
    repo       TEXT,
    path       TEXT,
    fetched_at TEXT NOT NULL,
    keys_found INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS kv (
    k TEXT PRIMARY KEY,
    v TEXT
);

CREATE TABLE IF NOT EXISTS runs (
    id       INTEGER PRIMARY KEY AUTOINCREMENT,
    mode     TEXT,
    started  TEXT,
    finished TEXT,
    stats    TEXT
);
"""


class Database:
    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(self.path), check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.lock = threading.RLock()
        with self.lock:
            self.conn.executescript(SCHEMA)
            self.conn.commit()

    # ------------------------------------------------------------------ keys
    def add_key(
        self,
        key: str,
        kind: str,
        *,
        source: str = "github",
        repo: str | None = None,
        path: str | None = None,
        url: str | None = None,
        context: str | None = None,
        confidence: float = 0.0,
        query: str | None = None,
    ) -> bool:
        now = iso()
        context = (context or "")[:800]
        inserted = False
        with self.lock:
            cur = self.conn.execute(
                """
                INSERT OR IGNORE INTO keys
                  (key, kind, status, confidence, source, repo, path, url, context,
                   first_seen, last_seen)
                VALUES (?, ?, 'new', ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (key, kind, float(confidence), source, repo, path, url, context, now, now),
            )
            inserted = cur.rowcount > 0
            if not inserted:
                self.conn.execute(
                    """
                    UPDATE keys SET last_seen=?,
                        confidence=MAX(confidence, ?),
                        provenance=provenance+1
                    WHERE key=?
                    """,
                    (now, float(confidence), key),
                )
            if repo or path:
                self.conn.execute(
                    """
                    INSERT OR IGNORE INTO sources(key, repo, path, url, query, seen_at)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (key, repo, path, url, query, now),
                )
            self.conn.commit()
        return inserted

    def get_key(self, key: str) -> sqlite3.Row | None:
        with self.lock:
            return self.conn.execute("SELECT * FROM keys WHERE key=?", (key,)).fetchone()

    def claim_key(self) -> sqlite3.Row | None:
        """Atomically claim one new or due key for validation."""
        now = iso()
        with self.lock:
            row = self.conn.execute(
                """
                SELECT key FROM keys
                WHERE status='new'
                   OR (status IN ('working','arrearage','exhausted','no_access','dead',
                                  'rate_limited','transient','error','ip_blocked')
                       AND (next_check IS NULL OR next_check <= ?))
                ORDER BY CASE status WHEN 'new' THEN 0 ELSE 1 END,
                         confidence DESC,
                         COALESCE(next_check, '') ASC
                LIMIT 1
                """,
                (now,),
            ).fetchone()
            if row is None:
                return None
            self.conn.execute(
                "UPDATE keys SET status='checking', last_checked=? WHERE key=?",
                (now, row["key"]),
            )
            self.conn.commit()
            return self.conn.execute("SELECT * FROM keys WHERE key=?", (row["key"],)).fetchone()

    def finish_key(
        self,
        key: str,
        status: str,
        *,
        region: str | None = None,
        best_model: str | None = None,
        models: dict | None = None,
        error_code: str | None = None,
        latency_ms: int | None = None,
        next_check: str | None = None,
        proof: dict | None = None,
    ) -> None:
        now = iso()
        with self.lock:
            if status == "working":
                self.conn.execute(
                    """
                    UPDATE keys SET status=?, region=?, best_model=?, models=?, error_code=?,
                        latency_ms=?, next_check=?, last_checked=?,
                        first_working=COALESCE(first_working, ?),
                        working_count=working_count+1,
                        proof=COALESCE(?, proof),
                        check_count=check_count+1
                    WHERE key=?
                    """,
                    (
                        status,
                        region,
                        best_model,
                        json.dumps(models or {}, ensure_ascii=False),
                        error_code,
                        latency_ms,
                        next_check,
                        now,
                        now,
                        json.dumps(proof or {}, ensure_ascii=False),
                        key,
                    ),
                )
            else:
                self.conn.execute(
                    """
                    UPDATE keys SET status=?, region=COALESCE(?, region),
                        models=?, error_code=?, latency_ms=?, next_check=?, last_checked=?,
                        check_count=check_count+1
                    WHERE key=?
                    """,
                    (
                        status,
                        region,
                        json.dumps(models or {}, ensure_ascii=False),
                        error_code,
                        latency_ms,
                        next_check,
                        now,
                        key,
                    ),
                )
            self.conn.commit()

    def record_check(
        self,
        key: str,
        region_name: str | None,
        model: str | None,
        alias: str | None,
        endpoint: str | None,
        http_status: int | None,
        code: str | None,
        message: str | None,
        category: str,
        ok: bool,
        content: str | None = None,
        usage: dict | None = None,
        latency_ms: int | None = None,
        proxy: str | None = None,
        request_id: str | None = None,
    ) -> None:
        with self.lock:
            self.conn.execute(
                """
                INSERT INTO checks(key, ts, region, model, alias, endpoint, http_status,
                    code, message, category, ok, content, usage, latency_ms, proxy, request_id)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    key,
                    iso(),
                    region_name,
                    model,
                    alias,
                    endpoint,
                    http_status,
                    (code or "")[:120],
                    (message or "")[:800],
                    category,
                    1 if ok else 0,
                    (content or "")[:1000],
                    json.dumps(usage or {}, ensure_ascii=False),
                    latency_ms,
                    _proxy_id(proxy),
                    request_id,
                ),
            )
            self.conn.commit()

    def reset_stale(self, minutes: int = 15) -> int:
        cutoff = after(minutes=-minutes)
        with self.lock:
            cur = self.conn.execute(
                "UPDATE keys SET status='new' WHERE status='checking' AND (last_checked IS NULL OR last_checked < ?)",
                (cutoff,),
            )
            self.conn.commit()
            return cur.rowcount

    # --------------------------------------------------------------- queries
    def enqueue_queries(self, queries: Iterable[tuple[str, str, int, int, str | None]], depth: int = 0) -> int:
        now = iso()
        added = 0
        with self.lock:
            for q, kind, priority, parent_depth, parent in queries:
                cur = self.conn.execute(
                    """
                    INSERT OR IGNORE INTO queries(q, kind, priority, parent, depth, created)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (q, kind, priority, parent, parent_depth, now),
                )
                added += max(0, cur.rowcount)
                self.conn.execute(
                    "UPDATE queries SET priority=? WHERE q=?",
                    (priority, q),
                )
            self.conn.commit()
        return added

    def next_query(self, kinds: Sequence[str] = ("code",)) -> sqlite3.Row | None:
        now = iso()
        placeholders = ",".join("?" for _ in kinds)
        with self.lock:
            return self.conn.execute(
                f"""
                SELECT * FROM queries
                WHERE kind IN ({placeholders}) AND done=0
                  AND (next_run IS NULL OR next_run <= ?)
                ORDER BY priority DESC, id ASC
                LIMIT 1
                """,
                (*kinds, now),
            ).fetchone()

    def update_query(
        self,
        query_id: int,
        *,
        page: int | None = None,
        total: int | None = None,
        done: bool | None = None,
        found_inc: int = 0,
        cooldown_s: int = 0,
    ) -> None:
        sets: list[str] = ["last_run=?"]
        vals: list[Any] = [iso()]
        if page is not None:
            sets.append("page=?")
            vals.append(page)
        if total is not None:
            sets.append("total=?")
            vals.append(total)
        if done is not None:
            sets.append("done=?")
            vals.append(1 if done else 0)
        if found_inc:
            sets.append("found=found+?")
            vals.append(found_inc)
        if cooldown_s:
            sets.append("next_run=?")
            vals.append(after(seconds=cooldown_s))
        vals.append(query_id)
        with self.lock:
            self.conn.execute(f"UPDATE queries SET {', '.join(sets)} WHERE id=?", vals)
            self.conn.commit()

    def query_stats(self) -> dict:
        with self.lock:
            rows = self.conn.execute(
                "SELECT kind, COUNT(*) n, SUM(done) done, SUM(found) found FROM queries GROUP BY kind"
            ).fetchall()
            return {r["kind"]: {"total": r["n"], "done": r["done"] or 0, "found": r["found"] or 0} for r in rows}

    # ------------------------------------------------------------ provenance
    def mark_blob(self, sha: str, repo: str | None = None, path: str | None = None) -> bool:
        """Claim a blob; returns True if this process should fetch it."""
        with self.lock:
            cur = self.conn.execute(
                "INSERT OR IGNORE INTO blobs(sha, repo, path, fetched_at) VALUES (?, ?, ?, ?)",
                (sha, repo, path, iso()),
            )
            self.conn.commit()
            return cur.rowcount > 0

    def update_blob(self, sha: str, keys_found: int) -> None:
        with self.lock:
            self.conn.execute("UPDATE blobs SET keys_found=? WHERE sha=?", (keys_found, sha))
            self.conn.commit()

    def mark_commit(self, sha: str, repo: str, ts: str, found: int = 0) -> bool:
        with self.lock:
            cur = self.conn.execute(
                "INSERT OR IGNORE INTO commits(sha, repo, ts, found) VALUES (?, ?, ?, ?)",
                (sha, repo, ts, found),
            )
            self.conn.commit()
            return cur.rowcount > 0

    def set_commit_found(self, sha: str, found: int) -> None:
        with self.lock:
            self.conn.execute("UPDATE commits SET found=? WHERE sha=?", (found, sha))
            self.conn.commit()

    # -------------------------------------------------------------------- kv
    def kv_get(self, k: str, default: str | None = None) -> str | None:
        with self.lock:
            row = self.conn.execute("SELECT v FROM kv WHERE k=?", (k,)).fetchone()
            return row["v"] if row else default

    def kv_set(self, k: str, v: str) -> None:
        with self.lock:
            self.conn.execute(
                "INSERT INTO kv(k, v) VALUES (?, ?) ON CONFLICT(k) DO UPDATE SET v=excluded.v",
                (k, v),
            )
            self.conn.commit()

    # ------------------------------------------------------------------ runs
    def run_start(self, mode: str) -> int:
        with self.lock:
            cur = self.conn.execute("INSERT INTO runs(mode, started) VALUES (?, ?)", (mode, iso()))
            self.conn.commit()
            return int(cur.lastrowid)

    def run_end(self, run_id: int, stats: dict) -> None:
        with self.lock:
            self.conn.execute(
                "UPDATE runs SET finished=?, stats=? WHERE id=?",
                (iso(), json.dumps(stats, ensure_ascii=False), run_id),
            )
            self.conn.commit()

    # ----------------------------------------------------------------- stats
    def status_counts(self) -> dict[str, int]:
        with self.lock:
            rows = self.conn.execute("SELECT status, COUNT(*) n FROM keys GROUP BY status").fetchall()
            return {r["status"]: r["n"] for r in rows}

    def stats(self) -> dict:
        with self.lock:
            total = self.conn.execute("SELECT COUNT(*) n FROM keys").fetchone()["n"]
            by_status = self.status_counts()
            by_model = {
                r["best_model"]: r["n"]
                for r in self.conn.execute(
                    "SELECT best_model, COUNT(*) n FROM keys WHERE status='working' GROUP BY best_model"
                ).fetchall()
            }
            by_region = {
                r["region"]: r["n"]
                for r in self.conn.execute(
                    "SELECT region, COUNT(*) n FROM keys WHERE status='working' GROUP BY region"
                ).fetchall()
            }
            by_kind = {
                f"{r['kind']}:{r['status']}": r["n"]
                for r in self.conn.execute(
                    "SELECT kind, status, COUNT(*) n FROM keys GROUP BY kind, status"
                ).fetchall()
            }
            checks_24h = {
                r["category"]: r["n"]
                for r in self.conn.execute(
                    "SELECT category, COUNT(*) n FROM checks WHERE ts >= ? GROUP BY category",
                    (after(days=-1),),
                ).fetchall()
            }
            top_sources = [
                {"repo": r["repo"], "n": r["n"]}
                for r in self.conn.execute(
                    "SELECT repo, COUNT(*) n FROM sources WHERE repo IS NOT NULL GROUP BY repo ORDER BY n DESC LIMIT 10"
                ).fetchall()
            ]
            recent = [
                dict(r)
                for r in self.conn.execute(
                    "SELECT key, best_model, region, first_working, provenance FROM keys WHERE status='working' ORDER BY first_working DESC LIMIT 10"
                ).fetchall()
            ]
            checked = self.conn.execute(
                "SELECT COUNT(*) n FROM keys WHERE last_checked IS NOT NULL"
            ).fetchone()["n"]
            return {
                "total_keys": total,
                "checked_keys": checked,
                "by_status": by_status,
                "by_kind": by_kind,
                "working_by_model": by_model,
                "working_by_region": by_region,
                "checks_24h": checks_24h,
                "top_sources": top_sources,
                "recent_working": recent,
            }

    def rows_by_status(self, statuses: Sequence[str]) -> list[sqlite3.Row]:
        placeholders = ",".join("?" for _ in statuses)
        with self.lock:
            return self.conn.execute(
                f"SELECT * FROM keys WHERE status IN ({placeholders}) ORDER BY first_working DESC, first_seen DESC",
                tuple(statuses),
            ).fetchall()

    def working_rows(self) -> list[sqlite3.Row]:
        with self.lock:
            return self.conn.execute(
                "SELECT * FROM keys WHERE status='working' ORDER BY first_working DESC"
            ).fetchall()

    def checks_for(self, key: str, limit: int = 20) -> list[sqlite3.Row]:
        with self.lock:
            return self.conn.execute(
                "SELECT * FROM checks WHERE key=? ORDER BY id DESC LIMIT ?", (key, limit)
            ).fetchall()

    def recent_checks(self, limit: int = 100) -> list[sqlite3.Row]:
        with self.lock:
            return self.conn.execute("SELECT * FROM checks ORDER BY id DESC LIMIT ?", (limit,)).fetchall()

    def prune(self, days: int = 30) -> None:
        cutoff = after(days=-days)
        with self.lock:
            self.conn.execute("DELETE FROM checks WHERE ts < ?", (cutoff,))
            self.conn.execute("DELETE FROM blobs WHERE fetched_at < ?", (cutoff,))
            self.conn.commit()

    def vacuum(self) -> None:
        with self.lock:
            self.conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            self.conn.commit()

    def close(self) -> None:
        with self.lock:
            self.conn.commit()
            self.conn.close()


def _proxy_id(proxy: str | None) -> str | None:
    if not proxy:
        return "direct"
    # never store credentials in checks
    try:
        tail = proxy.rsplit("@", 1)[-1]
        return tail
    except Exception:
        return proxy
