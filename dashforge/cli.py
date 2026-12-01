"""DashForge command line interface."""
from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import sys
from logging.handlers import RotatingFileHandler
from pathlib import Path

from rich.console import Console
from rich.table import Table

from .config import ConfigError, ensure_layout, import_resource_file, load_settings
from .db import Database
from .exporter import Exporter
from .github_client import GitHubPool
from .orchestrator import Forge
from .proxies import ProxyPool
from .publisher import Vault, VaultError
from .util import Stats, ensure_dir, mask_key

console = Console()
log = logging.getLogger("dashforge")


def setup_logging(settings, level: str) -> None:
    ensure_dir(settings.logs_dir)
    root = logging.getLogger()
    root.setLevel(getattr(logging, level.upper(), logging.INFO))
    root.handlers.clear()
    fmt = logging.Formatter("%(asctime)s %(levelname)-7s %(name)-22s %(message)s", "%H:%M:%S")
    sh = logging.StreamHandler(sys.stderr)
    sh.setFormatter(fmt)
    root.addHandler(sh)
    fh = RotatingFileHandler(
        settings.logs_dir / "dashforge.log",
        maxBytes=20_000_000,
        backupCount=int(settings.logging_cfg.get("keep_files", 5)),
        encoding="utf-8",
    )
    fh.setFormatter(fmt)
    root.addHandler(fh)
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)


def cmd_init(args) -> int:
    settings = load_settings(args.home)
    ensure_layout(settings)
    if args.from_file:
        tokens, proxies = import_resource_file(settings, args.from_file, force=args.force)
        console.print(f"[green]imported[/] tokens={tokens} proxies={proxies}")
        console.print(f"  tokens -> {settings.tokens_file}")
        console.print(f"  proxies -> {settings.proxies_file}")
    else:
        console.print("[yellow]no --from file given; layout created only[/]")
    console.print(f"[green]home[/] {settings.home}")
    console.print(f"[green]db[/]   {settings.db_path}")
    return 0


def _fmt_db_stats(stats: dict) -> None:
    t = Table(title="DashForge status", show_lines=False)
    t.add_column("Metric")
    t.add_column("Value", justify="right")
    t.add_row("total candidates", f"{stats.get('total_keys', 0):,}")
    t.add_row("checked", f"{stats.get('checked_keys', 0):,}")
    status = stats.get("by_status", {})
    for k in ["working", "auth_only", "arrearage", "exhausted", "no_access", "rate_limited", "dead", "error", "new", "checking"]:
        if k in status:
            t.add_row(f"  {k}", f"{status[k]:,}")
    console.print(t)

    if stats.get("working_by_model"):
        m = Table(title="Working by flagship")
        m.add_column("Model")
        m.add_column("Keys", justify="right")
        for k, v in stats["working_by_model"].items():
            m.add_row(str(k), f"{v:,}")
        console.print(m)
    if stats.get("working_by_region"):
        r = Table(title="Working by region")
        r.add_column("Region")
        r.add_column("Keys", justify="right")
        for k, v in stats["working_by_region"].items():
            r.add_row(str(k), f"{v:,}")
        console.print(r)
    if stats.get("recent_working"):
        w = Table(title="Recent working keys (masked)")
        w.add_column("Key")
        w.add_column("Model")
        w.add_column("Region")
        w.add_column("First working")
        for row in stats["recent_working"]:
            w.add_row(
                mask_key(row.get("key", "")),
                str(row.get("best_model") or ""),
                str(row.get("region") or ""),
                str(row.get("first_working") or ""),
            )
        console.print(w)


def cmd_status(args) -> int:
    settings = load_settings(args.home)
    if not settings.db_path.exists():
        console.print("[yellow]no database yet[/]")
        return 0
    db = Database(settings.db_path)
    stats = db.stats()
    _fmt_db_stats(stats)
    console.print(f"[dim]queries: {json.dumps(db.query_stats())}[/]")
    console.print(f"[dim]db: {settings.db_path}[/]")
    db.close()
    return 0


async def _doctor_async(settings) -> int:
    stats = Stats()
    console.print("[bold]DashForge doctor[/]")
    console.print(f"home: {settings.home}")
    console.print(f"db:   {settings.db_path}")
    console.print(f"tokens: {len(settings.github_tokens)}   proxies: {len(settings.proxies)}")
    console.print(f"regions: {', '.join(r.name for r in settings.regions)}")
    console.print(f"flagships: {', '.join(m.id for m in settings.models)}")

    if not settings.github_tokens:
        console.print("[red]no GitHub tokens[/]")
        return 2

    pool = GitHubPool(settings, stats)
    await pool.__aenter__()
    info = await pool.bootstrap()
    t = Table(title="GitHub tokens")
    for c in ["Token", "Login", "Status", "Core left", "Search left"]:
        t.add_column(c)
    for i in info:
        t.add_row(
            str(i.get("label"))[:14],
            str(i.get("login") or ""),
            str(i.get("status")),
            str(i.get("core_remaining") or ""),
            str(i.get("search_remaining") or ""),
        )
    console.print(t)
    await pool.__aexit__(None, None, None)

    if settings.proxies:
        pp = ProxyPool(settings, stats)
        await pp.check_all()
        pt = Table(title="Proxies")
        for c in ["Egress", "OK", "Score", "Latency"]:
            pt.add_column(c)
        for p in pp.summary():
            pt.add_row(p["proxy"], str(p["ok"]), str(p["score"]), f"{p.get('latency_ms') or ''}")
        console.print(pt)

    console.print(f"[green]ok[/] tokens ready: {sum(1 for i in info if i.get('status') == 'ok')}")
    return 0


def cmd_doctor(args) -> int:
    settings = load_settings(args.home)
    return asyncio.run(_doctor_async(settings))


def cmd_run(args) -> int:
    settings = load_settings(args.home)
    ensure_layout(settings)
    setup_logging(settings, args.log_level)
    forge = Forge(settings)
    try:
        asyncio.run(forge.run(seconds=args.seconds))
    except KeyboardInterrupt:
        console.print("[yellow]interrupted[/]")
    return 0


def cmd_harvest(args) -> int:
    settings = load_settings(args.home)
    ensure_layout(settings)
    setup_logging(settings, args.log_level)
    forge = Forge(settings)
    asyncio.run(forge.harvest_for(args.seconds))
    return 0


def cmd_validate(args) -> int:
    settings = load_settings(args.home)
    ensure_layout(settings)
    setup_logging(settings, args.log_level)
    forge = Forge(settings)
    done = asyncio.run(forge.validate_batch(args.limit))
    console.print(f"[green]validated {done} keys[/]")
    return 0


def cmd_export(args) -> int:
    settings = load_settings(args.home)
    ensure_layout(settings)
    db = Database(settings.db_path)
    ex = Exporter(settings, db)
    result = ex.export_all(run_stats={"mode": "manual-export"})
    db.close()
    console.print(f"[green]exported[/] working={result['working']} auth_only={result['auth_only']}")
    console.print(f"report: {settings.exports_dir / 'report.md'}")
    return 0


def cmd_report(args) -> int:
    settings = load_settings(args.home)
    db = Database(settings.db_path)
    ex = Exporter(settings, db)
    result = ex.export_all(run_stats={"mode": "manual-report"})
    db.close()
    console.print(result["report"])
    return 0


def cmd_token_check(args) -> int:
    return asyncio.run(_doctor_async(load_settings(args.home)))


def cmd_proxy_check(args) -> int:
    settings = load_settings(args.home)
    pp = ProxyPool(settings, Stats())
    asyncio.run(pp.check_all())
    t = Table(title="Proxies")
    for c in ["Egress", "OK", "Score", "Latency", "Failures", "Error"]:
        t.add_column(c)
    for p in pp.summary():
        t.add_row(
            p["proxy"], str(p["ok"]), str(p["score"]), f"{p.get('latency_ms') or ''}",
            str(p.get("failures", 0)), str(p.get("last_error") or "")
        )
    console.print(t)
    return 0


def _vault(settings) -> Vault:
    try:
        return Vault(settings.vault_token, settings.vault_repo)
    except VaultError as exc:
        console.print(f"[red]{exc}[/]")
        raise SystemExit(2)


def cmd_state(args) -> int:
    settings = load_settings(args.home)
    ensure_layout(settings)
    vault = _vault(settings)
    try:
        if args.action == "pull":
            ok = vault.pull_state(settings, force=True)
            console.print("[green]state pulled[/]" if ok else "[yellow]no remote state[/]")
        else:
            manifest = vault.push_state(settings, settings.exports_dir)
            console.print(f"[green]state pushed[/] {manifest}")
    finally:
        vault.close()
    return 0


def cmd_publish(args) -> int:
    settings = load_settings(args.home)
    ensure_layout(settings)
    db = Database(settings.db_path)
    if not args.no_export:
        Exporter(settings, db).export_all(run_stats={"mode": "publish"})
    db.close()
    vault = _vault(settings)
    try:
        manifest = vault.push_state(settings, settings.exports_dir)
        console.print(f"[green]published[/] {manifest}")
    finally:
        vault.close()
    return 0


def cmd_reset_stale(args) -> int:
    settings = load_settings(args.home)
    db = Database(settings.db_path)
    n = db.reset_stale(args.minutes)
    console.print(f"[green]reset[/] {n} stale checking keys")
    db.close()
    return 0


def cmd_prune(args) -> int:
    settings = load_settings(args.home)
    db = Database(settings.db_path)
    db.prune(args.days)
    db.vacuum()
    console.print(f"[green]pruned[/] checks older than {args.days}d")
    db.close()
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="dashforge", description="DashScope key forge")
    p.add_argument("--home", default=os.environ.get("DASHFORGE_HOME"), help="project home")
    p.add_argument("--log-level", default=os.environ.get("DASHFORGE_LOG_LEVEL", "INFO"))
    sub = p.add_subparsers(dest="command", required=True)

    s = sub.add_parser("init", help="create layout and import tokens/proxies")
    s.add_argument("--from", dest="from_file", help="resource txt file")
    s.add_argument("--force", action="store_true")
    s.set_defaults(func=cmd_init)

    s = sub.add_parser("doctor", help="check tokens, proxies, config")
    s.set_defaults(func=cmd_doctor)

    s = sub.add_parser("run", help="24/7 harvest + validate loop")
    s.add_argument("--seconds", type=int, default=None)
    s.set_defaults(func=cmd_run)

    s = sub.add_parser("harvest", help="harvest only")
    s.add_argument("--seconds", type=int, default=600)
    s.set_defaults(func=cmd_harvest)

    s = sub.add_parser("validate", help="validate pending keys")
    s.add_argument("--limit", type=int, default=100)
    s.set_defaults(func=cmd_validate)

    s = sub.add_parser("export", help="write exports + report")
    s.set_defaults(func=cmd_export)

    s = sub.add_parser("report", help="print report")
    s.set_defaults(func=cmd_report)

    s = sub.add_parser("status", help="database status")
    s.set_defaults(func=cmd_status)

    s = sub.add_parser("token-check", help="live GitHub token check")
    s.set_defaults(func=cmd_token_check)

    s = sub.add_parser("proxy-check", help="live proxy check")
    s.set_defaults(func=cmd_proxy_check)

    s = sub.add_parser("state", help="pull/push private vault state")
    s.add_argument("action", choices=["pull", "push"])
    s.set_defaults(func=cmd_state)

    s = sub.add_parser("publish", help="export and push to private vault")
    s.add_argument("--no-export", action="store_true")
    s.set_defaults(func=cmd_publish)

    s = sub.add_parser("reset-stale", help="re-queue stale checking keys")
    s.add_argument("--minutes", type=int, default=20)
    s.set_defaults(func=cmd_reset_stale)

    s = sub.add_parser("prune", help="delete old checks/blobs")
    s.add_argument("--days", type=int, default=30)
    s.set_defaults(func=cmd_prune)

    return p


def main(argv=None) -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
    parser = build_parser()
    args = parser.parse_args(argv)
    if getattr(args, "log_level", None):
        logging.basicConfig(level=args.log_level.upper())
    try:
        return args.func(args)
    except ConfigError as exc:
        console.print(f"[red]config error:[/] {exc}")
        return 2
    except KeyboardInterrupt:
        console.print("[yellow]interrupted[/]")
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
