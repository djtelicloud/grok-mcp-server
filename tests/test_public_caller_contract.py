"""Shipped caller contract: text in, no caller-set plane, one CLI retry."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from unigrok_public import server, xai_api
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
