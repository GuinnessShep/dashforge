"""DashScope response classification.

Turns heterogeneous error payloads into a stable taxonomy used by the state
machine: invalid_key, arrearage, no_model_access, quota_exhausted, rate_limited,
ip_blocked, model_missing, bad_request, transient, empty_output, ok.
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any


AUTH_VALID = {
    "ok",
    "arrearage",
    "no_model_access",
    "quota_exhausted",
    "rate_limited",
    "model_missing",
    "empty_output",
    "access_denied",
}


@dataclass
class Outcome:
    category: str
    http_status: int | None = None
    code: str | None = None
    message: str | None = None
    content: str | None = None
    reasoning: str | None = None
    usage: dict | None = None
    request_id: str | None = None
    latency_ms: int | None = None
    raw: dict | None = None
    region: str | None = None
    model: str | None = None
    alias: str | None = None
    proxy: str | None = None

    @property
    def ok(self) -> bool:
        return self.category == "ok"

    @property
    def auth_valid(self) -> bool:
        return self.category in AUTH_VALID

    @property
    def retryable(self) -> bool:
        return self.category in {"transient", "rate_limited", "ip_blocked", "empty_output"}


def _content_of(message: dict) -> tuple[str, str]:
    content = message.get("content")
    if isinstance(content, list):
        parts = []
        for p in content:
            if isinstance(p, dict):
                parts.append(str(p.get("text", "")))
            elif isinstance(p, str):
                parts.append(p)
        content = "".join(parts)
    content = content or ""
    reasoning = (
        message.get("reasoning_content")
        or message.get("reasoning")
        or message.get("thinking")
        or ""
    )
    if isinstance(reasoning, list):
        reasoning = "".join(str(x) for x in reasoning)
    return str(content), str(reasoning)


def parse_payload(text: str) -> dict:
    try:
        data = json.loads(text)
        return data if isinstance(data, dict) else {"_raw": data}
    except Exception:
        return {"_raw_text": text[:2000]}


def classify(
    status: int | None,
    headers: dict | None,
    text: str,
    *,
    latency_ms: int | None = None,
    exception: str | None = None,
) -> Outcome:
    data = parse_payload(text) if text else {}
    if exception is not None:
        return Outcome(
            category="transient",
            http_status=status,
            code="network",
            message=exception[:300],
            latency_ms=latency_ms,
            raw={"exception": exception},
        )

    err = data.get("error") if isinstance(data.get("error"), dict) else {}
    code = data.get("code") or err.get("code") or data.get("error_code")
    message = (
        data.get("message")
        or err.get("message")
        or data.get("msg")
        or (data.get("_raw_text") if isinstance(data.get("_raw_text"), str) else "")
    )
    request_id = data.get("request_id") or data.get("id") or err.get("request_id")
    if not request_id and headers:
        request_id = headers.get("x-request-id")

    content = ""
    reasoning = ""
    usage = data.get("usage") if isinstance(data.get("usage"), dict) else None
    choices = data.get("choices")
    if isinstance(choices, list) and choices:
        msg = choices[0].get("message") if isinstance(choices[0], dict) else {}
        if isinstance(msg, dict):
            content, reasoning = _content_of(msg)
        if not content:
            # some providers return text at choice level
            content = str(choices[0].get("text") or "")

    out = Outcome(
        category="unknown",
        http_status=status,
        code=str(code) if code is not None else None,
        message=str(message)[:800] if message else None,
        content=content,
        reasoning=reasoning,
        usage=usage,
        request_id=str(request_id) if request_id else None,
        latency_ms=latency_ms,
        raw=data,
    )

    if status == 200:
        if content.strip() or reasoning.strip():
            out.category = "ok"
        elif choices:
            out.category = "empty_output"
        else:
            out.category = "empty_output"
        return out

    blob = f"{code or ''} {message or ''}".lower()

    if "arrearage" in blob or "overdue" in blob or "good standing" in blob:
        out.category = "arrearage"
        return out

    if (
        "invalid_api_key" in blob
        or "incorrect api key" in blob
        or "invalid api-key" in blob
        or "invalid access token" in blob
        or "apikey-error" in blob
        or status == 401
    ):
        out.category = "invalid_key"
        return out

    if (
        "unpurchased" in blob
        or "not activated" in blob
        or "access to model denied" in blob
        or "activate products" in blob
        or "not eligible" in blob
        or "no permission" in blob
    ):
        out.category = "no_model_access"
        return out

    if "ip access denied" in blob or "ip whitelist" in blob or "ip_access" in blob:
        out.category = "ip_blocked"
        return out

    quota_specific = (
        "insufficient_quota" in blob
        or "quota exhausted" in blob
        or "free quota" in blob
        or "allocationquota" in blob
        or "insufficient quota" in blob
    )
    if quota_specific:
        out.category = "quota_exhausted"
        return out

    if (
        status == 429
        or "ratequota" in blob
        or "rate limit" in blob
        or "throttling" in blob
        or "too many requests" in blob
        or "requests rate" in blob
    ):
        out.category = "rate_limited"
        return out

    if (
        "model not exist" in blob
        or "modelnotfound" in blob
        or "model not found" in blob
        or "invalid model" in blob
        or (status == 404 and "model" in blob)
    ):
        out.category = "model_missing"
        return out

    if status is not None and 500 <= status < 600:
        out.category = "transient"
        return out
    if status in (408, 504):
        out.category = "transient"
        return out

    if status == 403:
        out.category = "access_denied"
        return out

    if status == 400:
        out.category = "bad_request"
        return out

    return out
