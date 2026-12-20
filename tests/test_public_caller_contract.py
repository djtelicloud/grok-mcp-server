"""Shipped caller contract: text in, no caller-set plane, one CLI retry."""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from unigrok_public import server, sky_relay, xai_api
from unigrok_public.caller_contract import (
    cli_failure_next,
    intake_caller_prompt,
)


def test_discover_doors_are_names_only(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("UNIGROK_RUNTIME", raising=False)
    monkeypatch.setenv("XAI_API_KEY", "super-secret-value-not-a-door")
    body = server._live_self_description(
        {
            "cli": {
                "ready": True,
                "models": ["grok-4.7"],
                "default_model": "grok-4.7",
            },
            "api": {
                "configured": True,
                "ready": True,
                "models": [{"id": "grok-4.7"}],
                "image_models": [],
                "default_model": "grok-4.7",
            },
            "local": {"configured": False, "ready": False, "models": []},
        }
    )
    raw = __import__("json").dumps(body)
    assert "super-secret-value-not-a-door" not in raw
    assert body["premium_available"] == ["grok_build", "xai"]


def test_broken_json_stays_text_and_does_not_select_a_plane() -> None:
    broken = '{"organ": "hive", "level": ultra, "plane": "api"'
    got = intake_caller_prompt(broken)
    assert "ultra" in got["text"]
    assert "hive" in got["text"]
    assert got["plane"] == "auto"
    assert got["effort"] is None
    assert got["organ"] is None
    assert got["model"] is None
    assert server.intake_caller_prompt is intake_caller_prompt


@pytest.mark.asyncio
async def test_one_cli_runtime_failure_retries_cli_before_api(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert cli_failure_next("cli_runtime_failure") == "retry_cli"
    assert cli_failure_next("cli_payment_required") == "leave_cli"
    assert cli_failure_next("api_spend_refused") == "leave_cli"

    cli_calls = 0
    api_calls = 0

    async def fake_catalogs(*, refresh: bool = False) -> dict[str, Any]:
        del refresh
        return {
            "cli": {
                "ready": True,
                "binary": True,
                "authenticated": True,
                "models": ["grok-4.7"],
                "default_model": "grok-4.7",
            },
            "api": {
                "configured": True,
                "ready": True,
                "models": [{"id": "grok-4.7"}],
                "image_models": [],
                "default_model": "grok-4.7",
            },
            "local": {"ready": False, "configured": False, "models": []},
        }

    async def fake_build_run(*args: Any, **kwargs: Any) -> dict[str, Any]:
        nonlocal cli_calls
        del args, kwargs
        cli_calls += 1
        if cli_calls == 1:
            raise RuntimeError("worker exploded before a completion")
        return {
            "text": "The CLI retry finished this task with a complete answer.",
            "model": "grok-4.7",
            "stop_reason": "stop",
        }

    async def fake_api_chat(*args: Any, **kwargs: Any) -> dict[str, Any]:
        nonlocal api_calls
        del args, kwargs
        api_calls += 1
        raise AssertionError("metered API ran before the CLI retry")

    async def noop(*args: Any, **kwargs: Any) -> None:
        del args, kwargs

    monkeypatch.setattr(server, "_CIRCUIT_BREAKERS", {})
    monkeypatch.setattr(server, "METERED_API_ENABLED", True)
    monkeypatch.setattr(server, "DIRECT_TALK_ACTIVE", False)
    monkeypatch.setattr(server, "_catalogs", fake_catalogs)
    monkeypatch.setattr(server, "BUILD_ACP", SimpleNamespace(run=fake_build_run, _workers={}))
    monkeypatch.setattr(xai_api, "chat", fake_api_chat)
    monkeypatch.setattr(server, "enforce_caller_budget", noop)
    monkeypatch.setattr(server, "reserve_local_budget", noop)

    result = await server._run_unified(
        "say the work is done",
        model=None,
        effort=None,
        plane="cli",
        fallback_policy="cross_plane",
        agentic=False,
        max_turns=1,
        allow_web=False,
        allow_x_search=False,
        allow_code=False,
    )
    assert cli_calls == 2
    assert api_calls == 0
    assert result["resolved_plane"] == "cli"
    assert result["fallback_reason"] == "cli_retry"


class _RelayHttp:
    """Stand-in for the Sky HTTP client. Records posts and never dials."""

    posts: list[dict[str, Any]] = []
    fail = False

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        del args
        self.timeout = kwargs.get("timeout")

    async def __aenter__(self) -> _RelayHttp:
        return self

    async def __aexit__(self, *args: Any) -> bool:
        del args
        return False

    async def post(self, url: str, json: dict[str, Any] | None = None, **kwargs: Any) -> Any:
        message = json or {}
        _RelayHttp.posts.append(
            {"url": url, "json": message, "timeout": self.timeout, **kwargs}
        )
        if _RelayHttp.fail:
            raise httpx.ConnectError("sky relay unreachable")
        method = message.get("method")
        if method == "initialize":
            return _RelayBody({}, headers={"mcp-session-id": "session-1"})
        if method == "notifications/initialized":
            return _RelayBody({}, status_code=202)
        name = (message.get("params") or {}).get("name")
        if name == "agent":
            envelope = json_module.dumps(
                {"status": "continue", "job_id": "job-1", "text": ""}
            )
            return _RelayBody(_tool_result(envelope), sse=True)
        if name == "agent_result":
            return _RelayBody(
                _tool_result(
                    "The Sky relay finished this hosted task with a complete answer."
                ),
                sse=True,
            )
        raise AssertionError(f"unexpected relay call {method} {name}")


def _tool_result(text: str) -> dict[str, Any]:
    return {
        "jsonrpc": "2.0",
        "id": 2,
        "result": {"content": [{"type": "text", "text": text}], "isError": False},
    }


json_module = json


class _RelayBody:
    def __init__(
        self,
        payload: dict[str, Any],
        *,
        status_code: int = 200,
        headers: dict[str, str] | None = None,
        sse: bool = False,
    ) -> None:
        self._payload = payload
        self.status_code = status_code
        self.headers = {"content-type": "text/event-stream" if sse else "application/json"}
        if headers:
            self.headers.update(headers)
        self._sse = sse

    def raise_for_status(self) -> None:
        return None

    def json(self) -> dict[str, Any]:
        return self._payload

    @property
    def text(self) -> str:
        encoded = json.dumps(self._payload)
        if self._sse:
            return f"event: message\ndata: {encoded}\n"
        return encoded


@pytest.mark.asyncio
async def test_hosted_sky_relay_is_asked_before_metered_xai(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Real hosted path. Only the relay HTTP client and the xAI call are stubbed."""
    api_calls = 0
    monkeypatch.setenv("UNIGROK_RUNTIME", "cloudrun")
    monkeypatch.setenv("UNIGROK_PUBLIC_MCP_URL", "https://mcp.example.test/mcp")
    monkeypatch.delenv("UNIGROK_CALLER_BUDGETS", raising=False)
    monkeypatch.setattr(server, "DIRECT_TALK_ACTIVE", False)
    monkeypatch.setattr(server, "METERED_API_ENABLED", True)
    monkeypatch.setattr(server, "LOCAL_RUNTIME_URL", "")
    monkeypatch.setattr(server, "_CIRCUIT_BREAKERS", {})
    monkeypatch.setattr(server, "_CATALOG_CACHE", {})
    monkeypatch.setattr(server, "_CATALOG_INFLIGHT", {})

    async def fake_probe(*, refresh: bool = False) -> dict[str, Any]:
        del refresh
        return {
            "ready": True,
            "configured": True,
            "authenticated": True,
            "models": [{"id": "grok-4.7"}],
            "language_models": [{"id": "grok-4.7"}],
            "image_models": [],
            "default_model": "grok-4.7",
        }

    async def fake_api_chat(*args: Any, **kwargs: Any) -> dict[str, Any]:
        nonlocal api_calls
        del args, kwargs
        api_calls += 1
        return {
            "text": "The metered API finished this hosted task with a complete answer.",
            "model": "grok-4.7",
            "stop_reason": "stop",
            "plane": "xai_api_key",
            "billing_class": "metered_api",
            "cost_usd": 0.001,
        }

    monkeypatch.setattr(xai_api, "probe_models", fake_probe)
    monkeypatch.setattr(xai_api, "chat", fake_api_chat)
    monkeypatch.setattr(sky_relay.httpx, "AsyncClient", _RelayHttp)

    async def hosted(prompt: str) -> dict[str, Any]:
        return await server._run_unified(
            prompt,
            model=None,
            effort=None,
            plane="api",
            fallback_policy="same_plane",
            agentic=False,
            max_turns=1,
            allow_web=False,
            allow_x_search=False,
            allow_code=False,
        )

    _RelayHttp.posts = []
    _RelayHttp.fail = False
    api_calls = 0
    monkeypatch.setenv("UNIGROK_RELAY_URL", "https://sky.example.test/mcp")
    answered = await hosted("answer from the relay")
    assert api_calls == 0
    names = [
        (post["json"].get("params") or {}).get("name")
        for post in _RelayHttp.posts
        if post["json"].get("method") == "tools/call"
    ]
    assert names == ["agent", "agent_result"]
    assert _RelayHttp.posts[0]["timeout"].connect == 3.0
    assert answered["text"].startswith("The Sky relay finished")
    assert answered["resolved_plane"] == "sky_relay"
    assert answered["billing_class"] == "relay"

    _RelayHttp.posts = []
    _RelayHttp.fail = True
    api_calls = 0
    monkeypatch.setattr(server, "_CATALOG_CACHE", {})
    fell_through = await hosted("relay is down")
    assert _RelayHttp.posts
    assert api_calls == 1
    assert fell_through["resolved_plane"] == "api"
    assert fell_through["billing_class"] == "metered_api"

    _RelayHttp.posts = []
    _RelayHttp.fail = False
    api_calls = 0
    monkeypatch.delenv("UNIGROK_RELAY_URL", raising=False)
    monkeypatch.setattr(server, "_CATALOG_CACHE", {})
    unset = await hosted("no relay configured")
    assert _RelayHttp.posts == []
    assert api_calls == 1
    assert unset["resolved_plane"] == "api"
