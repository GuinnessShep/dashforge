"""Configuration loading, secret import and typed access."""
from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from .util import ensure_dir, load_lines, split_env_list


class ConfigError(RuntimeError):
    pass


@dataclass(frozen=True)
class Region:
    name: str
    label: str
    region_id: str
    base_url: str
    key_kinds: tuple[str, ...]
    order: int = 50

    @property
    def chat_url(self) -> str:
        return self.base_url.rstrip("/") + "/chat/completions"


@dataclass(frozen=True)
class ModelSpec:
    id: str
    label: str
    aliases: tuple[str, ...]
    extra: dict[str, Any] = field(default_factory=dict)
    primary: bool = False

    @property
    def alias_list(self) -> list[str]:
        out = [self.id]
        for a in self.aliases:
            if a not in out:
                out.append(a)
        return out


@dataclass
class Settings:
    home: Path
    raw: dict[str, Any]
    regions: list[Region]
    models: list[ModelSpec]
    github_tokens: list[str]
    proxies: list[str]
    db_path: Path
    evidence_dir: Path
    exports_dir: Path
    logs_dir: Path
    tokens_file: Path
    proxies_file: Path
    vault_repo: str | None = None
    vault_token: str | None = None

    # ---- typed shortcuts -------------------------------------------------
    @property
    def gh(self) -> dict[str, Any]:
        return self.raw.get("github", {})

    @property
    def harvest_cfg(self) -> dict[str, Any]:
        return self.raw.get("harvest", {})

    @property
    def validation_cfg(self) -> dict[str, Any]:
        return self.raw.get("validation", {})

    @property
    def proxy_cfg(self) -> dict[str, Any]:
        return self.raw.get("proxy", {})

    @property
    def export_cfg(self) -> dict[str, Any]:
        return self.raw.get("export", {})

    @property
    def publish_cfg(self) -> dict[str, Any]:
        return self.raw.get("publish", {})

    @property
    def logging_cfg(self) -> dict[str, Any]:
        return self.raw.get("logging", {})

    def regions_for(self, key_kind: str) -> list[Region]:
        return sorted(
            [r for r in self.regions if key_kind in r.key_kinds],
            key=lambda r: r.order,
        )

    @property
    def primary_model(self) -> ModelSpec:
        for m in self.models:
            if m.primary:
                return m
        return self.models[0]

    def flagships(self) -> list[ModelSpec]:
        return list(self.models)


def _load_yaml(path: Path) -> dict[str, Any]:
    if not path.exists():
        raise ConfigError(f"missing config file: {path}")
    with path.open("r", encoding="utf-8") as fh:
        data = yaml.safe_load(fh) or {}
    if not isinstance(data, dict):
        raise ConfigError(f"invalid yaml root in {path}")
    return data


def _deep_merge(base: dict, extra: dict) -> dict:
    out = dict(base)
    for k, v in extra.items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _deep_merge(out[k], v)
        else:
            out[k] = v
    return out


def load_settings(home: str | Path | None = None) -> Settings:
    root = Path(home or os.environ.get("DASHFORGE_HOME") or Path.cwd()).resolve()
    cfg_dir = root / "config"
    settings = _load_yaml(cfg_dir / "settings.yaml")
    models_raw = _load_yaml(cfg_dir / "models.yaml")

    # local override (not committed)
    local = cfg_dir / "settings.local.yaml"
    if local.exists():
        settings = _deep_merge(settings, _load_yaml(local))

    storage = settings.get("storage", {})
    secrets_cfg = settings.get("secrets", {})

    db_path = (root / storage.get("db", "data/dashforge.db")).resolve()
    evidence_dir = (root / storage.get("evidence", "data/evidence")).resolve()
    exports_dir = (root / storage.get("exports", "exports")).resolve()
    logs_dir = (root / storage.get("logs", "data/logs")).resolve()

    tokens_file = (root / secrets_cfg.get("tokens_file", "secrets/github_tokens.txt")).resolve()
    proxies_file = (root / secrets_cfg.get("proxies_file", "secrets/proxies.txt")).resolve()

    tokens = split_env_list(os.environ.get("GITHUB_TOKENS"))
    if not tokens:
        tokens = load_lines(tokens_file)
    proxies = split_env_list(os.environ.get("DASHSCOPE_PROXIES"))
    if not proxies:
        proxies = load_lines(proxies_file)

    # de-duplicate preserving order
    tokens = list(dict.fromkeys(tokens))
    proxies = list(dict.fromkeys(proxies))

    regions: list[Region] = []
    for r in models_raw.get("regions", []):
        regions.append(
            Region(
                name=r["name"],
                label=r.get("label", r["name"]),
                region_id=r.get("region_id", ""),
                base_url=r["base_url"],
                key_kinds=tuple(r.get("key_kinds", ["standard"])),
                order=int(r.get("order", 50)),
            )
        )
    models: list[ModelSpec] = []
    for m in models_raw.get("models", []):
        models.append(
            ModelSpec(
                id=m["id"],
                label=m.get("label", m["id"]),
                aliases=tuple(m.get("aliases", [])),
                extra=dict(m.get("extra", {})),
                primary=bool(m.get("primary", False)),
            )
        )
    if not regions:
        raise ConfigError("no regions configured")
    if not models:
        raise ConfigError("no models configured")

    vault_token = os.environ.get(secrets_cfg.get("vault_token_env", "VAULT_TOKEN")) or None
    vault_repo = os.environ.get(secrets_cfg.get("vault_repo_env", "VAULT_REPO")) or None

    s = Settings(
        home=root,
        raw=settings,
        regions=regions,
        models=models,
        github_tokens=tokens,
        proxies=proxies,
        db_path=db_path,
        evidence_dir=evidence_dir,
        exports_dir=exports_dir,
        logs_dir=logs_dir,
        tokens_file=tokens_file,
        proxies_file=proxies_file,
        vault_repo=vault_repo,
        vault_token=vault_token,
    )
    return s


def ensure_layout(settings: Settings) -> None:
    for p in (
        settings.db_path.parent,
        settings.evidence_dir,
        settings.exports_dir,
        settings.logs_dir,
        settings.home / "secrets",
        settings.home / "data",
    ):
        ensure_dir(p)


TOKEN_RE = re.compile(r"^(ghp_|gho_|ghu_|ghs_|ghr_|github_pat_)", re.I)
PROXY_RE = re.compile(r"^(https?|socks5h?)://", re.I)


def import_resource_file(settings: Settings, path: str | Path, force: bool = False) -> tuple[int, int]:
    """Extract GitHub tokens and proxies from a text resource file.

    Returns (tokens_written, proxies_written). Existing secret files are only
    replaced when force=True; otherwise new entries are appended.
    """
    src = Path(path)
    if not src.exists():
        raise ConfigError(f"resource file not found: {src}")
    tokens: list[str] = []
    proxies: list[str] = []
    for line in src.read_text(encoding="utf-8", errors="ignore").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or line.startswith("["):
            continue
        if TOKEN_RE.match(line):
            tokens.append(line)
        elif PROXY_RE.match(line):
            proxies.append(line)
        else:
            # allow key=value form
            if "=" in line:
                k, v = line.split("=", 1)
                v = v.strip()
                if TOKEN_RE.match(v):
                    tokens.append(v)
                elif PROXY_RE.match(v):
                    proxies.append(v)
    tokens = list(dict.fromkeys(tokens))
    proxies = list(dict.fromkeys(proxies))

    if force or not settings.tokens_file.exists():
        settings.tokens_file.write_text("\n".join(tokens) + "\n", encoding="utf-8")
    else:
        old = set(load_lines(settings.tokens_file))
        merged = list(dict.fromkeys([*old, *tokens]))
        settings.tokens_file.write_text("\n".join(merged) + "\n", encoding="utf-8")

    if force or not settings.proxies_file.exists():
        settings.proxies_file.write_text("\n".join(proxies) + "\n", encoding="utf-8")
    else:
        old = set(load_lines(settings.proxies_file))
        merged = list(dict.fromkeys([*old, *proxies]))
        settings.proxies_file.write_text("\n".join(merged) + "\n", encoding="utf-8")

    settings.github_tokens = load_lines(settings.tokens_file)
    settings.proxies = load_lines(settings.proxies_file)
    return len(tokens), len(proxies)
