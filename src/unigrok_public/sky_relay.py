"""Hosted execution asks a configured Sky relay before spending xAI."""

from __future__ import annotations

import asyncio
import ipaddress
import json
import math
import os
import re
import time
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any, Literal
from urllib.parse import urlsplit

import httpx

from .state import redact_secrets

_URL_ENV = "UNIGROK_RELAY_URL"
_CONNECT_TIMEOUT_SECONDS = 3.0
_READ_TIMEOUT_SECONDS = 25.0
_DEADLINE_SECONDS = 40.0
_MAX_POLLS = 6
_MAX_TEXT = 100_000
_MAX_ID_CHARS = 256
_MAX_REPORTED_COST_USD = 1_000_000.0
_MAX_LEDGER_CURSOR = 1_000_000_000
_COST_ACCOUNTING_MODE = "cumulative_job_snapshot"

_POLLABLE_NONTERMINAL_STATUSES: frozenset[str] = frozenset(
    {"pending", "running", "verifying", "queued"}
)
_WAIT_NONTERMINAL_STATUSES: frozenset[str] = frozenset(
    {"needs_continuation", "waiting_event", "waiting_timer", "dormant"}
)
_TRUTHFUL_TERMINAL_STATUSES: frozenset[str] = frozenset(
    {"escalated", "cancelled", "budget_exhausted", "error", "failed", "lost"}
)
_SUPPORTED_COMPLETE_STOPS: frozenset[str] = frozenset({"stop", "endturn"})
_COMPLETE_LIKE_STOPS: frozenset[str] = frozenset({"stop", "endturn"})

_ZERO_COST_BILLING_CLASSES: frozenset[str] = frozenset(
    {"free", "local", "free_local", "subscription", "flat_rate", "zero_cost", "relay"}
)
_METERED_BILLING_CLASSES: frozenset[str] = frozenset(
    {"metered_api", "metered", "api", "paid"}
)
_ALLOWED_BILLING_CLASSES: frozenset[str] = (
    _ZERO_COST_BILLING_CLASSES | _METERED_BILLING_CLASSES | frozenset({"unknown"})
)
_SUPPORTED_MCP_PROTOCOL_VERSIONS: frozenset[str] = frozenset(
    {"2025-03-26", "2025-06-18", "2024-11-05"}
)
_CRITICAL_ENVELOPE_KEYS: frozenset[str] = frozenset(
    {
        "status",
        "stop_reason",
        "job_id",
        "session_id",
        "mcp_session_id",
        "session",
        "continue_token",
        "text",
        "model",
        "cost_usd",
        "billing_class",
        "plane",
        "resolved_plane",
        "effective_plane",
        "route",
        "orchestration",
        "mission",
        "autonomy",
        "reattach",
        "input_tokens",
        "output_tokens",
        "total_tokens",
    }
)
_LOCAL_PLANES: frozenset[str] = frozenset({"local", "free_local", "offline_local"})
_METERED_PLANES: frozenset[str] = frozenset({"api", "xai_api_key", "metered_api"})
_CLI_PLANES: frozenset[str] = frozenset({"cli", "grok_build", "build"})
_RELAY_PLANES: frozenset[str] = frozenset({"sky_relay", "relay"})
_USAGE_INT_FIELDS: tuple[str, ...] = ("input_tokens", "output_tokens", "total_tokens")

_SAFE_ID_RE = re.compile(r"^[A-Za-z0-9._:@/-]+$")
_SAFE_TOKEN_RE = re.compile(r"^[A-Za-z0-9._~:/+-]+$")
_SAFE_MODEL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}$")
_SAFE_LABEL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/-]{0,63}$")
_SAFE_HASH_RE = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")
_EXTRA_SECRET_RE = re.compile(
    r"(?i)(?:\bAKIA[0-9A-Z]{16}\b"
    r"|\b(?:xai|sk|gh[opusr]|glpat|xox[baprs])[-_][A-Za-z0-9_-]{8,}\b"
    r"|\bBearer\s+\S+"
    r"|-----BEGIN\s+[A-Z0-9 ]*PRIVATE KEY-----"
    r"|\b(?:api[_-]?key|access[_-]?token|secret[_-]?key|password|authorization)\s*[:=]\s*\S+)"
)

OutcomeKind = Literal[
    "complete",
    "pollable",
    "continue",
    "nonterminal",
    "terminal",
    "error",
    "malformed",
]


@dataclass(frozen=True)
class RelayOutcome:
    """Typed classification of a single Sky relay MCP tool response."""

    kind: OutcomeKind
    status: str
    text: str | None
    job_id: str | None
    session_id: str | None
    session: str | None
    continue_token: str | None
    stop_reason: str
    receipt: dict[str, Any] = field(default_factory=dict)
    envelope: dict[str, Any] = field(default_factory=dict)
    error_reason: str | None = None

    @property
    def is_complete(self) -> bool:
        return self.kind == "complete" and self.status == "complete" and bool(self.text)

    @property
    def pollable(self) -> bool:
        return self.kind == "pollable" and bool(self.job_id)


def relay_url() -> str | None:
    """HTTPS Sky relay, or None when unset or not a public host."""
    raw = os.environ.get(_URL_ENV, "").strip()
    if not raw or len(raw) > 500:
        return None
    parts = urlsplit(raw)
    host = parts.hostname
    if (
        parts.scheme != "https"
        or not host
        or parts.username
        or parts.password
        or parts.query
        or parts.fragment
    ):
        return None
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        address = None
    if address is not None and (
        address.is_private
        or address.is_loopback
        or address.is_link_local
        or address.is_reserved
        or address.is_multicast
        or address.is_unspecified
    ):
        return None
    return raw


def _contains_secret(value: str) -> bool:
    return redact_secrets(value) != value or bool(_EXTRA_SECRET_RE.search(value))


def _redact(value: Any, *, limit: int = 1000) -> str:
    text = redact_secrets(str(value or ""))
    text = _EXTRA_SECRET_RE.sub("[REDACTED]", text)
    return text.strip()[:limit]


def _normalize_stop(value: Any) -> str:
    return re.sub(r"[^a-z0-9]+", "", str(value or "").casefold())


def _nonstop_reason(raw: Any, *, default: str) -> str:
    if isinstance(raw, str):
        cleaned = raw.strip()
        if (
            cleaned
            and len(cleaned) <= 64
            and _SAFE_LABEL_RE.fullmatch(cleaned)
            and not _contains_secret(cleaned)
            and _normalize_stop(cleaned) not in _COMPLETE_LIKE_STOPS
        ):
            return cleaned
    return default


def _clean_text(value: Any, *, limit: int = _MAX_TEXT) -> str | None:
    if not isinstance(value, str):
        return None
    cleaned = _redact(value, limit=limit)
    return cleaned or None


def _default_receipt() -> dict[str, Any]:
    return {
        "model": None,
        "cost_usd": None,
        "cost_reported": False,
        "billing_class": "unknown",
        "upstream_plane": None,
        "upstream_route": None,
    }


def _validate_exact_str(
    raw: Any,
    *,
    pattern: re.Pattern[str],
    max_len: int,
) -> tuple[bool, str | None]:
    """Validate an exact bounded non-secret string without truncating it."""
    if not isinstance(raw, str):
        return False, None
    cleaned = raw.strip()
    if not cleaned or len(cleaned) > max_len:
        return False, None
    if not pattern.fullmatch(cleaned) or _contains_secret(cleaned):
        return False, None
    return True, cleaned


def _validate_optional_str_id(
    body: dict[str, Any],
    key: str,
    *,
    allow_none: bool = False,
    pattern: re.Pattern[str] = _SAFE_ID_RE,
    max_len: int = _MAX_ID_CHARS,
) -> tuple[bool, str | None]:
    """Validate an optional identifier key strictly; never truncate."""
    if key not in body:
        return True, None
    raw = body[key]
    if raw is None:
        return (True, None) if allow_none else (False, None)
    return _validate_exact_str(raw, pattern=pattern, max_len=max_len)


def _canonical_plane(value: str) -> str:
    norm = value.strip().casefold()
    if norm in _METERED_PLANES:
        return "api"
    if norm in _CLI_PLANES:
        return "cli"
    if norm in _LOCAL_PLANES:
        return "local"
    if norm in _RELAY_PLANES:
        return "sky_relay"
    return norm


def _strict_json_equal(a: Any, b: Any) -> bool:
    """Compare JSON values requiring strict type equality (bool != int, None != str)."""
    if isinstance(a, bool) or isinstance(b, bool):
        return type(a) is type(b) and a == b
    if a is None or b is None:
        return a is b
    if isinstance(a, dict) and isinstance(b, dict):
        return set(a) == set(b) and all(_strict_json_equal(a[k], b[k]) for k in a)
    if isinstance(a, list) and isinstance(b, list):
        return len(a) == len(b) and all(
            _strict_json_equal(x, y) for x, y in zip(a, b, strict=True)
        )
    if isinstance(a, (int, float)) and isinstance(b, (int, float)):
        if type(a) is type(b):
            return bool(a == b)
        try:
            fa = float(a)
            fb = float(b)
        except (OverflowError, ValueError, TypeError):
            return False
        return math.isfinite(fa) and math.isfinite(fb) and fa == fb
    return type(a) is type(b) and bool(a == b)


def _extract_receipt(body: dict[str, Any]) -> tuple[dict[str, Any], str | None]:
    """Extract and cross-check observed relay receipt fields without overflow or leaks."""
    receipt = _default_receipt()

    # 1. Model (optional, bounded, non-secret).
    if "model" in body and body["model"] is not None:
        ok, model = _validate_exact_str(
            body["model"], pattern=_SAFE_MODEL_RE, max_len=128
        )
        if not ok:
            return _default_receipt(), "invalid_model"
        receipt["model"] = model

    # 2. Cost (optional, bounded finite float, safe against int->float OverflowError).
    cost_usd: float | None = None
    cost_reported = False
    if "cost_usd" in body and body["cost_usd"] is not None:
        raw_cost = body["cost_usd"]
        if isinstance(raw_cost, bool) or not isinstance(raw_cost, (int, float)):
            return _default_receipt(), "invalid_cost_usd"
        try:
            cost_val = float(raw_cost)
        except (OverflowError, ValueError, TypeError):
            return _default_receipt(), "invalid_cost_usd"
        if (
            not math.isfinite(cost_val)
            or cost_val < 0.0
            or cost_val > _MAX_REPORTED_COST_USD
        ):
            return _default_receipt(), "invalid_cost_usd"
        cost_usd = cost_val
        cost_reported = True
    receipt["cost_usd"] = cost_usd
    receipt["cost_reported"] = cost_reported

    # 3. Plane fields (optional, non-secret, coherent across plane/resolved/effective).
    plane_values: dict[str, str] = {}
    for key in ("resolved_plane", "effective_plane", "plane"):
        if key in body and body[key] is not None:
            ok, val = _validate_exact_str(body[key], pattern=_SAFE_LABEL_RE, max_len=64)
            if not ok or val is None:
                return _default_receipt(), f"invalid_{key}"
            plane_values[key] = val.casefold()
    canonical_planes = {_canonical_plane(v) for v in plane_values.values()}
    if len(canonical_planes) > 1:
        return _default_receipt(), "contradictory_plane_fields"
    canon_plane = next(iter(canonical_planes)) if canonical_planes else None
    upstream_plane = (
        plane_values.get("resolved_plane")
        or plane_values.get("effective_plane")
        or plane_values.get("plane")
    )
    receipt["upstream_plane"] = upstream_plane

    # 4. Route (optional, non-secret, consistent between orchestration.route and route).
    orch_route: str | None = None
    orch = body.get("orchestration")
    if orch is not None:
        if not isinstance(orch, dict):
            return _default_receipt(), "invalid_orchestration"
        if "route" in orch and orch["route"] is not None:
            ok, val = _validate_exact_str(
                orch["route"], pattern=_SAFE_LABEL_RE, max_len=64
            )
            if not ok:
                return _default_receipt(), "invalid_route"
            orch_route = val
    top_route: str | None = None
    if "route" in body and body["route"] is not None:
        ok, val = _validate_exact_str(body["route"], pattern=_SAFE_LABEL_RE, max_len=64)
        if not ok:
            return _default_receipt(), "invalid_route"
        top_route = val
    if orch_route is not None and top_route is not None and orch_route != top_route:
        return _default_receipt(), "contradictory_route_fields"
    receipt["upstream_route"] = orch_route or top_route

    # 5. Billing class (optional, allowlisted, cross-checked against cost and plane).
    explicit_billing: str | None = None
    if "billing_class" in body and body["billing_class"] is not None:
        ok, raw_bc = _validate_exact_str(
            body["billing_class"], pattern=_SAFE_LABEL_RE, max_len=64
        )
        if not ok or raw_bc is None:
            return _default_receipt(), "invalid_billing_class"
        normalized_bc = raw_bc.casefold()
        if normalized_bc not in _ALLOWED_BILLING_CLASSES:
            return _default_receipt(), "invalid_billing_class"
        explicit_billing = normalized_bc

    if explicit_billing is not None:
        billing_class = explicit_billing
    elif cost_reported and cost_usd is not None and cost_usd > 0.0:
        billing_class = "metered_api"
    elif canon_plane == "api":
        billing_class = "metered_api"
    elif cost_reported and cost_usd == 0.0:
        billing_class = "relay"
    else:
        billing_class = "unknown"

    # Cross-check billing_class / canonical plane / cost_usd contradictions.
    if cost_reported and cost_usd is not None and cost_usd > 0.0:
        if billing_class in _ZERO_COST_BILLING_CLASSES:
            return _default_receipt(), "contradictory_billing_and_cost"
        if canon_plane == "local":
            return _default_receipt(), "contradictory_plane_and_cost"
    if canon_plane == "api" and billing_class in _ZERO_COST_BILLING_CLASSES:
        return _default_receipt(), "contradictory_billing_and_plane"
    if canon_plane == "local" and billing_class in _METERED_BILLING_CLASSES:
        return _default_receipt(), "contradictory_billing_and_plane"
    if canon_plane == "cli" and billing_class in {"local", "free_local"}:
        return _default_receipt(), "contradictory_billing_and_plane"

    receipt["billing_class"] = billing_class

    # 6. Bounded non-negative integer usage tokens.
    for key in _USAGE_INT_FIELDS:
        if key in body and body[key] is not None:
            val = body[key]
            if isinstance(val, bool) or not isinstance(val, int) or val < 0 or val > 10**12:
                return _default_receipt(), f"invalid_{key}"
            receipt[key] = val

    return receipt, None


def _extract_safe_scalars(body: dict[str, Any]) -> dict[str, Any]:
    """Allowlist only bounded, non-secret scalar fields; never propagate raw dicts."""
    preserved: dict[str, Any] = {}
    cursor = body.get("ledger_cursor")
    if (
        isinstance(cursor, int)
        and not isinstance(cursor, bool)
        and 0 <= cursor <= _MAX_LEDGER_CURSOR
    ):
        preserved["ledger_cursor"] = cursor
    acc = body.get("acceptance_hash")
    if acc is not None:
        ok, safe_acc = _validate_exact_str(acc, pattern=_SAFE_HASH_RE, max_len=128)
        if ok and safe_acc is not None:
            preserved["acceptance_hash"] = safe_acc
    err_type = body.get("error_type")
    if err_type is not None:
        ok, safe_err = _validate_exact_str(err_type, pattern=_SAFE_LABEL_RE, max_len=64)
        if ok and safe_err is not None:
            preserved["error_type"] = safe_err
    status_text = _clean_text(body.get("status_text"), limit=2000)
    if status_text:
        preserved["status_text"] = status_text
    return preserved


def _check_nested_status_contradictions(body: dict[str, Any], status: str) -> str | None:
    """Detect contradictions between top-level status and nested mission/autonomy hints."""
    mission = body.get("mission")
    if mission is not None:
        if not isinstance(mission, dict):
            return "invalid_mission_metadata"
        m_status = mission.get("status")
        if isinstance(m_status, str) and m_status.strip():
            m_norm = m_status.strip().casefold()
            if status == "complete" and m_norm != "complete":
                return "contradictory_mission_status"
            if status in _TRUTHFUL_TERMINAL_STATUSES and m_norm == "complete":
                return "contradictory_mission_status"
        if "committed" in mission and mission["committed"] is not None:
            if not isinstance(mission["committed"], bool):
                return "invalid_mission_committed_type"
            if status == "complete" and mission["committed"] is False:
                return "contradictory_mission_committed"

    autonomy = body.get("autonomy")
    if autonomy is not None:
        if not isinstance(autonomy, dict):
            return "invalid_autonomy_metadata"
        if "committed" in autonomy and autonomy["committed"] is not None:
            if not isinstance(autonomy["committed"], bool):
                return "invalid_autonomy_committed_type"
            if status == "complete" and autonomy["committed"] is False:
                return "contradictory_autonomy_committed"
        a_status = autonomy.get("status")
        if isinstance(a_status, str) and a_status.strip():
            a_norm = a_status.strip().casefold()
            if status == "complete" and a_norm not in {"complete", "committed"}:
                return "contradictory_autonomy_status"

    return None


def _content_text_from_result(result: dict[str, Any]) -> tuple[bool, str | None]:
    if "content" not in result or result["content"] is None:
        return True, None
    content = result["content"]
    if not isinstance(content, list):
        return False, None
    chunks: list[str] = []
    for item in content:
        if not isinstance(item, dict):
            return False, None
        item_type = item.get("type")
        if item_type is not None and str(item_type) != "text":
            continue
        text = item.get("text")
        if text is None:
            continue
        if not isinstance(text, str):
            return False, None
        stripped = text.strip()
        if stripped:
            chunks.append(stripped)
    if not chunks:
        return True, None
    return True, "\n".join(chunks)[:_MAX_TEXT]


def _malformed(
    reason: str,
    *,
    stop_reason: str = "relay_malformed_response",
    text: str | None = None,
    job_id: str | None = None,
    session_id: str | None = None,
    session: str | None = None,
    receipt: dict[str, Any] | None = None,
) -> RelayOutcome:
    safe_reason = _redact(reason, limit=120)
    safe_text = _redact(
        text or f"Sky relay returned a malformed or invalid response ({safe_reason}).",
        limit=1000,
    )
    return RelayOutcome(
        kind="malformed",
        status="error",
        text=safe_text,
        job_id=job_id,
        session_id=session_id,
        session=session,
        continue_token=None,
        stop_reason=stop_reason,
        receipt=receipt if receipt is not None else _default_receipt(),
        envelope={},
        error_reason=safe_reason,
    )


def _extract_envelope(
    payload: Any,
    *,
    require_jsonrpc: bool = False,
) -> tuple[dict[str, Any] | None, RelayOutcome | None]:
    """Extract a validated structured envelope dict or return a fail-closed outcome."""
    if not isinstance(payload, dict):
        return None, _malformed("non_dict_payload")

    if payload.get("error"):
        err = payload["error"]
        msg = (
            _clean_text(err.get("message"), limit=1000)
            if isinstance(err, dict)
            else _clean_text(str(err), limit=1000)
        )
        return None, RelayOutcome(
            kind="error",
            status="error",
            text=msg or "Sky relay returned a JSON-RPC error.",
            job_id=None,
            session_id=None,
            session=None,
            continue_token=None,
            stop_reason="relay_rpc_error",
            receipt=_default_receipt(),
            envelope={},
            error_reason="rpc_error",
        )

    if payload.get("isError") is True:
        msg = _clean_text(payload.get("text"), limit=1000)
        return None, RelayOutcome(
            kind="error",
            status="error",
            text=msg or "Sky relay reported a tool error.",
            job_id=None,
            session_id=None,
            session=None,
            continue_token=None,
            stop_reason="relay_tool_error",
            receipt=_default_receipt(),
            envelope={},
            error_reason="tool_error",
        )

    if "result" in payload:
        if require_jsonrpc and payload.get("jsonrpc") != "2.0":
            return None, _malformed("missing_jsonrpc_version")
        result = payload.get("result")
        if not isinstance(result, dict):
            return None, _malformed("non_dict_result")
        content_ok, content_text = _content_text_from_result(result)
        if result.get("isError") is True:
            msg = _clean_text(content_text, limit=1000)
            if not msg and isinstance(result.get("structuredContent"), dict):
                msg = _clean_text(result["structuredContent"].get("text"), limit=1000)
            return None, RelayOutcome(
                kind="error",
                status="error",
                text=msg or "Sky relay reported a tool error.",
                job_id=None,
                session_id=None,
                session=None,
                continue_token=None,
                stop_reason="relay_tool_error",
                receipt=_default_receipt(),
                envelope={},
                error_reason="tool_error",
            )
        if not content_ok:
            return None, _malformed("invalid_content_list")

        structured = result.get("structuredContent")
        if (
            "structuredContent" in result
            and structured is not None
            and not isinstance(structured, dict)
        ):
            return None, _malformed("invalid_structured_content")

        content_dict: dict[str, Any] | None = None
        if content_text is not None:
            try:
                parsed = json.loads(content_text)
            except json.JSONDecodeError:
                parsed = None
            if isinstance(parsed, dict):
                content_dict = parsed
            elif isinstance(structured, dict):
                structured_text = structured.get("text")
                if (
                    isinstance(structured.get("status"), str)
                    and isinstance(structured_text, str)
                    and content_text == structured_text.strip()
                ):
                    return structured, None
                return None, _malformed("contradictory_content_and_structured")
            else:
                return None, _malformed("non_object_content")

        if content_dict is not None and isinstance(structured, dict):
            # Require strict presence and type+value equality across representations.
            for key in sorted(set(content_dict) & set(structured)):
                if not _strict_json_equal(content_dict[key], structured[key]):
                    safe_key = (
                        key if _SAFE_LABEL_RE.fullmatch(key) else "field"
                    )
                    return None, _malformed(f"contradictory_structured_field:{safe_key}")
            for key in sorted(_CRITICAL_ENVELOPE_KEYS):
                in_c = key in content_dict
                in_s = key in structured
                if in_c != in_s:
                    present_val = content_dict[key] if in_c else structured[key]
                    if present_val is not None:
                        return None, _malformed(
                            f"contradictory_structured_presence:{key}"
                        )
            return {**content_dict, **structured}, None
        if isinstance(structured, dict):
            return structured, None
        if content_dict is not None:
            return content_dict, None
        return None, _malformed("empty_result_envelope")

    if require_jsonrpc or "jsonrpc" in payload:
        return None, _malformed("missing_jsonrpc_result")

    if "status" in payload:
        return payload, None

    direct_text = payload.get("text")
    if isinstance(direct_text, str) and direct_text.strip():
        try:
            parsed = json.loads(direct_text)
        except json.JSONDecodeError:
            return None, _malformed("non_json_text_payload")
        if isinstance(parsed, dict):
            return parsed, None
        return None, _malformed("non_object_text_payload")

    return None, _malformed("missing_envelope")


def _is_valid_jsonrpc_response(msg: Any, expected_rpc_id: int) -> bool:
    if not isinstance(msg, dict):
        return False
    if msg.get("jsonrpc") != "2.0":
        return False
    if "id" not in msg:
        return False
    msg_id = msg["id"]
    if type(msg_id) is not int or msg_id != expected_rpc_id:
        return False
    has_result = "result" in msg
    has_error = "error" in msg
    return has_result ^ has_error


def _payload_from_response(
    response: httpx.Response,
    *,
    expected_rpc_id: int | None = None,
) -> Any:
    raw = response.text or ""
    content_type = response.headers.get("content-type", "")
    if "text/event-stream" in content_type:
        blocks = re.split(r"\r?\n\r?\n", raw)
        messages: list[Any] = []
        for block in blocks:
            data_lines = [
                line[5:].lstrip(" ")
                for line in block.splitlines()
                if line.startswith("data:")
            ]
            if not data_lines:
                continue
            joined = "\n".join(data_lines).strip()
            if not joined:
                continue
            parsed = json.loads(joined)
            if (
                isinstance(parsed, dict)
                and "id" not in parsed
                and isinstance(parsed.get("method"), str)
            ):
                # Skip JSON-RPC server notifications (e.g. progress heartbeats).
                continue
            messages.append(parsed)
        if not messages:
            raise ValueError("empty SSE response from relay")
        if expected_rpc_id is not None:
            for msg in reversed(messages):
                if _is_valid_jsonrpc_response(msg, expected_rpc_id):
                    return msg
            raise ValueError("missing matching JSON-RPC 2.0 response in SSE stream")
        return messages[-1]
    if not raw.strip():
        raise ValueError("empty response body from relay")
    parsed = json.loads(raw)
    if expected_rpc_id is not None and not _is_valid_jsonrpc_response(
        parsed, expected_rpc_id
    ):
        raise ValueError("invalid or mismatched JSON-RPC 2.0 response")
    return parsed


def _validate_initialize_payload(payload: Any) -> bool:
    """Require a supported MCP protocolVersion, serverInfo name+version, and capabilities."""
    if not isinstance(payload, dict) or payload.get("error"):
        return False
    result = payload.get("result")
    if not isinstance(result, dict):
        return False
    raw_proto = result.get("protocolVersion")
    if not isinstance(raw_proto, str) or raw_proto.strip() not in _SUPPORTED_MCP_PROTOCOL_VERSIONS:
        return False
    server_info = result.get("serverInfo")
    if not isinstance(server_info, dict):
        return False
    name_ok, _ = _validate_exact_str(
        server_info.get("name"), pattern=_SAFE_MODEL_RE, max_len=128
    )
    ver_ok, _ = _validate_exact_str(
        server_info.get("version"), pattern=_SAFE_LABEL_RE, max_len=64
    )
    if not name_ok or not ver_ok:
        return False
    if "capabilities" not in result or not isinstance(result["capabilities"], dict):
        return False
    return True


def _interpret(
    payload: Any,
    *,
    expected_job_id: str | None = None,
    expected_session_id: str | None = None,
    expected_session: str | None = None,
    require_jsonrpc: bool = False,
) -> RelayOutcome:
    """Strictly classify a Sky relay payload; never promote non-complete states."""
    body, failure = _extract_envelope(payload, require_jsonrpc=require_jsonrpc)
    if failure is not None or body is None:
        return failure or _malformed("missing_envelope")

    receipt, receipt_error = _extract_receipt(body)
    metadata = _extract_safe_scalars(body)

    raw_status = body.get("status")
    if not isinstance(raw_status, str) or not raw_status.strip():
        return _malformed("missing_or_invalid_status")
    status = raw_status.strip().casefold()

    job_ok, job_id = _validate_optional_str_id(
        body,
        "job_id",
        allow_none=False,
    )
    if not job_ok:
        return _malformed(
            "invalid_job_id",
            text="Sky relay returned an invalid or out-of-bounds job_id; failing closed.",
        )

    sid_ok, env_sid = _validate_optional_str_id(body, "session_id", allow_none=True)
    mcp_sid_ok, env_mcp_sid = _validate_optional_str_id(
        body, "mcp_session_id", allow_none=True
    )
    if not sid_ok or not mcp_sid_ok:
        return _malformed(
            "invalid_session_id",
            text="Sky relay returned an invalid session_id; failing closed.",
            job_id=expected_job_id or job_id,
        )
    if env_sid is not None and env_mcp_sid is not None and env_sid != env_mcp_sid:
        return _malformed(
            "contradictory_session_id",
            stop_reason="relay_session_mismatch",
            text="Sky relay returned conflicting session identifiers; failing closed.",
            job_id=expected_job_id or job_id,
        )
    resolved_env_sid = env_sid or env_mcp_sid

    sess_ok, env_session = _validate_optional_str_id(body, "session", allow_none=True)
    if not sess_ok:
        return _malformed(
            "invalid_session",
            text="Sky relay returned an invalid session name; failing closed.",
            job_id=expected_job_id or job_id,
            session_id=resolved_env_sid,
        )

    if expected_job_id is not None and job_id != expected_job_id:
        return _malformed(
            "job_id_mismatch",
            stop_reason="relay_job_mismatch",
            text="Sky relay returned a mismatched job_id; refusing to accept output.",
            job_id=expected_job_id,
            session_id=resolved_env_sid or expected_session_id,
            session=env_session or expected_session,
        )

    if (
        expected_session_id is not None
        and resolved_env_sid is not None
        and resolved_env_sid != expected_session_id
    ):
        return _malformed(
            "session_id_mismatch",
            stop_reason="relay_session_mismatch",
            text=(
                "Sky relay returned a mismatched session_id; "
                "refusing to accept cross-session output."
            ),
            job_id=expected_job_id or job_id,
            session_id=expected_session_id,
            session=env_session or expected_session,
        )

    if expected_session is not None and env_session != expected_session:
        return _malformed(
            "session_mismatch",
            stop_reason="relay_session_mismatch",
            text=(
                "Sky relay returned a mismatched named session; "
                "refusing to accept cross-session output."
            ),
            job_id=expected_job_id or job_id,
            session_id=resolved_env_sid or expected_session_id,
            session=expected_session,
        )

    if receipt_error is not None:
        return _malformed(
            receipt_error,
            stop_reason="relay_invalid_receipt",
            text=(
                f"Sky relay returned an invalid or contradictory receipt ({receipt_error}); "
                "failing closed without retry."
            ),
            job_id=expected_job_id or job_id,
            session_id=resolved_env_sid or expected_session_id,
            session=env_session or expected_session,
            receipt=_default_receipt(),
        )

    nested_conflict = _check_nested_status_contradictions(body, status)
    if nested_conflict is not None:
        return _malformed(
            nested_conflict,
            stop_reason="relay_malformed_response",
            text=(
                f"Sky relay returned contradictory nested status metadata ({nested_conflict}); "
                "failing closed."
            ),
            job_id=expected_job_id or job_id,
            session_id=resolved_env_sid or expected_session_id,
            session=env_session or expected_session,
            receipt=receipt,
        )

    if status == "complete":
        has_top_token = "continue_token" in body and body["continue_token"] is not None and (
            not isinstance(body["continue_token"], str) or bool(body["continue_token"].strip())
        )
        raw_reattach = body.get("reattach")
        has_nested_token = (
            isinstance(raw_reattach, dict)
            and "continue_token" in raw_reattach
            and raw_reattach["continue_token"] is not None
            and (
                not isinstance(raw_reattach["continue_token"], str)
                or bool(raw_reattach["continue_token"].strip())
            )
        )
        if has_top_token or has_nested_token:
            return _malformed(
                "contradictory_complete_continue_token",
                stop_reason="relay_malformed_response",
                text=(
                    "Sky relay returned status=complete alongside a continue_token; "
                    "failing closed."
                ),
                job_id=job_id,
                session_id=resolved_env_sid,
                session=env_session,
                receipt=receipt,
            )
        done_text = _clean_text(body.get("text"))
        if not done_text:
            return _malformed(
                "empty_complete_text",
                job_id=job_id,
                session_id=resolved_env_sid,
                session=env_session,
                receipt=receipt,
            )
        raw_stop = body.get("stop_reason")
        if raw_stop is None or (isinstance(raw_stop, str) and not raw_stop.strip()):
            stop_reason = "stop"
        elif (
            isinstance(raw_stop, str)
            and _normalize_stop(raw_stop) in _SUPPORTED_COMPLETE_STOPS
            and len(raw_stop.strip()) <= 64
            and not _contains_secret(raw_stop.strip())
        ):
            stop_reason = raw_stop.strip()
        else:
            observed_stop = (
                _redact(raw_stop, limit=64) if isinstance(raw_stop, str) else "non_string"
            )
            bad_receipt = {**receipt, "observed_stop_reason": observed_stop}
            return _malformed(
                "unsupported_complete_stop_reason",
                stop_reason="relay_unsupported_stop_reason",
                text=(
                    "Sky relay returned status=complete with an unsupported or incomplete "
                    "stop_reason; failing closed."
                ),
                job_id=job_id,
                session_id=resolved_env_sid,
                session=env_session,
                receipt=bad_receipt,
            )
        return RelayOutcome(
            kind="complete",
            status="complete",
            text=done_text,
            job_id=job_id,
            session_id=resolved_env_sid,
            session=env_session,
            continue_token=None,
            stop_reason=stop_reason,
            receipt=receipt,
            envelope=metadata,
        )

    if status in _POLLABLE_NONTERMINAL_STATUSES:
        text = _clean_text(body.get("text")) or (
            f"Sky relay job {job_id or '(unassigned)'} is still {status}."
        )
        return RelayOutcome(
            kind="pollable",
            status=status,
            text=text,
            job_id=job_id,
            session_id=resolved_env_sid,
            session=env_session,
            continue_token=None,
            stop_reason=_nonstop_reason(body.get("stop_reason"), default="InProgress"),
            receipt=receipt,
            envelope=metadata,
        )

    if status == "continue":
        tok_ok, top_token = _validate_optional_str_id(
            body,
            "continue_token",
            allow_none=True,
            pattern=_SAFE_TOKEN_RE,
            max_len=_MAX_ID_CHARS,
        )
        reattach = body.get("reattach")
        reattach_token: str | None = None
        if reattach is not None:
            if not isinstance(reattach, dict):
                return _malformed(
                    "invalid_reattach_field",
                    stop_reason="relay_missing_continue_token",
                    job_id=job_id,
                    session_id=resolved_env_sid,
                    session=env_session,
                    receipt=receipt,
                )
            if "continue_token" in reattach:
                rt_ok, reattach_token = _validate_optional_str_id(
                    reattach,
                    "continue_token",
                    allow_none=True,
                    pattern=_SAFE_TOKEN_RE,
                    max_len=_MAX_ID_CHARS,
                )
                if not rt_ok:
                    return _malformed(
                        "invalid_continue_token",
                        stop_reason="relay_missing_continue_token",
                        job_id=job_id,
                        session_id=resolved_env_sid,
                        session=env_session,
                        receipt=receipt,
                    )
        if not tok_ok:
            return _malformed(
                "invalid_continue_token",
                stop_reason="relay_missing_continue_token",
                job_id=job_id,
                session_id=resolved_env_sid,
                session=env_session,
                receipt=receipt,
            )
        if top_token and reattach_token and top_token != reattach_token:
            return _malformed(
                "contradictory_continue_token",
                stop_reason="relay_malformed_response",
                text=(
                    "Sky relay returned conflicting continue_token values; "
                    "failing closed."
                ),
                job_id=job_id,
                session_id=resolved_env_sid,
                session=env_session,
                receipt=receipt,
            )
        token = top_token or reattach_token
        if not token:
            return _malformed(
                "missing_continue_token",
                stop_reason="relay_missing_continue_token",
                text=(
                    "Sky relay returned status=continue without a valid continue_token; "
                    "refusing to poll or resend."
                ),
                job_id=job_id,
                session_id=resolved_env_sid,
                session=env_session,
                receipt=receipt,
            )
        raw_text = _clean_text(body.get("text"))
        note = (
            "Remote relay continuation is not resumable through this public server's "
            "local agent(continue_token=...) authority."
        )
        text = f"{raw_text} ({note})" if raw_text else note
        return RelayOutcome(
            kind="continue",
            status="continue",
            text=text[:_MAX_TEXT],
            job_id=job_id,
            session_id=resolved_env_sid,
            session=env_session,
            continue_token=token,
            stop_reason=_nonstop_reason(body.get("stop_reason"), default="Continue"),
            receipt=receipt,
            envelope=metadata,
        )

    if status in _WAIT_NONTERMINAL_STATUSES:
        tok_ok, opt_token = _validate_optional_str_id(
            body,
            "continue_token",
            allow_none=True,
            pattern=_SAFE_TOKEN_RE,
            max_len=_MAX_ID_CHARS,
        )
        if not tok_ok:
            return _malformed(
                "invalid_continue_token",
                job_id=job_id,
                session_id=resolved_env_sid,
                session=env_session,
                receipt=receipt,
            )
        text = _clean_text(body.get("text")) or f"Sky relay returned nonterminal status {status}."
        return RelayOutcome(
            kind="nonterminal",
            status=status,
            text=text,
            job_id=job_id,
            session_id=resolved_env_sid,
            session=env_session,
            continue_token=opt_token,
            stop_reason=_nonstop_reason(body.get("stop_reason"), default=status),
            receipt=receipt,
            envelope=metadata,
        )

    if status in _TRUTHFUL_TERMINAL_STATUSES:
        default_stop = "Interrupted" if status == "lost" else status
        text = _clean_text(body.get("text")) or f"Sky relay stopped with status {status}."
        return RelayOutcome(
            kind="terminal",
            status=status,
            text=text,
            job_id=job_id,
            session_id=resolved_env_sid,
            session=env_session,
            continue_token=None,
            stop_reason=_nonstop_reason(body.get("stop_reason"), default=default_stop),
            receipt=receipt,
            envelope=metadata,
        )

    return _malformed(
        "unknown_status",
        stop_reason="relay_unknown_status",
        text="Sky relay returned an unrecognized status value; failing closed.",
        job_id=job_id,
        session_id=resolved_env_sid,
        session=env_session,
        receipt=receipt,
    )


_UNTRUSTED_RECEIPT_STOPS: frozenset[str] = frozenset(
    {
        "relay_job_mismatch",
        "relay_session_mismatch",
        "relay_invalid_receipt",
        "relay_rpc_error",
        "relay_tool_error",
    }
)


def _has_validated_snapshot_receipt(outcome: RelayOutcome) -> bool:
    if outcome.kind == "error" or outcome.stop_reason in _UNTRUSTED_RECEIPT_STOPS:
        return False
    receipt = outcome.receipt
    return bool(
        receipt.get("cost_reported")
        or receipt.get("billing_class") not in (None, "unknown")
        or receipt.get("upstream_plane")
        or receipt.get("model")
    )


@dataclass
class _RelayReceiptLedger:
    """Monotonic cumulative-snapshot receipt tracker across polls for one Sky job.

    Each valid same-session, same-job snapshot reports the cumulative job-to-date
    total (not an incremental per-poll delta), so repeated identical totals never
    double-count while missing, lower, contradictory, mismatched, or timed-out
    later snapshots never erase previously observed spend.
    """

    max_cost_usd: float | None = None
    ever_metered: bool = False
    observed_planes: list[str] = field(default_factory=list)
    observed_billing_classes: list[str] = field(default_factory=list)
    latest_model: str | None = None
    latest_plane: str | None = None
    latest_route: str | None = None
    latest_billing_class: str = "unknown"
    max_tokens: dict[str, int] = field(default_factory=dict)
    conflicts: list[str] = field(default_factory=list)
    cost_uncertain: bool = False
    cost_missing_on_final_snapshot: bool = False

    def _record_conflict(self, code: str, new_conflicts: list[str]) -> None:
        if code not in new_conflicts:
            new_conflicts.append(code)
        if code not in self.conflicts:
            self.conflicts.append(code)

    def observe_valid_snapshot(
        self,
        receipt: dict[str, Any],
        *,
        is_final: bool,
    ) -> list[str]:
        """Merge a validated same-job snapshot monotonically; return any new conflicts."""
        new_conflicts: list[str] = []
        in_cost = receipt.get("cost_usd")
        in_reported = bool(receipt.get("cost_reported")) and in_cost is not None
        in_billing = str(receipt.get("billing_class") or "unknown")
        in_plane_raw = receipt.get("upstream_plane")
        in_canon_plane = (
            _canonical_plane(in_plane_raw)
            if isinstance(in_plane_raw, str) and in_plane_raw
            else None
        )
        in_model = receipt.get("model")
        in_route = receipt.get("upstream_route")

        # 1. Cumulative cost monotonicity (never decrease or erase known spend).
        if in_reported and isinstance(in_cost, (int, float)):
            cost_val = float(in_cost)
            if self.max_cost_usd is not None and cost_val < self.max_cost_usd:
                self._record_conflict("cost_regression", new_conflicts)
                self.cost_uncertain = True
            else:
                self.max_cost_usd = cost_val
        else:
            self.cost_uncertain = True
            if self.max_cost_usd is not None and is_final:
                self.cost_missing_on_final_snapshot = True

        # 2. Billing & plane monotonicity (never regress metered spend to free/cli/local).
        in_is_metered = bool(
            (in_reported and isinstance(in_cost, (int, float)) and float(in_cost) > 0.0)
            or in_billing in _METERED_BILLING_CLASSES
            or in_canon_plane == "api"
        )
        prior_planes = list(self.observed_planes)
        if in_canon_plane is not None and in_canon_plane not in self.observed_planes:
            self.observed_planes.append(in_canon_plane)
        if in_billing != "unknown" and in_billing not in self.observed_billing_classes:
            self.observed_billing_classes.append(in_billing)

        if self.ever_metered:
            if in_billing in _ZERO_COST_BILLING_CLASSES:
                self._record_conflict("billing_regression", new_conflicts)
                self.cost_uncertain = True
            if in_canon_plane in {"cli", "local"}:
                self._record_conflict("plane_conflict", new_conflicts)
                self.cost_uncertain = True
        elif in_canon_plane is not None and prior_planes and in_canon_plane not in prior_planes:
            # Allow upward cli -> api failover; flag unexpected local transitions.
            if in_canon_plane == "local" or "local" in prior_planes:
                self._record_conflict("plane_conflict", new_conflicts)
                self.cost_uncertain = True

        self.ever_metered = self.ever_metered or in_is_metered
        if self.ever_metered:
            self.latest_billing_class = "metered_api"
        elif in_billing != "unknown":
            self.latest_billing_class = in_billing

        if not (self.ever_metered and in_canon_plane in {"cli", "local"}):
            if isinstance(in_plane_raw, str) and in_plane_raw:
                self.latest_plane = in_plane_raw
        if isinstance(in_model, str) and in_model:
            self.latest_model = in_model
        if isinstance(in_route, str) and in_route:
            self.latest_route = in_route

        # 3. Cumulative token monotonicity.
        for key in _USAGE_INT_FIELDS:
            if key in receipt and isinstance(receipt[key], int):
                val = int(receipt[key])
                if key in self.max_tokens and val < self.max_tokens[key]:
                    self._record_conflict(f"{key}_regression", new_conflicts)
                    self.cost_uncertain = True
                else:
                    self.max_tokens[key] = val

        if in_reported and not new_conflicts and not self.conflicts:
            if is_final:
                self.cost_uncertain = False
                self.cost_missing_on_final_snapshot = False
            else:
                self.cost_uncertain = True
        else:
            self.cost_uncertain = True

        return new_conflicts

    def mark_uncertain(self) -> None:
        self.cost_uncertain = True

    def to_receipt(self, *, observed_stop_reason: str | None = None) -> dict[str, Any]:
        out: dict[str, Any] = {
            "model": self.latest_model,
            "cost_usd": self.max_cost_usd,
            "observed_cost_lower_bound_usd": self.max_cost_usd,
            "cost_reported": self.max_cost_usd is not None,
            "cost_uncertain": self.cost_uncertain or (self.max_cost_usd is None),
            "cost_accounting_mode": _COST_ACCOUNTING_MODE,
            "cost_missing_on_final_snapshot": self.cost_missing_on_final_snapshot,
            "billing_class": self.latest_billing_class,
            "upstream_plane": self.latest_plane,
            "upstream_route": self.latest_route,
            "observed_planes": list(self.observed_planes),
            "observed_billing_classes": list(self.observed_billing_classes),
            "receipt_conflicts": list(self.conflicts),
        }
        for key, val in self.max_tokens.items():
            out[key] = val
        if observed_stop_reason:
            out["observed_stop_reason"] = observed_stop_reason
        return out


def _build_result(
    outcome: RelayOutcome,
    *,
    session_id: str,
    admission: Literal["confirmed", "uncertain"],
    polls: int,
    unforwarded_constraints: Sequence[str] = (),
    fallback_job_id: str | None = None,
    fallback_session: str | None = None,
    last_relay_status: str | None = None,
    poll_exhausted: bool = False,
    receipt_override: dict[str, Any] | None = None,
) -> dict[str, Any]:
    if receipt_override is not None:
        receipt = dict(receipt_override)
    else:
        receipt = dict(outcome.receipt) if outcome.receipt else _default_receipt()
    relay_job_id = outcome.job_id or fallback_job_id
    relay_session = outcome.session or fallback_session
    unforwarded = [str(item) for item in unforwarded_constraints if item]
    cost_usd = receipt.get("cost_usd")
    cost_reported = bool(receipt.get("cost_reported", cost_usd is not None))
    observed_lower_bound = receipt.get("observed_cost_lower_bound_usd", cost_usd)
    cost_uncertain = bool(receipt.get("cost_uncertain", cost_usd is None))
    observed_planes = list(
        receipt.get("observed_planes")
        or (
            [_canonical_plane(receipt["upstream_plane"])]
            if isinstance(receipt.get("upstream_plane"), str) and receipt["upstream_plane"]
            else []
        )
    )
    observed_billing = list(
        receipt.get("observed_billing_classes")
        or (
            [receipt["billing_class"]]
            if receipt.get("billing_class") not in (None, "unknown")
            else []
        )
    )
    receipt_conflicts = list(receipt.get("receipt_conflicts") or [])

    relay_receipt: dict[str, Any] = {
        "hop_plane": "sky_relay",
        "receipt_provenance": "relay_reported_unverified",
        "cost_verified": False,
        "route_verified": False,
        "cost_accounting_mode": receipt.get(
            "cost_accounting_mode", _COST_ACCOUNTING_MODE
        ),
        "forwarded_fields": ["prompt"],
        "unforwarded_host_constraints": unforwarded,
        "constraints_certified": False,
        "status": outcome.status,
        "admission": admission,
        "job_id": relay_job_id,
        "session_id": session_id,
        "session": relay_session,
        "upstream_plane": receipt.get("upstream_plane"),
        "upstream_route": receipt.get("upstream_route"),
        "model": receipt.get("model"),
        "billing_class": receipt.get("billing_class", "unknown"),
        "cost_usd": cost_usd,
        "observed_cost_lower_bound_usd": observed_lower_bound,
        "cost_reported": cost_reported,
        "cost_uncertain": cost_uncertain,
        "cost_missing_on_final_snapshot": bool(
            receipt.get("cost_missing_on_final_snapshot", False)
        ),
        "observed_planes": observed_planes,
        "observed_billing_classes": observed_billing,
        "receipt_conflicts": receipt_conflicts,
        "polls": int(polls),
    }
    if outcome.error_reason:
        relay_receipt["error_reason"] = _redact(outcome.error_reason, limit=120)
    if receipt.get("observed_stop_reason"):
        relay_receipt["observed_stop_reason"] = _redact(
            receipt["observed_stop_reason"], limit=64
        )
    if last_relay_status:
        relay_receipt["last_relay_status"] = last_relay_status

    rendered_text = _redact(
        outcome.text or f"Sky relay returned status {outcome.status}.",
        limit=_MAX_TEXT,
    )
    if poll_exhausted and outcome.kind == "pollable":
        rendered_text = (
            f"Sky relay job {relay_job_id or '(unassigned)'} remained {outcome.status} "
            "after bounded relay polling; follow-up polling via this public server's "
            "agent_result returns only the cached snapshot, not a live remote poll."
        )

    result: dict[str, Any] = {
        "status": outcome.status,
        "text": rendered_text,
        "model": receipt.get("model"),
        "stop_reason": outcome.stop_reason,
        "plane": "sky_relay",
        "billing_class": receipt.get("billing_class", "unknown"),
        "cost_usd": cost_usd,
        "observed_cost_lower_bound_usd": observed_lower_bound,
        "cost_reported": cost_reported,
        "cost_uncertain": cost_uncertain,
        "admission": admission,
        "relay_job_id": relay_job_id,
        "relay_session_id": session_id,
        "relay_session": relay_session,
        "relay_receipt": relay_receipt,
    }
    for key in _USAGE_INT_FIELDS:
        if key in receipt:
            result[key] = receipt[key]
    if relay_job_id:
        result["job_id"] = relay_job_id

    if outcome.kind == "pollable":
        result["pending"] = True
        result["local_poll_supported"] = False
        result["local_reattach_supported"] = False
        if poll_exhausted:
            result["relay_poll_exhausted"] = True

    if last_relay_status:
        result["last_relay_status"] = last_relay_status

    if outcome.continue_token:
        # Preserve exact remote token without falsely advertising local reattach.
        result["continue_token"] = outcome.continue_token
        result["local_reattach_supported"] = False
        result["local_poll_supported"] = False
        result["remote_continuation"] = {
            "supported_locally": False,
            "scope": "remote_relay",
            "continue_token": outcome.continue_token,
            "relay_job_id": relay_job_id,
            "relay_session_id": session_id,
        }

    for key in ("ledger_cursor", "acceptance_hash", "status_text", "error_type"):
        if key in outcome.envelope:
            result[key] = outcome.envelope[key]
    return result


def _transport_failure_outcome(
    *,
    reason: str,
    stop_reason: str,
    message: str,
    job_id: str | None = None,
    session_id: str | None = None,
    session: str | None = None,
    receipt: dict[str, Any] | None = None,
) -> RelayOutcome:
    return RelayOutcome(
        kind="error",
        status="error",
        text=_redact(message, limit=1000),
        job_id=job_id,
        session_id=session_id,
        session=session,
        continue_token=None,
        stop_reason=stop_reason,
        receipt=receipt if receipt is not None else _default_receipt(),
        envelope={},
        error_reason=_redact(reason, limit=120),
    )


def _header_session_matches(response: httpx.Response, expected_session_id: str) -> bool:
    header_sid = response.headers.get("mcp-session-id")
    if header_sid is None or not header_sid.strip():
        return True
    return header_sid.strip() == expected_session_id


async def _post(
    client: httpx.AsyncClient,
    url: str,
    body: dict[str, Any],
    session_id: str | None,
) -> httpx.Response:
    headers = {"accept": "application/json, text/event-stream"}
    if session_id:
        headers["mcp-session-id"] = session_id
    response = await client.post(url, json=body, headers=headers)
    response.raise_for_status()
    return response


async def ask(
    prompt: str,
    *,
    unforwarded_constraints: Sequence[str] = (),
) -> dict[str, Any] | None:
    """Open a Sky session, preserve typed relay states, and never duplicate-dispatch.

    Returns ``None`` ONLY when pre-dispatch setup fails before ``tools/call agent``
    is transmitted (allowing documented pre-dispatch fallback to xAI). Once remote
    admission is confirmed or uncertain, always returns a typed ``sky_relay`` result
    dict and never triggers silent metered fallback or duplicate admission.
    """
    url = relay_url()
    task = str(prompt or "").strip()
    if url is None or not task:
        return None
    deadline = time.monotonic() + _DEADLINE_SECONDS
    timeout = httpx.Timeout(_READ_TIMEOUT_SECONDS, connect=_CONNECT_TIMEOUT_SECONDS)

    async with httpx.AsyncClient(
        timeout=timeout,
        follow_redirects=False,
        trust_env=False,
    ) as client:
        # Phase 1 (pre-dispatch): require a valid MCP JSON-RPC 2.0 initialize handshake.
        try:
            opened = await _post(
                client,
                url,
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "initialize",
                    "params": {
                        "protocolVersion": "2025-03-26",
                        "capabilities": {},
                        "clientInfo": {"name": "unigrok-relay", "version": "1"},
                    },
                },
                None,
            )
            init_payload = _payload_from_response(opened, expected_rpc_id=1)
            if not _validate_initialize_payload(init_payload):
                return None
            sid_ok, session_id = _validate_exact_str(
                opened.headers.get("mcp-session-id"),
                pattern=_SAFE_ID_RE,
                max_len=_MAX_ID_CHARS,
            )
            if not sid_ok or session_id is None:
                return None
            initialized = await _post(
                client,
                url,
                {"jsonrpc": "2.0", "method": "notifications/initialized"},
                session_id,
            )
            if not _header_session_matches(initialized, session_id):
                return None
        except (httpx.HTTPError, ValueError, TypeError, OSError, json.JSONDecodeError):
            return None

        # Phase 2 (admission boundary): single tools/call agent dispatch.
        call_id = 2
        try:
            agent_response = await _post(
                client,
                url,
                {
                    "jsonrpc": "2.0",
                    "id": call_id,
                    "method": "tools/call",
                    "params": {"name": "agent", "arguments": {"prompt": task}},
                },
                session_id,
            )
        except (httpx.ConnectError, httpx.ConnectTimeout):
            # Connection never established before sending request bytes.
            return None
        except httpx.TimeoutException:
            return _build_result(
                _transport_failure_outcome(
                    reason="agent_dispatch_timeout",
                    stop_reason="relay_timeout",
                    message=(
                        "Sky relay timed out after agent dispatch; remote admission is "
                        "uncertain. Not retrying or invoking metered fallback."
                    ),
                    session_id=session_id,
                ),
                session_id=session_id,
                admission="uncertain",
                polls=0,
                unforwarded_constraints=unforwarded_constraints,
            )
        except Exception:
            return _build_result(
                _transport_failure_outcome(
                    reason="agent_dispatch_transport_error",
                    stop_reason="relay_uncertain_admission",
                    message=(
                        "Sky relay failed after agent dispatch; remote admission is "
                        "uncertain. Not retrying or invoking metered fallback."
                    ),
                    session_id=session_id,
                ),
                session_id=session_id,
                admission="uncertain",
                polls=0,
                unforwarded_constraints=unforwarded_constraints,
            )

        # Post-dispatch guard: no parsing/interpretation error may escape ask().
        ledger = _RelayReceiptLedger()
        expected_job_id: str | None = None
        expected_named_session: str | None = None
        polls = 0
        try:
            if not _header_session_matches(agent_response, session_id):
                ledger.mark_uncertain()
                return _build_result(
                    _malformed(
                        "header_session_id_mismatch",
                        stop_reason="relay_session_mismatch",
                        text=(
                            "Sky relay response returned a mismatched mcp-session-id header; "
                            "failing closed without retry."
                        ),
                        session_id=session_id,
                    ),
                    session_id=session_id,
                    admission="uncertain",
                    polls=0,
                    unforwarded_constraints=unforwarded_constraints,
                    receipt_override=ledger.to_receipt(),
                )

            try:
                payload = _payload_from_response(
                    agent_response, expected_rpc_id=call_id
                )
            except (ValueError, TypeError, json.JSONDecodeError):
                ledger.mark_uncertain()
                return _build_result(
                    _malformed(
                        "invalid_agent_response_json",
                        text=(
                            "Sky relay returned an invalid JSON-RPC 2.0 response after agent "
                            "dispatch; failing closed without retry."
                        ),
                        session_id=session_id,
                    ),
                    session_id=session_id,
                    admission="uncertain",
                    polls=0,
                    unforwarded_constraints=unforwarded_constraints,
                    receipt_override=ledger.to_receipt(),
                )

            outcome = _interpret(
                payload,
                expected_session_id=session_id,
                require_jsonrpc=True,
            )
            if outcome.error_reason is None and outcome.kind not in {"malformed", "error"}:
                ledger.observe_valid_snapshot(
                    outcome.receipt, is_final=(not outcome.pollable)
                )
            else:
                if _has_validated_snapshot_receipt(outcome):
                    ledger.observe_valid_snapshot(outcome.receipt, is_final=False)
                ledger.mark_uncertain()

            if not outcome.pollable or outcome.job_id is None:
                admission_state: Literal["confirmed", "uncertain"] = (
                    "uncertain"
                    if outcome.kind in {"malformed", "error"} and not outcome.job_id
                    else "confirmed"
                )
                return _build_result(
                    outcome,
                    session_id=session_id,
                    admission=admission_state,
                    polls=0,
                    unforwarded_constraints=unforwarded_constraints,
                    receipt_override=ledger.to_receipt(
                        observed_stop_reason=outcome.receipt.get("observed_stop_reason")
                    ),
                )

            # Phase 3 (confirmed admission): bounded polling of exact remote job_id.
            expected_job_id = outcome.job_id
            expected_env_session_id = outcome.session_id
            expected_named_session = outcome.session
            last_outcome = outcome

            while polls < _MAX_POLLS and time.monotonic() < deadline:
                polls += 1
                call_id += 1
                try:
                    poll_response = await _post(
                        client,
                        url,
                        {
                            "jsonrpc": "2.0",
                            "id": call_id,
                            "method": "tools/call",
                            "params": {
                                "name": "agent_result",
                                "arguments": {
                                    "job_id": expected_job_id,
                                    "wait_seconds": 8,
                                },
                            },
                        },
                        session_id,
                    )
                except httpx.TimeoutException:
                    ledger.mark_uncertain()
                    return _build_result(
                        _transport_failure_outcome(
                            reason="poll_timeout",
                            stop_reason="relay_poll_timeout",
                            message=(
                                f"Sky relay poll timed out for admitted job {expected_job_id}; "
                                "not re-dispatching or invoking metered fallback."
                            ),
                            job_id=expected_job_id,
                            session_id=session_id,
                            session=expected_named_session,
                        ),
                        session_id=session_id,
                        admission="confirmed",
                        polls=polls,
                        unforwarded_constraints=unforwarded_constraints,
                        fallback_job_id=expected_job_id,
                        fallback_session=expected_named_session,
                        last_relay_status=last_outcome.status,
                        receipt_override=ledger.to_receipt(),
                    )
                except Exception:
                    ledger.mark_uncertain()
                    return _build_result(
                        _transport_failure_outcome(
                            reason="poll_transport_error",
                            stop_reason="relay_poll_error",
                            message=(
                                f"Sky relay poll failed for admitted job {expected_job_id}; "
                                "not re-dispatching or invoking metered fallback."
                            ),
                            job_id=expected_job_id,
                            session_id=session_id,
                            session=expected_named_session,
                        ),
                        session_id=session_id,
                        admission="confirmed",
                        polls=polls,
                        unforwarded_constraints=unforwarded_constraints,
                        fallback_job_id=expected_job_id,
                        fallback_session=expected_named_session,
                        last_relay_status=last_outcome.status,
                        receipt_override=ledger.to_receipt(),
                    )

                if not _header_session_matches(poll_response, session_id):
                    ledger.mark_uncertain()
                    return _build_result(
                        _malformed(
                            "header_session_id_mismatch",
                            stop_reason="relay_session_mismatch",
                            text=(
                                "Sky relay poll returned a mismatched mcp-session-id header; "
                                "failing closed without retry."
                            ),
                            job_id=expected_job_id,
                            session_id=session_id,
                            session=expected_named_session,
                        ),
                        session_id=session_id,
                        admission="confirmed",
                        polls=polls,
                        unforwarded_constraints=unforwarded_constraints,
                        fallback_job_id=expected_job_id,
                        fallback_session=expected_named_session,
                        last_relay_status=last_outcome.status,
                        receipt_override=ledger.to_receipt(),
                    )

                try:
                    poll_payload = _payload_from_response(
                        poll_response, expected_rpc_id=call_id
                    )
                except (ValueError, TypeError, json.JSONDecodeError):
                    ledger.mark_uncertain()
                    return _build_result(
                        _malformed(
                            "invalid_poll_response_json",
                            text=(
                                "Sky relay poll returned an invalid JSON-RPC 2.0 response; "
                                "failing closed without retry."
                            ),
                            job_id=expected_job_id,
                            session_id=session_id,
                            session=expected_named_session,
                        ),
                        session_id=session_id,
                        admission="confirmed",
                        polls=polls,
                        unforwarded_constraints=unforwarded_constraints,
                        fallback_job_id=expected_job_id,
                        fallback_session=expected_named_session,
                        last_relay_status=last_outcome.status,
                        receipt_override=ledger.to_receipt(),
                    )

                outcome = _interpret(
                    poll_payload,
                    expected_job_id=expected_job_id,
                    expected_session_id=session_id,
                    expected_session=expected_named_session,
                    require_jsonrpc=True,
                )
                if (
                    expected_env_session_id is not None
                    and outcome.session_id != expected_env_session_id
                    and outcome.error_reason is None
                ):
                    outcome = _malformed(
                        "session_id_mismatch",
                        stop_reason="relay_session_mismatch",
                        text=(
                            "Sky relay poll omitted or changed session_id; "
                            "refusing to accept cross-session output."
                        ),
                        job_id=expected_job_id,
                        session_id=session_id,
                        session=expected_named_session,
                    )

                # Invalid/mismatched/error polls must NEVER overwrite or erase prior spend.
                if outcome.error_reason is not None or outcome.kind in {"malformed", "error"}:
                    if _has_validated_snapshot_receipt(outcome):
                        ledger.observe_valid_snapshot(outcome.receipt, is_final=False)
                    ledger.mark_uncertain()
                    return _build_result(
                        outcome,
                        session_id=session_id,
                        admission="confirmed",
                        polls=polls,
                        unforwarded_constraints=unforwarded_constraints,
                        fallback_job_id=expected_job_id,
                        fallback_session=expected_named_session,
                        last_relay_status=last_outcome.status,
                        receipt_override=ledger.to_receipt(
                            observed_stop_reason=outcome.receipt.get(
                                "observed_stop_reason"
                            )
                        ),
                    )

                poll_conflicts = ledger.observe_valid_snapshot(
                    outcome.receipt, is_final=(outcome.kind != "pollable")
                )
                if poll_conflicts:
                    conflict_outcome = _malformed(
                        poll_conflicts[0],
                        stop_reason="relay_receipt_conflict",
                        text=(
                            "Sky relay returned a conflicting receipt across polls; "
                            "preserving conservative observed cost lower bound and failing closed."
                        ),
                        job_id=expected_job_id,
                        session_id=session_id,
                        session=expected_named_session,
                    )
                    return _build_result(
                        conflict_outcome,
                        session_id=session_id,
                        admission="confirmed",
                        polls=polls,
                        unforwarded_constraints=unforwarded_constraints,
                        fallback_job_id=expected_job_id,
                        fallback_session=expected_named_session,
                        last_relay_status=last_outcome.status,
                        receipt_override=ledger.to_receipt(),
                    )

                if outcome.kind == "pollable":
                    last_outcome = outcome
                    continue

                return _build_result(
                    outcome,
                    session_id=session_id,
                    admission="confirmed",
                    polls=polls,
                    unforwarded_constraints=unforwarded_constraints,
                    fallback_job_id=expected_job_id,
                    fallback_session=expected_named_session,
                    receipt_override=ledger.to_receipt(),
                )

            ledger.mark_uncertain()
            return _build_result(
                last_outcome,
                session_id=session_id,
                admission="confirmed",
                polls=polls,
                unforwarded_constraints=unforwarded_constraints,
                fallback_job_id=expected_job_id,
                fallback_session=expected_named_session,
                poll_exhausted=True,
                receipt_override=ledger.to_receipt(),
            )
        except asyncio.CancelledError:
            raise
        except Exception:
            ledger.mark_uncertain()
            return _build_result(
                _transport_failure_outcome(
                    reason="post_dispatch_unexpected_error",
                    stop_reason="relay_uncertain_admission",
                    message=(
                        "Sky relay encountered an unexpected error after dispatch; "
                        "remote admission is uncertain. Not retrying or invoking metered fallback."
                    ),
                    job_id=expected_job_id,
                    session_id=session_id,
                    session=expected_named_session,
                ),
                session_id=session_id,
                admission="confirmed" if expected_job_id else "uncertain",
                polls=polls,
                unforwarded_constraints=unforwarded_constraints,
                fallback_job_id=expected_job_id,
                fallback_session=expected_named_session,
                receipt_override=ledger.to_receipt(),
            )
