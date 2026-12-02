"""Unit tests for Plan v8 Stage 1 public-core hardening (CORE-1..8, NEW-1..4, LIVE-2)."""

from __future__ import annotations

import ast
import asyncio
import hashlib
import sqlite3
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import anyio
import pytest
from starlette.requests import ClientDisconnect

from unigrok_public import (
    caller_budget,
    grok_build,
    harness,
    local_plane_loader,
    server,
    xai_api,
)
from unigrok_public.state import PublicStateStore


def test_core1_no_duplicate_module_globals_in_server() -> None:
    server_path = Path(server.__file__).resolve()
    tree = ast.parse(server_path.read_text(encoding="utf-8"))
    counts: dict[str, int] = {"_CALLER_ID_CONTEXT": 0, "STATE": 0, "BUILD_ACP": 0}
    for node in tree.body:
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name) and target.id in counts:
                    counts[target.id] += 1
        elif isinstance(node, ast.AnnAssign):
            if isinstance(node.target, ast.Name) and node.target.id in counts:
                counts[node.target.id] += 1
    assert counts == {"_CALLER_ID_CONTEXT": 1, "STATE": 1, "BUILD_ACP": 1}


@pytest.mark.asyncio
async def test_core1_lifespan_closes_build_acp_and_xai_pool(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    events: list[str] = []

    async def fake_shutdown_jobs(*, wait_seconds: float = 5.0) -> None:
        del wait_seconds
        events.append("shutdown_jobs")

    async def fake_acp_close() -> None:
        events.append("build_acp_close")

    async def fake_xai_close() -> None:
        events.append("xai_pool_close")

    monkeypatch.setattr(server, "shutdown_jobs", fake_shutdown_jobs)
    monkeypatch.setattr(server.BUILD_ACP, "close", fake_acp_close)
    monkeypatch.setattr(xai_api, "aclose_client_pool", fake_xai_close)

    from mcp.server.fastmcp import FastMCP

    app = server._configure_http_app(FastMCP("test-lifespan"))
    async with app.router.lifespan_context(app):
        events.append("running")

    assert events == ["running", "shutdown_jobs", "build_acp_close", "xai_pool_close"]


@pytest.mark.asyncio
async def test_core1_worker_close_awaits_cancelled_tasks(tmp_path: Path) -> None:
    auth = tmp_path / "auth.json"
    auth.write_text("{}", encoding="utf-8")
    worker = grok_build.GrokBuildWorker(
        binary="/usr/local/bin/grok",
        auth_path=auth,
        model="grok-live",
        effort="high",
        max_turns=2,
        allow_web=False,
        agentic=False,
        system_prompt="safe",
        timeout_seconds=30,
    )
    reader = asyncio.create_task(asyncio.sleep(60))
    stderr = asyncio.create_task(asyncio.sleep(60))
    worker._reader_task = reader
    worker._stderr_task = stderr

    await worker.close()
    assert reader.cancelled() and reader.done()
    assert stderr.cancelled() and stderr.done()
    assert worker._reader_task is None
    assert worker._stderr_task is None


@pytest.mark.asyncio
async def test_core2_acp_pool_lru_ttl_hashed_key_and_deferred_auth_inode(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    auth_a = tmp_path / "auth_a.json"
    auth_a.write_text('{"token":"a"}', encoding="utf-8")
    auth_b = tmp_path / "auth_b.json"
    auth_b.write_text('{"token":"b"}', encoding="utf-8")
    live_auth = tmp_path / "auth_live.json"
    live_auth.write_bytes(auth_a.read_bytes())

    manager = grok_build.GrokBuildACPManager(
        binary="/usr/local/bin/grok",
        auth_path=live_auth,
        timeout_seconds=30,
        max_workers=2,
        idle_ttl_s=0.05,
    )
    closed_workers: list[str] = []

    async def fake_worker_run(self: grok_build.GrokBuildWorker, prompt: str) -> dict[str, Any]:
        self._ready = True
        self.in_flight += 1
        try:
            await asyncio.sleep(0)
            return {
                "text": f"ok:{prompt}",
                "model": self.model,
                "stop_reason": "EndTurn",
                "plane": "grok_build_oauth",
                "billing_class": "subscription_build",
                "workspace_attached": False,
                "cost_usd": 0.0,
                "elapsed_ms": 1,
                "transport": "persistent_acp",
            }
        finally:
            self.in_flight -= 1

    async def fake_worker_close(self: grok_build.GrokBuildWorker) -> None:
        closed_workers.append(self.model or "")
        self._ready = False

    monkeypatch.setattr(grok_build.GrokBuildWorker, "run", fake_worker_run)
    monkeypatch.setattr(grok_build.GrokBuildWorker, "close", fake_worker_close)

    system_instruction = "CUSTOM_BOUNDARY_PROMPT_NEVER_IN_KEY"
    await manager.run(
        "p1",
        model="m1",
        effort=None,
        max_turns=1,
        allow_web=False,
        agentic=False,
        system_prompt=system_instruction,
    )
    # System prompt must be SHA-256 hashed in _workers keys, never raw.
    keys = list(manager._workers.keys())
    assert len(keys) == 1
    assert system_instruction not in repr(keys[0])
    assert hashlib.sha256(system_instruction.encode("utf-8")).hexdigest() in keys[0]

    # Add m2 and m3 -> max_workers=2 evicts LRU m1.
    await manager.run(
        "p2",
        model="m2",
        effort=None,
        max_turns=1,
        allow_web=False,
        agentic=False,
        system_prompt=system_instruction,
    )
    await manager.run(
        "p3",
        model="m3",
        effort=None,
        max_turns=1,
        allow_web=False,
        agentic=False,
        system_prompt=system_instruction,
    )
    assert len(manager._workers) == 2
    assert "m1" in closed_workers

    # Wait past idle_ttl_s=0.05 -> m2 and m3 get reaped on next run.
    await asyncio.sleep(0.08)
    await manager.run(
        "p4",
        model="m4",
        effort=None,
        max_turns=1,
        allow_web=False,
        agentic=False,
        system_prompt=system_instruction,
    )
    assert "m2" in closed_workers
    assert "m3" in closed_workers
    assert len(manager._workers) == 1

    # Deferred auth_inode retirement when in_flight > 0.
    gate = asyncio.Event()
    started = asyncio.Event()
    retired_closed: list[tuple[str, int]] = []

    async def blocking_run(self: grok_build.GrokBuildWorker, prompt: str) -> dict[str, Any]:
        self._ready = True
        self.in_flight += 1
        try:
            if prompt == "slow":
                started.set()
                await gate.wait()
            return {
                "text": prompt,
                "model": self.model,
                "stop_reason": "EndTurn",
                "plane": "grok_build_oauth",
                "billing_class": "subscription_build",
                "workspace_attached": False,
                "cost_usd": 0.0,
                "elapsed_ms": 1,
                "transport": "persistent_acp",
            }
        finally:
            self.in_flight -= 1

    async def track_close(self: grok_build.GrokBuildWorker) -> None:
        retired_closed.append((self.model or "", self.in_flight))
        self._ready = False

    monkeypatch.setattr(grok_build.GrokBuildWorker, "run", blocking_run)
    monkeypatch.setattr(grok_build.GrokBuildWorker, "close", track_close)

    # Use longer TTL so m4 isn't TTL-reaped during gate.
    manager.idle_ttl_s = 60.0
    slow_task = asyncio.create_task(
        manager.run(
            "slow",
            model="m-slow",
            effort=None,
            max_turns=1,
            allow_web=False,
            agentic=False,
            system_prompt="sys",
        )
    )
    await started.wait()

    # Rotate live_auth to a new inode while m-slow has in_flight == 1.
    rotated_tmp = tmp_path / "auth_rotated.json"
    rotated_tmp.write_bytes(auth_b.read_bytes())
    rotated_tmp.replace(live_auth)

    await manager.run(
        "fast",
        model="m-fast",
        effort=None,
        max_turns=1,
        allow_web=False,
        agentic=False,
        system_prompt="sys",
    )
    # m-slow must NOT have been closed while in_flight > 0.
    assert all(name != "m-slow" for name, _ in retired_closed)
    assert len(manager._retired_workers) == 1

    gate.set()
    await slow_task
    assert ("m-slow", 0) in retired_closed
    assert len(manager._retired_workers) == 0
    await manager.close()


@pytest.mark.asyncio
async def test_new1_http_426_stderr_preserved_when_dead_worker_popped(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    auth = tmp_path / "auth.json"
    auth.write_text("{}", encoding="utf-8")
    manager = grok_build.GrokBuildACPManager(
        binary="/usr/local/bin/grok", auth_path=auth, timeout_seconds=30
    )

    async def fail_426(self: grok_build.GrokBuildWorker, prompt: str) -> dict[str, Any]:
        del prompt
        self._ready = False
        self._stderr_tail = "HTTP 426 Upgrade Required: grok CLI is outdated"
        raise RuntimeError("Grok Build ACP runtime exited")

    monkeypatch.setattr(grok_build.GrokBuildWorker, "run", fail_426)
    monkeypatch.setattr(server, "BUILD_ACP", manager)

    with pytest.raises(RuntimeError) as captured:
        await manager.run(
            "ping",
            model="grok-live",
            effort=None,
            max_turns=1,
            allow_web=False,
            agentic=False,
            system_prompt="safe",
        )

    assert len(manager._workers) == 0
    assert "426" in manager._last_stderr_tail
    assert server._cli_upgrade_required_in_workers(captured.value) is True


@pytest.mark.asyncio
async def test_core4_dual_singleflight_coalescing_and_swr_no_deadlock(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    probe_calls = 0

    async def fake_cli() -> dict[str, Any]:
        nonlocal probe_calls
        probe_calls += 1
        await asyncio.sleep(0.02)
        return {"ready": True, "models": ["grok-cli-live"], "default_model": "grok-cli-live"}

    async def fake_api(*, refresh: bool = False) -> dict[str, Any]:
        del refresh
        await asyncio.sleep(0.02)
        return {
            "ready": True,
            "configured": True,
            "authenticated": True,
            "models": [{"id": "grok-4.7"}],
            "image_models": [],
            "default_model": "grok-4.7",
        }

    async def fake_local() -> dict[str, Any]:
        await asyncio.sleep(0.02)
        return {"configured": False, "ready": False, "models": [], "default_model": None}

    class HealthyState:
        async def health(self) -> bool:
            return True

    monkeypatch.setattr(server, "_CATALOG_CACHE", {})
    monkeypatch.setattr(server, "_CATALOG_INFLIGHT", {})
    monkeypatch.setattr(server, "_probe_cli", fake_cli)
    monkeypatch.setattr(xai_api, "probe_models", fake_api)
    monkeypatch.setattr(server, "_probe_local", fake_local)
    monkeypatch.setattr(server, "STATE", HealthyState())
    monkeypatch.setattr(server, "is_cloudrun_runtime", lambda: False)
    monkeypatch.setitem(server._health_cache, "ts", 0.0)
    monkeypatch.setitem(server._health_cache, "key", None)
    monkeypatch.setitem(server._health_cache, "body", None)
    monkeypatch.setitem(server._health_cache, "refresh_task", None)

    # 8 concurrent readyz -> _compute_readyz_snapshot -> _catalogs coalesce to 1 probe, 0 deadlock.
    responses = await asyncio.gather(*(server.readyz(None) for _ in range(8)))
    assert all(resp.status_code == 200 for resp in responses)
    assert probe_calls == 1

    # Also test SWR background refresh when age is between TTL (5s) and SWR (30s).
    monkeypatch.setattr(server, "_CATALOG_CACHE", {})
    server._health_cache["ts"] = time.monotonic() - 10.0
    swr_resp = await server.readyz(None)
    assert swr_resp.status_code == 200
    # Background refresh runs shortly after without blocking SWR response.
    await asyncio.sleep(0.05)
    assert probe_calls == 2


@pytest.mark.asyncio
async def test_core5_and_new2_client_pool_probe_ttl_and_honest_cost_none(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    xai_api.reset_client_pool()
    xai_api.reset_probe_models_cache()
    monkeypatch.setenv("XAI_API_KEY", "test-key-pool")

    list_calls = 0

    class PoolFakeClient:
        def __init__(self) -> None:
            self.closed = False
            self.models = SimpleNamespace(
                list_language_models=self._list_lang,
                list_image_generation_models=lambda: [],
            )
            self.chat = SimpleNamespace(create=self._create_conv)

        def _list_lang(self):
            nonlocal list_calls
            list_calls += 1
            return [SimpleNamespace(name="grok-4.7", max_prompt_length=256_000)]

        def _create_conv(self, **_params: Any):
            return SimpleNamespace(
                append=lambda _msg: None,
                sample=lambda: SimpleNamespace(
                    content="OK",
                    model="grok-4.7",
                    finish_reason="final_answer",
                    id="resp_1",
                    cost_usd=None,
                    usage=SimpleNamespace(
                        prompt_tokens=10,
                        completion_tokens=5,
                        total_tokens=15,
                        reasoning_tokens=4,
                        cached_prompt_text_tokens=3,
                    ),
                    citations=[],
                    tool_outputs=[],
                ),
            )

        def close(self) -> None:
            self.closed = True

    fake = PoolFakeClient()
    monkeypatch.setattr(xai_api, "_client", lambda **_: fake)

    r1 = await xai_api.chat(
        "one", model="grok-4.7", reasoning_effort=None, system_prompt="sys"
    )
    r2 = await xai_api.chat(
        "two", model="grok-4.7", reasoning_effort=None, system_prompt="sys"
    )
    # NEW-2: probe_models() cached across turns -> list_language_models called once, not twice.
    assert list_calls == 1
    assert r1["cost_usd"] is None
    assert r1["cost_unknown"] is True
    assert r1["usage"]["reasoning_tokens"] == 4
    assert r1["usage"]["cached_prompt_text_tokens"] == 3
    assert r2["cost_usd"] is None

    # refresh=True bypasses TTL cache.
    await xai_api.probe_models(refresh=True)
    assert list_calls == 2

    # CORE-5: settle_local_budget fails closed on cost_usd=None.
    store = PublicStateStore(tmp_path / "budget-none.db")
    monkeypatch.setenv("UNIGROK_LOCAL_DAILY_BUDGET_USD", "1.0")
    reservation = await caller_budget.reserve_local_budget(store)
    assert reservation is not None
    with pytest.raises(caller_budget.CallerBudgetUnavailable):
        await caller_budget.settle_local_budget(store, reservation, r1)


@pytest.mark.asyncio
async def test_core6_skipped_non_chat_vs_no_family_when_not_ready(tmp_path: Path) -> None:
    db_path = tmp_path / "core6.sqlite3"
    store = PublicStateStore(db_path)
    await store.initialize()
    with sqlite3.connect(db_path) as conn:
        conn.execute("PRAGMA foreign_keys = ON")
        local_plane_loader.ensure_dogfood_min_roles(conn, family="gemma")
        now = "2026-12-02T00:00:00+00:00"
        for role in ("router", "text_generator"):
            conn.execute(
                """
                INSERT INTO promote_gates
                  (cert_id, role, metric_id, status, family,
                   manifest_key, certified_at, payload_json)
                VALUES (?, ?, ?, 'certified', 'gemma', 'promote_gates', ?, '{}')
                ON CONFLICT(cert_id) DO UPDATE SET status='certified'
                """,
                (f"cert-{role}-gemma", role, f"{role}:gemma:offline-min", now),
            )
        report = local_plane_loader.rewrite_at_load(
            conn,
            [
                local_plane_loader.DiscoveredModel(
                    "docker.io/ai/gemma3-qat:latest", "gemma3-qat"
                ),
                local_plane_loader.DiscoveredModel(
                    "docker.io/ai/mxbai-embed-large:latest", "mxbai"
                ),
                local_plane_loader.DiscoveredModel(
                    "docker.io/ai/nemotron-3-nano:latest", "nemotron"
                ),
            ],
        )
        assert report.ready_candidate is True
        assert report.errors == ()
        assert "docker.io/ai/mxbai-embed-large:latest" in report.skipped_non_chat
        assert "docker.io/ai/nemotron-3-nano:latest" in report.skipped_non_chat


@pytest.mark.asyncio
async def test_live2_probe_local_honors_preferred_model(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    store = PublicStateStore(tmp_path / "live2.sqlite3")
    await store.health()

    class FakeProbe:
        name = "fake"

        async def list_models(
            self,
            base_url: str,
            timeout: float,  # noqa: ASYNC109
        ) -> local_plane_loader.ProbeResult:
            del base_url, timeout
            return local_plane_loader.ProbeResult(
                runtime_up=True,
                models=(
                    local_plane_loader.DiscoveredModel(
                        "docker.io/ai/functiongemma:latest",
                        "docker.io/ai/functiongemma:latest",
                        runtime="openai_compat",
                    ),
                    local_plane_loader.DiscoveredModel(
                        "docker.io/ai/gemma3-qat:latest",
                        "docker.io/ai/gemma3-qat:latest",
                        runtime="openai_compat",
                    ),
                ),
            )

    monkeypatch.setattr(server, "STATE", store)
    monkeypatch.setattr(server, "LOCAL_RUNTIME_URL", "http://local-runtime.test")
    monkeypatch.setattr(server, "_LOCAL_PROBE_BACKENDS", (FakeProbe(),))
    monkeypatch.setattr(server, "LOCAL_PREFERRED_MODEL", "docker.io/ai/gemma3-qat:latest")

    result = await server._probe_local()
    assert result["default_model"] == "docker.io/ai/gemma3-qat:latest"


@pytest.mark.asyncio
async def test_core7_frozen_34_tools_and_graceful_disconnect() -> None:
    assert len(server.PUBLIC_TOOLS) == 34
    assert len(server.mcp._tool_manager.list_tools()) == 34

    async def noop_send(_msg: Any) -> None:
        return None

    async def noop_receive() -> dict[str, Any]:
        return {"type": "http.disconnect"}

    for exc_factory in (
        lambda: ClientDisconnect(),
        lambda: anyio.ClosedResourceError(),
        lambda: anyio.BrokenResourceError(),
        lambda: BaseExceptionGroup("disconnect", [anyio.ClosedResourceError()]),
    ):
        async def raising_app(_scope: Any, _receive: Any, _send: Any, f=exc_factory) -> None:
            raise f()

        mw = server.GracefulDisconnectMiddleware(raising_app)
        await mw({"type": "http"}, noop_receive, noop_send)

    async def real_error_app(_scope: Any, _receive: Any, _send: Any) -> None:
        raise ValueError("real failure")

    mw_err = server.GracefulDisconnectMiddleware(real_error_app)
    with pytest.raises(ValueError, match="real failure"):
        await mw_err({"type": "http"}, noop_receive, noop_send)


@pytest.mark.asyncio
async def test_new3_and_new4_hive_fail_acc_and_expired_breaker(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    prompt = harness.build_merge_prompt(
        "Write f()",
        "def f(): return 1",
        [
            {
                "persona": "skeptic",
                "v": "fail",
                "acc": 10,
                "c": 0,
                "r": "broken edge case",
                "f": "fix edge case",
                "loc": "L1-L1",
            }
        ],
    )
    assert "v=fail (at any acc or c)" in prompt
    assert '"acc": 10' in prompt

    breakers: dict[str, dict[str, Any]] = {}
    monkeypatch.setattr(server, "_CIRCUIT_BREAKERS", breakers)
    monkeypatch.setattr(server, "BREAKER_FAILURE_THRESHOLD", 2)
    monkeypatch.setattr(server, "BREAKER_COOLDOWN_SECONDS", 5)
    server._breaker_failure(server._breaker_before_call("cli", "grok-live"))
    server._breaker_failure(server._breaker_before_call("cli", "grok-live"))
    key = server._breaker_key("cli", "grok-live")
    breakers[key]["open_until"] = time.monotonic() - 2.0
    snap = server._breaker_snapshot()["cli:grok-live"]
    assert snap["open"] is False
    assert snap["retry_after_seconds"] == 0


@pytest.mark.asyncio
async def test_core5_unpatched_client_pool_reuse_and_aclose(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    xai_api.reset_client_pool()
    created: list[Any] = []

    class DummySdkClient:
        def __init__(self, *, api_key: str, management_api_key: str, timeout: float) -> None:
            self.api_key = api_key
            self.management_api_key = management_api_key
            self.timeout = timeout
            self.closed = False
            created.append(self)

        def close(self) -> None:
            self.closed = True

    import sys

    fake_sdk = SimpleNamespace(Client=DummySdkClient)
    monkeypatch.setitem(sys.modules, "xai_sdk", fake_sdk)
    monkeypatch.setenv("XAI_API_KEY", "pool-key-1")

    with xai_api._leased_client(timeout_seconds=13.0) as c1:
        with xai_api._leased_client(timeout_seconds=13.0) as c2:
            assert c1 is c2
            assert c1.closed is False
    assert len(created) == 1
    assert created[0].closed is False

    # Rotating key closes stale pooled client on next lease.
    monkeypatch.setenv("XAI_API_KEY", "pool-key-2")
    with xai_api._leased_client(timeout_seconds=13.0) as c3:
        assert c3 is not created[0]
        assert created[0].closed is True
    assert len(created) == 2

    await xai_api.aclose_client_pool()
    assert created[1].closed is True


def test_core6_unknown_only_still_emits_no_family_when_not_ready(tmp_path: Path) -> None:
    db_path = tmp_path / "core6_unknown.sqlite3"
    store = PublicStateStore(db_path)
    asyncio.run(store.initialize())
    with sqlite3.connect(db_path) as conn:
        conn.execute("PRAGMA foreign_keys = ON")
        report = local_plane_loader.rewrite_at_load(
            conn,
            [local_plane_loader.DiscoveredModel("synth-unknown-only", "synth-unknown-only")],
        )
        assert report.ready_candidate is False
        assert "no_family:synth-unknown-only" in report.errors


@pytest.mark.asyncio
async def test_new3_server_hive_stages_votes_emits_acc(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    store = PublicStateStore(tmp_path / "hive_acc.sqlite3")
    await store.initialize()

    async def fake_catalogs(*, refresh: bool = False) -> dict[str, Any]:
        del refresh
        return {
            "cli": {"ready": True, "models": ["grok-live"], "default_model": "grok-live"},
            "api": {"ready": False, "models": [], "default_model": None},
            "local": {"ready": False, "models": [], "default_model": None},
        }

    async def fake_run_unified(
        prompt: str, **_kwargs: Any
    ) -> dict[str, Any]:
        if "Vote only" in prompt:
            return {
                "text": '{"v":"fail","acc":12,"r":"bad edge","f":"fix edge","loc":"L1-L1"}',
                "plane": "grok_build_oauth",
                "model": "grok-live",
                "cost_usd": 0.0,
            }
        if "hive merge editor" in prompt:
            return {
                "text": "def f(): return 2",
                "plane": "grok_build_oauth",
                "model": "grok-live",
                "cost_usd": 0.0,
            }
        return {
            "text": "def f(): return 1",
            "plane": "grok_build_oauth",
            "model": "grok-live",
            "cost_usd": 0.0,
        }

    monkeypatch.setattr(server, "STATE", store)
    monkeypatch.setattr(server, "_catalogs", fake_catalogs)
    monkeypatch.setattr(server, "_run_unified", fake_run_unified)

    res = await server._run_hive(
        "Write f()",
        allow_web=False,
        allow_x_search=False,
        allow_code=False,
        system_context=None,
        num_voters=1,
    )
    assert res["hive"]["stages"]["votes"][0]["acc"] == 12
    assert res["hive"]["stages"]["votes"][0]["v"] == "fail"


@pytest.mark.asyncio
async def test_core8_runtimez_exposes_turn_and_api_chat_timeouts(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    store = PublicStateStore(tmp_path / "runtimez.sqlite3")
    await store.initialize()

    async def fake_catalogs(*, refresh: bool = False) -> dict[str, Any]:
        del refresh
        return {
            "cli": {"ready": True, "models": ["grok-live"], "default_model": "grok-live"},
            "api": {"ready": False, "models": [], "default_model": None},
            "local": {"ready": False, "models": [], "default_model": None},
        }

    monkeypatch.setattr(server, "_catalogs", fake_catalogs)
    monkeypatch.setattr(server, "STATE", store)

    import json

    resp = await server.runtimez(None)
    body = json.loads(resp.body.decode())
    limits = body["request_limits"]
    assert limits["local_turn_timeout_seconds"] == server.LOCAL_TURN_TIMEOUT_SECONDS
    assert limits["api_turn_timeout_seconds"] == server.API_TURN_TIMEOUT_SECONDS
    assert limits["api_chat_timeout_seconds"] == xai_api.API_CHAT_TIMEOUT_SECONDS


def test_core2_acp_manager_defaults_and_metrics(tmp_path: Path) -> None:
    auth = tmp_path / "auth.json"
    auth.write_text("{}", encoding="utf-8")
    manager = grok_build.GrokBuildACPManager(
        binary="/usr/local/bin/grok", auth_path=auth, timeout_seconds=30
    )
    metrics = manager.metrics()
    assert metrics["max_workers"] == 4
    assert metrics["idle_ttl_s"] == 300.0
    assert metrics["retired_workers"] == 0


def test_core5_usage_preserves_optional_reasoning_and_cached_tokens() -> None:
    minimal = xai_api._usage(
        SimpleNamespace(usage=SimpleNamespace(prompt_tokens=3, completion_tokens=2, total_tokens=5))
    )
    assert minimal == {"prompt_tokens": 3, "completion_tokens": 2, "total_tokens": 5}
    rich = xai_api._usage(
        SimpleNamespace(
            usage=SimpleNamespace(
                prompt_tokens=3,
                completion_tokens=2,
                total_tokens=5,
                reasoning_tokens=7,
                cached_prompt_text_tokens=1,
            )
        )
    )
    assert rich["reasoning_tokens"] == 7
    assert rich["cached_prompt_text_tokens"] == 1


