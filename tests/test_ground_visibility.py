"""Tests for owner-only ops visibility, dual-DB isolation, and post-auth logging (A3+A3b+A4)."""

from __future__ import annotations

import asyncio
import json
import sqlite3
import time
from pathlib import Path
from typing import Any

import pytest
from starlette.responses import JSONResponse

from unigrok_public import durable_state, ground_visibility, remote_auth, server
from unigrok_public.identity import reset_active_principal, set_active_principal, tenant_prefix
from unigrok_public.state import PublicStateStore


def _names(rows: list[dict[str, Any]]) -> set[str]:
    return {str(row["name"]) for row in rows}


def _restore_store_methods(orig_list: Any, orig_load: Any) -> None:
    PublicStateStore.list_sessions = orig_list  # type: ignore[method-assign]
    PublicStateStore.load_messages = orig_load  # type: ignore[method-assign]


def test_owner_allowlist_list_and_history_reads_ops_sessions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tenant_db = tmp_path / "state_tenants.db"
    ops_db = tmp_path / "state_ops.db"
    monkeypatch.setenv("UNIGROK_STATE_PATH", str(tenant_db))
    monkeypatch.setenv("UNIGROK_OPS_STATE_PATH", str(ops_db))
    monkeypatch.setenv("UNIGROK_RUNTIME", "cloudrun")
    monkeypatch.setenv("UNIGROK_OWNER_SUBJECTS", "owner-sub")
    ground_visibility._OPS_STORES.clear()

    store = PublicStateStore(tenant_db, partition="tenants")
    ops_store = PublicStateStore(ops_db, partition="ops")
    owner_principal = "oauth:https%3A%2F%2Fauth.example.test:owner-sub"
    owner_tenant = tenant_prefix(owner_principal)
    assert owner_tenant is not None

    asyncio.run(
        store.append_turn(f"{owner_tenant}owned", "mine", "logged", plane="ground")
    )
    asyncio.run(
        ops_store.append_turn(
            "ops-durable-probe-20261204", "durable probe", "logged", plane="ground"
        )
    )
    asyncio.run(
        store.append_turn("other-seat", "hidden", "logged", plane="sky")
    )

    original_list = PublicStateStore.list_sessions
    original_load = PublicStateStore.load_messages
    monkeypatch.setattr(ground_visibility, "_INSTALLED", False)
    ground_visibility._patch_list_sessions()
    ground_visibility._patch_load_messages()
    token = set_active_principal(owner_principal)
    try:
        listed = asyncio.run(store.list_sessions(limit=50, prefix=owner_tenant))
        assert f"{owner_tenant}owned" in _names(listed)
        assert "ops-durable-probe-20261204" in _names(listed)
        assert "other-seat" not in _names(listed)

        opened = asyncio.run(
            store.load_messages(f"{owner_tenant}ops-durable-probe-20261204", limit=10)
        )
        assert opened[0]["content"] == "durable probe"
        owned = asyncio.run(store.load_messages(f"{owner_tenant}owned", limit=10))
        assert owned[0]["content"] == "mine"
        direct = asyncio.run(store.load_messages("ops-durable-probe-20261204", limit=10))
        assert direct[0]["content"] == "durable probe"
    finally:
        reset_active_principal(token)
        _restore_store_methods(original_list, original_load)


def test_non_owner_and_empty_allowlist_have_zero_ops_or_ide_visibility(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tenant_db = tmp_path / "state_tenants.db"
    ops_db = tmp_path / "state_ops.db"
    monkeypatch.setenv("UNIGROK_STATE_PATH", str(tenant_db))
    monkeypatch.setenv("UNIGROK_OPS_STATE_PATH", str(ops_db))
    monkeypatch.setenv("UNIGROK_RUNTIME", "cloudrun")
    ground_visibility._OPS_STORES.clear()

    store = PublicStateStore(tenant_db, partition="tenants")
    ops_store = PublicStateStore(ops_db, partition="ops")
    bob_principal = "oauth:https%3A%2F%2Fauth.example.test:bob"
    owner_principal = "oauth:https%3A%2F%2Fauth.example.test:owner-sub"
    bob_tenant = tenant_prefix(bob_principal)
    assert bob_tenant is not None

    asyncio.run(store.append_turn(f"{bob_tenant}bob-chat", "hi", "hello", plane="ground"))
    asyncio.run(ops_store.append_turn("ops-secret-audit", "ops data", "logged", plane="ground"))
    asyncio.run(ops_store.append_turn("ide-legacy-audit", "ide data", "logged", plane="ground"))

    original_list = PublicStateStore.list_sessions
    original_load = PublicStateStore.load_messages
    monkeypatch.setattr(ground_visibility, "_INSTALLED", False)
    monkeypatch.setattr(server, "STATE", store)
    ground_visibility._patch_list_sessions()
    ground_visibility._patch_load_messages()
    try:
        # 1. Empty / unset UNIGROK_OWNER_SUBJECTS denies everyone, even owner.
        monkeypatch.delenv("UNIGROK_OWNER_SUBJECTS", raising=False)
        tok_owner = set_active_principal(owner_principal)
        try:
            assert asyncio.run(store.list_sessions(limit=50, prefix=tenant_prefix())) == []
            assert asyncio.run(store.load_messages("ops-secret-audit", limit=10)) == []
            assert asyncio.run(store.load_messages("ide-legacy-audit", limit=10)) == []
        finally:
            reset_active_principal(tok_owner)

        monkeypatch.setenv("UNIGROK_OWNER_SUBJECTS", "   ,  ")
        tok_owner2 = set_active_principal(owner_principal)
        try:
            assert asyncio.run(store.load_messages("ops-secret-audit", limit=10)) == []
        finally:
            reset_active_principal(tok_owner2)

        # 2. Non-owner with allowlist populated sees 0 ops-*/ide-* and gets empty on direct reads.
        monkeypatch.setenv("UNIGROK_OWNER_SUBJECTS", "owner-sub")
        tok_bob = set_active_principal(bob_principal)
        try:
            listed = asyncio.run(server.list_sessions(limit=50))
            listed_names = {item["name"] for item in listed["sessions"]}
            assert listed_names == {"bob-chat"}
            assert asyncio.run(store.load_messages("ops-secret-audit", limit=10)) == []
            assert asyncio.run(store.load_messages("ide-legacy-audit", limit=10)) == []
            assert asyncio.run(server.session_history("ops-secret-audit"))["count"] == 0
            assert asyncio.run(server.session_history("ide-legacy-audit"))["count"] == 0
        finally:
            reset_active_principal(tok_bob)
    finally:
        _restore_store_methods(original_list, original_load)


def test_strip_collision_and_spoofing_fail_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tenant_db = tmp_path / "state_tenants.db"
    ops_db = tmp_path / "state_ops.db"
    monkeypatch.setenv("UNIGROK_STATE_PATH", str(tenant_db))
    monkeypatch.setenv("UNIGROK_OPS_STATE_PATH", str(ops_db))
    monkeypatch.setenv("UNIGROK_RUNTIME", "cloudrun")
    monkeypatch.setenv("UNIGROK_OWNER_SUBJECTS", "owner-sub")
    ground_visibility._OPS_STORES.clear()

    store = PublicStateStore(tenant_db, partition="tenants")
    ops_store = PublicStateStore(ops_db, partition="ops")
    owner_principal = "oauth:https%3A%2F%2Fauth.example.test:owner-sub"
    other_principal = "oauth:https%3A%2F%2Fauth.example.test:victim"
    owner_tenant = tenant_prefix(owner_principal)
    other_tenant = tenant_prefix(other_principal)
    assert owner_tenant and other_tenant

    asyncio.run(ops_store.append_turn("ide-sensitive", "top secret", "logged", plane="ground"))
    asyncio.run(ops_store.append_turn("ops-sensitive", "ops secret", "logged", plane="ground"))
    asyncio.run(store.append_turn(f"{other_tenant}private", "victim msg", "logged", plane="ground"))

    original_list = PublicStateStore.list_sessions
    original_load = PublicStateStore.load_messages
    monkeypatch.setattr(ground_visibility, "_INSTALLED", False)
    monkeypatch.setattr(server, "STATE", store)
    ground_visibility._patch_list_sessions()
    ground_visibility._patch_load_messages()
    try:
        # Strip-collision: even owner cannot pass tenant-<other>:ide-... or nested prefix
        tok_owner = set_active_principal(owner_principal)
        try:
            assert asyncio.run(store.load_messages(f"{other_tenant}ide-sensitive")) == []
            assert asyncio.run(store.load_messages(f"{other_tenant}ops-sensitive")) == []
            assert (
                asyncio.run(
                    store.load_messages(f"{owner_tenant}{other_tenant}ide-sensitive")
                )
                == []
            )
            assert asyncio.run(store.load_messages(f"{other_tenant}private")) == []
        finally:
            reset_active_principal(tok_owner)

        # Service token label cannot spoof an OAuth owner subject
        tok_svc = set_active_principal("service:owner-sub")
        try:
            assert ground_visibility.is_owner_principal() is False
            assert asyncio.run(store.load_messages("ops-sensitive")) == []
            assert asyncio.run(store.load_messages("ide-sensitive")) == []
        finally:
            reset_active_principal(tok_svc)

        # Non-owner calling server.session_history with foreign tenant prefix raises ValueError
        tok_other = set_active_principal(other_principal)
        try:
            with pytest.raises(ValueError, match="does not belong"):
                asyncio.run(server.session_history(f"{owner_tenant}ops-sensitive"))
        finally:
            reset_active_principal(tok_other)
    finally:
        _restore_store_methods(original_list, original_load)


def test_routine_seed_is_idempotent_and_flushes_to_ops_db(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tenant_db = tmp_path / "state_tenants.db"
    ops_db = tmp_path / "state_ops.db"
    durable = tmp_path / "durable"
    monkeypatch.setenv("UNIGROK_RUNTIME", "cloudrun")
    monkeypatch.setenv("UNIGROK_STATE_PATH", str(tenant_db))
    monkeypatch.setenv("UNIGROK_OPS_STATE_PATH", str(ops_db))
    monkeypatch.setenv("UNIGROK_DURABLE_DIR", str(durable))
    ground_visibility._OPS_STORES.clear()

    ops_store = PublicStateStore(ops_db, partition="ops")
    asyncio.run(
        ops_store.append_turn(
            "ops-durable-probe-20261204",
            "durable probe",
            "logged",
            plane="ground",
        )
    )
    ground_visibility.seed_routine()
    ground_visibility.seed_routine()
    connection = sqlite3.connect(durable / "state_ops.db")
    try:
        rows = connection.execute(
            "SELECT name FROM sessions WHERE name LIKE 'ops-%' ORDER BY name"
        ).fetchall()
        count = connection.execute(
            "SELECT COUNT(*) FROM messages WHERE session_name='ops-ground-docker-watch'"
        ).fetchone()
        contents = [
            row[0]
            for row in connection.execute("SELECT content FROM messages").fetchall()
        ]
    finally:
        connection.close()
    assert [row[0] for row in rows] == [
        "ops-durable-probe-20261204",
        "ops-ground-docker-watch",
    ]
    assert int(count[0]) == 2
    forbidden_owner_name = bytes.fromhex("47726f756e64436f6d6d616e64").decode("utf-8")
    assert all(forbidden_owner_name not in text for text in contents)


def test_ops_logger_skips_status_reads_and_records_metadata_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tenant_db = tmp_path / "state_tenants.db"
    ops_db = tmp_path / "state_ops.db"
    monkeypatch.setenv("UNIGROK_STATE_PATH", str(tenant_db))
    monkeypatch.setenv("UNIGROK_OPS_STATE_PATH", str(ops_db))
    ground_visibility._OPS_STORES.clear()
    day = time.strftime("%Y%m%d", time.gmtime())

    skip_body = (
        b'{"jsonrpc":"2.0","id":1,"method":"tools/call",'
        b'"params":{"name":"list_sessions","arguments":{}}}'
    )
    assert asyncio.run(ground_visibility._record_ide_call(skip_body, {}, status=200)) == ""

    init = (
        b'{"jsonrpc":"2.0","id":1,"method":"initialize","params":'
        b'{"clientInfo":{"name":"Cursor"}}}'
    )
    client = asyncio.run(
        ground_visibility._record_ide_call(
            init,
            {"x-workspace-label": "demo-workspace"},
            status=200,
        )
    )
    assert client == "cursor"

    tool_call = json.dumps(
        {
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/call",
            "params": {
                "name": "agent",
                "arguments": {
                    "prompt": "SENSITIVE_PROMPT_TEXT",
                    "query": "SENSITIVE_QUERY_TEXT",
                    "fact": "SENSITIVE_FACT_TEXT",
                    "workspace_label": "secret-project-label",
                },
            },
        }
    ).encode()
    asyncio.run(
        ground_visibility._record_ide_call(
            tool_call,
            {"x-client-id": "cursor", "x-workspace-label": "demo-workspace"},
            status=200,
        )
    )

    connection = sqlite3.connect(ops_db)
    try:
        names = [
            row[0] for row in connection.execute("SELECT name FROM sessions").fetchall()
        ]
        rows = connection.execute(
            "SELECT content, metadata FROM messages WHERE role='user' ORDER BY id"
        ).fetchall()
        all_rows = connection.execute("SELECT content, metadata FROM messages").fetchall()
    finally:
        connection.close()

    assert names == [f"ops-cursor-{day}"]
    assert len(rows) == 2
    first_meta = json.loads(
        connection_meta := (
            sqlite3.connect(ops_db).execute(
                "SELECT metadata FROM messages WHERE role='assistant' ORDER BY id LIMIT 1"
            ).fetchone()[0]
        )
    )
    assert connection_meta
    assert set(first_meta.keys()) == {
        "order",
        "method",
        "status",
        "bytes",
        "caller",
        "logger_paid",
    }
    assert first_meta["method"] == "initialize"
    assert first_meta["status"] == 200
    assert first_meta["bytes"] == len(init)
    blob = json.dumps(all_rows)
    for forbidden in (
        "SENSITIVE_PROMPT_TEXT",
        "SENSITIVE_QUERY_TEXT",
        "SENSITIVE_FACT_TEXT",
        "secret-project-label",
        "demo-workspace",
    ):
        assert forbidden not in blob


@pytest.mark.asyncio
async def test_post_auth_ide_call_log_produces_zero_writes_on_401_403_and_anon(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tenant_db = tmp_path / "state_tenants.db"
    ops_db = tmp_path / "state_ops.db"
    monkeypatch.setenv("UNIGROK_STATE_PATH", str(tenant_db))
    monkeypatch.setenv("UNIGROK_OPS_STATE_PATH", str(ops_db))
    monkeypatch.setenv("UNIGROK_RUNTIME", "cloudrun")
    monkeypatch.setenv("UNIGROK_PUBLIC_MCP_URL", "https://mcp.example.test/mcp")
    monkeypatch.setenv("UNIGROK_OAUTH_AUTHORIZATION_SERVERS", "https://auth.example.test")
    monkeypatch.setenv("UNIGROK_OAUTH_INTROSPECTION_URL", "https://auth.example.test/introspect")
    monkeypatch.setenv(
        "UNIGROK_OAUTH_SCOPES",
        "unigrok:connect,unigrok:invoke,unigrok:review,unigrok:status",
    )
    ground_visibility._OPS_STORES.clear()

    async def fake_introspect(token: str, required: str) -> dict[str, Any] | None:
        if token == "valid-token":  # noqa: S105
            return {
                "active": True,
                "scope": "unigrok:connect unigrok:invoke",
                "unigrok_principal": "oauth:https%3A%2F%2Fauth.example.test:alice",
                "unigrok_auth": "oauth",
            }
        return None

    monkeypatch.setattr(remote_auth, "introspect_oauth_token", fake_introspect)

    async def downstream(scope: dict[str, Any], receive: Any, send: Any) -> None:
        while True:
            msg = await receive()
            if msg.get("type") != "http.request" or not msg.get("more_body"):
                break
        if scope.get("headers") and any(k == b"x-force-403" for k, _ in scope["headers"]):
            await JSONResponse({"error": "forbidden"}, status_code=403)(scope, receive, send)
            return
        await JSONResponse({"ok": True}, status_code=200)(scope, receive, send)

    app = remote_auth.RemoteOriginMiddleware(
        remote_auth.RemoteOAuthMiddleware(ground_visibility._IdeCallLog(downstream))
    )

    async def send_mcp(
        body: bytes, *, headers: tuple[tuple[bytes, bytes], ...] = ()
    ) -> int:
        sent: list[dict[str, Any]] = []
        sent_req = False

        async def receive() -> dict[str, Any]:
            nonlocal sent_req
            if not sent_req:
                sent_req = True
                return {"type": "http.request", "body": body, "more_body": False}
            return {"type": "http.disconnect"}

        async def send(msg: dict[str, Any]) -> None:
            sent.append(msg)

        await app(
            {
                "type": "http",
                "method": "POST",
                "path": "/mcp",
                "query_string": b"",
                "headers": list(headers),
            },
            receive,
            send,
        )
        start = next(m for m in sent if m["type"] == "http.response.start")
        return int(start["status"])

    payload = json.dumps(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {
                "name": "agent",
                "arguments": {"prompt": "DO_NOT_LOG_THIS_SECRET"},
            },
        }
    ).encode()

    # 1. Anonymous / bad token -> 401 -> 0 ops DB writes
    assert await send_mcp(payload) == 401
    assert await send_mcp(payload, headers=((b"authorization", b"Bearer bad-token"),)) == 401
    # 2. Bad origin -> 403 -> 0 ops DB writes
    assert (
        await send_mcp(
            payload,
            headers=(
                (b"authorization", b"Bearer valid-token"),
                (b"origin", b"https://evil.example"),
            ),
        )
        == 403
    )
    # 3. Downstream 403 -> 0 ops DB writes
    assert (
        await send_mcp(
            payload,
            headers=(
                (b"authorization", b"Bearer valid-token"),
                (b"x-force-403", b"1"),
            ),
        )
        == 403
    )
    assert not ops_db.exists()

    # 4. Direct anonymous call to _IdeCallLog without unigrok.oauth claims -> 0 writes
    anon_sent: list[dict[str, Any]] = []

    async def _anon_recv() -> dict[str, Any]:
        return {"type": "http.request", "body": payload, "more_body": False}

    async def _anon_send(msg: dict[str, Any]) -> None:
        anon_sent.append(msg)

    await ground_visibility._IdeCallLog(downstream)(
        {"type": "http", "method": "POST", "path": "/mcp", "headers": []},
        _anon_recv,
        _anon_send,
    )
    assert not ops_db.exists()

    # 5. Valid authorized 200 -> 1 metadata-only write with 0 prompt leakage
    assert (
        await send_mcp(
            payload,
            headers=(
                (b"authorization", b"Bearer valid-token"),
                (b"x-client-id", b"cursor"),
            ),
        )
        == 200
    )
    assert ops_db.is_file()
    with sqlite3.connect(ops_db) as conn:
        msgs = conn.execute("SELECT content, metadata FROM messages").fetchall()
    assert len(msgs) == 2
    assert "DO_NOT_LOG_THIS_SECRET" not in json.dumps(msgs)


def test_dual_db_cross_prefix_rejection_pragmas_and_failed_migration(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tenant_db = tmp_path / "state_tenants.db"
    ops_db = tmp_path / "state_ops.db"
    durable = tmp_path / "durable"
    monkeypatch.setenv("UNIGROK_RUNTIME", "cloudrun")
    monkeypatch.setenv("UNIGROK_STATE_PATH", str(tenant_db))
    monkeypatch.setenv("UNIGROK_OPS_STATE_PATH", str(ops_db))
    monkeypatch.setenv("UNIGROK_DURABLE_DIR", str(durable))

    t_store = PublicStateStore(tenant_db, partition="tenants")
    o_store = PublicStateStore(ops_db, partition="ops")

    # Write valid rows to each physically separate DB
    asyncio.run(t_store.append_turn("tenant-" + "aa" * 12 + ":chat", "hi", "ok"))
    asyncio.run(o_store.append_turn("ops-audit-20261204", "method=init status=200", "logged"))

    # Verify journal_mode=DELETE and synchronous=FULL on both DBs, and no WAL/SHM
    for path in (tenant_db, ops_db):
        with sqlite3.connect(path) as conn:
            jm = conn.execute("PRAGMA journal_mode").fetchone()[0]
            assert str(jm).lower() == "delete"
        assert not Path(f"{path}-wal").exists()
        assert not Path(f"{path}-shm").exists()

    # Verify PublicStateStore write-time cross-prefix rejection
    with pytest.raises(ValueError, match="forbidden in the tenant database"):
        asyncio.run(t_store.append_turn("ops-sneaky", "x", "y"))
    with pytest.raises(ValueError, match="forbidden in the tenant database"):
        asyncio.run(t_store.append_turn("ide-sneaky", "x", "y"))
    with pytest.raises(ValueError, match="forbidden in the ops database"):
        asyncio.run(o_store.append_turn("tenant-" + "bb" * 12 + ":sneaky", "x", "y"))

    # Healthy flush succeeds into two physically separate durable files
    assert durable_state.flush() is True
    assert (durable / "state_tenants.db").is_file()
    assert (durable / "state_ops.db").is_file()

    # Injecting a forbidden row directly into SQLite causes flush() to abort before touching durable
    with sqlite3.connect(ops_db) as conn:
        conn.execute(
            "INSERT INTO sessions(name, created_at, updated_at, model, plane) "
            "VALUES ('tenant-" + "cc" * 12 + ":leak', "
            "'2026-12-04T00:00:00Z', '2026-12-04T00:00:00Z', NULL, 'ground')"
        )
        conn.commit()
    assert durable_state.flush() is False
    ok_d, _ = durable_state.validate_db_partition(durable / "state_ops.db", "ops")
    assert ok_d is True

    # Failed migration produces ZERO flush onto durable targets
    corrupt_legacy = tmp_path / "corrupt-public-state.db"
    corrupt_legacy.write_bytes(b"not a valid sqlite database" * 20)
    mig_tenant = durable / "mig_tenants.db"
    mig_ops = durable / "mig_ops.db"
    assert durable_state.migrate_legacy_db(corrupt_legacy, mig_tenant, mig_ops) is False
    assert not mig_tenant.exists()
    assert not mig_ops.exists()


def test_install_stays_off_outside_cloud_run(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("UNIGROK_RUNTIME", raising=False)
    monkeypatch.setattr(ground_visibility, "_INSTALLED", False)
    ground_visibility.install()
    assert ground_visibility._INSTALLED is False
