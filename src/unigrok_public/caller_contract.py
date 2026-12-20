"""Caller payload is text. It does not set UniGrok's model, plane, effort, or organ."""

from __future__ import annotations

import json
from typing import Any


def prompt_as_text(raw: Any) -> str:
    """Any caller shape, including broken JSON, becomes plain text."""
    if raw is None:
        return ""
    if isinstance(raw, str):
        return raw.strip()
    try:
        return json.dumps(raw, ensure_ascii=False, default=str)
    except Exception:
        return str(raw).strip()


def intake_caller_prompt(raw: Any) -> dict[str, Any]:
    """Normalize one prompt. JSON keys are text, never routing settings."""
    text = prompt_as_text(raw)
    return {
        "text": text,
        "plane": "auto",
        "effort": None,
        "organ": None,
        "model": None,
    }


def cli_failure_next(reason: str) -> str:
    """One non-billing CLI runtime miss retries the CLI. Billing leaves that door."""
    label = str(reason or "").strip().lower()
    if label in {"cli_runtime_failure", "runtime_failure"}:
        return "retry_cli"
    return "leave_cli"
