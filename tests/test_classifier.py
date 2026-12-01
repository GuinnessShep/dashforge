import json

from dashforge.classifier import classify


def _c(status, payload, headers=None):
    return classify(status, headers or {}, json.dumps(payload))


def test_ok():
    out = _c(200, {
        "choices": [{"message": {"content": "FORGE_OK"}, "finish_reason": "stop"}],
        "usage": {"completion_tokens": 2, "total_tokens": 10},
        "id": "req-1",
    })
    assert out.ok
    assert out.category == "ok"
    assert out.content == "FORGE_OK"


def test_invalid_key_intl():
    out = _c(401, {"error": {"message": "Invalid API-key provided.", "code": "invalid_api_key"}})
    assert out.category == "invalid_key"
    assert not out.auth_valid


def test_arrearage_cn():
    out = _c(400, {"code": "Arrearage", "message": "Access denied, please make sure your account is in good standing."})
    assert out.category == "arrearage"
    assert out.auth_valid


def test_unpurchased():
    out = _c(403, {"error": {"code": "AccessDenied.Unpurchased", "message": "Access to model denied."}})
    assert out.category == "no_model_access"


def test_rate_limit():
    out = _c(429, {"error": {"code": "Throttling.RateQuota", "message": "Requests rate limit exceeded"}})
    assert out.category == "rate_limited"


def test_quota_exhausted():
    out = _c(429, {"error": {"code": "insufficient_quota", "message": "free quota exhausted"}})
    assert out.category == "quota_exhausted"


def test_ip_blocked():
    out = _c(403, {"error": {"code": "AccessDenied", "message": "IP access denied by API-Key restrictions"}})
    assert out.category == "ip_blocked"


def test_empty_output():
    out = _c(200, {"choices": [{"message": {"content": ""}}]})
    assert out.category == "empty_output"
    assert out.auth_valid


def test_network():
    out = classify(None, None, "", exception="ConnectError: boom")
    assert out.category == "transient"
    assert out.retryable
