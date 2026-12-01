"""Extract DashScope-looking keys from arbitrary text / commit patches.

The extractor is deliberately conservative about shape (sk- + 32 lowercase hex,
or sk-sp- plan keys) and context-aware (DASHSCOPE/QWEN/BAILIAN/aliyun nearby),
but broad enough to catch keys in .env, YAML, JSON, notebooks, README and code.
"""
from __future__ import annotations

import re
from dataclasses import dataclass

KEY_RE = re.compile(
    r"(?<![A-Za-z0-9_\-])sk-(sp-)?([A-Za-z0-9][A-Za-z0-9_\-]{14,120})(?![A-Za-z0-9_\-])"
)
VAR_RE = re.compile(r"([A-Za-z_][A-Za-z0-9_]{1,48})\s*[:=]\s*[\"']?\s*$")

DASHSCOPE_HINTS = ("dashscope", "aliyun", "bailian", "tongyi", "qwen", "百炼", "通义")
OTHER_PROVIDERS = (
    "deepseek",
    "moonshot",
    "zhipu",
    "bigmodel",
    "openai",
    "anthropic",
    "claude",
    "gemini",
    "google",
    "groq",
    "together",
    "openrouter",
    "siliconflow",
    "volcengine",
    "ark",
    "minimax",
    "mistral",
    "cohere",
)
NON_DASHSCOPE_PREFIXES = (
    "sk-ant-",
    "sk-proj-",
    "sk-or-",
    "sk-live-",
    "sk-test-",
    "sk-svcacct-",
    "sk-admin-",
    "sk-rev-",
    "sk-sess-",
    "sk-org-",
    "sk-pt-",
    "sk-lt-",
    "sk-sb-",
)
PLACEHOLDER_RE = re.compile(
    r"(xxxx|your|here|replace|placeholder|example|dummy|todo|changeme|change_me|"
    r"insert|none|null|secret|api[_-]?key|token|dashscope|qwen|bailian|aliyun|"
    r"test|demo|sample|fake|mock|foobar|abcdefgh|1234567890)",
    re.I,
)


@dataclass
class Extracted:
    key: str
    kind: str
    confidence: float
    var: str | None
    context: str
    score: float

    def to_dict(self) -> dict:
        return {
            "key": self.key,
            "kind": self.kind,
            "confidence": self.confidence,
            "var": self.var,
            "context": self.context,
            "score": self.score,
        }


def _valid_body(raw: str, kind: str) -> tuple[bool, str | None]:
    if kind == "plan":
        body = raw[len("sk-sp-") :]
    else:
        body = raw[3:]
    if len(body) < 16:
        return False, "short"
    if PLACEHOLDER_RE.search(body):
        return False, "placeholder"
    if len(set(body.lower())) < 6:
        return False, "low-entropy"
    if kind == "standard":
        if re.fullmatch(r"[0-9a-f]{32}", body):
            return True, "hex32"
        # rare long hex variants are accepted only with strong context later
        if re.fullmatch(r"[0-9a-f]{40,64}", body):
            return True, "hex-long"
        return False, "shape"
    # plan keys: opaque token, require some entropy and length
    if re.fullmatch(r"[A-Za-z0-9_\-]{16,120}", body):
        return True, "plan"
    return False, "shape"


def _line_context(text: str, start: int, end: int, radius: int = 2) -> tuple[str, str, str]:
    line_start = text.rfind("\n", 0, start) + 1
    line_end = text.find("\n", end)
    if line_end == -1:
        line_end = len(text)
    line = text[line_start:line_end]
    # surrounding window
    before_lines = text[:line_start].splitlines()[-radius:]
    after_lines = text[line_end + 1 :].splitlines()[:radius]
    window = "\n".join([*before_lines, line, *after_lines])
    prefix = text[line_start:start]
    m = VAR_RE.search(prefix)
    var = m.group(1) if m else None
    return line, window, var or ""


def extract_from_text(text: str, path: str = "") -> list[Extracted]:
    if not text:
        return []
    low_file = text.lower()
    file_has_dashscope = any(h in low_file for h in DASHSCOPE_HINTS)
    out: list[Extracted] = []
    seen: set[str] = set()

    for m in KEY_RE.finditer(text):
        raw = "sk-" + (("sp-" if m.group(1) else "") + m.group(2))
        raw = raw.rstrip("-_.,;:)]}\"'")
        if raw in seen:
            continue
        kind = "plan" if m.group(1) else "standard"
        if kind == "standard" and raw.startswith(NON_DASHSCOPE_PREFIXES):
            continue
        ok, shape = _valid_body(raw, kind)
        if not ok:
            continue

        line, window, var = _line_context(text, m.start(), m.end())
        low_line = line.lower()
        low_window = window.lower()
        low_var = (var or "").lower()
        context = " ".join(window.split())[:400]

        score = 0.0
        if re.search(r"dashscope|bailian|qwen|tongyi|alibaba", low_var):
            score += 0.62
        if any(h in low_window for h in ("dashscope", "aliyun", "bailian", "tongyi")):
            score += 0.28
        if file_has_dashscope:
            score += 0.08
        if kind == "plan":
            score += 0.08
        if shape == "hex-long":
            score += 0.05

        var_is_other = any(p in low_var for p in OTHER_PROVIDERS)
        line_has_dashscope = any(h in low_line for h in DASHSCOPE_HINTS)
        window_has_dashscope = any(h in low_window for h in DASHSCOPE_HINTS)
        if var_is_other and not line_has_dashscope and not window_has_dashscope:
            score -= 0.8
        if "deepseek" in low_window and not line_has_dashscope and not window_has_dashscope:
            score -= 0.25

        # A generic key inside a DashScope-heavy file (base_url + DASHSCOPE var)
        # is still worth validating; the validator is the final arbiter.
        generic_var = (var or "").upper() in {
            "API_KEY",
            "APIKEY",
            "KEY",
            "TOKEN",
            "OPENAI_API_KEY",
            "LLM_API_KEY",
            "MODEL_API_KEY",
            "ACCESS_KEY",
        }
        if generic_var and file_has_dashscope:
            score += 0.18

        threshold = 0.5
        if kind == "plan":
            threshold = 0.45
        if shape == "hex-long":
            threshold = 0.75
        if score < threshold:
            continue

        seen.add(raw)
        out.append(
            Extracted(
                key=raw,
                kind=kind,
                confidence=round(min(1.0, max(0.05, score)), 3),
                var=var or None,
                context=context,
                score=score,
            )
        )
    return out


def extract_from_patch(patch: str) -> list[Extracted]:
    """Extract keys from the added lines of a unified diff only."""
    if not patch:
        return []
    added: list[str] = []
    for line in patch.splitlines():
        if line.startswith("+++") or line.startswith("---"):
            continue
        if line.startswith("+"):
            added.append(line[1:])
    if not added:
        return []
    return extract_from_text("\n".join(added))


def extract_from_json_like(obj, path: str = "") -> list[Extracted]:
    """Walk a decoded JSON object and join string values for extraction."""
    parts: list[str] = []
    if isinstance(obj, dict):
        for k, v in obj.items():
            if isinstance(v, str):
                parts.append(f"{k}={v}")
            else:
                parts.extend(e.key for e in extract_from_json_like(v, path))
    elif isinstance(obj, list):
        for v in obj:
            if isinstance(v, str):
                parts.append(v)
            else:
                parts.extend(e.key for e in extract_from_json_like(v, path))
    return extract_from_text("\n".join(parts), path)
