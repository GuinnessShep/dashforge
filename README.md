# DashForge

**DashForge** — софт для непрерывного сбора, проверки и выдачи рабочих ключей Alibaba DashScope
(Model Studio), которые **реально генерируют** на строгих флагманах:

| Флагман | Model ID |
|---|---|
| QWEN 4 MAX | `qwen4-max` |
| KIMI K3.1 | `kimi-k3.1-pro` (fallback `kimi-k3.1`, `kimi-k3`) |
| GLM 5.3 | `glm-5.3` |

Никаких дешёвых моделей для квалификации. Ключ попадает в `working_keys.txt` только после
настоящего `POST /chat/completions` с непустым ответом модели и ненулевым usage.

---

## Что внутри

```
GitHub Code Search ─┐
GitHub issues/PR   ─┼─► extractor ─► SQLite ─► validator ─► exports + report + private vault
freshness poll     ─┘   (sk-…/sk-sp-…)  (dedupe)   (3 flagships,
                                                    3 regions,
                                                    proxies)
```

- **Harvest**: 12+ GitHub-токенов, у каждого своё окно 10 поисков/мин; обработка secondary limit
  (`try again in Xs`), ротация, cooldown, адаптивное шардирование запросов (обход лимита 1000
  результатов), свежесть через `sort=indexed`, issues/PR и коммиты.
- **Extract**: `sk-` + 32 hex и плановые `sk-sp-…`; контекстная привязка к DashScope; отсечение
  плейсхолдеров, `sk-proj-`, `sk-ant-`, `sk-or-v1-`, DeepSeek/OpenAI и прочего шума.
- **Validate**: определение домашнего региона (`intl` / `cn` / `hk` и плановые endpoint-ы),
  последовательная проверка трёх флагманов, classify всех ошибок DashScope, retry/backoff,
  прокси-пул + direct fallback, доказательства в `data/evidence/`.
- **Store**: SQLite WAL, провенанс каждого ключа (репозиторий/файл/URL/запрос), история проверок,
  статусы, расписание перепроверок.
- **Export / publish**: полные ключи в `exports/`, публичный отчёт с маскированными ключами,
  приватный GitHub-vault для состояния и полных экспортов.
- **24/7**: GitHub Actions (бесплатные минуты для public-репозитория), Docker/VPS, Windows daemon.

---

## Быстрый старт

```powershell
cd D:\Koharu\dashforge

# 1. Импортировать токены/прокси из ресурсного файла
python -m dashforge init --from "C:\Users\quiz\Desktop\dashscope_forge_resources.txt"

# 2. Проверить токены, прокси, конфиг
python -m dashforge doctor

# 3. Запустить полный цикл (сбор + валидация) на 15 минут
python -m dashforge run --seconds 900

# 4. Посмотреть результат
python -m dashforge status
python -m dashforge export
```

Полные рабочие ключи: `exports/working_keys.txt`, `exports/working_keys.jsonl`.
Отчёт: `exports/report.md`. Доказательства: `data/evidence/*.json`.

### CLI

| Команда | Назначение |
|---|---|
| `init --from file` | создать layout, импортировать токены/прокси |
| `doctor` | живая проверка токенов, прокси, конфига |
| `run --seconds N` | 24/7 цикл: harvest + validate + export |
| `harvest --seconds N` | только сбор |
| `validate --limit N` | проверить очередь |
| `export` | записать exports + report |
| `status` | статистика БД |
| `token-check` / `proxy-check` | отдельные проверки |
| `state pull|push` | состояние из/в приватный vault |
| `publish` | export + push в vault |
| `reset-stale` | вернуть зависшие `checking` в очередь |
| `prune --days N` | почистить старые проверки/блобы |

---

## Строгая валидация

Для каждого кандидата:

1. **Регион.** Ключи DashScope региональны. Проверяются `intl` (Singapore), `cn` (Beijing),
   `hk` (Hong Kong); для `sk-sp-` — Coding Plan (`coding-intl`, `coding`) и Token Plan.
2. **Флагманы.** В домашнем регионе последовательно вызываются `qwen4-max`, `kimi-k3.1-pro`,
   `glm-5.3` (алиасы — только как fallback при `ModelNotFound`).
3. **Proof.** Успех = HTTP 200 + непустой `content` или `reasoning_content` + `usage`.
   Сохраняются: endpoint, регион, alias модели, latency, usage, request_id, proxy, timestamp,
   repo/path/url источника и полный ответ в `data/evidence/<hash>.json`.

Статусы:

| Статус | Значение |
|---|---|
| `working` | есть генерация хотя бы на одном флагмане |
| `auth_only` | auth ок, но пустой ответ модели |
| `arrearage` | аккаунт с долгом/просрочкой |
| `exhausted` | квота исчерпана |
| `no_access` | модель не активирована/не куплена |
| `rate_limited` | 429, будет retry |
| `ip_blocked` | IP-whitelist, пробуются другие egress |
| `transient` | сеть/5xx, retry |
| `dead` | 401 во всех регионах |
| `error` | прочее |

---

## Конфигурация

- `config/settings.yaml` — лимиты, конкурентность, расписания, прокси, экспорт.
- `config/models.yaml` — регионы, endpoint-ы, строгие флагманы и их параметры.
- `config/settings.local.yaml` — локальные override (не коммитится).
- `secrets/github_tokens.txt` — токены (gitignored).
- `secrets/proxies.txt` — прокси (gitignored).

Переменные окружения: `GITHUB_TOKENS`, `DASHSCOPE_PROXIES`, `VAULT_REPO`, `VAULT_TOKEN`,
`DASHFORGE_HOME`, `DASHFORGE_LOG_LEVEL`.

---

## 24/7

### GitHub Actions

` .github/workflows/forge.yml` запускается каждые 5 минут:

- код в **public** репозитории (бесплатные минуты);
- состояние и полные ключи — в **private** `dashforge-vault` (обновляется через API);
- `report.md`/`stats.json` — в артефактах и vault;
- cache `data/` как второй уровень сохранности;
- `keepalive.yml` не даёт GitHub отключить schedule после 60 дней неактивности.

Секреты репозитория:

| Secret | Значение |
|---|---|
| `GH_TOKEN_POOL` | токены, по одному в строке |
| `DASHSCOPE_PROXIES` | прокси, по одному в строке |
| `VAULT_TOKEN` | токен с доступом к private vault |
| `VAULT_REPO` | `owner/dashforge-vault` |

### VPS / Docker

```bash
docker compose -f deploy/docker-compose.yml up -d --build
```

Контейнер перезапускается (`restart: unless-stopped`) и крутит `python -m dashforge run`.

### Windows daemon

```powershell
.\scripts\run-daemon.ps1
```

---

## Обходы ограничений

- **GitHub**: 12 токенов × 10 поисков/мин, отдельные cooldown на secondary limit, шардирование
  запросов по языкам/путям/именам файлов, дедупликация блобов, core API 5000/ч на токен.
- **DashScope**: региональный routing, direct + 4 прокси, sticky egress на ключ, fallback при
  `ip_blocked`, последовательные вызовы на ключ (не ловим TPM), exponential backoff на 429/5xx.
- **Модели**: alias fallback, retry без `enable_thinking` при 400, увеличение `max_tokens` при
  пустом ответе.
- **Дедуп**: ключ + blob SHA + commit SHA + issue URL; один ключ не проверяется повторно без need.

---

## Безопасность

- Токены/прокси и БД — в `secrets/` и `data/`, исключены из git.
- В логах ключи маскируются; полные ключи только в `exports/` и private vault.
- В публичный отчёт попадают только маскированные ключи и hash-based evidence.
- `report.md` можно публиковать; `working_keys.*` — только в приватное хранилище.

---

## Research

Актуальные данные (декабрь 2026): `research/NOTES.md`.
Ключевые источники:

- https://www.alibabacloud.com/help/en/model-studio/text-generation-model
- https://www.alibabacloud.com/help/en/model-studio/regions
- https://www.alibabacloud.com/help/en/model-studio/get-api-key
- https://www.alibabacloud.com/help/en/model-studio/error-code
- https://therouter.ai/news/dashscope-coding-plan-routing-isolation/

---

DashForge • evidence over claims.
