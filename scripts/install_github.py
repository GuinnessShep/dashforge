"""Create the public forge repo + private vault, push code, set secrets, trigger Actions.

Usage:
  python scripts/install_github.py --repo dashforge --vault dashforge-vault

Requires: PyNaCl (installed), git, network.
The first token that can access /user is used as the owner.  All valid tokens are
stored in the GH_TOKEN_POOL secret; proxies in DASHSCOPE_PROXIES.
"""
from __future__ import annotations

import argparse
import base64
import json
import os
import subprocess
import sys
import time
from pathlib import Path
from urllib.parse import quote

import httpx
from nacl import encoding, public

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from dashforge.config import load_settings  # noqa: E402
from dashforge.util import load_lines  # noqa: E402

API = "https://api.github.com"


def hdr(token: str) -> dict:
    return {
        "Authorization": f"token {token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "dashforge-installer/1.0",
    }


def git(*args: str, env: dict | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", *args],
        cwd=ROOT,
        check=True,
        text=True,
        capture_output=True,
        env=env,
    )


def pick_owner(client: httpx.Client, tokens: list[str]) -> tuple[str, str]:
    for tok in tokens:
        r = client.get(f"{API}/user", headers=hdr(tok))
        if r.status_code == 200:
            login = r.json().get("login")
            if login:
                return tok, login
    raise SystemExit("no valid GitHub token found")


def ensure_repo(client: httpx.Client, token: str, login: str, name: str, private: bool) -> str:
    full = f"{login}/{name}"
    r = client.get(f"{API}/repos/{full}", headers=hdr(token))
    if r.status_code == 200:
        return full
    body = {
        "name": name,
        "private": private,
        "auto_init": False,
        "description": "DashForge — DashScope leak forge" if not private else "DashForge private vault",
        "has_issues": True,
        "has_wiki": False,
    }
    r = client.post(f"{API}/user/repos", headers=hdr(token), json=body)
    if r.status_code in (200, 201):
        return full
    raise SystemExit(f"cannot create {full}: {r.status_code} {r.text[:400]}")


def encrypt_secret(public_key: str, value: str) -> str:
    pk = public.PublicKey(base64.b64decode(public_key), encoder=encoding.Base64)
    sealed = public.SealedBox(pk).encrypt(value.encode("utf-8"))
    return base64.b64encode(sealed).decode("ascii")


def set_secret(client: httpx.Client, token: str, repo: str, name: str, value: str) -> None:
    r = client.get(f"{API}/repos/{repo}/actions/secrets/public-key", headers=hdr(token))
    if r.status_code != 200:
        raise SystemExit(f"public-key failed for {repo}: {r.status_code} {r.text[:300]}")
    d = r.json()
    enc = encrypt_secret(d["key"], value)
    r = client.put(
        f"{API}/repos/{repo}/actions/secrets/{name}",
        headers=hdr(token),
        json={"encrypted_value": enc, "key_id": d["key_id"]},
    )
    if r.status_code not in (201, 204):
        raise SystemExit(f"set secret {name} failed: {r.status_code} {r.text[:300]}")
    print(f"  secret {name}: ok")


def push_code(token: str, login: str, repo: str) -> None:
    git("init", "-b", "main")
    git("config", "user.name", login)
    git("config", "user.email", f"{login}@users.noreply.github.com")
    git("add", "-A")
    if subprocess.run(["git", "diff", "--cached", "--quiet"], cwd=ROOT).returncode != 0:
        git("commit", "-m", "DashForge v1: harvester + strict flagship validator + 24/7 workflows")
    remote = f"https://x-access-token:{token}@github.com/{repo}.git"
    remotes = git("remote").stdout.split()
    if "origin" in remotes:
        git("remote", "set-url", "origin", remote)
    else:
        git("remote", "add", "origin", remote)
    git("push", "-u", "origin", "main")
    # keep the token out of .git/config after a successful push
    git("remote", "set-url", "origin", f"https://github.com/{repo}.git")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--repo", default="dashforge")
    ap.add_argument("--vault", default="dashforge-vault")
    ap.add_argument("--token", default=None)
    ap.add_argument("--no-push", action="store_true")
    ap.add_argument("--no-trigger", action="store_true")
    args = ap.parse_args()

    settings = load_settings(ROOT)
    tokens = settings.github_tokens or load_lines(settings.tokens_file)
    if not tokens:
        raise SystemExit("no tokens")
    if args.token:
        tokens = [args.token, *[t for t in tokens if t != args.token]]

    with httpx.Client(timeout=60, follow_redirects=True) as client:
        token, login = pick_owner(client, tokens)
        print(f"owner: {login} (token {token[:8]}...)")
        repo = ensure_repo(client, token, login, args.repo, private=False)
        vault = ensure_repo(client, token, login, args.vault, private=True)
        print(f"repo:  https://github.com/{repo}")
        print(f"vault: https://github.com/{vault} (private)")

        if not args.no_push:
            push_code(token, login, repo)
            print("code pushed")

        print("setting secrets...")
        set_secret(client, token, repo, "GH_TOKEN_POOL", "\n".join(tokens))
        set_secret(client, token, repo, "DASHSCOPE_PROXIES", "\n".join(settings.proxies))
        set_secret(client, token, repo, "VAULT_TOKEN", token)
        set_secret(client, token, repo, "VAULT_REPO", vault)

        # enable actions (best effort)
        r = client.put(
            f"{API}/repos/{repo}/actions/permissions",
            headers=hdr(token),
            json={"enabled": True, "allowed_actions": "all"},
        )
        print(f"actions permissions: {r.status_code}")

        if not args.no_trigger:
            time.sleep(2)
            r = client.post(
                f"{API}/repos/{repo}/actions/workflows/forge.yml/dispatches",
                headers=hdr(token),
                json={"ref": "main"},
            )
            print(f"workflow dispatch: {r.status_code}")
            time.sleep(3)
            r = client.get(f"{API}/repos/{repo}/actions/runs", headers=hdr(token), params={"per_page": 3})
            if r.status_code == 200:
                for run in r.json().get("workflow_runs", []):
                    print(f"  run {run['id']}: {run['html_url']} [{run['status']}]")

        print(f"\nDONE\n  https://github.com/{repo}\n  https://github.com/{vault}")
        print("Secrets are set. Actions will run every 5 minutes.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
