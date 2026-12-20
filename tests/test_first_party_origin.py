"""First-party browser origins skip the bearer. A missing Origin does not."""

from __future__ import annotations

import json
from typing import Any

import pytest

from unigrok_public import remote_auth


def _exchange(
    app: Any, *, origin: str | None, authorization: str | None = None
) -> tuple[int, bytes]:
    body = json.dumps(
        {"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}}
    ).encode()
    headers: list[tuple[bytes, bytes]] = []
    if origin is not None:
        headers.append((b"origin", origin.encode()))
    if authorization is not None:
        headers.append((b"authorization", authorization.encode()))
    sent: list[dict[str, Any]] = []

    async def receive() -> dict[str, Any]:
        return {"type": "http.request", "body": body, "more_body": False}

    async def send(message: dict[str, Any]) -> None:
        sent.append(message)

    scope = {
        "type": "http",
        "http_version": "1.1",
        "method": "POST",
        "path": "/mcp",
        "raw_path": b"/mcp",
        "query_string": b"",
        "headers": headers,
        "scheme": "https",
        "client": ("127.0.0.1", 1234),
        "server": ("mcp.example.test", 443),
    }

    import asyncio

    asyncio.run(app(scope, receive, send))
    status = next(item["status"] for item in sent if item["type"] == "http.response.start")
    chunks = [item.get("body", b"") for item in sent if item["type"] == "http.response.body"]
    return status, b"".join(chunks)


@pytest.fixture
def remote_oauth_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("UNIGROK_RUNTIME", "cloudrun")
    monkeypatch.setenv("UNIGROK_PUBLIC_MCP_URL", "https://mcp.example.test/mcp")
    monkeypatch.setenv("UNIGROK_OAUTH_AUTHORIZATION_SERVERS", "https://auth.example.test")
    monkeypatch.setenv("UNIGROK_OAUTH_INTROSPECTION_URL", "https://auth.example.test/oauth/introspect")
    monkeypatch.setenv("UNIGROK_OAUTH_SCOPES", "unigrok:connect")
    monkeypatch.delenv("UNIGROK_ALLOW_UNAUTHENTICATED", raising=False)
    monkeypatch.delenv("UNIGROK_SERVICE_TOKENS", raising=False)
    monkeypatch.delenv("UNIGROK_SERVICE_TOKEN_SHA256", raising=False)


def _gateway(downstream: Any) -> Any:
    """Same order as the live app: origin gate outside, bearer gate inside."""
    return remote_auth.RemoteOriginMiddleware(
        remote_auth.RemoteOAuthMiddleware(downstream)
    )


@pytest.mark.parametrize(
    "origin",
    [
        "https://coparentai.ai.studio",
        "https://coparentai.org",
        "https://agentixos.org",
        "https://grokmcp.org",
    ],
)
def test_first_party_origin_is_accepted_without_a_bearer(
    remote_oauth_env: None, origin: str
) -> None:
    reached = {"ok": False}

    async def downstream(scope: dict[str, Any], receive: Any, send: Any) -> None:
        reached["ok"] = scope.get("unigrok.oauth", {}).get("unigrok_auth") == "first_party_origin"
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"ok"})

    status, _body = _exchange(_gateway(downstream), origin=origin)
    assert status == 200
    assert reached["ok"] is True


def test_transport_security_allows_the_same_four_origins(remote_oauth_env: None) -> None:
    from unigrok_public import server

    allowed = set(server._transport_security_settings().allowed_origins)
    for origin in (
        "https://coparentai.ai.studio",
        "https://coparentai.org",
        "https://agentixos.org",
        "https://grokmcp.org",
    ):
        assert origin in allowed


def test_missing_origin_is_unauthorized_without_a_service_token(remote_oauth_env: None) -> None:
    async def downstream(scope: dict[str, Any], receive: Any, send: Any) -> None:
        raise AssertionError("missing origin reached the application")

    status, body = _exchange(_gateway(downstream), origin=None)
    assert status == 401
    assert json.loads(body) == {"error": "unauthorized"}
