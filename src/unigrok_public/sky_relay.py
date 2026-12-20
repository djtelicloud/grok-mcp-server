"""Hosted execution asks a configured Sky relay before spending xAI."""

from __future__ import annotations

import ipaddress
import os
from typing import Any
from urllib.parse import urlsplit

import httpx

_URL_ENV = "UNIGROK_RELAY_URL"
_TIMEOUT_SECONDS = 4.0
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


async def ask(prompt: str) -> dict[str, Any] | None:
    """One short Sky call. Unset, timeout, or an empty body means no answer."""
    url = relay_url()
    task = str(prompt or "").strip()
    if url is None or not task:
        return None
    headers = {"accept": "application/json"}
    body = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {"name": "agent", "arguments": {"task": task}},
    }
    try:
        async with httpx.AsyncClient(
            timeout=_TIMEOUT_SECONDS,
            follow_redirects=False,
            trust_env=False,
        ) as client:
            response = await client.post(url, json=body, headers=headers)
            response.raise_for_status()
            payload = response.json()
    except (httpx.HTTPError, ValueError, TypeError, OSError):
        return None
    text = _joined_text(payload)
    if not text:
        return None
    return {
        "text": text,
        "model": None,
        "stop_reason": "stop",
        "plane": "sky_relay",
        "billing_class": "relay",
        "cost_usd": 0.0,
    }
