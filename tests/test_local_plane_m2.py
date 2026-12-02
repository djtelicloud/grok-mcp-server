"""GemmaGrok Local-Plane M2 — Cost-aware local routing, budget fallback & boundary suite."""
from __future__ import annotations

import inspect
from pathlib import Path
from typing import Any

import pytest

from unigrok_public import gemmagrok_peer, local_plane_loader, server, xai_api
from unigrok_public.caller_budget import CallerBudgetExceeded
from unigrok_public.state import PublicStateStore


def _ready_api_and_local_catalogs() -> dict[str, Any]:
    return {
        "cli": {
            "ready": False,
            "binary": False,
            "authenticated": False,
            "models": [],
            "default_model": None,
        },
        "api": {
            "configured": True,
            "ready": True,
            "models": [{"id": "grok-4.20"}, {"id": "grok-4-fast"}],
            "image_models": [],
            "default_model": "grok-4.20",
        },
        "local": {
            "configured": True,
            "ready": True,
            "runtime_up": True,
            "data_ready": True,
            "models": ["ai/gemma3-qat:4B", "ai/functiongemma:latest"],
            "default_model": "ai/gemma3-qat:4B",
            "router_models": ["ai/functiongemma:latest"],
            "runtime_kind": "openai_compat",
        },
    }


@pytest.mark.asyncio
async def test_auto_cross_plane_budget_exhausted_serves_local_degraded(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """1. plane='auto' + fallback_policy='cross_plane' with ready local and API budget
    exceeded serves on local with degraded=True, trigger='budget_exhausted',
    reason='api_budget_exceeded', and zero post-guard API calls.
    """
    catalogs = _ready_api_and_local_catalogs()

    async def fake_catalogs(*, refresh: bool = False) -> dict[str, Any]:
        del refresh
        return catalogs

    api_calls: list[str] = []

    async def forbidden_api_chat(*args: Any, **kwargs: Any) -> dict[str, Any]:
        api_calls.append(str(args or kwargs))
        raise AssertionError("xai_api.chat must never be called after budget guard fires")

    async def fake_enforce_budget(_store: Any) -> None:
        raise CallerBudgetExceeded(
            "Caller daily budget of $1.00 USD reached ($1.00 USD recorded today)"
        )

    async def fake_local_slot_acquire() -> bool:
        return True

    async def fake_serve_local_offline(
        prompt: str,
        *,
        system_context: str | None = None,
        prior_continue_count: int = 0,
    ) -> dict[str, Any]:
        return {
            "text": f"local-degraded-answer:{prompt}",
            "model": "ai/gemma3-qat:4B",
            "plane": "local",
            "billing_class": "local_runtime",
            "cost_usd": 0.0,
            "stop_reason": "stop",
            "requested_plane": "auto",
            "resolved_plane": "local",
            "effective_plane": "local",
            "fallback_policy": "cross_plane",
            "fallback_occurred": False,
            "fallback_from": None,
            "fallback_reason": None,
            "degraded": True,
            "trigger": "none",
            "continue_count": prior_continue_count,
            "memory_used": bool(system_context),
            "orchestration": {
                "lead": "ai/functiongemma:latest",
                "route": "direct",
                "specialist_model": "ai/gemma3-qat:4B",
                "brief_authored_by_lead": True,
                "router_source": "local_router_floor",
                "brief_source": "local_router_floor",
            },
        }

    monkeypatch.setattr(server, "_catalogs", fake_catalogs)
    monkeypatch.setattr(server, "METERED_API_ENABLED", True)
    monkeypatch.setattr(server, "enforce_caller_budget", fake_enforce_budget)
    monkeypatch.setattr(server, "_local_slot_acquire", fake_local_slot_acquire)
    monkeypatch.setattr(server, "_serve_local_offline", fake_serve_local_offline)
    monkeypatch.setattr(xai_api, "chat", forbidden_api_chat)

    result = await server._run_unified(
        "Explain local M2 budget fallback.",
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

    assert api_calls == []
    assert result["resolved_plane"] == "local"
    assert result["effective_plane"] == "local"
    assert result["degraded"] is True
    assert result["trigger"] == "budget_exhausted"
    assert result["fallback_reason"] == "api_budget_exceeded"
    assert result["fallback_from"] == "api"
    assert result["fallback_occurred"] is True
    assert result["cost_usd"] == 0.0


@pytest.mark.asyncio
async def test_explicit_api_budget_exceeded_fail_closed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """2. Explicit plane='api' blocks on CallerBudgetExceeded; local loader is never called."""
    catalogs = _ready_api_and_local_catalogs()

    async def fake_catalogs(*, refresh: bool = False) -> dict[str, Any]:
        del refresh
        return catalogs

    local_called = False

    async def forbidden_local_offline(*args: Any, **kwargs: Any) -> dict[str, Any]:
        nonlocal local_called
        local_called = True
        raise AssertionError("local plane must never be called when plane='api' is explicit")

    async def fake_enforce_budget(_store: Any) -> None:
        raise CallerBudgetExceeded("Caller daily budget exhausted")

    monkeypatch.setattr(server, "_catalogs", fake_catalogs)
    monkeypatch.setattr(server, "METERED_API_ENABLED", True)
    monkeypatch.setattr(server, "enforce_caller_budget", fake_enforce_budget)
    monkeypatch.setattr(server, "_serve_local_offline", forbidden_local_offline)

    with pytest.raises(CallerBudgetExceeded, match="Caller daily budget exhausted"):
        await server._run_unified(
            "Explicit API call under exhausted budget",
            model=None,
            effort="low",
            plane="api",
            fallback_policy="cross_plane",
            agentic=False,
            max_turns=1,
            allow_web=False,
            allow_x_search=False,
            allow_code=False,
        )

    assert local_called is False


@pytest.mark.asyncio
async def test_same_plane_budget_exceeded_fail_closed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """3. plane='auto' + fallback_policy='same_plane' fails closed on CallerBudgetExceeded
    without crossing to local.
    """
    catalogs = _ready_api_and_local_catalogs()

    async def fake_catalogs(*, refresh: bool = False) -> dict[str, Any]:
        del refresh
        return catalogs

    local_called = False

    async def forbidden_local_offline(*args: Any, **kwargs: Any) -> dict[str, Any]:
        nonlocal local_called
        local_called = True
        raise AssertionError("same_plane policy must never cross to local")

    async def fake_enforce_budget(_store: Any) -> None:
        raise CallerBudgetExceeded("Local daily spend guard declined the requested reservation")

    monkeypatch.setattr(server, "_catalogs", fake_catalogs)
    monkeypatch.setattr(server, "METERED_API_ENABLED", True)
    monkeypatch.setattr(server, "enforce_caller_budget", fake_enforce_budget)
    monkeypatch.setattr(server, "_serve_local_offline", forbidden_local_offline)

    with pytest.raises(CallerBudgetExceeded, match="spend guard declined"):
        await server._run_unified(
            "Auto plane with same_plane fallback policy",
            model=None,
            effort="low",
            plane="auto",
            fallback_policy="same_plane",
            agentic=False,
            max_turns=1,
            allow_web=False,
            allow_x_search=False,
            allow_code=False,
        )

    assert local_called is False


@pytest.mark.asyncio
async def test_route_floor_zero_cost_when_api_unready(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """4. When _heuristic_route(prompt) is None and API is unready/budget-exceeded
    while local is ready, _route_task uses the zero-cost local router floor
    (route in {'direct', 'code', 'image', 'video'}) without opening a remote API
    client or charging metered budget.
    """
    prompt = "Implement and refactor a Python parser module for streaming JSON."
    assert server._heuristic_route(prompt) is None

    catalogs = _ready_api_and_local_catalogs()
    catalogs["api"]["ready"] = False

    api_called = False

    async def forbidden_api_chat(*args: Any, **kwargs: Any) -> dict[str, Any]:
        nonlocal api_called
        api_called = True
        raise AssertionError("xai_api.chat must not be called when API is unready")

    async def fake_local_router_floor(
        task_prompt: str, *, system_context: str | None = None
    ) -> dict[str, Any]:
        del system_context
        return {
            "route": "code",
            "brief": f"Write clean Python parser module for: {task_prompt[:40]}",
            "router_model": "ai/functiongemma:latest",
        }

    monkeypatch.setattr(xai_api, "chat", forbidden_api_chat)
    monkeypatch.setattr(server, "_local_router_floor", fake_local_router_floor)

    routed = await server._route_task(prompt, catalogs)
    assert api_called is False
    assert routed["route"] in {"direct", "code", "image", "video"}
    assert routed["route"] == "code"
    assert routed["router_cost_usd"] == 0.0
    assert routed["router_source"] == "local_router_floor"
    assert routed["router_plane"] == "local"

    # Also verify when API is ready in catalog but caller budget is exhausted:
    catalogs["api"]["ready"] = True

    async def fake_budget_exhausted(_store: Any) -> dict[str, Any]:
        return {
            "exhausted": True,
            "reason": "local_daily_budget_exhausted",
            "source": "local_spend_guard",
        }

    monkeypatch.setattr(server, "inspect_caller_budget_pressure", fake_budget_exhausted)
    routed_budget = await server._route_task(prompt, catalogs)
    assert api_called is False
    assert routed_budget["route"] in {"direct", "code", "image", "video"}
    assert routed_budget["router_cost_usd"] == 0.0
    assert routed_budget["router_source"] == "local_router_floor"


@pytest.mark.asyncio
async def test_public_boundary_no_remote_no_private_leak(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """5. Peer bind set <= {'router', 'text_generator', 'code', 'judge'}, session-scoped
    memory recall ('memory_used' boolean in receipt), and public boundary invariants.
    """
    allowed_roles = {"router", "text_generator", "code", "judge"}
    assert local_plane_loader.M2_PEER_ALLOWED_ROLES == allowed_roles
    assert gemmagrok_peer.PEER_ALLOWED_ROLES == allowed_roles

    # Verify dogfood binds in SQLite never exceed {'router', 'text_generator', 'code', 'judge'}
    store = PublicStateStore(tmp_path / "m2-state.sqlite3")
    await store.health()
    rewrite = await store.rewrite_local_binds(
        [
            {
                "model_id": "ai/gemma3-qat:4B",
                "raw_name": "ai/gemma3-qat:4B",
                "runtime": "openai_compat",
                "adapters": [],
            }
        ]
    )
    bound_roles = {str(b["role"]) for b in rewrite["binds"]}
    assert bound_roles <= allowed_roles

    # Verify public server source never imports or references gemmagrok_peer/GEMMAGROK
    server_source = inspect.getsource(server)
    assert "gemmagrok_peer" not in server_source
    assert "GEMMAGROK" not in server_source
    assert "gemmagrok" not in server.PUBLIC_TOOL_NAMES

    # Verify session-scoped memory recall stamps memory_used boolean in gemmagrok_peer.chat
    monkeypatch.setenv("GEMMAGROK_STATE_DIR", str(tmp_path / "peer_sessions"))
    monkeypatch.setenv("GEMMAGROK_MODEL_ID", "gemma-3-4b-it")

    async def fake_runtime_request(
        method: str, path: str, *, payload: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        del method, payload
        if path == "/v1/models":
            return {"data": [{"id": "gemma-3-4b-it"}]}
        return {
            "choices": [
                {
                    "message": {"content": "remembered session response"},
                    "finish_reason": "stop",
                }
            ]
        }

    monkeypatch.setattr(gemmagrok_peer, "_runtime_request", fake_runtime_request)

    first = await gemmagrok_peer.chat(
        "store TEAM_GOAL=ship_m2",
        session="m2-session",
    )
    assert first["memory_used"] is False
    assert first["remote_fallback"] is False

    second = await gemmagrok_peer.chat(
        "What is TEAM_GOAL?",
        session="m2-session",
    )
    assert second["memory_used"] is True
    assert second["remote_fallback"] is False
    assert second["cost_usd"] == 0.0

    judge_reply = await gemmagrok_peer.chat(
        "Score candidate quality",
        role="judge",
    )
    assert judge_reply["role"] == "judge"
    assert judge_reply["floor_role"] == "judge"
    assert judge_reply["contract"] == "model"
    assert judge_reply["reason"] == "beats_null"
    assert judge_reply["cost_usd"] == 0.0


@pytest.mark.asyncio
async def test_certified_judge_delegation_and_free_local_effort_adapter(
    tmp_path: Path,
) -> None:
    """6. Certified 'judge' role resolves with contract='model', reason='beats_null',
    free_local / effort_band adapter preserves explicit plane fail-closed semantics,
    and touch_mission_envelope supports both lease-enforced and legacy callers.
    """
    import sqlite3

    db_path = tmp_path / "judge-state.sqlite3"
    store = PublicStateStore(db_path)
    await store.initialize()

    now = "2026-11-11T00:00:00+00:00"
    with sqlite3.connect(db_path) as conn:
        local_plane_loader.ensure_dogfood_min_roles(conn, family="gemma")
        conn.execute(
            """
            INSERT INTO role_floors
              (metric_id, role, family, filled, is_scaffold, floor_value, sample_n, updated_at)
            VALUES ('judge:gemma:offline-min', 'judge', 'gemma', 1, 0, 0.85, 10, ?)
            ON CONFLICT(metric_id) DO UPDATE SET filled=1, is_scaffold=0
            """,
            (now,),
        )
        conn.execute(
            """
            INSERT INTO promote_gates
              (cert_id, role, metric_id, status, family, manifest_key, certified_at, payload_json)
            VALUES (
              'cert-offline-judge-gemma', 'judge', 'judge:gemma:offline-min',
              'certified', 'gemma', 'promote_gates', ?, '{}'
            )
            ON CONFLICT(cert_id) DO UPDATE SET status='certified'
            """,
            (now,),
        )
        report = local_plane_loader.rewrite_at_load(
            conn,
            [
                local_plane_loader.DiscoveredModel(
                    model_id="ai/gemma3-qat:4B",
                    raw_name="ai/gemma3-qat:4B",
                )
            ],
        )
        assert report.ready_candidate is True
        delegation = local_plane_loader.resolve_peer_role_delegation(conn, "judge")
        assert delegation["ok"] is True
        assert delegation["role"] == "judge"
        assert delegation["contract"] == "model"
        assert delegation["reason"] == "beats_null"
        assert delegation["certified"] is True
        assert delegation["floor_role"] == "judge"
        assert delegation["floor_metric_ids"] == ["judge:gemma:offline-min"]

    catalogs = _ready_api_and_local_catalogs()
    route_free = local_plane_loader.resolve_m2_plane_route(
        "auto",
        catalogs,
        cost_tier="free_local",
    )
    assert route_free["resolved_plane"] == "local"
    assert route_free["fallback_reason"] == "m2_cost_tier_local"

    route_band = local_plane_loader.resolve_m2_plane_route(
        "auto",
        catalogs,
        effort_band="none",
    )
    assert route_band["resolved_plane"] == "local"

    with pytest.raises(RuntimeError, match="exhausted"):
        local_plane_loader.resolve_m2_plane_route(
            "api",
            catalogs,
            cost_tier="free_local",
            budget_exhausted=True,
            budget_reason="caller budget exhausted",
        )

    # Verify touch_mission_envelope supports legacy (1-kwarg) and lease-enforced (3-kwarg) calls
    await store.create_mission(
        "m-env-1",
        job_id="j-env-1",
        acceptance_hash="h-env-1",
        acceptance_text="Return OK",
        continue_token="a" * 32,
        package={"task": "Return OK"},
        lease_token="lease-tok-1",  # noqa: S106
        lease_generation=1,
        lease_expires_at="2099-01-01T00:00:00+00:00",
    )
    assert await store.touch_mission_envelope("m-env-1", envelope_version=2) is True
    assert (
        await store.touch_mission_envelope(
            "m-env-1",
            envelope_version=3,
            lease_token="wrong-token",  # noqa: S106
            lease_generation=1,
        )
        is False
    )
    assert (
        await store.touch_mission_envelope(
            "m-env-1",
            envelope_version=4,
            lease_token="lease-tok-1",  # noqa: S106
            lease_generation=1,
        )
        is True
    )
    loaded = await store.load_mission("m-env-1")
    assert loaded is not None and loaded["envelope_version"] == 4


@pytest.mark.asyncio
async def test_stage1_p1_dynamic_auth_path_and_anon_rss_guard(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """7. Dynamic _select_auth_path() rejects unlinked/missing files and falls back
    to live linked auth.json; probe_local_combined_rss_mb() enforces anon-only RSS,
    36,864 MB soft reserve, 49,152 MB hard ceiling, <=30s LKG cache, and never caches 0.0 MB.
    """
    from unigrok_public import grok_build

    stale_auth = tmp_path / "stale_auth.json"
    live_auth = tmp_path / "live_auth.json"
    live_auth.write_text('{"token":"ok"}', encoding="utf-8")

    # stale_auth does not exist -> is_readable_linked_file is False
    assert grok_build.is_readable_linked_file(stale_auth) is False
    assert grok_build.is_readable_linked_file(live_auth) is True

    monkeypatch.setenv("UNIGROK_AUTH_PATH", str(live_auth))
    monkeypatch.setattr(server, "AUTH_PATH", stale_auth)
    # _select_auth_path dynamically skips stale_auth and picks live_auth
    selected = server._select_auth_path()
    assert selected == live_auth

    # Test anon-only extraction from Docker stats JSON (excludes inactive_file cache)
    stats_payload = {
        "memory_stats": {
            "usage": 10 * 1024 * 1024 * 1024,  # 10 GB total usage including file cache
            "stats": {
                "anon": 1536 * 1024 * 1024,  # 1536 MB anonymous memory
                "inactive_file": 8 * 1024 * 1024 * 1024,
            },
        }
    }
    anon_mb = local_plane_loader._extract_anon_rss_mb_from_docker_stats(stats_payload)
    assert anon_mb == pytest.approx(1536.0)

    # Test probe_local_combined_rss_mb LKG cache and 0.0 MB / error fail-closed behavior
    local_plane_loader.reset_local_rss_cache()
    with pytest.raises(local_plane_loader.LocalRssProbeError):
        local_plane_loader.probe_local_combined_rss_mb(
            now=100.0,
            fetcher=lambda: (0.0, {}),
        )

    good = local_plane_loader.probe_local_combined_rss_mb(
        now=105.0,
        fetcher=lambda: (4096.0, {"gemma": 4096.0}),
    )
    assert good["ok"] is True
    assert good["combined_rss_mb"] == 4096.0
    assert good["ceiling_mb"] == 49152.0
    assert good["soft_reserve_mb"] == 36864.0
    assert good["within_soft_reserve"] is True
    assert good["within_hard_ceiling"] is True
    assert good["accounting"] == "anon_only"
    assert good["cached"] is False

    # Error within 30s uses LKG cache instead of returning 0.0 MB
    cached = local_plane_loader.probe_local_combined_rss_mb(
        now=120.0,
        fetcher=lambda: (_ for _ in ()).throw(RuntimeError("socket timeout")),
    )
    assert cached["ok"] is True
    assert cached["combined_rss_mb"] == 4096.0
    assert cached["cached"] is True

    # Error after >30s TTL fails closed (never returns 0.0 MB)
    with pytest.raises(local_plane_loader.LocalRssProbeError):
        local_plane_loader.probe_local_combined_rss_mb(
            now=140.0,
            fetcher=lambda: (_ for _ in ()).throw(RuntimeError("socket timeout")),
        )


@pytest.mark.asyncio
async def test_stage1_p1_readyz_swr_health_cache_under_50ms(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """8. /readyz uses bounded 5s SWR _health_cache (p99 < 50ms) with workspace_context."""
    calls = 0

    async def fake_catalogs(*, refresh: bool = False) -> dict[str, Any]:
        nonlocal calls
        calls += 1
        return _ready_api_and_local_catalogs()

    class HealthyState:
        async def health(self) -> bool:
            return True

    monkeypatch.setattr(server, "_catalogs", fake_catalogs)
    monkeypatch.setattr(server, "STATE", HealthyState())
    monkeypatch.setattr(server, "is_cloudrun_runtime", lambda: False)

    import time

    t0 = time.monotonic()
    r1 = await server.readyz(None)
    r2 = await server.readyz(None)
    elapsed_ms = (time.monotonic() - t0) * 1000.0
    assert r1.status_code == 200
    assert r2.status_code == 200
    assert calls == 1, "Second readyz within 5s SWR window must hit _health_cache"
    assert elapsed_ms < 50.0


@pytest.mark.asyncio
async def test_stage1_p1_organ_doors_preserve_workspace_context(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """9. Named organ doors preserve optional workspace_context on self-description."""
    captured: list[dict[str, Any]] = []

    async def fake_agent(**kwargs: Any) -> dict[str, Any]:
        captured.append(kwargs)
        return {"status": "complete", "text": "ok"}

    monkeypatch.setattr(server, "agent", fake_agent)
    await server.counsel("check diff", workspace_context="diff-A")
    await server.ask("check diff", workspace_context="diff-B")
    assert captured[0]["workspace_context"] == "diff-A"
    assert captured[1]["workspace_context"] == "diff-B"
    desc = server._live_self_description(_ready_api_and_local_catalogs())
    assert desc["workspace_context"] == "explicit_bounded_redacted_courier_only"



