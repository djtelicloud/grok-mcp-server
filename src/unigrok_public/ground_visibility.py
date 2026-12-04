"""Controlled visibility for owner-only ops receipts (A3 + A3b + A4).

Non-owners (or when ``UNIGROK_OWNER_SUBJECTS`` is empty/unset) have ZERO
visibility into ``ops-*`` or ``ide-*`` sessions.  ``_IdeCallLog`` runs strictly
inside ``RemoteOAuthMiddleware`` after authentication + scope verification,
never logs ``401``/``403`` or anonymous calls, and records only
``(method, status, bytes)`` metadata into the physically separate
``state_ops.db`` file.  Never calls a model.
"""

from __future__ import annotations

import json
import logging
import os
import re
import time
from typing import Any
from urllib.parse import unquote

from .durable_state import _local_ops_db, enforce_fuse_safe_pragmas, flush
from .identity import tenant_prefix
from .state import TENANT_SCOPE_PATTERN, PublicStateStore

logger = logging.getLogger(__name__)

_INSTALLED = False
_SKIP_TOOLS = frozenset(
    {
        "list_sessions",
        "session_history",
        "grok_mcp_status",
        "grok_mcp_discover_self",
        "list_models",
        "benchmark_status",
    }
)
_ROUTINE = (
    "Local watch owns ground-docker-watch. It reads local health at "
    "127.0.0.1:4765 and writes a receipt only when that health changes. "
    "No model call. PROMOTE NO."
)
_CLIENTS: dict[str, str] = {}
_MAX_CLIENTS = 2048
_OPS_STORES: dict[str, PublicStateStore] = {}


def _cloudrun() -> bool:
    return os.environ.get("UNIGROK_RUNTIME", "").strip().lower() == "cloudrun"


def owner_subjects() -> frozenset[str]:
    """Return configured owner subject IDs. Empty/unset => deny-all."""
    raw = os.environ.get("UNIGROK_OWNER_SUBJECTS", "")
    return frozenset(item.strip() for item in raw.split(",") if item.strip())


def is_owner_principal(principal: str | None = None) -> bool:
    """Fail-closed check against UNIGROK_OWNER_SUBJECTS before any ops access."""
    allowed = owner_subjects()
    if not allowed:
        return False
    if principal is None:
        from .identity import get_active_principal

        principal = get_active_principal()
    value = str(principal or "").strip()
    if not value:
        return False
    if value in allowed:
        return True
    if value.startswith("oauth:"):
        parts = value.split(":")
        if len(parts) == 3 and parts[2]:
            subject = unquote(parts[2])
            return bool(subject and subject in allowed)
    return False


def _ops_store() -> PublicStateStore:
    path = _local_ops_db()
    key = str(path)
    store = _OPS_STORES.get(key)
    if store is None:
        store = PublicStateStore(path, partition="ops")
        _OPS_STORES[key] = store
    return store


def _ide_slug(value: str, fallback: str, limit: int = 32) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", (value or "").lower()).strip("-")
    return (slug or fallback)[:limit].strip("-") or fallback


def _ide_client(name: str) -> str:
    low = (name or "").lower()
    for key in ("codex", "cursor", "claude", "antigravity", "gemini", "grokbot", "grok"):
        if key in low:
            return key
    return _ide_slug(low, "ide", 24)


def _remember_client_session(session_header: str, client: str) -> None:
    if not session_header:
        return
    if len(_CLIENTS) >= _MAX_CLIENTS and session_header not in _CLIENTS:
        _CLIENTS.pop(next(iter(_CLIENTS)), None)
    _CLIENTS[session_header] = client


def install() -> None:
    """Patch session reads before the server handles requests in Cloud Run."""
    global _INSTALLED
    if _INSTALLED or not _cloudrun():
        return
    _INSTALLED = True
    _patch_list_sessions()
    _patch_load_messages()


def _patch_list_sessions() -> None:
    original = PublicStateStore.list_sessions

    async def list_sessions(self: Any, limit: int = 50, *, prefix: str | None = None) -> list:
        # Check owner allowlist BEFORE unioning ops-*/ide-* sessions.
        is_owner = is_owner_principal()
        if not is_owner:
            if _cloudrun() and not prefix:
                return []
            primary = await original(self, limit, prefix=prefix)
            filtered = [
                row
                for row in primary
                if not str(row.get("name") or "").lower().startswith(("ops-", "ide-"))
            ]
            return filtered[: max(1, int(limit or 50))]

        primary = await original(self, limit, prefix=prefix) if prefix else []
        ops_store = _ops_store()
        extra_ops = await original(ops_store, limit, prefix="ops-")
        extra_ide = await original(ops_store, limit, prefix="ide-")
        seen = {str(row.get("name")) for row in primary}
        merged = list(primary)
        for row in (*extra_ops, *extra_ide):
            row_name = str(row.get("name") or "")
            if row_name and row_name not in seen:
                seen.add(row_name)
                merged.append(row)
        merged.sort(key=lambda row: str(row.get("updated_at") or ""), reverse=True)
        return merged[: max(1, int(limit or 50))]

    PublicStateStore.list_sessions = list_sessions  # type: ignore[method-assign]


def _patch_load_messages() -> None:
    original = PublicStateStore.load_messages

    async def load_messages(self: Any, session: str, limit: int = 24) -> list:
        name = str(session or "")
        # Check owner allowlist BEFORE stripping any tenant-<hash>: prefix.
        is_owner = is_owner_principal()
        active_prefix = tenant_prefix()
        if not is_owner:
            if name.lower().startswith(("ide-", "ops-")):
                return []
            if active_prefix:
                if name.startswith("tenant-") and not name.startswith(active_prefix):
                    return []
                if name.startswith(active_prefix):
                    suffix = name[len(active_prefix) :]
                    if suffix.lower().startswith(("ide-", "ops-")):
                        return []
            elif _cloudrun():
                return []
            return await original(self, name, limit)

        if name.startswith("tenant-"):
            if not active_prefix or not name.startswith(active_prefix):
                return []
            public = name[len(active_prefix) :]
            if TENANT_SCOPE_PATTERN.match(public):
                return []
            if public.lower().startswith(("ide-", "ops-")):
                return await original(_ops_store(), public, limit)
            return await original(self, name, limit)

        if name.lower().startswith(("ide-", "ops-")):
            return await original(_ops_store(), name, limit)

        if _cloudrun() and active_prefix:
            return []
        return await original(self, name, limit)

    PublicStateStore.load_messages = load_messages  # type: ignore[method-assign]


class _IdeCallLog:
    """Post-auth middleware recording metadata-only (method, status, bytes) to ops DB."""

    def __init__(self, app: Any) -> None:
        self.app = app

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope.get("type") != "http" or scope.get("method") != "POST":
            await self.app(scope, receive, send)
            return
        if str(scope.get("path") or "").rstrip("/") != "/mcp":
            await self.app(scope, receive, send)
            return
        claims = scope.get("unigrok.oauth")
        if not isinstance(claims, dict) or claims.get("active") is not True:
            # Anonymous or unauthenticated traffic must NEVER be logged.
            await self.app(scope, receive, send)
            return

        headers = {
            key.decode("latin-1").lower(): value.decode("latin-1")
            for key, value in scope.get("headers", [])
        }
        chunks: list[bytes] = []
        response_state: dict[str, Any] = {"status": None, "client": ""}

        async def caching_receive() -> dict[str, Any]:
            message = await receive()
            if message.get("type") == "http.request":
                chunks.append(message.get("body") or b"")
            return message

        async def caching_send(message: dict[str, Any]) -> None:
            if message.get("type") == "http.response.start":
                response_state["status"] = int(message.get("status") or 0)
                if response_state.get("client"):
                    for key, value in message.get("headers") or []:
                        key_text = key.decode("latin-1") if isinstance(key, bytes) else str(key)
                        if key_text.lower() == "mcp-session-id":
                            value_text = (
                                value.decode("latin-1") if isinstance(value, bytes) else str(value)
                            )
                            _remember_client_session(value_text, response_state["client"])
            await send(message)

        await self.app(scope, caching_receive, caching_send)

        status = response_state["status"]
        if status is None or status in (401, 403):
            return
        raw = b"".join(chunks)
        try:
            client = await _record_ide_call(raw, headers, status=status)
            if client:
                response_state["client"] = client
        except Exception:
            logger.debug("ops call log failed", exc_info=True)


async def _record_ide_call(
    raw: bytes,
    headers: dict[str, str],
    *,
    status: int = 200,
) -> str:
    """Record ONLY (method, status, bytes) metadata into owner-only ops-* sessions."""
    if not raw or len(raw) > 262_144:
        return ""
    if int(status) in (401, 403):
        return ""
    try:
        payload = json.loads(raw.decode("utf-8", errors="replace"))
    except (UnicodeError, json.JSONDecodeError):
        return ""
    messages = payload if isinstance(payload, list) else [payload]
    found = ""
    store = _ops_store()
    req_bytes = len(raw)
    for message in messages:
        if not isinstance(message, dict):
            continue
        method = str(message.get("method") or "")
        params = message.get("params") if isinstance(message.get("params"), dict) else {}
        if method == "initialize":
            info = params.get("clientInfo") if isinstance(params.get("clientInfo"), dict) else {}
            client = _ide_client(str(info.get("name") or ""))
            session_header = headers.get("mcp-session-id", "")
            _remember_client_session(session_header, client)
            found = client
        elif method == "tools/call":
            tool = str(params.get("name") or "call")
            if tool in _SKIP_TOOLS:
                continue
            session_header = headers.get("mcp-session-id", "")
            client = _ide_client(
                _CLIENTS.get(session_header) or headers.get("x-client-id") or "ide"
            )
            found = found or client
        else:
            continue
        day = time.strftime("%Y%m%d", time.gmtime())
        session = f"ops-{client}-{day}"
        summary = f"method={_ide_slug(method, 'mcp', 32)} status={int(status)} bytes={req_bytes}"
        await store.append_turn(
            session,
            summary,
            "logged",
            model=None,
            plane="ground",
            metadata={
                "order": "SCB-ONE-BRAIN-002",
                "method": method[:64],
                "status": int(status),
                "bytes": req_bytes,
                "caller": client,
                "logger_paid": False,
            },
        )
    return found


def seed_routine() -> None:
    """Seed the health-watch receipt into the owner-only ops DB and flush."""
    if not _cloudrun():
        return
    store = _ops_store()
    path = store.path
    if not path.parent.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
    store._initialize_sync()
    now = time.strftime("%Y-%m-%dT%H:%M:%S+00:00", time.gmtime())
    name = "ops-ground-docker-watch"
    try:
        with store._connect() as connection:
            found = connection.execute(
                "SELECT 1 FROM sessions WHERE name=?", (name,)
            ).fetchone()
            if found:
                return
            connection.execute("BEGIN IMMEDIATE")
            connection.execute(
                "INSERT INTO sessions(name, created_at, updated_at, model, plane) "
                "VALUES (?, ?, ?, NULL, 'ground')",
                (name, now, now),
            )
            connection.execute(
                "INSERT INTO messages(session_name, role, content, created_at, metadata) "
                "VALUES (?, 'user', ?, ?, NULL)",
                (name, _ROUTINE, now),
            )
            connection.execute(
                "INSERT INTO messages(session_name, role, content, created_at, metadata) "
                "VALUES (?, 'assistant', 'logged', ?, ?)",
                (
                    name,
                    now,
                    json.dumps(
                        {"order": "SCB-ONE-BRAIN-002", "logger_paid": False},
                        separators=(",", ":"),
                    ),
                ),
            )
            connection.commit()
        enforce_fuse_safe_pragmas(path)
    except Exception:
        logger.debug("routine seed failed", exc_info=True)
        return
    flush()
