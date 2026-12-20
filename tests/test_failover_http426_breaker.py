"""Deterministic tests for ordered plane failover and CLI HTTP 426 circuit breaking."""

from __future__ import annotations

import time
from types import SimpleNamespace
from typing import Any

import pytest

from unigrok_public import server, xai_api


def _full_catalogs(
    *,
    cli_ready: bool = True,
    api_ready: bool = True,
    local_ready: bool = True,
    cli_models: list[str] | None = None,
    api_models: list[str] | None = None,
) -> dict[str, Any]:
    cli_list = ["grok-4.7", "grok-4-fast"] if cli_models is None else cli_models
    api_list = ["grok-4.7", "grok-4-fast"] if api_models is None else api_models
    return {
        "cli": {
            "ready": cli_ready,
            "binary": cli_ready,
            "authenticated": cli_ready,
            "models": list(cli_list),
            "default_model": cli_list[0] if cli_list else None,
        },
        "api": {
            "configured": api_ready,
            "ready": api_ready,
            "models": [{"id": mid} for mid in api_list],
            "image_models": [],
            "default_model": api_list[0] if api_list else None,
        },
        "local": {
            "configured": local_ready,
            "ready": local_ready,
            "runtime_up": local_ready,
            "data_ready": local_ready,
            "models": ["local-router", "local-specialist"] if local_ready else [],
            "default_model": "local-specialist" if local_ready else None,
            "router_models": ["local-router"] if local_ready else [],
        },
    }


@pytest.mark.asyncio
async def test_alternate_plane_prefers_healthy_api_over_local(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """cli failover chooses healthy api first and never consumes a local slot."""
    catalogs = _full_catalogs(cli_ready=True, api_ready=True, local_ready=True)

    async def fake_catalogs(*, refresh: bool = False) -> dict[str, Any]:
        del refresh
        return catalogs

    slot_acquired = False

    async def spy_local_slot() -> bool:
        nonlocal slot_acquired
        slot_acquired = True
        return True

    monkeypatch.setattr(server, "_CIRCUIT_BREAKERS", {})
    monkeypatch.setattr(server, "METERED_API_ENABLED", True)
    monkeypatch.setattr(server, "_catalogs", fake_catalogs)
    monkeypatch.setattr(server, "_local_slot_acquire", spy_local_slot)

    alt = await server._alternate_plane("cli", None, requires_api=False)
    assert alt == "api"
    assert slot_acquired is False


@pytest.mark.asyncio
async def test_alternate_plane_falls_back_to_local_only_when_api_unavailable_or_open(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """cli failover reaches local only if api is unconfigured, disabled, or breaker-open."""
    breakers: dict[str, dict[str, Any]] = {}
    monkeypatch.setattr(server, "_CIRCUIT_BREAKERS", breakers)

    async def fake_local_slot() -> bool:
        return True

    monkeypatch.setattr(server, "_local_slot_acquire", fake_local_slot)

    # Case 1: API ready, metered enabled, but API breaker is open -> local
    catalogs_all = _full_catalogs(cli_ready=True, api_ready=True, local_ready=True)

    async def fake_catalogs_all(*, refresh: bool = False) -> dict[str, Any]:
        del refresh
        return catalogs_all

    monkeypatch.setattr(server, "_catalogs", fake_catalogs_all)
    monkeypatch.setattr(server, "METERED_API_ENABLED", True)
    server._breaker_trip_immediate("api", "grok-4.7", cooldown_seconds=120.0)
    assert server._breaker_is_open("api", "grok-4.7") is True
    assert await server._alternate_plane("cli", None, requires_api=False) == "local"

    # Case 2: API breaker cleared, but metered API disabled -> local
    breakers.clear()
    monkeypatch.setattr(server, "METERED_API_ENABLED", False)
    assert await server._alternate_plane("cli", None, requires_api=False) == "local"

    # Case 3: Metered API enabled, but API unconfigured/not ready -> local
    monkeypatch.setattr(server, "METERED_API_ENABLED", True)
    catalogs_no_api = _full_catalogs(cli_ready=True, api_ready=False, local_ready=True)

    async def fake_catalogs_no_api(*, refresh: bool = False) -> dict[str, Any]:
        del refresh
        return catalogs_no_api

    monkeypatch.setattr(server, "_catalogs", fake_catalogs_no_api)
    assert await server._alternate_plane("cli", None, requires_api=False) == "local"


@pytest.mark.asyncio
async def test_alternate_plane_api_prefers_healthy_cli_before_local(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """api failover prefers healthy cli over local, and falls back to local when cli is open."""
    breakers: dict[str, dict[str, Any]] = {}
    catalogs = _full_catalogs(cli_ready=True, api_ready=True, local_ready=True)

    async def fake_catalogs(*, refresh: bool = False) -> dict[str, Any]:
        del refresh
        return catalogs

    async def fake_local_slot() -> bool:
        return True

    monkeypatch.setattr(server, "_CIRCUIT_BREAKERS", breakers)
    monkeypatch.setattr(server, "_catalogs", fake_catalogs)
    monkeypatch.setattr(server, "_local_slot_acquire", fake_local_slot)

    assert await server._alternate_plane("api", None, requires_api=False) == "cli"

    server._breaker_trip_immediate("cli", "grok-4.7", cooldown_seconds=300.0)
    assert await server._alternate_plane("api", None, requires_api=False) == "local"

    # API-only capabilities must never fall back to cli or local.
    assert await server._alternate_plane("api", None, requires_api=True) is None


@pytest.mark.parametrize(
    "message",
    [
        "HTTP 426 Upgrade Required",
        "Client upgrade required before connecting",
        "Grok CLI 0.2.101 is outdated",
        "Please update to version 1.0.89",
    ],
)
def test_cli_upgrade_required_detection_markers(
    monkeypatch: pytest.MonkeyPatch,
    message: str,
) -> None:
    """All upgrade-required markers are detected in exceptions and worker stderr."""
    fake_acp = SimpleNamespace(_workers={})
    monkeypatch.setattr(server, "BUILD_ACP", fake_acp)

    direct_exc = RuntimeError(message)
    assert server._cli_upgrade_required_in_workers(direct_exc) is True
    assert server._classify_fallback_reason("cli", direct_exc) == "cli_upgrade_required"
    assert server._classify_fallback_reason("api", direct_exc) != "cli_upgrade_required"

    wrapped_exc = server._IncurredUsageError(direct_exc, [])
    assert server._cli_upgrade_required_in_workers(wrapped_exc) is True

    # Generic exception message with marker in worker stderr tail
    fake_acp._workers = {
        ("grok-4.7",): SimpleNamespace(_stderr_tail=f"stderr: {message}"),
    }
    generic_exc = RuntimeError("Grok Build ACP request failed: unknown error")
    assert server._cli_upgrade_required_in_workers(generic_exc) is True
    assert server._classify_fallback_reason("cli", generic_exc) == "cli_upgrade_required"

    # Unrelated failure without markers must not false-trigger
    fake_acp._workers = {("grok-4.7",): SimpleNamespace(_stderr_tail="connection reset")}
    assert server._cli_upgrade_required_in_workers(RuntimeError("timed out")) is False


@pytest.mark.asyncio
async def test_http_426_immediately_trips_cli_breaker_300s_and_routes_to_healthy_api(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A single CLI HTTP 426 opens the CLI breaker for 300s and resolves straight to healthy API."""
    breakers: dict[str, dict[str, Any]] = {}
    catalogs = _full_catalogs(cli_ready=True, api_ready=True, local_ready=True)
    cli_calls = 0
    api_calls = 0

    async def fake_catalogs(*, refresh: bool = False) -> dict[str, Any]:
        del refresh
        return catalogs

    async def fake_build_run(*args: Any, **kwargs: Any) -> dict[str, Any]:
        nonlocal cli_calls
        cli_calls += 1
        raise RuntimeError(
            "Grok Build ACP request failed: HTTP 426 Upgrade Required — "
            "CLI is outdated, please update to version 1.0.89"
        )

    async def fake_api_chat(prompt: str, **kwargs: Any) -> dict[str, Any]:
        nonlocal api_calls
        api_calls += 1
        return {
            "text": f"api-ok:{prompt}",
            "model": kwargs.get("model") or "grok-4.7",
            "plane": "xai_api",
            "billing_class": "metered_api",
            "cost_usd": 0.001,
            "stop_reason": "stop",
        }

    async def noop_enforce_budget(_store: Any) -> None:
        return None

    async def noop_reserve_budget(_store: Any) -> None:
        return None

    async def forbidden_local_offline(*args: Any, **kwargs: Any) -> dict[str, Any]:
        raise AssertionError("local plane must not be called while API is healthy")

    monkeypatch.setattr(server, "_CIRCUIT_BREAKERS", breakers)
    monkeypatch.setattr(server, "BREAKER_FAILURE_THRESHOLD", 3)
    monkeypatch.setattr(server, "METERED_API_ENABLED", True)
    monkeypatch.setattr(server, "_catalogs", fake_catalogs)
    monkeypatch.setattr(
        server,
        "BUILD_ACP",
        SimpleNamespace(run=fake_build_run, _workers={}),
    )
    monkeypatch.setattr(xai_api, "chat", fake_api_chat)
    monkeypatch.setattr(server, "enforce_caller_budget", noop_enforce_budget)
    monkeypatch.setattr(server, "reserve_local_budget", noop_reserve_budget)
    monkeypatch.setattr(server, "_serve_local_offline", forbidden_local_offline)

    # First call: CLI fails once with HTTP 426 -> immediate 300s breaker trip + failover to API.
    before = time.monotonic()
    first = await server._run_unified(
        "first turn",
        model=None,
        effort="low",
        plane="auto",
        fallback_policy="cross_plane",
        agentic=False,
        max_turns=1,
        allow_web=False,
        allow_x_search=False,
        allow_code=False,
    )
    assert cli_calls == 1
    assert api_calls == 1
    assert first["resolved_plane"] == "api"
    assert first["fallback_occurred"] is True
    assert first["fallback_from"] == "cli"
    assert first["fallback_reason"] == "cli_upgrade_required"

    # CLI breaker must be immediately open with ~300s cooldown after a single failure.
    assert server._breaker_is_open("cli", "grok-4.7") is True
    cli_state = breakers[server._breaker_key("cli", "grok-4.7")]
    assert cli_state["trips"] == 1
    assert cli_state["failures"] >= 3
    remaining = float(cli_state["open_until"]) - before
    assert 295.0 <= remaining <= 310.0

    # _resolve_plane respects the open CLI breaker (both unpinned and model-pinned).
    resolved_auto, _ = await server._resolve_plane("auto", None, requires_api=False)
    assert resolved_auto == "api"
    resolved_pinned, _ = await server._resolve_plane("auto", "grok-4.7", requires_api=False)
    assert resolved_pinned == "api"

    # Second call routes directly to healthy API without invoking CLI again.
    second = await server._run_unified(
        "second turn",
        model=None,
        effort="low",
        plane="auto",
        fallback_policy="cross_plane",
        agentic=False,
        max_turns=1,
        allow_web=False,
        allow_x_search=False,
        allow_code=False,
    )
    assert cli_calls == 1
    assert api_calls == 2
    assert second["resolved_plane"] == "api"
    assert second["fallback_occurred"] is False


def test_api_billing_limit_is_a_hard_stop_not_an_overage(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Prepaid/billing refusal stops the API. CLI 402 still failovers the other way."""
    fake_acp = SimpleNamespace(_workers={}, _last_stderr_tail="")
    monkeypatch.setattr(server, "BUILD_ACP", fake_acp)
    refused = RuntimeError(
        "PERMISSION_DENIED: Your team 45717c55-df06-41e0-8b75-7dfbf87091c8 cannot "
        "make API requests because its usage billing limit was reached or its "
        "prepaid balance is insufficient."
    )
    assert server._api_spend_refused(refused) is True
    assert server._payment_required(refused) is False
    assert server._classify_fallback_reason("api", refused) == "api_spend_refused"
    cli_402 = RuntimeError(
        "HTTP 402 Payment Required: Grok Build usage balance exhausted"
    )
    assert server._api_spend_refused(cli_402) is False
    assert server._classify_fallback_reason("cli", cli_402) == "cli_payment_required"


@pytest.mark.parametrize(
    "message",
    [
        "HTTP 402 Payment Required: Grok Build usage balance exhausted",
        "payment required",
        "usage balance exhausted",
        "billing exhausted",
        "insufficient quota",
    ],
)
def test_cli_payment_required_detection_markers(
    monkeypatch: pytest.MonkeyPatch,
    message: str,
) -> None:
    """Subscription 402 is a plane-leave, not a generic runtime failure."""
    fake_acp = SimpleNamespace(_workers={}, _last_stderr_tail="")
    monkeypatch.setattr(server, "BUILD_ACP", fake_acp)
    exc = RuntimeError(message)
    assert server._payment_required(exc) is True
    assert server._classify_fallback_reason("cli", exc) == "cli_payment_required"
    assert server._classify_fallback_reason("api", exc) == "api_payment_required"

    fake_acp._workers = {("grok-4.7",): SimpleNamespace(_stderr_tail=f"stderr: {message}")}
    generic = RuntimeError("Grok Build ACP request failed: unknown error")
    assert server._payment_required(generic) is True
    assert server._classify_fallback_reason("cli", generic) == "cli_payment_required"

    fake_acp._workers = {("grok-4.7",): SimpleNamespace(_stderr_tail="connection reset")}
    assert server._payment_required(RuntimeError("timed out")) is False
    assert server._classify_fallback_reason("cli", RuntimeError("timed out")) == "cli_timeout"


@pytest.mark.asyncio
async def test_http_402_leaves_cli_for_api_even_when_discovery_failed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """CLI usage-balance 402 opens the CLI breaker and calls the API on the known model."""
    breakers: dict[str, dict[str, Any]] = {}
    cli_calls = 0
    api_calls = 0

    async def fake_cli() -> dict[str, Any]:
        return {
            "ready": True,
            "binary": True,
            "authenticated": True,
            "models": ["grok-4.7"],
            "default_model": "grok-4.7",
        }

    async def fake_api(*, refresh: bool = False) -> dict[str, Any]:
        del refresh
        return {
            "ready": False,
            "configured": True,
            "authenticated": False,
            "models": [],
            "default_model": None,
            "reason": "model discovery failed",
        }

    async def fake_local() -> dict[str, Any]:
        return {"configured": False, "ready": False, "models": [], "default_model": None}

    async def fake_build_run(*args: Any, **kwargs: Any) -> dict[str, Any]:
        nonlocal cli_calls
        del args, kwargs
        cli_calls += 1
        raise RuntimeError(
            "HTTP 402 Payment Required: Grok Build usage balance exhausted"
        )

    async def fake_api_chat(prompt: str, **kwargs: Any) -> dict[str, Any]:
        nonlocal api_calls
        api_calls += 1
        assert kwargs.get("model") == "grok-4.7"
        return {
            "text": f"api-ok:{prompt}",
            "model": "grok-4.7",
            "plane": "xai_api",
            "billing_class": "metered_api",
            "cost_usd": 0.001,
            "stop_reason": "stop",
        }

    async def noop_enforce_budget(_store: Any) -> None:
        return None

    async def noop_reserve_budget(_store: Any) -> None:
        return None

    async def forbidden_local_offline(*args: Any, **kwargs: Any) -> dict[str, Any]:
        del args, kwargs
        raise AssertionError("local plane must not run while a configured API key exists")

    monkeypatch.setattr(server, "_CIRCUIT_BREAKERS", breakers)
    monkeypatch.setattr(server, "_CATALOG_CACHE", {})
    monkeypatch.setattr(server, "_CATALOG_INFLIGHT", {})
    monkeypatch.setattr(server, "BREAKER_FAILURE_THRESHOLD", 3)
    monkeypatch.setattr(server, "METERED_API_ENABLED", True)
    monkeypatch.setattr(server, "_probe_cli", fake_cli)
    monkeypatch.setattr(xai_api, "probe_models", fake_api)
    monkeypatch.setattr(server, "_probe_local", fake_local)
    monkeypatch.setattr(
        server,
        "BUILD_ACP",
        SimpleNamespace(run=fake_build_run, _workers={}, _last_stderr_tail=""),
    )
    monkeypatch.setattr(xai_api, "chat", fake_api_chat)
    monkeypatch.setattr(server, "enforce_caller_budget", noop_enforce_budget)
    monkeypatch.setattr(server, "reserve_local_budget", noop_reserve_budget)
    monkeypatch.setattr(server, "_serve_local_offline", forbidden_local_offline)

    before = time.monotonic()
    first = await server._run_unified(
        "first turn",
        model=None,
        effort="low",
        plane="auto",
        fallback_policy="cross_plane",
        agentic=False,
        max_turns=1,
        allow_web=False,
        allow_x_search=False,
        allow_code=False,
    )
    assert cli_calls == 1
    assert api_calls == 1
    assert first["resolved_plane"] == "api"
    assert first["fallback_occurred"] is True
    assert first["fallback_from"] == "cli"
    assert first["fallback_reason"] == "cli_payment_required"
    assert server._breaker_is_open("cli", "grok-4.7") is True
    cli_state = breakers[server._breaker_key("cli", "grok-4.7")]
    assert cli_state["trips"] == 1
    remaining = float(cli_state["open_until"]) - before
    assert 295.0 <= remaining <= 310.0

    second = await server._run_unified(
        "second turn",
        model=None,
        effort="low",
        plane="auto",
        fallback_policy="cross_plane",
        agentic=False,
        max_turns=1,
        allow_web=False,
        allow_x_search=False,
        allow_code=False,
    )
    assert cli_calls == 1
    assert api_calls == 2
    assert second["resolved_plane"] == "api"
    assert second["fallback_occurred"] is False


@pytest.mark.asyncio
async def test_api_prepaid_refusal_does_not_call_the_api_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """CLI 402 gets one API attempt. A billing-limit refusal opens the API breaker."""
    breakers: dict[str, dict[str, Any]] = {}
    api_calls = 0

    async def fake_cli() -> dict[str, Any]:
        return {
            "ready": True,
            "binary": True,
            "authenticated": True,
            "models": ["grok-4.7"],
            "default_model": "grok-4.7",
        }

    async def fake_api(*, refresh: bool = False) -> dict[str, Any]:
        del refresh
        return {
            "ready": True,
            "configured": True,
            "authenticated": True,
            "models": [{"id": "grok-4.7"}],
            "default_model": "grok-4.7",
        }

    async def fake_local() -> dict[str, Any]:
        return {"configured": False, "ready": False, "models": [], "default_model": None}

    async def fake_build_run(*args: Any, **kwargs: Any) -> dict[str, Any]:
        del args, kwargs
        raise RuntimeError(
            "HTTP 402 Payment Required: Grok Build usage balance exhausted"
        )

    async def fake_api_chat(prompt: str, **kwargs: Any) -> dict[str, Any]:
        nonlocal api_calls
        del prompt, kwargs
        api_calls += 1
        raise RuntimeError(
            "PERMISSION_DENIED: Your team cannot make API requests because its "
            "usage billing limit was reached or its prepaid balance is insufficient."
        )

    async def noop_budget(_store: Any) -> None:
        return None

    monkeypatch.setattr(server, "_CIRCUIT_BREAKERS", breakers)
    monkeypatch.setattr(server, "_CATALOG_CACHE", {})
    monkeypatch.setattr(server, "_CATALOG_INFLIGHT", {})
    monkeypatch.setattr(server, "METERED_API_ENABLED", True)
    monkeypatch.setattr(server, "_probe_cli", fake_cli)
    monkeypatch.setattr(xai_api, "probe_models", fake_api)
    monkeypatch.setattr(server, "_probe_local", fake_local)
    monkeypatch.setattr(
        server,
        "BUILD_ACP",
        SimpleNamespace(run=fake_build_run, _workers={}, _last_stderr_tail=""),
    )
    monkeypatch.setattr(xai_api, "chat", fake_api_chat)
    monkeypatch.setattr(server, "enforce_caller_budget", noop_budget)
    monkeypatch.setattr(server, "reserve_local_budget", noop_budget)

    with pytest.raises(RuntimeError, match="prepaid balance is insufficient"):
        await server._run_unified(
            "spend stop",
            model=None,
            effort="low",
            plane="auto",
            fallback_policy="cross_plane",
            agentic=False,
            max_turns=1,
            allow_web=False,
            allow_x_search=False,
            allow_code=False,
        )
    assert api_calls == 1
    assert server._breaker_is_open("cli", "grok-4.7") is True
    assert server._breaker_is_open("api", "grok-4.7") is True

    with pytest.raises(RuntimeError):
        await server._run_unified(
            "no second spend",
            model=None,
            effort="low",
            plane="auto",
            fallback_policy="cross_plane",
            agentic=False,
            max_turns=1,
            allow_web=False,
            allow_x_search=False,
            allow_code=False,
        )
    assert api_calls == 1


@pytest.mark.asyncio
async def test_discovery_failure_does_not_invent_an_api_without_a_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """No key stays not-ready. A build-only CLI id is not borrowed onto the API."""
    monkeypatch.setattr(server, "_CATALOG_CACHE", {})
    monkeypatch.setattr(server, "_CATALOG_INFLIGHT", {})

    async def fake_cli() -> dict[str, Any]:
        return {
            "ready": True,
            "models": ["grok-build-0.1"],
            "default_model": "grok-build-0.1",
        }

    async def fake_api(*, refresh: bool = False) -> dict[str, Any]:
        del refresh
        return {
            "ready": False,
            "configured": False,
            "authenticated": False,
            "models": [],
            "default_model": None,
        }

    async def fake_local() -> dict[str, Any]:
        return {"configured": False, "ready": False}

    monkeypatch.setattr(server, "_probe_cli", fake_cli)
    monkeypatch.setattr(xai_api, "probe_models", fake_api)
    monkeypatch.setattr(server, "_probe_local", fake_local)
    catalogs = await server._catalogs(refresh=True)
    assert catalogs["api"]["ready"] is False
    assert catalogs["api"]["configured"] is False

    async def configured_but_build_only(*, refresh: bool = False) -> dict[str, Any]:
        del refresh
        return {
            "ready": False,
            "configured": True,
            "authenticated": False,
            "models": [],
            "default_model": None,
            "reason": "model discovery failed",
        }

    monkeypatch.setattr(server, "_CATALOG_CACHE", {})
    monkeypatch.setattr(xai_api, "probe_models", configured_but_build_only)
    catalogs = await server._catalogs(refresh=True)
    assert catalogs["api"]["ready"] is False
    assert catalogs["api"].get("degraded") is not True
