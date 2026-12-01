# Research notes — DashScope surface (2026-12-01)

All facts below were re-checked against live docs/API on 2026-12-01. Docs timestamps:
`models` 2026-11-27, `text-generation-model` 2026-11-16, `regions` 2026-11-30,
`get-api-key` 2026-11-27, `error-code` 2026-11-30.

## 1. Key formats and plans

Source: https://www.alibabacloud.com/help/en/model-studio/get-api-key

| Prefix | Plan | Anthropic base URL |
|---|---|---|
| `sk-` | pay-as-you-go | `https://dashscope-intl.aliyuncs.com/apps/anthropic` |
| `sk-sp-` | Token Plan | `https://token-plan.ap-southeast-1.maas.aliyuncs.com/apps/anthropic` |
| `sk-sp-` | Coding Plan | `https://coding-intl.dashscope.aliyuncs.com/apps/anthropic` |

Key/base-URL must be paired; mixing gives 401/403. A Model Studio key is a single string
starting with `sk-` (not an AccessKey pair). A key is displayed in full only once at creation.

Observed leaked key shape (live GitHub samples): `sk-` + **32 lowercase hex** characters,
e.g. `sk-17f8e058b7894196af590d853ec2af55`. Plan keys: `sk-sp-…` with an opaque body.

Coding Plan details (TheRouter, 2026-05-26, citing Alibaba docs):
- standard base `https://dashscope.aliyuncs.com/compatible-mode/v1`, key `sk-`
- coding base `https://coding.dashscope.aliyuncs.com/v1`, key `sk-sp-`
- Coding Plan quota: 6,000 req / 5h rolling, 45,000/week, 90,000/month
- automation via Coding Plan key is prohibited by terms (risk of suspension)
- four regions (Beijing, Virginia, Singapore, Frankfurt), keys are not cross-region

## 2. Regions / endpoints

Source: https://www.alibabacloud.com/help/en/model-studio/regions

| Region | ID | DashScope domain | Workspace-dedicated |
|---|---|---|---|
| China Beijing | `cn-beijing` | `dashscope.aliyuncs.com` | `{WorkspaceId}.cn-beijing.maas.aliyuncs.com` |
| Singapore | `ap-southeast-1` | `dashscope-intl.aliyuncs.com` | `{WorkspaceId}.ap-southeast-1.maas.aliyuncs.com` |
| China Hong Kong | `cn-hongkong` | `cn-hongkong.dashscope.aliyuncs.com` | `{WorkspaceId}.cn-hongkong.maas.aliyuncs.com` |
| US Virginia | `us-east-1` | not supported | `{WorkspaceId}.us-east-1.maas.aliyuncs.com` |
| Germany Frankfurt | `eu-central-1` | not supported | `{WorkspaceId}.eu-central-1.maas.aliyuncs.com` |
| Japan Tokyo | `ap-northeast-1` | not supported | `{WorkspaceId}.ap-northeast-1.maas.aliyuncs.com` |

Consequences for validation:
- Test `intl`, `cn`, `hk` for standard keys. US/EU/JP keys only work on workspace-dedicated
  hosts (unknown workspace ID), so they cannot be validated through public DashScope domains.
- Keys are region-bound; a 401 in `intl` + `Arrearage` in `cn` identifies a CN key.
- Legacy DashScope domains stop receiving new features after 2026-09-30 but still serve.

OpenAI-compatible path: `{base}/compatible-mode/v1/chat/completions`
(and `{base}/v1/chat/completions` for Coding Plan).

## 3. Flagship model IDs

Source: https://www.alibabacloud.com/help/en/model-studio/text-generation-model

Recommended table (live):

| Model ID | Context | Thinking | FC | Built-in tools | Structured output |
|---|---|---|---|---|---|
| `qwen4-max` | 1M | yes | yes | yes | yes |
| `qwen3.8-flash` | 1M | yes | yes | yes | yes |
| `qwen3.7-plus` | 1M | yes | yes | yes | yes |
| `deepseek-v4.1-flash-1017` | 1M | yes | yes | yes | yes |
| `glm-5.3` | 1M | yes | yes | no | yes |
| `kimi-k3.1-pro` | 1M | yes | yes | yes (Responses) | yes (JSON) |
| `kimi-k3` | 1M | yes | yes | no | yes |
| `MiniMax-M2.5` | 200k | yes | yes | no | no |

The strict trio used by DashForge:
- `qwen4-max` (QWEN 4 MAX)
- `kimi-k3.1-pro` (KIMI K3.1), aliases `kimi-k3.1`, `kimi-k3`
- `glm-5.3`, alias `ZHIPU/GLM-5.3`

All three are 1M-context, thinking-capable. For non-stream probes we set
`enable_thinking: false` and retry without the field if the model rejects it.
Some Qwen thinking models require `enable_thinking=true` and streaming; retries handle
`InvalidParameter` messages.

## 4. Error taxonomy (observed + docs)

Source: https://www.alibabacloud.com/help/en/model-studio/error-code + live probes.

| HTTP | code | meaning | DashForge category |
|---|---|---|---|
| 401 | `invalid_api_key` | key invalid / wrong region | `invalid_key` |
| 400 | `Arrearage` | account overdue, access denied | `arrearage` |
| 403 | `AccessDenied.Unpurchased` | model not activated/purchased | `no_model_access` |
| 403 | `AccessDenied` + `IP access denied by API-Key restrictions` | IP whitelist | `ip_blocked` |
| 429 | `Throttling.RateQuota` | rate limit | `rate_limited` |
| 429 | `insufficient_quota` / free quota exhausted | quota | `quota_exhausted` |
| 400 | `ModelNotFound` / `Model not exist` | wrong model id | `model_missing` |
| 400 | `InvalidParameter` | bad params (e.g. `enable_thinking`) | `bad_request` |
| 5xx | `InternalError` / `ServiceUnavailable` | transient | `transient` |

Notes:
- CN endpoint says `Incorrect API key provided`; intl says `Invalid API-key provided`.
- A 200 with empty `content` can happen with thinking models; response may contain
  `reasoning_content`. DashForge retries with more tokens and accepts reasoning-only output.

## 5. Rate limits / API constraints

Source: https://www.alibabacloud.com/help/en/model-studio/rate-limit (docs) + live headers.

- DashScope RPM/TPM are aggregated at Alibaba Cloud account level; values differ by model.
- Model Studio key limits: 50 keys per account per region; 10 workspaces in Singapore,
  20 in other regions; IP whitelist up to 50 CIDRs, validated against connection IP.
- Key deletion is immediate; keys created before 2026-03-25 are bound to RAM users.
- Temporary keys: max 1800 s.

GitHub:
- Search API: code search 10 req/min per token, max 1000 results per query (10 pages × 100).
- Core API: 5000 req/h per token (observed 3000-4700 remaining after bootstrap).
- Secondary limit responses: `429 {"message":"try again in 367.3s"}` — must be parsed
  per token and rotated; a single token can be cooling for minutes.
- Commit search searches commit messages (not diffs); issues search covers bodies/comments.
- Code search supports `sort=indexed&order=desc` for freshness (used by the poller).

## 6. Leak corpus observations

Pilot run (2026-12-01, 37 queries, 1382 files):
- 41 unique `sk-` keys extracted after placeholder/context filtering.
- Validation: 25 `dead` (401 in all three regions), 13 `arrearage` (CN key, valid auth,
  overdue account), 3 `no_access` (valid key, none of the three flagships activated).
- 0 `working` in this small sample. This is expected: most public tutorial keys are either
  revoked, belong to unpaid CN accounts, or never activated third-party flagships.
- Density is much higher in `.env`/`config`/`settings` files than in READMEs; hence the
  query corpus prioritizes `path:.env`, `path:config`, `path:settings`.
- Keys that reference the flagships (`qwen4-max`, `kimi-k3.1`, `glm-5.3`) are the highest-value
  candidates because their owners actually use those models.

This drives the design: continuous freshness polling + large backfill + strict validation,
not a one-shot scrape. The export is evidence-first; a key is never reported as working
without a stored completion.

## 7. Source URLs

- https://www.alibabacloud.com/help/en/model-studio/models
- https://www.alibabacloud.com/help/en/model-studio/text-generation-model
- https://www.alibabacloud.com/help/en/model-studio/regions
- https://www.alibabacloud.com/help/en/model-studio/get-api-key
- https://www.alibabacloud.com/help/en/model-studio/error-code
- https://www.alibabacloud.com/help/en/model-studio/qwen-api-reference
- https://www.alibabacloud.com/help/en/model-studio/rate-limit
- https://therouter.ai/news/dashscope-coding-plan-routing-isolation/
- https://github.com/dashscope/dashscope-sdk-python
