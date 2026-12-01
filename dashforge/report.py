"""Markdown report builder (public-safe: keys are masked)."""
from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Any

from .util import mask_key


def _pct(a: int, b: int) -> str:
    if not b:
        return "0%"
    return f"{(a / b) * 100:.2f}%"


def build_report(
    db_stats: dict,
    settings,
    *,
    tokens: list[dict] | None = None,
    proxies: list[dict] | None = None,
    run_stats: dict | None = None,
    query_stats: dict | None = None,
    generated_at: str | None = None,
) -> str:
    now = generated_at or datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
    total = db_stats.get("total_keys", 0)
    checked = db_stats.get("checked_keys", 0)
    status = db_stats.get("by_status", {})
    working = status.get("working", 0)
    by_model = db_stats.get("working_by_model", {})
    by_region = db_stats.get("working_by_region", {})
    checks = db_stats.get("checks_24h", {})

    labels = {m.id: m.label for m in settings.models}
    lines: list[str] = []
    lines.append("# DashForge — отчёт по утечкам и валидации ключей DashScope")
    lines.append("")
    lines.append(f"**Сгенерировано:** {now}  ")
    lines.append(f"**Проверка:** строго флагманы — {', '.join(labels.values())}  ")
    lines.append(
        "**Регионы:** "
        + ", ".join(f"`{r.name}`" for r in settings.regions)
        + "  "
    )
    lines.append("")
    lines.append("## KPI")
    lines.append("")
    lines.append("| Метрика | Значение |")
    lines.append("|---|---:|")
    lines.append(f"| Уникальных кандидатов в базе | **{total:,}** |")
    lines.append(f"| Проверено хотя бы раз | **{checked:,}** |")
    lines.append(f"| Рабочих генерирующих ключей | **{working:,}** |")
    lines.append(f"| Конверсия кандидат → рабочий | **{_pct(working, total)}** |")
    lines.append(f"| Конверсия проверенный → рабочий | **{_pct(working, checked)}** |")
    lines.append(f"| Проверок за 24 ч | **{sum(checks.values()):,}** |")
    lines.append("")

    lines.append("## Воронка статусов")
    lines.append("")
    lines.append("| Статус | Кол-во | Доля |")
    lines.append("|---|---:|---:|")
    order = [
        "working",
        "auth_only",
        "arrearage",
        "exhausted",
        "no_access",
        "rate_limited",
        "ip_blocked",
        "transient",
        "dead",
        "error",
        "new",
        "checking",
    ]
    for key in order:
        if key not in status:
            continue
        lines.append(f"| `{key}` | {status[key]:,} | {_pct(status[key], total)} |")
    for key, n in sorted(status.items()):
        if key not in order:
            lines.append(f"| `{key}` | {n:,} | {_pct(n, total)} |")
    lines.append("")

    lines.append("## Матрица флагманов (рабочие ключи)")
    lines.append("")
    lines.append("| Модель | Model ID | Рабочих ключей |")
    lines.append("|---|---|---:|")
    for m in settings.models:
        lines.append(f"| {m.label} | `{m.id}` | **{by_model.get(m.id, 0):,}** |")
    lines.append("")
    if by_region:
        lines.append("### Регионы рабочих ключей")
        lines.append("")
        lines.append("| Регион | Кол-во |")
        lines.append("|---|---:|")
        for r, n in sorted(by_region.items(), key=lambda x: -x[1]):
            lines.append(f"| `{r}` | {n:,} |")
        lines.append("")

    if checks:
        lines.append("## Классификация проверок за 24 ч")
        lines.append("")
        lines.append("| Категория | Кол-во |")
        lines.append("|---|---:|")
        for k, n in sorted(checks.items(), key=lambda x: -x[1]):
            lines.append(f"| `{k}` | {n:,} |")
        lines.append("")

    recent = db_stats.get("recent_working", [])
    if recent:
        lines.append("## Свежие доказательства")
        lines.append("")
        lines.append("> Полные ключи и полные ответы лежат в `exports/working_keys.jsonl` и `data/evidence/`.")
        lines.append("")
        lines.append("| # | Ключ | Модель | Регион | Найден | Источников |")
        lines.append("|---|---|---|---|---|---:|")
        for i, r in enumerate(recent[:25], 1):
            lines.append(
                f"| {i} | `{mask_key(r.get('key',''))}` | `{r.get('best_model','')}` | "
                f"`{r.get('region','')}` | {r.get('first_working','')} | {r.get('provenance',0)} |"
            )
        lines.append("")

    top_sources = db_stats.get("top_sources", [])
    if top_sources:
        lines.append("## Топ источников")
        lines.append("")
        lines.append("| Репозиторий | Ключей найдено |")
        lines.append("|---|---:|")
        for s in top_sources:
            lines.append(f"| `{s.get('repo')}` | {s.get('n', 0)} |")
        lines.append("")

    if tokens:
        lines.append("## GitHub token pool")
        lines.append("")
        lines.append("| Token | Login | Core remaining | Cooldown | Requests |")
        lines.append("|---|---|---:|---:|---:|")
        for t in tokens:
            lines.append(
                f"| `{t.get('label','')}` | `{t.get('login','')}` | "
                f"{t.get('remaining','?')} | {t.get('cooldown_s', 0)}s | {t.get('requests', 0)} |"
            )
        lines.append("")

    if proxies:
        lines.append("## Прокси")
        lines.append("")
        lines.append("| Egress | OK | Score | Latency | Failures | Last error |")
        lines.append("|---|---|---:|---:|---:|---|")
        for p in proxies:
            lines.append(
                f"| `{p.get('proxy','')}` | {p.get('ok')} | {p.get('score')} | "
                f"{p.get('latency_ms','')} ms | {p.get('failures',0)} | `{p.get('last_error') or ''}` |"
            )
        lines.append("")

    if query_stats:
        lines.append("## Поисковые шарды")
        lines.append("")
        lines.append("| Тип | Всего | Завершено | Найдено |")
        lines.append("|---|---:|---:|---:|")
        for k, v in query_stats.items():
            lines.append(f"| `{k}` | {v.get('total',0):,} | {v.get('done',0):,} | {v.get('found',0):,} |")
        lines.append("")

    if run_stats:
        lines.append("## Метрики запуска")
        lines.append("")
        lines.append("| Счётчик | Значение |")
        lines.append("|---|---:|")
        for k, v in sorted(run_stats.items()):
            if isinstance(v, (int, float)):
                lines.append(f"| `{k}` | {v:,} |")
        lines.append("")

    lines.append("## Методика")
    lines.append("")
    lines.append(
        "1. **Сбор.** GitHub Code Search (адаптивное шардирование по языкам/путям, "
        "чтобы обойти лимит 1000 результатов на запрос), свежесть через `sort=indexed`, "
        "поиск по коммитам и issue/PR."
    )
    lines.append(
        "2. **Извлечение.** Формат DashScope `sk-` + 32 lowercase hex и плановые `sk-sp-…`; "
        "контекстная привязка к `DASHSCOPE_API_KEY` / `dashscope.aliyuncs.com` / `bailian`, "
        "отсечение плейсхолдеров и чужих провайдеров."
    )
    lines.append(
        "3. **Определение региона.** Ключи DashScope привязаны к региону; проверяются "
        "`intl` (Singapore), `cn` (Beijing), `hk` (Hong Kong) и плановые endpoint-ы."
    )
    lines.append(
        "4. **Строгая генерация.** Для каждого ключа выполняется реальный "
        "`POST /chat/completions` с `max_tokens=8` на каждом из флагманов. "
        "Ключ считается рабочим только при непустом ответе модели (content/reasoning) "
        "и ненулевом usage."
    )
    lines.append(
        "5. **Обходы.** Ротация 12 GitHub-токенов с обработкой secondary limit, "
        "прокси-пул со sticky-маршрутизацией и fallback на direct, повторные попытки "
        "с экспоненциальным backoff, отдельные окна для 429, повторная проверка ключей по расписанию."
    )
    lines.append("")
    lines.append("---")
    lines.append("DashForge • evidence over claims.")
    return "\n".join(lines)
