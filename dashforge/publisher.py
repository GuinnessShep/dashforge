"""Private GitHub vault: durable state + private key exports across Actions runs."""
from __future__ import annotations

import base64
import gzip
import json
import logging
import os
import time
from pathlib import Path

import httpx

from .config import Settings
from .util import atomic_write, iso, utcnow

log = logging.getLogger("dashforge.publish")

API = "https://api.github.com"


class VaultError(RuntimeError):
    pass


class Vault:
    def __init__(self, token: str | None, repo: str | None):
        if not token:
            raise VaultError("VAULT_TOKEN is not set")
        if not repo or "/" not in repo:
            raise VaultError("VAULT_REPO must be owner/name")
        self.token = token
        self.repo = repo
        self.client = httpx.Client(
            headers={
                "Authorization": f"token {token}",
                "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": "2022-11-28",
                "User-Agent": "dashforge/1.0",
            },
            timeout=60,
            follow_redirects=True,
        )

    def close(self) -> None:
        self.client.close()

    # ------------------------------------------------------------- repo/files
    def ensure_repo(self, private: bool = True) -> None:
        r = self.client.get(f"{API}/repos/{self.repo}")
        if r.status_code == 200:
            return
        if r.status_code != 404:
            raise VaultError(f"repo check failed: {r.status_code} {r.text[:200]}")
        name = self.repo.split("/", 1)[1]
        body = {"name": name, "private": private, "auto_init": False, "description": "DashForge vault (private)"}
        r = self.client.post(f"{API}/user/repos", json=body)
        if r.status_code not in (200, 201, 422):
            raise VaultError(f"repo create failed: {r.status_code} {r.text[:300]}")
        log.info("vault repo ready: %s", self.repo)

    def get_file(self, path: str) -> tuple[bytes, str | None] | None:
        r = self.client.get(f"{API}/repos/{self.repo}/contents/{path}")
        if r.status_code == 404:
            return None
        if r.status_code != 200:
            raise VaultError(f"get {path} failed: {r.status_code} {r.text[:200]}")
        data = r.json()
        content = data.get("content") or ""
        if content:
            raw = base64.b64decode(content)
        elif data.get("download_url"):
            dr = self.client.get(data["download_url"])
            if dr.status_code != 200:
                raise VaultError(f"download {path} failed: {dr.status_code}")
            raw = dr.content
        else:
            raw = b""
        return raw, data.get("sha")

    def put_file(self, path: str, data: bytes, message: str, *, attempts: int = 4) -> None:
        for attempt in range(attempts):
            existing = self.get_file(path)
            sha = existing[1] if existing else None
            body = {
                "message": message,
                "content": base64.b64encode(data).decode("ascii"),
            }
            if sha:
                body["sha"] = sha
            r = self.client.put(f"{API}/repos/{self.repo}/contents/{path}", json=body)
            if r.status_code in (200, 201):
                return
            if r.status_code in (409, 422):
                time.sleep(1.5 * (attempt + 1))
                continue
            raise VaultError(f"put {path} failed: {r.status_code} {r.text[:300]}")
        raise VaultError(f"put {path} failed after retries")

    # ---------------------------------------------------------------- state
    def push_state(self, settings: Settings, exports: Path) -> dict:
        self.ensure_repo(private=True)
        state_path = settings.publish_cfg.get("state_path", "state/dashforge.db.gz")
        db_bytes = settings.db_path.read_bytes()
        compressed = gzip.compress(db_bytes, compresslevel=6)
        self.put_file(state_path, compressed, "state: update database")

        files = [
            "report.md",
            "stats.json",
            "working_keys.txt",
            "working_keys.jsonl",
            "working_keys.csv",
            "proofs.jsonl",
            "auth_only.jsonl",
            "README.md",
        ]
        uploaded = []
        for name in files:
            p = exports / name
            if p.exists():
                self.put_file(f"vault/{name}", p.read_bytes(), f"vault: {name}")
                uploaded.append(name)

        manifest = {
            "updated_at": iso(),
            "db_bytes": len(db_bytes),
            "db_gz_bytes": len(compressed),
            "exports": uploaded,
        }
        self.put_file(
            "state/manifest.json",
            json.dumps(manifest, indent=1).encode(),
            "state: manifest",
        )
        return manifest

    def pull_state(self, settings: Settings, *, force: bool = True) -> bool:
        state_path = settings.publish_cfg.get("state_path", "state/dashforge.db.gz")
        got = self.get_file(state_path)
        if not got:
            log.warning("vault has no state yet: %s", state_path)
            return False
        raw, _ = got
        db_bytes = gzip.decompress(raw)
        old_size = settings.db_path.stat().st_size if settings.db_path.exists() else -1
        if not force and old_size > len(db_bytes):
            return False
        settings.db_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = settings.db_path.with_suffix(".pull.tmp")
        tmp.write_bytes(db_bytes)
        os.replace(tmp, settings.db_path)
        log.info("pulled state: %s bytes", len(db_bytes))
        return True
