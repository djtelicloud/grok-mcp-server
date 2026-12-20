"""Hosted execution asks a configured Sky relay before spending xAI."""

from __future__ import annotations

import ipaddress
import json
import os
import time
from typing import Any
from urllib.parse import urlsplit

import httpx

_URL_ENV = "UNIGROK_RELAY_URL"
_CONNECT_TIMEOUT_SECONDS = 3.0
_READ_TIMEOUT_SECONDS = 25.0
_DEADLINE_SECONDS = 40.0
_MAX_TEXT = 100_000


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


def _joined_text(payload: Any) -> str | None:
    if not isinstance(payload, dict) or payload.get("error") or payload.get("isError") is True:
        return None
    direct = payload.get("text")
    if isinstance(direct, str) and direct.strip():
        return direct.strip()[:_MAX_TEXT]
    result = payload.get("result")
    if not isinstance(result, dict) or result.get("isError") is True:
        return None
    content = result.get("content")
    if isinstance(content, list):
        chunks = [
            str(item.get("text") or "").strip()
            for item in content
            if isinstance(item, dict) and str(item.get("type") or "text") == "text"
        ]
        joined = "\n".join(part for part in chunks if part).strip()
        if joined:
            return joined[:_MAX_TEXT]
    structured = result.get("structuredContent")
    if isinstance(structured, dict):
        text = structured.get("text")
        if isinstance(text, str) and text.strip():
            return text.strip()[:_MAX_TEXT]
    return None


def _payload_from_response(response: httpx.Response) -> Any:
    raw = response.text or ""
    content_type = response.headers.get("content-type", "")
    if "text/event-stream" in content_type:
        data_lines = [line[5:].strip() for line in raw.splitlines() if line.startswith("data:")]
        if not data_lines:
            return None
        return json.loads(data_lines[-1])
    if not raw.strip():
        return None
    return json.loads(raw)


def _interpret(payload: Any) -> tuple[str | None, str | None]:
    """Return a finished answer, or a job id when Sky is still working."""
    text = _joined_text(payload)
    if not text:
        return None, None
    try:
        body = json.loads(text)
    except json.JSONDecodeError:
        return text, None
    if not isinstance(body, dict):
        return text, None
    status = str(body.get("status") or "")
    if status in {"continue", "pending"} and body.get("job_id"):
        return None, str(body["job_id"])
    if status in {"error", "failed"}:
        return None, None
    if status == "complete":
        done = body.get("text")
        if isinstance(done, str) and done.strip():
            return done.strip()[:_MAX_TEXT], None
        return None, None
    return text, None


def _answer(text: str) -> dict[str, Any]:
    return {
        "text": text,
        "model": None,
        "stop_reason": "stop",
        "plane": "sky_relay",
        "billing_class": "relay",
        "cost_usd": 0.0,
    }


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
    """Open a Sky session, take a finished answer, or leave the call for xAI."""
    url = relay_url()
    task = str(prompt or "").strip()
    if url is None or not task:
        return None
    deadline = time.monotonic() + _DEADLINE_SECONDS
    timeout = httpx.Timeout(_READ_TIMEOUT_SECONDS, connect=_CONNECT_TIMEOUT_SECONDS)
    try:
        async with httpx.AsyncClient(
            timeout=timeout,
            follow_redirects=False,
            trust_env=False,
        ) as client:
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
            session_id = opened.headers.get("mcp-session-id")
            if not session_id:
                return None
            await _post(
                client,
                url,
                {"jsonrpc": "2.0", "method": "notifications/initialized"},
                session_id,
            )
            call_id = 2
            payload = _payload_from_response(
                await _post(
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
            )
            text, job_id = _interpret(payload)
            while job_id and time.monotonic() < deadline:
                call_id += 1
                payload = _payload_from_response(
                    await _post(
                        client,
                        url,
                        {
                            "jsonrpc": "2.0",
                            "id": call_id,
                            "method": "tools/call",
                            "params": {
                                "name": "agent_result",
                                "arguments": {"job_id": job_id, "wait_seconds": 8},
                            },
                        },
                        session_id,
                    )
                )
                text, job_id = _interpret(payload)
    except (httpx.HTTPError, ValueError, TypeError, OSError, json.JSONDecodeError):
        return None
    if not text:
        return None
    return _answer(text)
