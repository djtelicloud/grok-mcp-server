"""Hosted execution asks a configured Sky relay before spending xAI."""

from __future__ import annotations

import ipaddress
import json
import math
import os
import re
import time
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

_POLLABLE_NONTERMINAL_STATUSES: frozenset[str] = frozenset(
    {"pending", "running", "verifying", "queued"}
)
_WAIT_NONTERMINAL_STATUSES: frozenset[str] = frozenset(
    {"needs_continuation", "waiting_event", "waiting_timer", "dormant"}
)
_TRUTHFUL_TERMINAL_STATUSES: frozenset[str] = frozenset(
    {"escalated", "cancelled", "budget_exhausted", "error", "failed", "lost"}
)
_CONTRADICTORY_COMPLETE_STOPS: frozenset[str] = frozenset(
    {
        "error",
        "failed",
        "cancelled",
        "canceled",
        "budgetexhausted",
        "escalated",
        "inprogress",
        "continue",
        "interrupted",
    }
)
_COMPLETE_LIKE_STOPS: frozenset[str] = frozenset({"stop", "endturn"})
_CONFLICT_CHECK_KEYS: tuple[str, ...] = (
    "status",
    "job_id",
    "session_id",
    "mcp_session_id",
    "session",
    "continue_token",
    "text",
    "model",
    "cost_usd",
    "billing_class",
    "resolved_plane",
    "plane",
)
_USAGE_INT_FIELDS: tuple[str, ...] = ("input_tokens", "output_tokens", "total_tokens")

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


def _normalize_stop(value: Any) -> str:
    return re.sub(r"[^a-z0-9]+", "", str(value or "").casefold())


def _nonstop_reason(raw: Any, *, default: str) -> str:
    if isinstance(raw, str) and raw.strip():
        cleaned = raw.strip()[:80]
        if _normalize_stop(cleaned) not in _COMPLETE_LIKE_STOPS:
            return cleaned
    return default


def _clean_text(value: Any, *, limit: int = _MAX_TEXT) -> str | None:
    if not isinstance(value, str):
        return None
    cleaned = redact_secrets(value).strip()
    if not cleaned:
        return None
    return cleaned[:limit]


def _default_receipt() -> dict[str, Any]:
    return {
        "model": None,
        "cost_usd": None,
        "cost_reported": False,
        "billing_class": "unknown",
        "upstream_plane": None,
        "upstream_route": None,
    }


def _extract_receipt(body: dict[str, Any]) -> dict[str, Any]:
    raw_model = body.get("model")
    model = (
        raw_model.strip()[:160]
        if isinstance(raw_model, str) and raw_model.strip()
        else None
    )

    raw_cost = body.get("cost_usd")
    cost_usd: float | None = None
    cost_reported = False
    if (
        isinstance(raw_cost, (int, float))
        and not isinstance(raw_cost, bool)
        and math.isfinite(raw_cost)
        and raw_cost >= 0.0
    ):
        cost_usd = float(raw_cost)
        cost_reported = True

    upstream_plane: str | None = None
    for key in ("resolved_plane", "effective_plane", "plane"):
        candidate = body.get(key)
        if isinstance(candidate, str) and candidate.strip():
            upstream_plane = candidate.strip()[:64]
            break

    upstream_route: str | None = None
    orch = body.get("orchestration")
    if isinstance(orch, dict):
        route_val = orch.get("route")
        if isinstance(route_val, str) and route_val.strip():
            upstream_route = route_val.strip()[:80]
    if upstream_route is None:
        route_val = body.get("route")
        if isinstance(route_val, str) and route_val.strip():
            upstream_route = route_val.strip()[:80]

    raw_billing = body.get("billing_class")
    if isinstance(raw_billing, str) and raw_billing.strip():
        billing_class = raw_billing.strip()[:64]
    elif cost_reported and cost_usd is not None and cost_usd > 0.0:
        billing_class = "metered_api"
    elif upstream_plane in {"api", "xai_api_key"}:
        billing_class = "metered_api"
    elif cost_reported and cost_usd == 0.0:
        billing_class = "relay"
    else:
        billing_class = "unknown"

    receipt: dict[str, Any] = {
        "model": model,
        "cost_usd": cost_usd,
        "cost_reported": cost_reported,
        "billing_class": billing_class,
        "upstream_plane": upstream_plane,
        "upstream_route": upstream_route,
    }
    for key in _USAGE_INT_FIELDS:
        val = body.get(key)
        if isinstance(val, int) and not isinstance(val, bool) and val >= 0:
            receipt[key] = val
    return receipt


def _extract_preserved_metadata(body: dict[str, Any]) -> dict[str, Any]:
    preserved: dict[str, Any] = {}
    for key in ("autonomy", "mission", "reattach"):
        val = body.get(key)
        if isinstance(val, dict):
            preserved[key] = dict(val)
    cursor = body.get("ledger_cursor")
    if isinstance(cursor, int) and not isinstance(cursor, bool) and cursor >= 0:
        preserved["ledger_cursor"] = cursor
    acc = body.get("acceptance_hash")
    if isinstance(acc, str) and acc.strip():
        preserved["acceptance_hash"] = acc.strip()[:128]
    refs = body.get("artifact_refs")
    if isinstance(refs, list) and all(isinstance(item, str) for item in refs):
        preserved["artifact_refs"] = [item[:256] for item in refs[:50]]
    for key in ("proposed_text", "status_text"):
        val = _clean_text(body.get(key))
        if val:
            preserved[key] = val
    err_type = body.get("error_type")
    if isinstance(err_type, str) and err_type.strip():
        preserved["error_type"] = err_type.strip()[:160]
    return preserved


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
    return RelayOutcome(
        kind="malformed",
        status="error",
        text=text or f"Sky relay returned a malformed or invalid response ({reason}).",
        job_id=job_id,
        session_id=session_id,
        session=session,
        continue_token=None,
        stop_reason=stop_reason,
        receipt=receipt if receipt is not None else _default_receipt(),
        envelope={},
        error_reason=reason,
    )


def _extract_envelope(payload: Any) -> tuple[dict[str, Any] | None, RelayOutcome | None]:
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
            for key in _CONFLICT_CHECK_KEYS:
                if (
                    key in content_dict
                    and key in structured
                    and content_dict[key] is not None
                    and structured[key] is not None
                    and content_dict[key] != structured[key]
                ):
                    return None, _malformed(f"contradictory_structured_field:{key}")
            return {**content_dict, **structured}, None
        if isinstance(structured, dict):
            return structured, None
        if content_dict is not None:
            return content_dict, None
        return None, _malformed("empty_result_envelope")

    if "jsonrpc" in payload:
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
                if isinstance(msg, dict) and msg.get("id") == expected_rpc_id:
                    return msg
            raise ValueError("missing matching JSON-RPC id in SSE response")
        return messages[-1]
    if not raw.strip():
        raise ValueError("empty response body from relay")
    parsed = json.loads(raw)
    if (
        expected_rpc_id is not None
        and isinstance(parsed, dict)
        and "id" in parsed
        and parsed.get("id") != expected_rpc_id
    ):
        raise ValueError("mismatched JSON-RPC id in relay response")
    return parsed


def _validate_optional_str_id(
    body: dict[str, Any],
    key: str,
    *,
    allow_none: bool = False,
) -> tuple[bool, str | None]:
    if key not in body:
        return True, None
    raw = body[key]
    if raw is None:
        return (True, None) if allow_none else (False, None)
    if not isinstance(raw, str) or not raw.strip():
        return False, None
    return True, raw.strip()[:256]


def _interpret(
    payload: Any,
    *,
    expected_job_id: str | None = None,
    expected_session_id: str | None = None,
    expected_session: str | None = None,
) -> RelayOutcome:
    """Strictly classify a Sky relay payload; never promote non-complete states."""
    body, failure = _extract_envelope(payload)
    if failure is not None or body is None:
        return failure or _malformed("missing_envelope")

    receipt = _extract_receipt(body)
    metadata = _extract_preserved_metadata(body)

    raw_status = body.get("status")
    if not isinstance(raw_status, str) or not raw_status.strip():
        return _malformed(
            "missing_or_invalid_status",
            receipt=receipt,
        )
    status = raw_status.strip().casefold()

    job_ok, job_id = _validate_optional_str_id(
        body,
        "job_id",
        allow_none=False,
    )
    if not job_ok:
        return _malformed("invalid_job_id", receipt=receipt)

    sid_ok, env_sid = _validate_optional_str_id(body, "session_id", allow_none=True)
    mcp_sid_ok, env_mcp_sid = _validate_optional_str_id(
        body, "mcp_session_id", allow_none=True
    )
    if not sid_ok or not mcp_sid_ok:
        return _malformed("invalid_session_id", job_id=job_id, receipt=receipt)
    if env_sid is not None and env_mcp_sid is not None and env_sid != env_mcp_sid:
        return _malformed(
            "contradictory_session_id",
            stop_reason="relay_session_mismatch",
            job_id=job_id,
            receipt=receipt,
        )
    resolved_env_sid = env_sid or env_mcp_sid

    sess_ok, env_session = _validate_optional_str_id(body, "session", allow_none=True)
    if not sess_ok:
        return _malformed(
            "invalid_session",
            job_id=job_id,
            session_id=resolved_env_sid,
            receipt=receipt,
        )

    if expected_job_id is not None and job_id != expected_job_id:
        return _malformed(
            "job_id_mismatch",
            stop_reason="relay_job_mismatch",
            text=(
                f"Sky relay returned job_id={job_id!r}, expected {expected_job_id!r}; "
                "refusing to accept mismatched job output."
            ),
            job_id=expected_job_id,
            session_id=resolved_env_sid or expected_session_id,
            session=env_session or expected_session,
            receipt=receipt,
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
            receipt=receipt,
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
            receipt=receipt,
        )

    if status == "complete":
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
        if raw_stop is not None and not isinstance(raw_stop, str):
            return _malformed(
                "invalid_stop_reason",
                job_id=job_id,
                session_id=resolved_env_sid,
                session=env_session,
                receipt=receipt,
            )
        stop_norm = _normalize_stop(raw_stop)
        if stop_norm in _CONTRADICTORY_COMPLETE_STOPS:
            return _malformed(
                f"contradictory_stop_reason:{raw_stop}",
                job_id=job_id,
                session_id=resolved_env_sid,
                session=env_session,
                receipt=receipt,
            )
        stop_reason = (
            raw_stop.strip()[:80]
            if isinstance(raw_stop, str) and raw_stop.strip()
            else "stop"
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
            body, "continue_token", allow_none=True
        )
        reattach = body.get("reattach")
        reattach_token: str | None = None
        if isinstance(reattach, dict) and "continue_token" in reattach:
            rt_ok, reattach_token = _validate_optional_str_id(
                reattach, "continue_token", allow_none=True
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
        text = _clean_text(body.get("text")) or (
            "Sky relay sealed a continue quantum. Resume explicitly with continue_token."
        )
        return RelayOutcome(
            kind="continue",
            status="continue",
            text=text,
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
            body, "continue_token", allow_none=True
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
        f"unknown_status:{status[:64]}",
        stop_reason="relay_unknown_status",
        text=f"Sky relay returned unknown status {status!r}; failing closed.",
        job_id=job_id,
        session_id=resolved_env_sid,
        session=env_session,
        receipt=receipt,
    )


def _build_result(
    outcome: RelayOutcome,
    *,
    session_id: str,
    admission: Literal["confirmed", "uncertain"],
    polls: int,
    fallback_job_id: str | None = None,
    fallback_session: str | None = None,
    last_relay_status: str | None = None,
) -> dict[str, Any]:
    receipt = dict(outcome.receipt) if outcome.receipt else _default_receipt()
    relay_job_id = outcome.job_id or fallback_job_id
    relay_session = outcome.session or fallback_session
    relay_receipt: dict[str, Any] = {
        "hop_plane": "sky_relay",
        "status": outcome.status,
        "admission": admission,
        "job_id": relay_job_id,
        "session_id": session_id,
        "session": relay_session,
        "upstream_plane": receipt.get("upstream_plane"),
        "upstream_route": receipt.get("upstream_route"),
        "model": receipt.get("model"),
        "billing_class": receipt.get("billing_class", "unknown"),
        "cost_usd": receipt.get("cost_usd"),
        "cost_reported": bool(receipt.get("cost_reported", False)),
        "polls": int(polls),
    }
    if outcome.error_reason:
        relay_receipt["error_reason"] = outcome.error_reason
    if last_relay_status:
        relay_receipt["last_relay_status"] = last_relay_status

    result: dict[str, Any] = {
        "status": outcome.status,
        "text": outcome.text or f"Sky relay returned status {outcome.status}.",
        "model": receipt.get("model"),
        "stop_reason": outcome.stop_reason,
        "plane": "sky_relay",
        "billing_class": receipt.get("billing_class", "unknown"),
        "cost_usd": receipt.get("cost_usd"),
        "cost_reported": bool(receipt.get("cost_reported", False)),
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
    if last_relay_status:
        result["last_relay_status"] = last_relay_status
    if outcome.continue_token:
        result["continue_token"] = outcome.continue_token
        result["reattach"] = {
            "tool": "agent",
            "argument": "continue_token",
            "continue_token": outcome.continue_token,
        }
    for key in (
        "ledger_cursor",
        "acceptance_hash",
        "artifact_refs",
        "autonomy",
        "mission",
        "proposed_text",
        "status_text",
        "error_type",
    ):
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
        text=message,
        job_id=job_id,
        session_id=session_id,
        session=session,
        continue_token=None,
        stop_reason=stop_reason,
        receipt=receipt if receipt is not None else _default_receipt(),
        envelope={},
        error_reason=reason,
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


async def ask(prompt: str) -> dict[str, Any] | None:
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
        # Phase 1 (pre-dispatch): initialize Streamable HTTP MCP session.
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
            session_id = (opened.headers.get("mcp-session-id") or "").strip()
            if not session_id:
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
            )
        except (httpx.HTTPError, ValueError, TypeError, OSError):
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
            )

        if not _header_session_matches(agent_response, session_id):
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
            )

        try:
            payload = _payload_from_response(agent_response, expected_rpc_id=call_id)
        except (ValueError, TypeError, json.JSONDecodeError):
            return _build_result(
                _malformed(
                    "invalid_agent_response_json",
                    text=(
                        "Sky relay returned an unparseable response after agent dispatch; "
                        "failing closed without retry."
                    ),
                    session_id=session_id,
                ),
                session_id=session_id,
                admission="uncertain",
                polls=0,
            )

        outcome = _interpret(payload, expected_session_id=session_id)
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
            )

        # Phase 3 (confirmed admission): bounded polling of exact remote job_id.
        expected_job_id = outcome.job_id
        expected_env_session_id = outcome.session_id
        expected_named_session = outcome.session
        last_outcome = outcome
        polls = 0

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
                            "arguments": {"job_id": expected_job_id, "wait_seconds": 8},
                        },
                    },
                    session_id,
                )
            except httpx.TimeoutException:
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
                        receipt=last_outcome.receipt,
                    ),
                    session_id=session_id,
                    admission="confirmed",
                    polls=polls,
                    fallback_job_id=expected_job_id,
                    fallback_session=expected_named_session,
                    last_relay_status=last_outcome.status,
                )
            except (httpx.HTTPError, ValueError, TypeError, OSError):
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
                        receipt=last_outcome.receipt,
                    ),
                    session_id=session_id,
                    admission="confirmed",
                    polls=polls,
                    fallback_job_id=expected_job_id,
                    fallback_session=expected_named_session,
                    last_relay_status=last_outcome.status,
                )

            if not _header_session_matches(poll_response, session_id):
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
                        receipt=last_outcome.receipt,
                    ),
                    session_id=session_id,
                    admission="confirmed",
                    polls=polls,
                    fallback_job_id=expected_job_id,
                    fallback_session=expected_named_session,
                    last_relay_status=last_outcome.status,
                )

            try:
                poll_payload = _payload_from_response(poll_response, expected_rpc_id=call_id)
            except (ValueError, TypeError, json.JSONDecodeError):
                return _build_result(
                    _malformed(
                        "invalid_poll_response_json",
                        text=(
                            f"Sky relay poll returned unparseable JSON for job {expected_job_id}; "
                            "failing closed without retry."
                        ),
                        job_id=expected_job_id,
                        session_id=session_id,
                        session=expected_named_session,
                        receipt=last_outcome.receipt,
                    ),
                    session_id=session_id,
                    admission="confirmed",
                    polls=polls,
                    fallback_job_id=expected_job_id,
                    fallback_session=expected_named_session,
                    last_relay_status=last_outcome.status,
                )

            outcome = _interpret(
                poll_payload,
                expected_job_id=expected_job_id,
                expected_session_id=session_id,
                expected_session=expected_named_session,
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
                    receipt=outcome.receipt,
                )

            if outcome.kind == "pollable":
                last_outcome = outcome
                continue

            return _build_result(
                outcome,
                session_id=session_id,
                admission="confirmed",
                polls=polls,
                fallback_job_id=expected_job_id,
                fallback_session=expected_named_session,
            )

        return _build_result(
            last_outcome,
            session_id=session_id,
            admission="confirmed",
            polls=polls,
            fallback_job_id=expected_job_id,
            fallback_session=expected_named_session,
        )
