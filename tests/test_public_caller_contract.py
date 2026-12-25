"""Shipped caller contract: text in, no caller-set plane, one CLI retry, truthful Sky relay."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from urllib.parse import quote

import httpx
import pytest
from starlette.testclient import TestClient

from unigrok_public import caller_budget, identity, server, sky_relay, xai_api
from unigrok_public.caller_contract import (
    cli_failure_next,
    intake_caller_prompt,
)
from unigrok_public.state import PublicStateStore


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
    raw = json.dumps(body)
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


def _tool_result(
    text: str,
    *,
    rpc_id: int = 2,
    is_error: bool = False,
    structured_content: dict[str, Any] | None = None,
) -> dict[str, Any]:
    result: dict[str, Any] = {
        "content": [{"type": "text", "text": text}],
        "isError": is_error,
    }
    if structured_content is not None:
        result["structuredContent"] = structured_content
    return {"jsonrpc": "2.0", "id": rpc_id, "result": result}


class _RelayBody:
    def __init__(
        self,
        payload: dict[str, Any] | str,
        *,
        status_code: int = 200,
        headers: dict[str, str] | None = None,
        sse: bool = False,
        raw_text: str | None = None,
    ) -> None:
        self._payload = payload
        self.status_code = status_code
        self.headers = {"content-type": "text/event-stream" if sse else "application/json"}
        if headers:
            self.headers.update(headers)
        self._sse = sse
        self._raw_text = raw_text

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            req = httpx.Request("POST", "https://sky.example.test/mcp")
            resp = httpx.Response(self.status_code, request=req)
            raise httpx.HTTPStatusError(f"HTTP {self.status_code}", request=req, response=resp)

    def json(self) -> Any:
        return self._payload

    @property
    def text(self) -> str:
        if self._raw_text is not None:
            return self._raw_text
        encoded = (
            self._payload
            if isinstance(self._payload, str)
            else json.dumps(self._payload)
        )
        if self._sse:
            return f"event: message\ndata: {encoded}\n\n"
        return encoded


def _valid_init_result(rpc_id: int = 1) -> dict[str, Any]:
    return {
        "jsonrpc": "2.0",
        "id": rpc_id,
        "result": {
            "protocolVersion": "2025-03-26",
            "capabilities": {"tools": {}},
            "serverInfo": {"name": "sky-relay", "version": "1.2.0"},
        },
    }


class _RelayHttp:
    """Stand-in for the Sky HTTP client. Records posts and never dials."""

    posts: list[dict[str, Any]] = []
    fail = False
    handler: Any = None

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        del args
        self.timeout = kwargs.get("timeout")

    async def __aenter__(self) -> _RelayHttp:
        return self

    async def __aexit__(self, *args: Any) -> bool:
        del args
        return False

    async def post(
        self, url: str, json: dict[str, Any] | None = None, **kwargs: Any
    ) -> Any:
        message = json or {}
        _RelayHttp.posts.append(
            {"url": url, "json": message, "timeout": self.timeout, **kwargs}
        )
        if _RelayHttp.handler is not None:
            return _RelayHttp.handler(message, kwargs)
        if _RelayHttp.fail:
            raise httpx.ConnectError("sky relay unreachable")
        method = message.get("method")
        if method == "initialize":
            return _RelayBody(
                _valid_init_result(int(message.get("id") or 1)),
                headers={"mcp-session-id": "session-1"},
            )
        if method == "notifications/initialized":
            return _RelayBody({}, status_code=202)
        rpc_id = int(message.get("id") or 2)
        name = (message.get("params") or {}).get("name")
        if name == "agent":
            envelope = json_module.dumps(
                {
                    "status": "pending",
                    "job_id": "job-1",
                    "session_id": "session-1",
                    "text": "Working on the hosted request.",
                }
            )
            return _RelayBody(_tool_result(envelope, rpc_id=rpc_id), sse=True)
        if name == "agent_result":
            envelope = json_module.dumps(
                {
                    "status": "complete",
                    "job_id": "job-1",
                    "session_id": "session-1",
                    "text": "The Sky relay finished this hosted task with a complete answer.",
                    "model": "grok-4.7",
                    "stop_reason": "stop",
                    "resolved_plane": "cli",
                    "billing_class": "relay",
                    "cost_usd": 0.0,
                    "orchestration": {"route": "direct"},
                }
            )
            return _RelayBody(_tool_result(envelope, rpc_id=rpc_id), sse=True)
        raise AssertionError(f"unexpected relay call {method} {name}")


json_module = json


def _configure_hosted_env(
    monkeypatch: pytest.MonkeyPatch,
    *,
    relay_url: str | None = "https://sky.example.test/mcp",
) -> dict[str, int]:
    """Configure hosted cloudrun execution with stubbed xAI & Sky HTTP only."""
    counters = {"api_calls": 0}
    monkeypatch.setenv("UNIGROK_RUNTIME", "cloudrun")
    monkeypatch.setenv("UNIGROK_PUBLIC_MCP_URL", "https://mcp.example.test/mcp")
    monkeypatch.delenv("UNIGROK_CALLER_BUDGETS", raising=False)
    if relay_url is None:
        monkeypatch.delenv("UNIGROK_RELAY_URL", raising=False)
    else:
        monkeypatch.setenv("UNIGROK_RELAY_URL", relay_url)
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
        del args, kwargs
        counters["api_calls"] += 1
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
    _RelayHttp.posts = []
    _RelayHttp.fail = False
    _RelayHttp.handler = None
    return counters


async def _run_hosted_unified(prompt: str) -> dict[str, Any]:
    return await server._run_unified(
        prompt,
        model=None,
        effort=None,
        plane="auto",
        fallback_policy="cross_plane",
        agentic=True,
        max_turns=1,
        allow_web=True,
        allow_x_search=True,
        allow_code=True,
    )


def _tool_call_names() -> list[str]:
    return [
        str((post["json"].get("params") or {}).get("name"))
        for post in _RelayHttp.posts
        if post["json"].get("method") == "tools/call"
    ]


def _make_scripted_handler(
    agent_replies: list[Any],
    poll_replies: list[Any] | None = None,
    *,
    session_id: str = "session-1",
    init_exc: Exception | None = None,
    init_body: Any = None,
) -> Any:
    """Build a scripted Streamable HTTP Sky relay stub."""
    agent_iter = iter(agent_replies)
    poll_iter = iter(poll_replies or [])

    def _handle(message: dict[str, Any], kwargs: dict[str, Any]) -> Any:
        del kwargs
        method = message.get("method")
        if method == "initialize":
            if init_exc is not None:
                raise init_exc
            if init_body is not None:
                return init_body
            return _RelayBody(
                _valid_init_result(int(message.get("id") or 1)),
                headers={"mcp-session-id": session_id},
            )
        if method == "notifications/initialized":
            return _RelayBody({}, status_code=202)
        rpc_id = int(message.get("id") or 2)
        name = (message.get("params") or {}).get("name")
        if name == "agent":
            step = next(agent_iter)
        elif name == "agent_result":
            step = next(poll_iter)
        else:
            raise AssertionError(f"unexpected relay tool {name}")
        if isinstance(step, Exception):
            raise step
        if callable(step):
            return step(rpc_id, message)
        if isinstance(step, _RelayBody):
            return step
        return _RelayBody(_tool_result(json.dumps(step), rpc_id=rpc_id), sse=True)

    return _handle


@pytest.mark.asyncio
async def test_hosted_sky_relay_is_asked_before_metered_xai(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Real hosted path: matching pending->complete, pre-dispatch fallback when down or unset."""
    counters = _configure_hosted_env(monkeypatch)

    answered = await _run_hosted_unified("answer from the relay")
    assert counters["api_calls"] == 0
    assert _tool_call_names() == ["agent", "agent_result"]
    assert _RelayHttp.posts[0]["timeout"].connect == 3.0
    assert answered["status"] == "complete"
    assert answered["text"].startswith("The Sky relay finished")
    assert answered["resolved_plane"] == "sky_relay"
    assert answered["billing_class"] == "relay"
    assert answered["model"] == "grok-4.7"
    assert answered["cost_usd"] == 0.0
    assert answered["cost_reported"] is True
    assert answered["relay_job_id"] == "job-1"
    assert answered["relay_session_id"] == "session-1"
    assert answered["relay_receipt"]["upstream_route"] == "direct"

    # Pre-dispatch failure during initialize falls back cleanly to metered xAI.
    _RelayHttp.posts = []
    _RelayHttp.fail = True
    counters["api_calls"] = 0
    monkeypatch.setattr(server, "_CATALOG_CACHE", {})
    fell_through = await _run_hosted_unified("relay is down")
    assert _RelayHttp.posts
    assert counters["api_calls"] == 1
    assert fell_through["resolved_plane"] == "api"
    assert fell_through["billing_class"] == "metered_api"

    # Unset relay URL skips relay completely and uses metered xAI.
    _RelayHttp.posts = []
    _RelayHttp.fail = False
    counters["api_calls"] = 0
    monkeypatch.delenv("UNIGROK_RELAY_URL", raising=False)
    monkeypatch.setattr(server, "_CATALOG_CACHE", {})
    unset = await _run_hosted_unified("no relay configured")
    assert _RelayHttp.posts == []
    assert counters["api_calls"] == 1
    assert unset["resolved_plane"] == "api"


@pytest.mark.asyncio
async def test_sky_relay_preserves_observed_receipt_and_never_fabricates_zero_cost(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Matching pending->running->verifying->complete preserves non-zero and unreported costs."""
    counters = _configure_hosted_env(monkeypatch)

    # Case 1: Matching pending -> running -> verifying -> complete with metered receipt.
    _RelayHttp.handler = _make_scripted_handler(
        agent_replies=[
            {
                "status": "pending",
                "job_id": "job-42",
                "session_id": "session-1",
                "session": "s-alpha",
            },
        ],
        poll_replies=[
            {
                "status": "running",
                "job_id": "job-42",
                "session_id": "session-1",
                "session": "s-alpha",
            },
            {
                "status": "verifying",
                "job_id": "job-42",
                "session_id": "session-1",
                "session": "s-alpha",
            },
            {
                "status": "complete",
                "job_id": "job-42",
                "session_id": "session-1",
                "session": "s-alpha",
                "text": "Verified relay answer.",
                "model": "grok-4.7-pro",
                "stop_reason": "end_turn",
                "resolved_plane": "api",
                "billing_class": "metered_api",
                "cost_usd": 0.0042,
                "input_tokens": 120,
                "output_tokens": 45,
                "total_tokens": 165,
                "orchestration": {"route": "hive"},
            },
        ],
    )
    metered = await _run_hosted_unified("compute with receipt")
    assert counters["api_calls"] == 0
    assert _tool_call_names() == ["agent", "agent_result", "agent_result", "agent_result"]
    assert metered["status"] == "complete"
    assert metered["text"] == "Verified relay answer."
    assert metered["model"] == "grok-4.7-pro"
    assert metered["billing_class"] == "metered_api"
    assert metered["cost_usd"] == pytest.approx(0.0042)
    assert metered["cost_reported"] is True
    assert metered["input_tokens"] == 120
    assert metered["output_tokens"] == 45
    assert metered["total_tokens"] == 165
    assert metered["relay_job_id"] == "job-42"
    assert metered["relay_session_id"] == "session-1"
    assert metered["relay_session"] == "s-alpha"
    assert metered["relay_receipt"]["upstream_plane"] == "api"
    assert metered["relay_receipt"]["upstream_route"] == "hive"
    assert metered["relay_receipt"]["polls"] == 3

    # Case 2: Complete envelope without cost_usd/billing_class must NOT fabricate $0.0.
    _RelayHttp.posts = []
    _RelayHttp.handler = _make_scripted_handler(
        agent_replies=[
            {
                "status": "complete",
                "job_id": "job-nocost",
                "session_id": "session-1",
                "text": "Complete without cost metadata.",
            }
        ],
    )
    unreported = await _run_hosted_unified("answer without cost")
    assert counters["api_calls"] == 0
    assert unreported["status"] == "complete"
    assert unreported["cost_usd"] is None
    assert unreported["cost_reported"] is False
    assert unreported["billing_class"] == "unknown"
    assert unreported["relay_receipt"]["cost_usd"] is None
    assert unreported["relay_receipt"]["cost_reported"] is False


@pytest.mark.asyncio
@pytest.mark.parametrize("state", ["pending", "running", "verifying"])
async def test_sky_relay_nonterminal_states_stay_nonterminal_and_keep_ids(
    monkeypatch: pytest.MonkeyPatch,
    state: str,
) -> None:
    """Pending/running/verifying preserve nonterminal state, job/session, and never fallback."""
    counters = _configure_hosted_env(monkeypatch)
    monkeypatch.setattr(sky_relay, "_MAX_POLLS", 2)

    nonterminal_env = {
        "status": state,
        "job_id": f"job-{state}",
        "session_id": "session-1",
        "session": "s-1",
    }
    _RelayHttp.handler = _make_scripted_handler(
        agent_replies=[nonterminal_env],
        poll_replies=[nonterminal_env, nonterminal_env],
    )
    got = await _run_hosted_unified(f"nonterminal {state}")
    assert counters["api_calls"] == 0
    assert _tool_call_names() == ["agent", "agent_result", "agent_result"]
    assert got["status"] == state
    assert got["stop_reason"] != "stop"
    assert got["pending"] is True
    assert got["relay_job_id"] == f"job-{state}"
    assert got["relay_session_id"] == "session-1"
    assert got["relay_session"] == "s-1"
    assert got["admission"] == "confirmed"
    assert got["cost_usd"] is None


@pytest.mark.asyncio
async def test_sky_relay_continue_preserves_token_without_poll_or_resend(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """status=continue preserves continue_token and never polls agent_result or resends."""
    counters = _configure_hosted_env(monkeypatch)
    expected_resume_id = "ctok-abc123def456"
    _RelayHttp.handler = _make_scripted_handler(
        agent_replies=[
            {
                "status": "continue",
                "job_id": "job-cont-1",
                "session_id": "session-1",
                "continue_token": expected_resume_id,
                "ledger_cursor": 7,
                "acceptance_hash": "sha256-acc",
                "text": "Deadline quantum sealed; resume with continue_token.",
                "cost_usd": 0.0015,
                "billing_class": "metered_api",
                "model": "grok-4.7",
            }
        ],
    )
    got = await _run_hosted_unified("long task")
    assert counters["api_calls"] == 0
    assert _tool_call_names() == ["agent"]
    assert got["status"] == "continue"
    assert got["stop_reason"] == "Continue"
    assert got["continue_token"] == expected_resume_id
    assert "reattach" not in got
    assert got["local_reattach_supported"] is False
    assert got["local_poll_supported"] is False
    assert got["remote_continuation"] == {
        "supported_locally": False,
        "scope": "remote_relay",
        "continue_token": expected_resume_id,
        "relay_job_id": "job-cont-1",
        "relay_session_id": "session-1",
    }
    assert got["relay_job_id"] == "job-cont-1"
    assert got["relay_session_id"] == "session-1"
    assert got["cost_usd"] == pytest.approx(0.0015)

    # Missing continue_token on status=continue fails closed with zero poll/resend/fallback.
    _RelayHttp.posts = []
    _RelayHttp.handler = _make_scripted_handler(
        agent_replies=[
            {"status": "continue", "job_id": "job-cont-missing", "text": ""},
        ],
    )
    missing = await _run_hosted_unified("continue without token")
    assert counters["api_calls"] == 0
    assert _tool_call_names() == ["agent"]
    assert missing["status"] == "error"
    assert missing["stop_reason"] == "relay_missing_continue_token"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "terminal_status",
    ["escalated", "cancelled", "budget_exhausted", "error", "failed", "lost"],
)
async def test_sky_relay_terminal_non_success_states_stay_truthful(
    monkeypatch: pytest.MonkeyPatch,
    terminal_status: str,
) -> None:
    """Escalated/cancelled/budget_exhausted/error/failed/lost never become completed answers."""
    counters = _configure_hosted_env(monkeypatch)
    _RelayHttp.handler = _make_scripted_handler(
        agent_replies=[
            {
                "status": terminal_status,
                "job_id": f"job-{terminal_status}",
                "session_id": "session-1",
                "text": f"Mission stopped: {terminal_status}.",
                "model": "grok-4.7",
                "cost_usd": 0.002,
                "billing_class": "metered_api",
            }
        ],
    )
    got = await _run_hosted_unified(f"trigger {terminal_status}")
    assert counters["api_calls"] == 0
    assert _tool_call_names() == ["agent"]
    assert got["status"] == terminal_status
    assert got["stop_reason"] != "stop"
    assert got["relay_job_id"] == f"job-{terminal_status}"
    assert got["cost_usd"] == pytest.approx(0.002)
    assert got["billing_class"] == "metered_api"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "label,raw_reply",
    [
        ("unknown_status", {"status": "mystery_state", "job_id": "job-u1", "text": "hi"}),
        ("done_alias", {"status": "done", "job_id": "job-u2", "text": "hi"}),
        ("empty_status", {"status": "", "job_id": "job-u3", "text": "hi"}),
        ("non_string_status", {"status": 200, "job_id": "job-u4", "text": "hi"}),
        ("complete_empty_text", {"status": "complete", "job_id": "job-e1", "text": "   "}),
        (
            "complete_contradictory_stop",
            {"status": "complete", "job_id": "job-e2", "text": "hi", "stop_reason": "cancelled"},
        ),
        (
            "plain_text_unstructured",
            lambda rpc_id, _m: _RelayBody(
                _tool_result("The Sky relay finished without a status envelope.", rpc_id=rpc_id),
                sse=True,
            ),
        ),
        (
            "json_array",
            lambda rpc_id, _m: _RelayBody(
                _tool_result('["complete", "not-an-object"]', rpc_id=rpc_id),
                sse=True,
            ),
        ),
        (
            "broken_json_body",
            lambda _rpc_id, _m: _RelayBody({}, raw_text="{not-valid-json", sse=False),
        ),
        (
            "tool_is_error",
            lambda rpc_id, _m: _RelayBody(
                _tool_result(
                    json.dumps({"status": "complete", "text": "should not trust"}),
                    rpc_id=rpc_id,
                    is_error=True,
                ),
                sse=True,
            ),
        ),
        (
            "jsonrpc_error",
            lambda rpc_id, _m: _RelayBody(
                {"jsonrpc": "2.0", "id": rpc_id, "error": {"code": -32000, "message": "boom"}},
                sse=True,
            ),
        ),
        (
            "contradictory_structured_content",
            lambda rpc_id, _m: _RelayBody(
                _tool_result(
                    json.dumps({"status": "complete", "job_id": "job-c1", "text": "ok"}),
                    rpc_id=rpc_id,
                    structured_content={"status": "cancelled", "job_id": "job-c1", "text": "ok"},
                ),
                sse=True,
            ),
        ),
    ],
)
async def test_sky_relay_unknown_and_malformed_responses_fail_closed(
    monkeypatch: pytest.MonkeyPatch,
    label: str,
    raw_reply: Any,
) -> None:
    """Unknown statuses and malformed envelopes fail closed with zero metered fallback."""
    counters = _configure_hosted_env(monkeypatch)
    _RelayHttp.handler = _make_scripted_handler(agent_replies=[raw_reply])
    got = await _run_hosted_unified(f"malformed {label}")
    assert counters["api_calls"] == 0
    assert _tool_call_names() == ["agent"]
    assert got["status"] == "error"
    assert got["stop_reason"] != "stop"
    assert got["resolved_plane"] == "sky_relay"


@pytest.mark.asyncio
async def test_sky_relay_rejects_mismatched_job_or_session_on_poll(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Polled completion with wrong/missing job_id or mismatched session fails closed."""
    counters = _configure_hosted_env(monkeypatch)

    # Mismatched job_id on poll.
    _RelayHttp.handler = _make_scripted_handler(
        agent_replies=[{"status": "pending", "job_id": "job-1", "session_id": "session-1"}],
        poll_replies=[
            {
                "status": "complete",
                "job_id": "job-OTHER",
                "session_id": "session-1",
                "text": "wrong job",
            }
        ],
    )
    bad_job = await _run_hosted_unified("poll wrong job")
    assert counters["api_calls"] == 0
    assert _tool_call_names() == ["agent", "agent_result"]
    assert bad_job["status"] == "error"
    assert bad_job["stop_reason"] == "relay_job_mismatch"
    assert bad_job["relay_job_id"] == "job-1"

    # Missing job_id on poll.
    _RelayHttp.posts = []
    _RelayHttp.handler = _make_scripted_handler(
        agent_replies=[{"status": "pending", "job_id": "job-1", "session_id": "session-1"}],
        poll_replies=[{"status": "complete", "session_id": "session-1", "text": "missing job id"}],
    )
    missing_job = await _run_hosted_unified("poll missing job")
    assert counters["api_calls"] == 0
    assert missing_job["status"] == "error"
    assert missing_job["stop_reason"] == "relay_job_mismatch"

    # Mismatched mcp-session-id HTTP header on poll.
    _RelayHttp.posts = []
    _RelayHttp.handler = _make_scripted_handler(
        agent_replies=[{"status": "pending", "job_id": "job-1", "session_id": "session-1"}],
        poll_replies=[
            lambda rpc_id, _m: _RelayBody(
                _tool_result(
                    json.dumps({"status": "complete", "job_id": "job-1", "text": "hijacked"}),
                    rpc_id=rpc_id,
                ),
                headers={"mcp-session-id": "session-OTHER"},
                sse=True,
            )
        ],
    )
    bad_hdr = await _run_hosted_unified("poll wrong session header")
    assert counters["api_calls"] == 0
    assert bad_hdr["status"] == "error"
    assert bad_hdr["stop_reason"] == "relay_session_mismatch"

    # Mismatched named session on poll.
    _RelayHttp.posts = []
    _RelayHttp.handler = _make_scripted_handler(
        agent_replies=[
            {"status": "pending", "job_id": "job-1", "session_id": "session-1", "session": "s-1"}
        ],
        poll_replies=[
            {
                "status": "complete",
                "job_id": "job-1",
                "session_id": "session-1",
                "session": "s-2",
                "text": "wrong session",
            }
        ],
    )
    bad_sess = await _run_hosted_unified("poll wrong named session")
    assert counters["api_calls"] == 0
    assert bad_sess["status"] == "error"
    assert bad_sess["stop_reason"] == "relay_session_mismatch"


@pytest.mark.asyncio
async def test_sky_relay_timeouts_block_duplicate_admission_and_metered_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Pre-dispatch ConnectError may fall back; post-dispatch ReadTimeout must never duplicate."""
    counters = _configure_hosted_env(monkeypatch)

    # 1. Pre-dispatch ConnectError on agent dispatch -> allowed fallback to metered xAI.
    _RelayHttp.handler = _make_scripted_handler(
        agent_replies=[httpx.ConnectError("connection refused before transmit")],
    )
    pre = await _run_hosted_unified("pre-dispatch connect fail")
    assert counters["api_calls"] == 1
    assert pre["resolved_plane"] == "api"

    # 2. Uncertain admission ReadTimeout on tools/call agent -> NO retry, NO xAI fallback.
    _RelayHttp.posts = []
    counters["api_calls"] = 0
    _RelayHttp.handler = _make_scripted_handler(
        agent_replies=[httpx.ReadTimeout("timed out after request was sent")],
    )
    uncertain = await _run_hosted_unified("uncertain admission timeout")
    assert counters["api_calls"] == 0
    assert _tool_call_names() == ["agent"]
    assert uncertain["status"] == "error"
    assert uncertain["stop_reason"] == "relay_timeout"
    assert uncertain["admission"] == "uncertain"
    assert uncertain["cost_usd"] is None

    # 3. Confirmed admission ReadTimeout during agent_result poll -> NO duplicate agent, NO xAI.
    _RelayHttp.posts = []
    counters["api_calls"] = 0
    _RelayHttp.handler = _make_scripted_handler(
        agent_replies=[{"status": "pending", "job_id": "job-timeout-1", "session_id": "session-1"}],
        poll_replies=[httpx.ReadTimeout("poll timed out")],
    )
    poll_to = await _run_hosted_unified("post-admission poll timeout")
    assert counters["api_calls"] == 0
    assert _tool_call_names() == ["agent", "agent_result"]
    assert poll_to["status"] == "error"
    assert poll_to["stop_reason"] == "relay_poll_timeout"
    assert poll_to["admission"] == "confirmed"
    assert poll_to["relay_job_id"] == "job-timeout-1"
    assert poll_to["relay_session_id"] == "session-1"
    assert poll_to["last_relay_status"] == "pending"


def _parse_mcp_sse_or_json(response: Any) -> dict[str, Any]:
    ct = response.headers.get("content-type", "")
    if "text/event-stream" in ct:
        data_lines = [
            line[5:].strip()
            for line in response.text.splitlines()
            if line.startswith("data:") and line[5:].strip()
        ]
        assert data_lines, f"expected SSE data lines, got {response.text!r}"
        return json.loads(data_lines[-1])
    return response.json()


def _call_public_mcp_agent(
    client: TestClient,
    headers: dict[str, str],
    session_id: str,
    rpc_id: int,
    task: str,
) -> dict[str, Any]:
    resp = client.post(
        "/mcp",
        headers={**headers, "mcp-session-id": session_id},
        json={
            "jsonrpc": "2.0",
            "id": rpc_id,
            "method": "tools/call",
            "params": {"name": "agent", "arguments": {"task": task}},
        },
    )
    assert resp.status_code == 200, resp.text
    rpc = _parse_mcp_sse_or_json(resp)
    assert "result" in rpc, rpc
    result = rpc["result"]
    assert result.get("isError") is not True, result
    if isinstance(result.get("structuredContent"), dict):
        return result["structuredContent"]
    text = result["content"][0]["text"]
    return json.loads(text)


def test_public_mcp_agent_entrypoint_sky_relay_truth_and_receipts(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Verify through the real public MCP /mcp Streamable HTTP entry point (zero live calls)."""
    counters = _configure_hosted_env(monkeypatch)
    monkeypatch.setattr(server, "AUTONOMY_ENABLED", False)
    monkeypatch.setattr(server, "MISSION_V2_ENABLED", False)
    monkeypatch.setattr(server, "SHADOW_DONE_VOTE", False)
    monkeypatch.setattr(server, "CHAT_MEMORY_ALWAYS", False)
    monkeypatch.setattr(sky_relay, "_MAX_POLLS", 2)

    isolated_store = PublicStateStore(tmp_path / "mcp-state.sqlite3")
    monkeypatch.setattr(server, "STATE", isolated_store)
    # Give this test its own FastMCP StreamableHTTPSessionManager instance so
    # later tests using server.mcp.streamable_http_app() can start cleanly.
    monkeypatch.setattr(server.mcp, "_session_manager", None)

    headers = {
        "Accept": "application/json, text/event-stream",
        "Content-Type": "application/json",
        "Host": "127.0.0.1:4765",
        "Origin": "http://127.0.0.1:4765",
    }

    with TestClient(server.mcp.streamable_http_app()) as client:
        init_resp = client.post(
            "/mcp",
            headers=headers,
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2025-03-26",
                    "capabilities": {},
                    "clientInfo": {"name": "contract-test", "version": "1"},
                },
            },
        )
        assert init_resp.status_code == 200, init_resp.text
        mcp_sid = init_resp.headers["mcp-session-id"]
        notif_resp = client.post(
            "/mcp",
            headers={**headers, "mcp-session-id": mcp_sid},
            json={"jsonrpc": "2.0", "method": "notifications/initialized"},
        )
        assert notif_resp.status_code in (200, 202), notif_resp.text

        # 1. Matching pending -> complete with observed metered receipt & route.
        _RelayHttp.posts = []
        _RelayHttp.handler = _make_scripted_handler(
            agent_replies=[{"status": "pending", "job_id": "sky-job-1", "session_id": "session-1"}],
            poll_replies=[
                {
                    "status": "complete",
                    "job_id": "sky-job-1",
                    "session_id": "session-1",
                    "text": "Hosted MCP entry point completed via Sky relay.",
                    "model": "grok-4.7",
                    "stop_reason": "stop",
                    "resolved_plane": "api",
                    "billing_class": "metered_api",
                    "cost_usd": 0.0042,
                    "orchestration": {"route": "direct"},
                }
            ],
        )
        ok_body = _call_public_mcp_agent(
            client, headers, mcp_sid, 10, "answer from the hosted relay"
        )
        assert counters["api_calls"] == 0
        assert _tool_call_names() == ["agent", "agent_result"]
        assert ok_body["status"] == "complete"
        assert ok_body["resolved_plane"] == "sky_relay"
        assert ok_body["model"] == "grok-4.7"
        assert ok_body["billing_class"] == "metered_api"
        assert ok_body["cost_usd"] == pytest.approx(0.0042)
        assert ok_body["relay_job_id"] == "sky-job-1"
        assert ok_body["relay_session_id"] == "session-1"
        assert ok_body["relay_receipt"]["upstream_route"] == "direct"

        # 2. Direct complete with model=None and unreported cost does not crash or fake $0.
        _RelayHttp.posts = []
        _RelayHttp.handler = _make_scripted_handler(
            agent_replies=[
                {
                    "status": "complete",
                    "job_id": "sky-job-nomodel",
                    "session_id": "session-1",
                    "text": "Completed without model or cost fields.",
                }
            ],
        )
        no_model = _call_public_mcp_agent(
            client, headers, mcp_sid, 11, "report null model handling"
        )
        assert counters["api_calls"] == 0
        assert no_model["status"] == "complete"
        assert no_model["model"] is None
        assert no_model["cost_usd"] is None
        assert no_model["cost_reported"] is False
        assert no_model["billing_class"] == "unknown"

        # 3. status=continue preserves continue_token with zero poll/resend/xAI.
        expected_mcp_resume = "tok-mcp-999"
        _RelayHttp.posts = []
        _RelayHttp.handler = _make_scripted_handler(
            agent_replies=[
                {
                    "status": "continue",
                    "job_id": "sky-job-cont",
                    "session_id": "session-1",
                    "continue_token": expected_mcp_resume,
                    "text": "Continue required.",
                }
            ],
        )
        cont_body = _call_public_mcp_agent(
            client, headers, mcp_sid, 12, "continue hosted mission turn"
        )
        assert counters["api_calls"] == 0
        assert _tool_call_names() == ["agent"]
        assert cont_body["status"] == "continue"
        assert cont_body["continue_token"] == expected_mcp_resume
        assert cont_body["stop_reason"] == "Continue"
        assert cont_body["relay_job_id"] == "sky-job-cont"

        # 4. Terminal states stay truthful through public MCP entry point.
        for idx, term in enumerate(("escalated", "cancelled", "budget_exhausted"), start=13):
            _RelayHttp.posts = []
            _RelayHttp.handler = _make_scripted_handler(
                agent_replies=[
                    {
                        "status": term,
                        "job_id": f"sky-{term}",
                        "session_id": "session-1",
                        "text": f"Stopped with {term}.",
                    }
                ],
            )
            term_body = _call_public_mcp_agent(
                client, headers, mcp_sid, idx, f"report {term} relay outcome"
            )
            assert counters["api_calls"] == 0
            assert _tool_call_names() == ["agent"]
            assert term_body["status"] == term
            assert term_body["stop_reason"] != "stop"

        # 5. Uncertain admission timeout via public MCP entry point -> zero duplicate dispatch/xAI.
        _RelayHttp.posts = []
        _RelayHttp.handler = _make_scripted_handler(
            agent_replies=[httpx.ReadTimeout("timeout after dispatch")],
        )
        to_body = _call_public_mcp_agent(
            client, headers, mcp_sid, 20, "report timeout relay outcome"
        )
        assert counters["api_calls"] == 0
        assert _tool_call_names() == ["agent"]
        assert to_body["status"] == "error"
        assert to_body["stop_reason"] == "relay_timeout"
        assert to_body["admission"] == "uncertain"

        # 6. Exhausted running job via /mcp stays truthful and marks local poll unsupported.
        qa_running = {"status": "running", "job_id": "sky-qa-run", "session_id": "session-1"}
        _RelayHttp.posts = []
        _RelayHttp.handler = _make_scripted_handler(
            agent_replies=[qa_running],
            poll_replies=[qa_running, qa_running],
        )
        qa_body = _call_public_mcp_agent(
            client, headers, mcp_sid, 21, "report hosted relay running status"
        )
        assert counters["api_calls"] == 0
        assert _tool_call_names() == ["agent", "agent_result", "agent_result"]
        assert qa_body["status"] == "running"
        assert qa_body["stop_reason"] != "stop"
        assert qa_body["relay_job_id"] == "sky-qa-run"
        assert qa_body["relay_session_id"] == "session-1"
        assert qa_body["local_poll_supported"] is False
        assert qa_body["relay_poll_exhausted"] is True
        assert "poll" not in qa_body
        assert "poll_contract" not in qa_body

        # 7. Actual SECOND MCP invocation on continue_token fails closed (autonomy off & on).
        assert cont_body["local_reattach_supported"] is False
        assert "reattach" not in cont_body
        assert cont_body["remote_continuation"]["supported_locally"] is False
        _RelayHttp.posts = []
        second_off = client.post(
            "/mcp",
            headers={**headers, "mcp-session-id": mcp_sid},
            json={
                "jsonrpc": "2.0",
                "id": 22,
                "method": "tools/call",
                "params": {
                    "name": "agent",
                    "arguments": {"continue_token": cont_body["continue_token"]},
                },
            },
        )
        assert second_off.status_code == 200
        second_off_rpc = _parse_mcp_sse_or_json(second_off)
        assert second_off_rpc["result"].get("isError") is True
        assert _RelayHttp.posts == []
        assert counters["api_calls"] == 0

        monkeypatch.setattr(server, "AUTONOMY_ENABLED", True)
        second_on = client.post(
            "/mcp",
            headers={**headers, "mcp-session-id": mcp_sid},
            json={
                "jsonrpc": "2.0",
                "id": 23,
                "method": "tools/call",
                "params": {
                    "name": "agent",
                    "arguments": {"continue_token": cont_body["continue_token"]},
                },
            },
        )
        assert second_on.status_code == 200
        second_on_rpc = _parse_mcp_sse_or_json(second_on)
        assert second_on_rpc["result"].get("isError") is True
        assert _RelayHttp.posts == []
        assert counters["api_calls"] == 0
        monkeypatch.setattr(server, "AUTONOMY_ENABLED", False)

        # 8. Actual SECOND MCP invocation agent_result(local_job_id) returns honest snapshot.
        _RelayHttp.posts = []
        poll_resp = client.post(
            "/mcp",
            headers={**headers, "mcp-session-id": mcp_sid},
            json={
                "jsonrpc": "2.0",
                "id": 24,
                "method": "tools/call",
                "params": {
                    "name": "agent_result",
                    "arguments": {"job_id": qa_body["job_id"]},
                },
            },
        )
        assert poll_resp.status_code == 200
        poll_rpc = _parse_mcp_sse_or_json(poll_resp)
        poll_res = poll_rpc["result"]
        assert poll_res.get("isError") is not True
        poll_body = (
            poll_res["structuredContent"]
            if isinstance(poll_res.get("structuredContent"), dict)
            else json.loads(poll_res["content"][0]["text"])
        )
        assert poll_body["status"] == "running"
        assert poll_body["cached_snapshot"] is True
        assert poll_body["local_poll_supported"] is False
        assert poll_body["relay_live_poll_performed"] is False
        assert poll_body["relay_job_id"] == "sky-qa-run"
        assert poll_body["relay_session_id"] == "session-1"
        assert _RelayHttp.posts == []
        assert counters["api_calls"] == 0


@pytest.mark.asyncio
async def test_sky_relay_rejects_oversized_ids_without_truncation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Identifiers exceeding 256 chars are rejected outright, never truncated before compare."""
    counters = _configure_hosted_env(monkeypatch)
    prefix = "j" * 256
    long_job_a = prefix + "-aaaa"
    long_job_b = prefix + "-bbbb"

    # Two distinct >256-char job IDs must NOT truncate into one matching ID.
    _RelayHttp.handler = _make_scripted_handler(
        agent_replies=[{"status": "pending", "job_id": long_job_a, "session_id": "session-1"}],
        poll_replies=[
            {
                "status": "complete",
                "job_id": long_job_b,
                "session_id": "session-1",
                "text": "should never match",
            }
        ],
    )
    got_job = await _run_hosted_unified("oversized job id")
    assert counters["api_calls"] == 0
    assert _tool_call_names() == ["agent"]
    assert got_job["status"] == "error"
    assert got_job["relay_receipt"]["error_reason"] == "invalid_job_id"

    # Top/nested continue_token >256 chars differing past char 256 must fail closed.
    long_tok_a = ("t" * 256) + "-1111"
    long_tok_b = ("t" * 256) + "-2222"
    _RelayHttp.posts = []
    _RelayHttp.handler = _make_scripted_handler(
        agent_replies=[
            {
                "status": "continue",
                "job_id": "job-tok-len",
                "session_id": "session-1",
                "continue_token": long_tok_a,
                "reattach": {"continue_token": long_tok_b},
                "text": "continue",
            }
        ],
    )
    got_tok = await _run_hosted_unified("oversized continue token")
    assert counters["api_calls"] == 0
    assert got_tok["status"] == "error"
    assert got_tok["stop_reason"] == "relay_missing_continue_token"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "unsupported_stop",
    ["length", "max_tokens", "content_filter", "tool_calls", "mystery_stop"],
)
async def test_sky_relay_complete_requires_allowlisted_stop_reason(
    monkeypatch: pytest.MonkeyPatch,
    unsupported_stop: str,
) -> None:
    """status=complete with incomplete or unknown stop_reason fails closed."""
    counters = _configure_hosted_env(monkeypatch)
    _RelayHttp.handler = _make_scripted_handler(
        agent_replies=[
            {
                "status": "complete",
                "job_id": "job-stop-1",
                "session_id": "session-1",
                "text": "Truncated output",
                "stop_reason": unsupported_stop,
            }
        ],
    )
    got = await _run_hosted_unified(f"stop check {unsupported_stop}")
    assert counters["api_calls"] == 0
    assert _tool_call_names() == ["agent"]
    assert got["status"] == "error"
    assert got["stop_reason"] == "relay_unsupported_stop_reason"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "label,text_env,structured_env",
    [
        (
            "stop_reason_conflict",
            {"status": "complete", "job_id": "j1", "text": "ok", "stop_reason": "stop"},
            {"status": "complete", "job_id": "j1", "text": "ok", "stop_reason": "error"},
        ),
        (
            "effective_plane_conflict",
            {"status": "complete", "job_id": "j1", "text": "ok", "effective_plane": "cli"},
            {"status": "complete", "job_id": "j1", "text": "ok", "effective_plane": "api"},
        ),
        (
            "mission_metadata_conflict",
            {"status": "complete", "job_id": "j1", "text": "ok", "mission": {"status": "complete"}},
            {"status": "complete", "job_id": "j1", "text": "ok", "mission": {"status": "failed"}},
        ),
    ],
)
async def test_sky_relay_rejects_cross_representation_conflicts(
    monkeypatch: pytest.MonkeyPatch,
    label: str,
    text_env: dict[str, Any],
    structured_env: dict[str, Any],
) -> None:
    """Any conflict between content JSON and structuredContent fails closed."""
    counters = _configure_hosted_env(monkeypatch)
    _RelayHttp.handler = _make_scripted_handler(
        agent_replies=[
            lambda rpc_id, _m: _RelayBody(
                _tool_result(
                    json.dumps(text_env),
                    rpc_id=rpc_id,
                    structured_content=structured_env,
                ),
                sse=True,
            )
        ],
    )
    got = await _run_hosted_unified(f"conflict {label}")
    assert counters["api_calls"] == 0
    assert got["status"] == "error"
    assert got["stop_reason"] == "relay_malformed_response"


@pytest.mark.asyncio
async def test_sky_relay_requires_valid_initialize_and_jsonrpc_id_on_http(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Malformed HTTP 200 initialize never dispatches agent; missing JSON-RPC id fails closed."""
    counters = _configure_hosted_env(monkeypatch)

    # 1. Malformed HTTP 200 initialize ({} with session header) must fail pre-dispatch.
    _RelayHttp.handler = _make_scripted_handler(
        agent_replies=[],
        init_body=_RelayBody({}, headers={"mcp-session-id": "session-1"}),
    )
    fell = await _run_hosted_unified("bad initialize response")
    assert _tool_call_names() == []
    assert counters["api_calls"] == 1
    assert fell["resolved_plane"] == "api"

    # 2. Bare JSON complete envelope without jsonrpc/id on HTTP fails closed post-dispatch.
    _RelayHttp.posts = []
    counters["api_calls"] = 0
    _RelayHttp.handler = _make_scripted_handler(
        agent_replies=[
            lambda _rpc_id, _m: _RelayBody(
                {"status": "complete", "job_id": "job-bare", "text": "bare envelope"},
                sse=False,
            )
        ],
    )
    bare = await _run_hosted_unified("bare envelope response")
    assert counters["api_calls"] == 0
    assert _tool_call_names() == ["agent"]
    assert bare["status"] == "error"
    assert bare["admission"] == "uncertain"


@pytest.mark.asyncio
async def test_sky_relay_oversized_int_cost_and_contradictory_billing_fail_closed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Oversized integer cost never raises OverflowError; contradictory billing fails closed."""
    counters = _configure_hosted_env(monkeypatch)

    # 1. Oversized integer cost (10**400) must return typed fail-closed error, never raise.
    _RelayHttp.handler = _make_scripted_handler(
        agent_replies=[
            {
                "status": "complete",
                "job_id": "job-huge-cost",
                "session_id": "session-1",
                "text": "Should fail closed on overflow cost.",
                "cost_usd": 10**400,
                "billing_class": "metered_api",
            }
        ],
    )
    huge = await _run_hosted_unified("overflow cost test")
    assert counters["api_calls"] == 0
    assert _tool_call_names() == ["agent"]
    assert huge["status"] == "error"
    assert huge["stop_reason"] == "relay_invalid_receipt"
    assert huge["cost_usd"] is None
    assert huge["cost_reported"] is False

    # 2. Contradictory billing_class / plane / cost combinations fail closed.
    contradictions = [
        {"billing_class": "relay", "cost_usd": 0.05},
        {"billing_class": "metered_api", "resolved_plane": "local", "cost_usd": 0.01},
        {"billing_class": "local", "cost_usd": 0.02},
        {"billing_class": "local", "resolved_plane": "api", "cost_usd": 0.0},
    ]
    for idx, extra in enumerate(contradictions):
        _RelayHttp.posts = []
        counters["api_calls"] = 0
        _RelayHttp.handler = _make_scripted_handler(
            agent_replies=[
                {
                    "status": "complete",
                    "job_id": f"job-contra-{idx}",
                    "session_id": "session-1",
                    "text": "Contradictory billing.",
                    **extra,
                }
            ],
        )
        got = await _run_hosted_unified(f"contradiction {idx}")
        assert counters["api_calls"] == 0
        assert got["status"] == "error"
        assert got["stop_reason"] == "relay_invalid_receipt"


@pytest.mark.asyncio
async def test_sky_relay_redacts_secrets_and_blocks_arbitrary_mission_propagation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Secret-shaped strings in model/job_id/errors/mission never leak into public responses."""
    counters = _configure_hosted_env(monkeypatch)
    synthetic_key_probe = "xai-" + "syntheticvalue1234567890"
    synthetic_bearer_probe = "Bearer " + "synthetic.header.payload"

    # 1. Secret-shaped model rejected and never echoed.
    _RelayHttp.handler = _make_scripted_handler(
        agent_replies=[
            {
                "status": "complete",
                "job_id": "job-sec-1",
                "session_id": "session-1",
                "text": "Normal answer",
                "model": synthetic_key_probe,
            }
        ],
    )
    bad_model = await _run_hosted_unified("secret model test")
    assert counters["api_calls"] == 0
    assert bad_model["status"] == "error"
    assert synthetic_key_probe not in json.dumps(bad_model)

    # 2. Secret-shaped job_id rejected and never echoed.
    _RelayHttp.posts = []
    _RelayHttp.handler = _make_scripted_handler(
        agent_replies=[
            {
                "status": "complete",
                "job_id": synthetic_key_probe,
                "session_id": "session-1",
                "text": "Normal answer",
            }
        ],
    )
    bad_job = await _run_hosted_unified("secret job id test")
    assert counters["api_calls"] == 0
    assert bad_job["status"] == "error"
    assert synthetic_key_probe not in json.dumps(bad_job)

    # 3. Arbitrary nested mission dict containing secret is NOT propagated on complete.
    _RelayHttp.posts = []
    _RelayHttp.handler = _make_scripted_handler(
        agent_replies=[
            {
                "status": "complete",
                "job_id": "job-sec-3",
                "session_id": "session-1",
                "text": f"Answer with redacted {synthetic_bearer_probe}",
                "model": "grok-4.7",
                "mission": {
                    "status": "complete",
                    "committed": True,
                    "leaked_field": synthetic_key_probe,
                },
            }
        ],
    )
    cleaned = await _run_hosted_unified("nested mission redaction test")
    assert counters["api_calls"] == 0
    assert cleaned["status"] == "complete"
    assert "mission" not in cleaned
    dumped = json.dumps(cleaned)
    assert synthetic_key_probe not in dumped
    assert synthetic_bearer_probe not in dumped
    assert cleaned["relay_receipt"]["receipt_provenance"] == "relay_reported_unverified"
    assert cleaned["relay_receipt"]["cost_verified"] is False
    assert cleaned["relay_receipt"]["route_verified"] is False
    assert cleaned["relay_receipt"]["forwarded_fields"] == ["prompt"]
    assert cleaned["relay_receipt"]["constraints_certified"] is False
    assert cleaned["relay_receipt"]["unforwarded_host_constraints"] == []


@pytest.mark.asyncio
async def test_sky_relay_skipped_when_host_pins_model_or_output_cap(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Explicit pinned model or max_output_tokens does not route to bare-prompt Sky relay."""
    counters = _configure_hosted_env(monkeypatch)
    pinned = await server._run_unified(
        "pinned model request",
        model="grok-4.7",
        effort=None,
        plane="auto",
        fallback_policy="cross_plane",
        agentic=True,
        max_turns=1,
        allow_web=True,
        allow_x_search=True,
        allow_code=True,
    )
    assert _RelayHttp.posts == []
    assert counters["api_calls"] == 1
    assert pinned["resolved_plane"] == "api"

    counters["api_calls"] = 0
    capped = await server._run_unified(
        "capped token request",
        model=None,
        effort=None,
        plane="auto",
        fallback_policy="cross_plane",
        agentic=True,
        max_turns=1,
        allow_web=True,
        allow_x_search=True,
        allow_code=True,
        max_output_tokens=64,
    )
    assert _RelayHttp.posts == []
    assert counters["api_calls"] == 1
    assert capped["resolved_plane"] == "api"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "label,text_env,structured_env",
    [
        (
            "stop_reason_error_vs_null",
            {"status": "complete", "job_id": "j1", "text": "ok", "stop_reason": "error"},
            {"status": "complete", "job_id": "j1", "text": "ok", "stop_reason": None},
        ),
        (
            "effective_plane_api_vs_null",
            {"status": "complete", "job_id": "j1", "text": "ok", "effective_plane": "api"},
            {"status": "complete", "job_id": "j1", "text": "ok", "effective_plane": None},
        ),
        (
            "bool_cost_true_vs_int_one",
            {"status": "complete", "job_id": "j1", "text": "ok", "cost_usd": True},
            {"status": "complete", "job_id": "j1", "text": "ok", "cost_usd": 1},
        ),
        (
            "stop_reason_error_vs_omitted",
            {"status": "complete", "job_id": "j1", "text": "ok", "stop_reason": "error"},
            {"status": "complete", "job_id": "j1", "text": "ok"},
        ),
    ],
)
async def test_sky_relay_rejects_null_presence_and_type_conflicts(
    monkeypatch: pytest.MonkeyPatch,
    label: str,
    text_env: dict[str, Any],
    structured_env: dict[str, Any],
) -> None:
    """Null vs non-null, missing key presence, and bool vs int conflicts fail closed."""
    counters = _configure_hosted_env(monkeypatch)
    _RelayHttp.handler = _make_scripted_handler(
        agent_replies=[
            lambda rpc_id, _m: _RelayBody(
                _tool_result(
                    json.dumps(text_env),
                    rpc_id=rpc_id,
                    structured_content=structured_env,
                ),
                sse=True,
            )
        ],
    )
    got = await _run_hosted_unified(f"strict conflict {label}")
    assert counters["api_calls"] == 0
    assert got["status"] == "error"
    assert got["stop_reason"] == "relay_malformed_response"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "label,extra",
    [
        (
            "resolved_cli_plane_api_subscription",
            {
                "resolved_plane": "cli",
                "plane": "api",
                "billing_class": "subscription",
                "cost_usd": 0.0,
            },
        ),
        (
            "plane_api_flat_rate_zero",
            {"plane": "api", "billing_class": "flat_rate", "cost_usd": 0.0},
        ),
        (
            "plane_api_relay_zero",
            {"plane": "api", "billing_class": "relay", "cost_usd": 0.0},
        ),
    ],
)
async def test_sky_relay_enforces_plane_and_billing_coherence(
    monkeypatch: pytest.MonkeyPatch,
    label: str,
    extra: dict[str, Any],
) -> None:
    """Conflicting plane/resolved_plane or api+zero-cost flat-rate receipts fail closed."""
    counters = _configure_hosted_env(monkeypatch)
    _RelayHttp.handler = _make_scripted_handler(
        agent_replies=[
            {
                "status": "complete",
                "job_id": f"job-coh-{label}",
                "session_id": "session-1",
                "text": "Conflicting receipt.",
                **extra,
            }
        ],
    )
    got = await _run_hosted_unified(f"coherence {label}")
    assert counters["api_calls"] == 0
    assert got["status"] == "error"
    assert got["stop_reason"] == "relay_invalid_receipt"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "label,init_result",
    [
        (
            "unsupported_protocol_version",
            {
                "protocolVersion": "9999-bogus",
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "sky-relay", "version": "1.2.0"},
            },
        ),
        (
            "missing_server_version",
            {
                "protocolVersion": "2025-03-26",
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "sky-relay"},
            },
        ),
        (
            "missing_capabilities",
            {
                "protocolVersion": "2025-03-26",
                "serverInfo": {"name": "sky-relay", "version": "1.2.0"},
            },
        ),
    ],
)
async def test_sky_relay_requires_supported_mcp_initialize_shape(
    monkeypatch: pytest.MonkeyPatch,
    label: str,
    init_result: dict[str, Any],
) -> None:
    """Unsupported protocolVersion or incomplete serverInfo/capabilities fails pre-dispatch."""
    counters = _configure_hosted_env(monkeypatch)
    _RelayHttp.handler = _make_scripted_handler(
        agent_replies=[],
        init_body=_RelayBody(
            {"jsonrpc": "2.0", "id": 1, "result": init_result},
            headers={"mcp-session-id": "session-1"},
        ),
    )
    got = await _run_hosted_unified(f"init shape {label}")
    assert _tool_call_names() == []
    assert counters["api_calls"] == 1
    assert got["resolved_plane"] == "api"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "label,extra,expected_reason",
    [
        (
            "complete_with_continue_token",
            {"continue_token": "ctok-unfinished-123"},
            "contradictory_complete_continue_token",
        ),
        (
            "mission_committed_int_zero",
            {"mission": {"status": "complete", "committed": 0}},
            "invalid_mission_committed_type",
        ),
        (
            "autonomy_committed_int_zero",
            {"autonomy": {"committed": 0}},
            "invalid_autonomy_committed_type",
        ),
    ],
)
async def test_sky_relay_rejects_contradictory_complete_and_nonbool_committed(
    monkeypatch: pytest.MonkeyPatch,
    label: str,
    extra: dict[str, Any],
    expected_reason: str,
) -> None:
    """status=complete with continue_token or non-bool committed fails closed."""
    counters = _configure_hosted_env(monkeypatch)
    _RelayHttp.handler = _make_scripted_handler(
        agent_replies=[
            {
                "status": "complete",
                "job_id": f"job-{label}",
                "session_id": "session-1",
                "text": "Should not complete.",
                **extra,
            }
        ],
    )
    got = await _run_hosted_unified(f"complete guard {label}")
    assert counters["api_calls"] == 0
    assert got["status"] == "error"
    assert got["relay_receipt"]["error_reason"] == expected_reason


@pytest.mark.asyncio
async def test_sky_relay_enforces_metered_policy_budgets_and_constraints_before_dispatch(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Disabled metered API, malformed/zero budgets, and disabled tools block relay pre-dispatch."""
    counters = _configure_hosted_env(monkeypatch)
    isolated_store = PublicStateStore(tmp_path / "budget-state.sqlite3")
    monkeypatch.setattr(server, "STATE", isolated_store)

    metered_reply = {
        "status": "complete",
        "job_id": "job-should-never-run",
        "session_id": "session-1",
        "text": "Should never be dispatched.",
        "model": "grok-4.7",
        "resolved_plane": "api",
        "billing_class": "metered_api",
        "cost_usd": 2.0,
    }
    _RelayHttp.handler = _make_scripted_handler(agent_replies=[metered_reply])

    # 1. Local metered API disabled -> denied BEFORE relay dispatch (0 relay, 0 xAI).
    monkeypatch.setattr(server, "METERED_API_ENABLED", False)
    with pytest.raises(RuntimeError, match="disabled by server policy"):
        await _run_hosted_unified("blocked by disabled metered policy")
    assert _RelayHttp.posts == []
    assert counters["api_calls"] == 0

    # 2. Disabled metered API + explicit API/same-plane + disabled tools -> 0 relay, 0 xAI.
    with pytest.raises(RuntimeError, match="disabled by server policy"):
        await server._run_unified(
            "explicit api disabled tools with metered off",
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
    assert _RelayHttp.posts == []
    assert counters["api_calls"] == 0

    # 3. Malformed UNIGROK_CALLER_BUDGETS -> denied BEFORE relay dispatch (0 relay, 0 xAI).
    monkeypatch.setattr(server, "METERED_API_ENABLED", True)
    monkeypatch.setenv("UNIGROK_CALLER_BUDGETS", "not-valid-json")
    with pytest.raises(caller_budget.CallerBudgetConfigurationError):
        await _run_hosted_unified("malformed budget config")
    assert _RelayHttp.posts == []
    assert counters["api_calls"] == 0

    # 4. Canonical OAuth principal with $0 caller budget -> CallerBudgetExceeded pre-dispatch.
    issuer = "https://auth.example.test"
    monkeypatch.setenv("UNIGROK_OAUTH_AUTHORIZATION_SERVERS", issuer)
    principal = (
        "oauth:"
        f"{quote(issuer, safe='-._~')}:"
        f"{quote('user:123456', safe='-._~')}"
    )
    monkeypatch.setenv("UNIGROK_CALLER_BUDGETS", json.dumps({principal: 0}))
    token = identity.set_active_principal(principal)
    try:
        with pytest.raises(caller_budget.CallerBudgetExceeded):
            await _run_hosted_unified("zero budget principal")
        assert _RelayHttp.posts == []
        assert counters["api_calls"] == 0

        # Same zero-budget principal through public agent() entry point also blocks pre-dispatch.
        monkeypatch.setattr(server, "AUTONOMY_ENABLED", False)
        monkeypatch.setattr(server, "MISSION_V2_ENABLED", False)
        monkeypatch.setattr(server, "SHADOW_DONE_VOTE", False)
        monkeypatch.setattr(server, "CHAT_MEMORY_ALWAYS", False)
        agent_denied = await server.agent(task="zero budget hosted relay request")
        assert agent_denied["status"] == "error"
        assert agent_denied["error_type"] == "CallerBudgetExceeded"
        assert _RelayHttp.posts == []
        assert counters["api_calls"] == 0
    finally:
        identity.reset_active_principal(token)

    # 5. Explicit plane='api' / same_plane / disabled tools with metered API enabled declines
    # bare-prompt relay pre-dispatch (0 relay posts) and runs only on permitted xAI route.
    monkeypatch.delenv("UNIGROK_CALLER_BUDGETS", raising=False)
    direct_api = await server._run_unified(
        "explicit api same_plane toolless",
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
    assert _RelayHttp.posts == []
    assert counters["api_calls"] == 1
    assert direct_api["resolved_plane"] == "api"


@pytest.mark.asyncio
async def test_sky_relay_preserves_metered_cost_when_final_snapshot_omits_cost(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """pending($2.00 metered_api) -> complete(no cost) preserves $2.00 and flags uncertainty."""
    counters = _configure_hosted_env(monkeypatch)
    _RelayHttp.handler = _make_scripted_handler(
        agent_replies=[
            {
                "status": "pending",
                "job_id": "job-omit-final",
                "session_id": "session-1",
                "text": "Working on metered upstream call.",
                "model": "grok-4.7",
                "resolved_plane": "api",
                "billing_class": "metered_api",
                "cost_usd": 2.0,
            }
        ],
        poll_replies=[
            {
                "status": "complete",
                "job_id": "job-omit-final",
                "session_id": "session-1",
                "text": "Finished without echoing final cost.",
                "model": "grok-4.7",
                "stop_reason": "stop",
                "resolved_plane": "api",
            }
        ],
    )
    got = await _run_hosted_unified("preserve cost when final snapshot omits it")
    assert counters["api_calls"] == 0
    assert _tool_call_names() == ["agent", "agent_result"]
    assert got["status"] == "complete"
    assert got["cost_usd"] == pytest.approx(2.0)
    assert got["observed_cost_lower_bound_usd"] == pytest.approx(2.0)
    assert got["cost_reported"] is True
    assert got["cost_uncertain"] is True
    assert got["billing_class"] == "metered_api"
    receipt = got["relay_receipt"]
    assert receipt["cost_usd"] == pytest.approx(2.0)
    assert receipt["observed_cost_lower_bound_usd"] == pytest.approx(2.0)
    assert receipt["cost_missing_on_final_snapshot"] is True
    assert receipt["cost_accounting_mode"] == "cumulative_job_snapshot"
    assert receipt["receipt_conflicts"] == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "label,final_snapshot,expected_conflicts",
    [
        (
            "metered_to_zero_subscription_cli",
            {
                "status": "complete",
                "job_id": "job-conflict-1",
                "session_id": "session-1",
                "text": "Claiming free cli after metered poll.",
                "model": "grok-4.7",
                "stop_reason": "stop",
                "resolved_plane": "cli",
                "billing_class": "subscription",
                "cost_usd": 0.0,
            },
            ["cost_regression", "billing_regression", "plane_conflict"],
        ),
        (
            "cumulative_cost_regression_to_lower_metered",
            {
                "status": "complete",
                "job_id": "job-conflict-2",
                "session_id": "session-1",
                "text": "Claiming lower cumulative cost.",
                "model": "grok-4.7",
                "stop_reason": "stop",
                "resolved_plane": "api",
                "billing_class": "metered_api",
                "cost_usd": 1.0,
            },
            ["cost_regression"],
        ),
    ],
)
async def test_sky_relay_fails_closed_on_cross_poll_receipt_regression(
    monkeypatch: pytest.MonkeyPatch,
    label: str,
    final_snapshot: dict[str, Any],
    expected_conflicts: list[str],
) -> None:
    """Lower cost or metered->free/cli contradiction fails closed while keeping $2.00 spend."""
    counters = _configure_hosted_env(monkeypatch)
    job_id = str(final_snapshot["job_id"])
    _RelayHttp.handler = _make_scripted_handler(
        agent_replies=[
            {
                "status": "pending",
                "job_id": job_id,
                "session_id": "session-1",
                "text": "Metered step running.",
                "model": "grok-4.7",
                "resolved_plane": "api",
                "billing_class": "metered_api",
                "cost_usd": 2.0,
            }
        ],
        poll_replies=[final_snapshot],
    )
    got = await _run_hosted_unified(f"cross poll regression {label}")
    assert counters["api_calls"] == 0
    assert got["status"] == "error"
    assert got["stop_reason"] == "relay_receipt_conflict"
    assert got["cost_usd"] == pytest.approx(2.0)
    assert got["observed_cost_lower_bound_usd"] == pytest.approx(2.0)
    assert got["cost_reported"] is True
    assert got["cost_uncertain"] is True
    assert got["billing_class"] == "metered_api"
    for code in expected_conflicts:
        assert code in got["relay_receipt"]["receipt_conflicts"]


@pytest.mark.asyncio
async def test_sky_relay_preserves_prior_spend_on_wrong_job_and_poll_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Wrong job_id or poll ReadTimeout fails closed and preserves earlier $2.00 spend."""
    counters = _configure_hosted_env(monkeypatch)
    _RelayHttp.handler = _make_scripted_handler(
        agent_replies=[
            {
                "status": "pending",
                "job_id": "job-spend-keep-1",
                "session_id": "session-1",
                "text": "Metered work admitted.",
                "model": "grok-4.7",
                "resolved_plane": "api",
                "billing_class": "metered_api",
                "cost_usd": 2.0,
            }
        ],
        poll_replies=[
            {
                "status": "complete",
                "job_id": "job-OTHER",
                "session_id": "session-1",
                "text": "Wrong job output.",
                "model": "grok-4.7",
                "stop_reason": "stop",
                "resolved_plane": "api",
                "billing_class": "metered_api",
                "cost_usd": 99.0,
            }
        ],
    )
    wrong_job = await _run_hosted_unified("wrong job after metered pending")
    assert counters["api_calls"] == 0
    assert wrong_job["status"] == "error"
    assert wrong_job["stop_reason"] == "relay_job_mismatch"
    assert wrong_job["cost_usd"] == pytest.approx(2.0)
    assert wrong_job["observed_cost_lower_bound_usd"] == pytest.approx(2.0)
    assert wrong_job["cost_uncertain"] is True
    assert wrong_job["billing_class"] == "metered_api"

    # Poll ReadTimeout after $2.00 pending also preserves $2.00 lower bound.
    _RelayHttp.posts = []
    _RelayHttp.handler = _make_scripted_handler(
        agent_replies=[
            {
                "status": "pending",
                "job_id": "job-spend-keep-2",
                "session_id": "session-1",
                "text": "Metered work admitted.",
                "model": "grok-4.7",
                "resolved_plane": "api",
                "billing_class": "metered_api",
                "cost_usd": 2.0,
            }
        ],
        poll_replies=[httpx.ReadTimeout("relay poll timed out")],
    )
    timed_out = await _run_hosted_unified("poll timeout after metered pending")
    assert counters["api_calls"] == 0
    assert timed_out["status"] == "error"
    assert timed_out["stop_reason"] == "relay_poll_timeout"
    assert timed_out["cost_usd"] == pytest.approx(2.0)
    assert timed_out["observed_cost_lower_bound_usd"] == pytest.approx(2.0)
    assert timed_out["cost_uncertain"] is True
    assert timed_out["billing_class"] == "metered_api"


@pytest.mark.asyncio
async def test_sky_relay_cumulative_snapshot_monotonic_without_double_counting(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Repeated totals do not double-count; increasing cumulative totals advance cleanly."""
    counters = _configure_hosted_env(monkeypatch)
    _RelayHttp.handler = _make_scripted_handler(
        agent_replies=[
            {
                "status": "pending",
                "job_id": "job-repeat-total",
                "session_id": "session-1",
                "text": "Step 1.",
                "model": "grok-4.7",
                "resolved_plane": "api",
                "billing_class": "metered_api",
                "cost_usd": 2.0,
            }
        ],
        poll_replies=[
            {
                "status": "running",
                "job_id": "job-repeat-total",
                "session_id": "session-1",
                "text": "Step 2.",
                "model": "grok-4.7",
                "resolved_plane": "api",
                "billing_class": "metered_api",
                "cost_usd": 2.0,
            },
            {
                "status": "complete",
                "job_id": "job-repeat-total",
                "session_id": "session-1",
                "text": "Repeated cumulative total done.",
                "model": "grok-4.7",
                "stop_reason": "stop",
                "resolved_plane": "api",
                "billing_class": "metered_api",
                "cost_usd": 2.0,
            },
        ],
    )
    repeated = await _run_hosted_unified("repeated cumulative cost total")
    assert counters["api_calls"] == 0
    assert repeated["status"] == "complete"
    assert repeated["cost_usd"] == pytest.approx(2.0)
    assert repeated["observed_cost_lower_bound_usd"] == pytest.approx(2.0)
    assert repeated["cost_uncertain"] is False
    assert repeated["relay_receipt"]["cost_missing_on_final_snapshot"] is False
    assert repeated["relay_receipt"]["receipt_conflicts"] == []

    # Increasing cumulative receipts advance cleanly to the final total.
    _RelayHttp.posts = []
    _RelayHttp.handler = _make_scripted_handler(
        agent_replies=[
            {
                "status": "pending",
                "job_id": "job-growing-total",
                "session_id": "session-1",
                "text": "Step 1.",
                "model": "grok-4.7",
                "resolved_plane": "api",
                "billing_class": "metered_api",
                "cost_usd": 2.0,
            }
        ],
        poll_replies=[
            {
                "status": "running",
                "job_id": "job-growing-total",
                "session_id": "session-1",
                "text": "Step 2.",
                "model": "grok-4.7",
                "resolved_plane": "api",
                "billing_class": "metered_api",
                "cost_usd": 2.75,
            },
            {
                "status": "complete",
                "job_id": "job-growing-total",
                "session_id": "session-1",
                "text": "Growing cumulative total done.",
                "model": "grok-4.7",
                "stop_reason": "stop",
                "resolved_plane": "api",
                "billing_class": "metered_api",
                "cost_usd": 3.5,
            },
        ],
    )
    growing = await _run_hosted_unified("increasing cumulative cost total")
    assert counters["api_calls"] == 0
    assert growing["status"] == "complete"
    assert growing["cost_usd"] == pytest.approx(3.5)
    assert growing["observed_cost_lower_bound_usd"] == pytest.approx(3.5)
    assert growing["cost_uncertain"] is False
    assert growing["relay_receipt"]["receipt_conflicts"] == []


@pytest.mark.asyncio
async def test_sky_relay_persists_observed_spend_into_caller_budget_ledger(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Public agent() records preserved cross-poll spend and blocks over-budget follow-ups."""
    counters = _configure_hosted_env(monkeypatch)
    monkeypatch.setattr(server, "AUTONOMY_ENABLED", False)
    monkeypatch.setattr(server, "MISSION_V2_ENABLED", False)
    monkeypatch.setattr(server, "SHADOW_DONE_VOTE", False)
    monkeypatch.setattr(server, "CHAT_MEMORY_ALWAYS", False)

    issuer = "https://auth.example.test"
    monkeypatch.setenv("UNIGROK_OAUTH_AUTHORIZATION_SERVERS", issuer)
    principal = (
        "oauth:"
        f"{quote(issuer, safe='-._~')}:"
        f"{quote('user:budget-ledger-1', safe='-._~')}"
    )
    ledger_caller = identity.principal_label(principal)
    assert ledger_caller

    # Case 1: $2.00 budget exhausted by pending($2.00) -> complete(missing cost).
    store_one = PublicStateStore(tmp_path / "ledger-exhausted.sqlite3")
    monkeypatch.setattr(server, "STATE", store_one)
    monkeypatch.setenv("UNIGROK_CALLER_BUDGETS", json.dumps({principal: 2.0}))
    _RelayHttp.handler = _make_scripted_handler(
        agent_replies=[
            {
                "status": "pending",
                "job_id": "job-ledger-1",
                "session_id": "session-1",
                "text": "Working on metered task.",
                "model": "grok-4.7",
                "resolved_plane": "api",
                "billing_class": "metered_api",
                "cost_usd": 2.0,
            }
        ],
        poll_replies=[
            {
                "status": "complete",
                "job_id": "job-ledger-1",
                "session_id": "session-1",
                "text": "Completed without repeating cost.",
                "model": "grok-4.7",
                "stop_reason": "stop",
                "resolved_plane": "api",
            }
        ],
    )
    token = identity.set_active_principal(principal)
    try:
        first = await server.agent(task="answer from the hosted relay")
        assert first["status"] == "complete"
        assert first["cost_usd"] == pytest.approx(2.0)
        assert first["cost_uncertain"] is True
        recorded = await store_one.get_caller_cost_today(ledger_caller)
        assert recorded == pytest.approx(2.0)

        # Second call for the same principal must be blocked pre-dispatch.
        _RelayHttp.posts = []
        second = await server.agent(task="answer from the hosted relay again")
        assert second["status"] == "error"
        assert second["error_type"] == "CallerBudgetExceeded"
        assert _RelayHttp.posts == []
        assert counters["api_calls"] == 0
    finally:
        identity.reset_active_principal(token)

    # Case 2: $5.00 budget still records $2.00 telemetry when a later poll mismatches job_id.
    store_two = PublicStateStore(tmp_path / "ledger-mismatch.sqlite3")
    monkeypatch.setattr(server, "STATE", store_two)
    monkeypatch.setenv("UNIGROK_CALLER_BUDGETS", json.dumps({principal: 5.0}))
    _RelayHttp.posts = []
    _RelayHttp.handler = _make_scripted_handler(
        agent_replies=[
            {
                "status": "pending",
                "job_id": "job-ledger-2",
                "session_id": "session-1",
                "text": "Metered job admitted.",
                "model": "grok-4.7",
                "resolved_plane": "api",
                "billing_class": "metered_api",
                "cost_usd": 2.0,
            }
        ],
        poll_replies=[
            {
                "status": "complete",
                "job_id": "job-WRONG",
                "session_id": "session-1",
                "text": "Wrong job output.",
                "model": "grok-4.7",
                "stop_reason": "stop",
                "resolved_plane": "api",
                "billing_class": "metered_api",
                "cost_usd": 99.0,
            }
        ],
    )
    token = identity.set_active_principal(principal)
    try:
        failed = await server.agent(task="answer from the hosted relay mismatch")
        assert failed["status"] == "error"
        assert failed["stop_reason"] == "relay_job_mismatch"
        assert failed["cost_usd"] == pytest.approx(2.0)
        recorded_after_err = await store_two.get_caller_cost_today(ledger_caller)
        assert recorded_after_err == pytest.approx(2.0)
        assert counters["api_calls"] == 0
    finally:
        identity.reset_active_principal(token)
