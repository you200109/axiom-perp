"""Extra offline tests for OkxClient private error classification & cooldowns.

All tests use httpx.MockTransport and fake clocks — zero network traffic.
"""

from __future__ import annotations

import httpx
import pytest

from axiom_perp.data.okx import OFFICIAL_BASES, OkxClient, OkxError

NOW = 1_700_000_100.0


def _client(handler, *, simulated: bool = True, clock=None, **kw) -> OkxClient:
    return OkxClient(
        enabled=True,
        api_key="k-1",
        api_secret="s-1",
        passphrase="p-1",
        simulated=simulated,
        base_url="https://www.okx.reise",
        transport=httpx.MockTransport(handler),
        clock=clock or (lambda: NOW),
        **kw,
    )


def test_private_401_with_okx_code_50101_is_classified_as_auth_not_cooldown():
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        # If simulated header is present, pretend OKX says key/environment mismatch.
        assert request.headers.get("x-simulated-trading") == "1"
        return httpx.Response(
            401, json={"code": "50101", "msg": "APIKey does not match current environment."}
        )

    client = _client(handler)
    with pytest.raises(OkxError) as exc_info:
        client.orders_pending("SWAP")
    err = exc_info.value
    assert err.http_status == 401
    assert err.code == "50101"
    assert "APIKey does not match current environment." in str(err)
    assert "50101" in str(err)
    assert err.kind == "auth"
    assert err.cooling_down is False
    assert client.is_ready("private") is True
    # No misleading cooldown lock: a second call reaches transport immediately.
    with pytest.raises(OkxError) as second:
        client.orders_pending("SWAP")
    assert second.value.cooling_down is False
    assert calls["n"] == 2


def test_private_permission_50114_gives_actionable_permission_message_without_cooldown():
    def handler(request):
        return httpx.Response(200, json={"code": "50114", "msg": "Permission denied"})

    client = _client(handler)
    with pytest.raises(OkxError) as exc_info:
        client.bills()
    err = exc_info.value
    assert err.code == "50114"
    assert err.kind == "permission"
    assert err.retryable is False
    assert "权限" in str(err)
    assert err.cooling_down is False
    assert client.is_ready("private") is True


def test_private_429_rate_limit_reports_50011_and_cools_only_briefly():
    now = [NOW]
    calls = {"bills": 0, "orders": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/bills"):
            calls["bills"] += 1
            return httpx.Response(429, json={"msg": "Too Many Requests", "code": "50011"})
        calls["orders"] += 1
        return httpx.Response(200, json={"code": "0", "msg": "", "data": []})

    client = _client(handler, clock=lambda: now[0], failure_cooldown_seconds=30.0)
    with pytest.raises(OkxError) as exc_info:
        client.bills()
    err = exc_info.value
    assert err.http_status == 429
    assert err.code == "50011"
    assert err.kind == "rate_limit"
    assert "50011" in str(err)
    # Other private endpoints are NOT blocked by bills' rate-limit cooldown.
    assert client.orders_pending("SWAP") == []
    assert calls["orders"] == 1
    # Immediate repeat on bills is reported explicitly as cooldown replay.
    with pytest.raises(OkxError) as cool_err:
        client.bills()
    assert cool_err.value.cooling_down is True
    assert cool_err.value.kind == "cooldown"
    assert "最近一次上游失败" in str(cool_err.value)
    # Advance 5s (rate-limit cooldown is capped short, not 30s): bills recovers.
    now[0] += 5.0
    with pytest.raises(OkxError) as again:
        client.bills()
    assert again.value.cooling_down is False
    assert calls["bills"] == 2


def test_private_503_is_retried_once_and_keeps_error_body_code_msg():
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        return httpx.Response(
            503, json={"code": "50001", "msg": "Service temporarily unavailable (gateway)"}
        )

    client = _client(handler, failure_cooldown_seconds=30.0)
    with pytest.raises(OkxError) as exc_info:
        client.orders_history("SWAP")
    err = exc_info.value
    assert calls["n"] == 2  # retried once for transient 5xx
    assert err.http_status == 503
    assert err.code == "50001"
    assert "50001" in str(err) and "Service temporarily unavailable" in str(err)
    assert err.kind == "upstream"
    # Per-endpoint cooldown: fills (different path) is NOT locked out by orders-history.
    assert client.is_ready("private") is True


def test_private_503_then_200_succeeds_via_builtin_retry():
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        if calls["n"] == 1:
            return httpx.Response(503, text="<html>cloudflare bad gateway</html>")
        return httpx.Response(200, json={"code": "0", "msg": "", "data": [{"ordId": "7"}]})

    client = _client(handler)
    rows = client.orders_pending("SWAP")
    assert rows == [{"ordId": "7"}]
    assert calls["n"] == 2
    assert client.last_error is None


def test_private_non_json_503_still_reports_http_503_clearly():
    client = _client(lambda request: httpx.Response(503, text="upstream connect timeout"))
    with pytest.raises(OkxError) as exc_info:
        client.bills()
    err = exc_info.value
    assert err.http_status == 503
    assert "HTTP 503" in str(err)
    assert "upstream connect timeout" in str(err)


def test_network_timeout_is_classified_transport_and_never_leaks_credentials():
    def handler(request):
        raise httpx.ConnectTimeout("timed out", request=request)

    client = _client(handler)
    with pytest.raises(OkxError) as exc_info:
        client.orders_pending()
    text = str(exc_info.value)
    assert "s-1" not in text and "p-1" not in text and "k-1" not in text
    assert exc_info.value.kind == "transport"


def test_account_config_reads_okx_account_metadata():
    payload = {
        "code": "0",
        "msg": "",
        "data": [{"acctLv": "2", "posMode": "long_short_mode", "perm": "read_only,trade", "label": "模拟账户"}],
    }
    client = _client(lambda request: httpx.Response(200, json=payload))
    cfg = client.account_config()
    assert cfg["posMode"] == "long_short_mode"
    assert cfg["perm"] == "read_only,trade"


def test_okx_base_url_env_accepts_official_reise_and_ignores_non_official_hostname(monkeypatch):
    monkeypatch.delenv("OKX_BASE_URL", raising=False)
    monkeypatch.setenv("AXIOM_OKX_HOSTNAME", "www.okx.reise")
    c1 = OkxClient(enabled=True)
    assert c1.base_url == "https://www.okx.reise"

    monkeypatch.setenv("OKX_BASE_URL", "https://www.okx.reise")
    monkeypatch.setenv("AXIOM_OKX_HOSTNAME", "evil.example.com")
    c2 = OkxClient(enabled=True)
    # Explicit OKX_BASE_URL wins over hostname fallback; non-official hostnames
    # are never substituted by AXIOM_OKX_HOSTNAME.
    assert c2.base_url == "https://www.okx.reise"
    assert c2.base_url in OFFICIAL_BASES


def test_error_to_dict_is_json_serialisable_and_secret_free():
    client = _client(
        lambda request: httpx.Response(403, json={"code": "50120", "msg": "IP not in whitelist"})
    )
    with pytest.raises(OkxError) as exc_info:
        client.bills()
    info = exc_info.value.to_dict()
    assert info["http_status"] == 403
    assert info["code"] == "50120"
    assert info["kind"] == "permission"
    assert "s-1" not in repr(info)
