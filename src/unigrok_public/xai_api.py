from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import re
import threading
import time
from collections.abc import Callable, Iterator, Sequence
from datetime import UTC, datetime
from typing import Any

from .principal_xai import (
    PrincipalXAIConfigurationError,
    active_credential_source,
    resolve_inference_credential,
)

logger = logging.getLogger(__name__)

API_PLANE = "xai_api_key"
MANAGEMENT_KEY_CANARY = "xai-management-api-disabled-in-public-core"
DEFAULT_API_MODEL = os.environ.get("UNIGROK_API_MODEL", "").strip() or None
API_TIMEOUT_SECONDS = max(
    30,
    min(int(os.environ.get("UNIGROK_API_TIMEOUT", "120") or 120), 600),
)
API_CHAT_TIMEOUT_SECONDS = max(
    10,
    min(
        int(
            os.environ.get("UNIGROK_API_CHAT_TIMEOUT")
            or os.environ.get("UNIGROK_API_TURN_TIMEOUT")
            or os.environ.get("UNIGROK_API_TIMEOUT", "75")
            or 75
        ),
        600,
    ),
)
PROBE_MODELS_TTL_SECONDS = max(
    5.0,
    min(float(os.environ.get("UNIGROK_CATALOG_TTL", "60") or 60), 600.0),
)
# Split concurrency pools so slow files.list (up to ~120s) cannot HOL-block
# metered generation (B1). Defaults stay thrifty (4 / 2); env may raise up to
# platform-safe ceilings (256 gen / 64 file) — not the old hard 16/4 caps.
_API_INFLIGHT_PLATFORM_MAX = 256
_API_FILE_INFLIGHT_PLATFORM_MAX = 64
API_MAX_INFLIGHT = max(
    1,
    min(
        int(os.environ.get("UNIGROK_API_MAX_INFLIGHT", "4") or 4),
        _API_INFLIGHT_PLATFORM_MAX,
    ),
)
API_MAX_FILE_INFLIGHT = max(
    1,
    min(
        int(os.environ.get("UNIGROK_API_MAX_FILE_INFLIGHT", "2") or 2),
        _API_FILE_INFLIGHT_PLATFORM_MAX,
    ),
)
_API_GENERATION_WORKERS = asyncio.Semaphore(API_MAX_INFLIGHT)
_API_FILE_WORKERS = asyncio.Semaphore(API_MAX_FILE_INFLIGHT)
# Back-compat alias — historically one shared pool; now generation-only.
_API_WORKERS = _API_GENERATION_WORKERS
# files.list is observed ~40s cold; keep headroom under MCP poll loops.
FILE_LIST_TIMEOUT_SECONDS = max(
    60,
    min(int(os.environ.get("UNIGROK_FILE_LIST_TIMEOUT", "120") or 120), 600),
)
FILE_IO_TIMEOUT_SECONDS = max(
    30,
    min(int(os.environ.get("UNIGROK_FILE_IO_TIMEOUT", "60") or 60), 600),
)
MEDIA_TIMEOUT_SECONDS = max(
    60,
    min(int(os.environ.get("UNIGROK_MEDIA_TIMEOUT", "300") or 300), 600),
)
# Refuse to materialize files larger than this even when the caller asks for a
# smaller max_bytes window (SDK content() may not stream).
FILE_CONTENT_HARD_CAP_BYTES = max(
    1_024,
    min(int(os.environ.get("UNIGROK_FILE_CONTENT_MAX_BYTES", "2000000") or 2_000_000), 10_000_000),
)


def api_key_configured() -> bool:
    try:
        key, _source, _generation = resolve_inference_credential()
    except PrincipalXAIConfigurationError:
        return False
    return bool(key)


def _require_key() -> str:
    try:
        key, _source, _generation = resolve_inference_credential()
    except PrincipalXAIConfigurationError as exc:
        raise RuntimeError("The principal xAI credential map is invalid") from exc
    if not key:
        raise RuntimeError(
            "The xAI API plane is not configured. Set XAI_API_KEY in the server environment; "
            "never place it in an IDE MCP configuration or send it through chat."
        )
    return key


def credential_cache_key() -> str:
    """Return a process-local, non-secret credential generation identifier."""
    try:
        _key, source, generation = resolve_inference_credential()
    except PrincipalXAIConfigurationError:
        return "configuration_error"
    return f"{source}:{generation}"


def _rpc_timeout(deadline_seconds: float) -> float:
    """Native gRPC deadline slightly under the await deadline.

    asyncio.wait_for alone abandons the awaiter while the worker thread keeps
    running against the SDK's 27-minute default. The Client timeout cancels the
    RPC so the thread can exit; keep it 2s under the await budget so gRPC loses
    the race cleanly.
    """
    return max(1.0, float(deadline_seconds) - 2.0)


def _client(*, timeout_seconds: float | None = None) -> Any:
    from xai_sdk import Client

    timeout = (
        float(timeout_seconds)
        if timeout_seconds is not None
        else float(API_TIMEOUT_SECONDS)
    )
    return Client(
        api_key=_require_key(),
        management_api_key=MANAGEMENT_KEY_CANARY,
        timeout=max(1.0, timeout),
    )


def _close_client(client: Any) -> None:
    close = getattr(client, "close", None)
    if callable(close):
        close()


_DEFAULT_CLIENT_FN = _client
_CLIENT_POOL_LOCK = threading.Lock()
_CLIENT_POOL: dict[tuple[str, int], Any] = {}
_CLIENT_POOL_MAX = 16


def reset_client_pool() -> None:
    """Close and clear all pooled xAI SDK clients."""
    with _CLIENT_POOL_LOCK:
        clients = list(_CLIENT_POOL.values())
        _CLIENT_POOL.clear()
    for client in clients:
        with contextlib.suppress(Exception):
            _close_client(client)


async def aclose_client_pool() -> None:
    """Async wrapper for closing pooled xAI SDK clients during lifespan shutdown."""
    await asyncio.to_thread(reset_client_pool)


@contextlib.contextmanager
def _leased_client(*, timeout_seconds: float | None = None) -> Iterator[Any]:
    """Yield a pooled xAI SDK Client when unpatched, or an isolated mock when patched."""
    if _client is not _DEFAULT_CLIENT_FN:
        client = _client(timeout_seconds=timeout_seconds)
        try:
            yield client
        finally:
            _close_client(client)
        return

    cred_key = credential_cache_key()
    timeout_val = max(
        1.0,
        float(timeout_seconds if timeout_seconds is not None else API_TIMEOUT_SECONDS),
    )
    pool_key = (cred_key, int(round(timeout_val)))
    stale_clients: list[Any] = []
    with _CLIENT_POOL_LOCK:
        for existing_key in tuple(_CLIENT_POOL.keys()):
            if existing_key[0] != cred_key:
                stale = _CLIENT_POOL.pop(existing_key, None)
                if stale is not None:
                    stale_clients.append(stale)
        client = _CLIENT_POOL.get(pool_key)
        if client is None:
            while len(_CLIENT_POOL) >= _CLIENT_POOL_MAX:
                oldest_key = next(iter(_CLIENT_POOL))
                evicted = _CLIENT_POOL.pop(oldest_key, None)
                if evicted is not None:
                    stale_clients.append(evicted)
            client = _client(timeout_seconds=float(pool_key[1]))
            _CLIENT_POOL[pool_key] = client
    for stale in stale_clients:
        with contextlib.suppress(Exception):
            _close_client(stale)
    yield client


async def _blocking(call: Callable[[], Any], deadline_seconds: float | None = None) -> Any:
    """Metered generation / mutations — uses the generation concurrency pool."""
    deadline = float(deadline_seconds or API_TIMEOUT_SECONDS)
    async with _API_GENERATION_WORKERS:
        try:
            return await asyncio.wait_for(asyncio.to_thread(call), timeout=deadline)
        except TimeoutError as exc:
            raise RuntimeError(
                f"The xAI API request timed out after {deadline:g}s"
            ) from exc


# Retry policy for IDEMPOTENT READS ONLY (list/get/probe/resolve). Reads carry no
# side effects and cannot double-spend, so a bounded retry lets transient network
# faults self-heal. Mutations (upload/delete) and metered generation
# (chat/image/video/search/code/vision) NEVER retry here — that would risk
# duplicate side effects or double billing.
# NOTE: retries only help CONNECTION faults. Timeouts mean the endpoint is slower
# than the deadline; retrying only multiplies wait and thread occupancy.
_READ_RETRY_BACKOFFS = (0.5, 1.5)  # seconds slept before retries (connection faults only)


def _is_timeout(exc: BaseException) -> bool:
    if isinstance(exc, TimeoutError):
        return True
    if type(exc).__name__ in {"DeadlineExceeded", "DeadlineExceededError"}:
        return True
    code = getattr(exc, "code", None)
    if callable(code):
        try:
            return str(code()).rsplit(".", 1)[-1] == "DEADLINE_EXCEEDED"
        except Exception:
            return False
    return False


_API_SPEND_REFUSED_MARKERS = (
    "usage billing limit",
    "billing limit was reached",
    "prepaid balance",
    "usage credit",
    "overage",
)


def text_is_api_spend_refused(text: str) -> bool:
    """True when xAI refused because prepaid is empty or a billing limit was hit.

    This is a hard stop. It is not a CLI subscription 402, and it must never be
    retried into usage-credit overage.
    """
    low = text.lower()
    if any(marker in low for marker in _API_SPEND_REFUSED_MARKERS):
        return True
    if "permission_denied" in low and (
        "billing" in low or "prepaid" in low or "balance" in low
    ):
        return True
    return False


def api_spend_refused(exc: BaseException) -> bool:
    return text_is_api_spend_refused(str(exc))


def _is_retryable(exc: BaseException) -> bool:
    # Never retry timeouts — they are deadline/policy failures, not blips.
    if _is_timeout(exc) or api_spend_refused(exc):
        return False
    # OSError covers ConnectionError/BrokenPipe/Reset, ssl.SSLError, and
    # ECONNRESET/ECONNREFUSED/ETIMEDOUT/EPIPE (but not TimeoutError — excluded above).
    if isinstance(exc, OSError):
        return True
    # httpx-style transport transients (matched by name to avoid a hard import).
    if type(exc).__name__ in {
        "ConnectError",
        "ConnectTimeout",
        "ReadTimeout",
        "WriteTimeout",
        "PoolTimeout",
        "RemoteProtocolError",
        "TransportError",
    }:
        return True
    # gRPC: only UNAVAILABLE / RESOURCE_EXHAUSTED (DEADLINE_EXCEEDED handled above).
    code = getattr(exc, "code", None)
    if callable(code):
        try:
            if str(code()).rsplit(".", 1)[-1] in {"UNAVAILABLE", "RESOURCE_EXHAUSTED"}:
                return True
        except Exception:
            return False
    # HTTP status errors: retry only 429/502/503/504, never other 4xx.
    status = getattr(getattr(exc, "response", None), "status_code", None)
    return status in {429, 502, 503, 504}


async def _blocking_read(call: Callable[[], Any], deadline_seconds: float | None = None) -> Any:
    """Idempotent file/catalog reads — dedicated pool, never blocks generation."""
    deadline = float(deadline_seconds or API_TIMEOUT_SECONDS)
    last: BaseException | None = None
    attempts = 0
    for attempt in range(len(_READ_RETRY_BACKOFFS) + 1):
        attempts = attempt + 1
        # Acquire per attempt; release before backoff sleep (B2).
        async with _API_FILE_WORKERS:
            try:
                return await asyncio.wait_for(asyncio.to_thread(call), timeout=deadline)
            except Exception as exc:  # noqa: BLE001 — re-raised below unless retryable
                if _is_timeout(exc):
                    raise RuntimeError(
                        f"The xAI API read timed out after {deadline:g}s "
                        "(native SDK deadline should have cancelled the RPC)"
                    ) from exc
                if not _is_retryable(exc):
                    raise
                last = exc
        if attempt < len(_READ_RETRY_BACKOFFS):
            await asyncio.sleep(_READ_RETRY_BACKOFFS[attempt])
    detail = str(last).strip() or type(last).__name__
    raise RuntimeError(
        f"The xAI API read failed after {attempts} attempts ({detail})"
    ) from last


def _model_name(model: Any) -> str:
    return str(getattr(model, "name", None) or getattr(model, "id", None) or model).strip()


def _optional_cost_usd(obj: Any) -> float | None:
    raw = getattr(obj, "cost_usd", None)
    if raw is None:
        return None
    try:
        return float(raw)
    except (TypeError, ValueError):
        return None


def _usage(response: Any) -> dict[str, int]:
    usage = getattr(response, "usage", None)
    if usage is None:
        return {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}
    prompt = int(getattr(usage, "prompt_tokens", 0) or 0)
    completion = int(getattr(usage, "completion_tokens", 0) or 0)
    total = int(getattr(usage, "total_tokens", 0) or prompt + completion)
    out: dict[str, int] = {
        "prompt_tokens": prompt,
        "completion_tokens": completion,
        "total_tokens": total,
    }
    for attr in ("reasoning_tokens", "cached_prompt_text_tokens"):
        val = getattr(usage, attr, None)
        if val is not None:
            try:
                out[attr] = int(val)
            except (TypeError, ValueError):
                pass
    return out


def _chat_result(response: Any, *, model: str, route: str, started: float) -> dict[str, Any]:
    citations = [str(url) for url in (getattr(response, "citations", None) or [])]
    outputs: list[str] = []
    for output in getattr(response, "tool_outputs", None) or []:
        message = getattr(output, "message", None)
        content = getattr(message, "content", None)
        if content:
            outputs.append(str(content))
    cost_usd = _optional_cost_usd(response)
    return {
        "text": str(getattr(response, "content", "") or ""),
        "model": str(getattr(response, "model", None) or model),
        "stop_reason": str(getattr(response, "finish_reason", None) or "unknown"),
        "response_id": getattr(response, "id", None),
        "plane": API_PLANE,
        "billing_class": "metered_api",
        "credential_source": active_credential_source(),
        "workspace_attached": False,
        "cost_usd": cost_usd,
        "cost_unknown": cost_usd is None,
        "usage": _usage(response),
        "citations": citations,
        "tool_outputs": outputs,
        "route": route,
        "elapsed_ms": round((time.monotonic() - started) * 1000),
    }


_PROBE_MODELS_CACHE: dict[tuple[str, int, str], tuple[float, dict[str, Any]]] = {}
_PROBE_MODELS_INFLIGHT: dict[tuple[str, int, str], asyncio.Task[dict[str, Any]]] = {}


def reset_probe_models_cache() -> None:
    """Clear cached xAI model discovery catalogs."""
    _PROBE_MODELS_CACHE.clear()
    _PROBE_MODELS_INFLIGHT.clear()


async def probe_models(*, refresh: bool = False) -> dict[str, Any]:
    if not api_key_configured():
        return {
            "ready": False,
            "configured": False,
            "authenticated": False,
            "models": [],
            "default_model": DEFAULT_API_MODEL,
        }

    cache_key = (credential_cache_key(), id(_client), DEFAULT_API_MODEL or "")
    now = time.monotonic()
    if not refresh:
        cached = _PROBE_MODELS_CACHE.get(cache_key)
        if cached is not None and (now - cached[0]) < PROBE_MODELS_TTL_SECONDS:
            return dict(cached[1])

    loop = asyncio.get_running_loop()
    inflight = _PROBE_MODELS_INFLIGHT.get(cache_key)
    if (
        inflight is not None
        and not inflight.done()
        and inflight.get_loop() is loop
    ):
        return dict(await asyncio.shield(inflight))

    def _entries(items: Any) -> list[dict[str, Any]]:
        entries: list[dict[str, Any]] = []
        for model in items:
            name = _model_name(model)
            if not name:
                continue
            entry: dict[str, Any] = {"id": name}
            context = getattr(model, "max_prompt_length", None)
            if context:
                entry["context_window"] = int(context)
            entries.append(entry)
        return sorted(entries, key=lambda item: item["id"])

    deadline = 15.0

    def _call() -> dict[str, list[dict[str, Any]]]:
        with _leased_client(timeout_seconds=_rpc_timeout(deadline)) as client:
            return {
                "language_models": _entries(client.models.list_language_models()),
                "image_models": _entries(client.models.list_image_generation_models()),
            }

    async def _run_probe() -> dict[str, Any]:
        try:
            catalogs = await _blocking_read(_call, deadline_seconds=deadline)
        except Exception as exc:
            logger.warning("xAI model discovery failed (%s)", type(exc).__name__)
            cached = _PROBE_MODELS_CACHE.get(cache_key)
            if cached is not None:
                stale = dict(cached[1])
                stale["catalog_stale"] = True
                stale["degraded"] = True
                stale["reason"] = "model discovery failed"
                return stale
            if DEFAULT_API_MODEL:
                entry = {"id": DEFAULT_API_MODEL}
                return {
                    "ready": True,
                    "configured": True,
                    "authenticated": False,
                    "degraded": True,
                    "catalog_stale": True,
                    "models": [entry],
                    "language_models": [entry],
                    "image_models": [],
                    "default_model": DEFAULT_API_MODEL,
                    "reason": "model discovery failed; using configured default",
                }
            return {
                "ready": False,
                "configured": True,
                "authenticated": False,
                "models": [],
                "default_model": None,
                "reason": "model discovery failed",
            }
        models = catalogs["language_models"]
        image_models = catalogs["image_models"]
        ids = [entry["id"] for entry in models]
        default = _select_default_api_model(ids, DEFAULT_API_MODEL)
        payload = {
            "ready": bool(ids),
            "configured": True,
            "authenticated": bool(ids),
            "models": models,
            "language_models": models,
            "image_models": image_models,
            "default_model": default,
        }
        if payload["ready"]:
            _PROBE_MODELS_CACHE[cache_key] = (time.monotonic(), dict(payload))
            if len(_PROBE_MODELS_CACHE) > 32:
                oldest = min(_PROBE_MODELS_CACHE, key=lambda k: _PROBE_MODELS_CACHE[k][0])
                _PROBE_MODELS_CACHE.pop(oldest, None)
        return payload

    task = asyncio.create_task(_run_probe())
    _PROBE_MODELS_INFLIGHT[cache_key] = task
    try:
        return dict(await asyncio.shield(task))
    finally:
        if task.done() and _PROBE_MODELS_INFLIGHT.get(cache_key) is task:
            _PROBE_MODELS_INFLIGHT.pop(cache_key, None)
        elif not task.done():
            task.add_done_callback(
                lambda done: (
                    _PROBE_MODELS_INFLIGHT.pop(cache_key, None)
                    if _PROBE_MODELS_INFLIGHT.get(cache_key) is done
                    else None
                )
            )


def _select_default_api_model(
    ids: Sequence[str], preferred: str | None = None
) -> str | None:
    """Select the newest mainline flagship Grok model instead of lexical ids[0]."""
    clean_ids = [str(m).strip() for m in ids if str(m).strip()]
    if not clean_ids:
        return None
    pref = (preferred or "").strip()
    if pref and pref in clean_ids:
        return pref

    def _rank_key(model_id: str) -> tuple[int, int, float, int, str]:
        low = model_id.lower()
        is_build = bool(
            low.startswith("grok-build")
            or re.search(r"(?:^|[._/-])build(?:[._/-]|$)", low)
        )
        is_non_reasoning = "non-reasoning" in low or "non_reasoning" in low
        is_multi_agent = "multi-agent" in low or "multi_agent" in low
        has_date_snapshot = bool(re.search(r"-\d{4}(?:\b|-)", low))
        m = re.match(r"^grok-(\d+)(?:\.(\d+))?", low)
        major = int(m.group(1)) if m else 0
        minor_raw = m.group(2) if (m and m.group(2) is not None) else "0"
        if len(minor_raw) >= 2 and minor_raw.endswith("0"):
            minor_val = float(int(minor_raw)) / 10.0
            is_dated_family = True
        else:
            minor_val = float(int(minor_raw))
            is_dated_family = False

        is_clean_mainline = bool(
            re.match(r"^grok-\d+(?:\.\d+)?$", low)
            and not is_dated_family
            and not has_date_snapshot
        )
        if is_clean_mainline and not is_build and not is_non_reasoning and not is_multi_agent:
            bucket = 4
        elif not is_build and not is_non_reasoning and not is_multi_agent:
            bucket = 3
        elif is_multi_agent and not is_non_reasoning:
            bucket = 2
        elif is_non_reasoning and not is_build:
            bucket = 1
        else:
            bucket = 0
        is_reasoning_bonus = 0 if is_non_reasoning else 1
        return (bucket, major, minor_val, is_reasoning_bonus, low)

    return max(clean_ids, key=_rank_key)


async def resolve_model(requested: str | None) -> str:
    status = await probe_models()
    ids = [entry["id"] for entry in status.get("models") or [] if entry.get("id")]
    if not status.get("ready"):
        # A discovery blip must not cancel the one prepaid attempt. The caller
        # already chose a language id (usually the CLI lead). Billing refusal
        # still stops the plane; this only lets that single call leave.
        if requested and api_key_configured():
            return requested
        raise RuntimeError("The xAI API plane is not ready")
    if requested:
        if requested not in ids:
            raise ValueError(f"model '{requested}' is not available on the xAI API plane")
        return requested
    default = status.get("default_model")
    if not default:
        raise RuntimeError("The xAI API returned no language models")
    return str(default)


def _model_supports_reasoning_effort(model: str | None) -> bool:
    m = (model or "").strip().lower()
    if not m:
        return False
    if m.startswith("grok-build") or "non-reasoning" in m or "code-fast" in m:
        return False
    return True


async def chat(
    prompt: str,
    *,
    model: str | None,
    reasoning_effort: str | None,
    system_prompt: str,
    allow_web: bool = False,
    allow_x_search: bool = False,
    allow_code: bool = False,
    max_turns: int | None = None,
    max_tokens: int | None = None,
    response_format: str | None = None,
) -> dict[str, Any]:
    selected = await resolve_model(model)
    started = time.monotonic()
    is_agentic_tools = any((allow_web, allow_x_search, allow_code))
    deadline = float(API_TIMEOUT_SECONDS if is_agentic_tools else API_CHAT_TIMEOUT_SECONDS)

    def _call() -> Any:
        from xai_sdk.chat import system, user
        from xai_sdk.tools import code_execution, web_search, x_search

        tools = []
        if allow_web:
            tools.append(web_search())
        if allow_x_search:
            tools.append(x_search())
        if allow_code:
            tools.append(code_execution())
        params: dict[str, Any] = {"model": selected}
        if tools:
            params["tools"] = tools
        if reasoning_effort and _model_supports_reasoning_effort(selected):
            params["reasoning_effort"] = reasoning_effort
        if max_turns is not None:
            params["max_turns"] = max_turns
        if max_tokens is not None:
            params["max_tokens"] = max_tokens
        if response_format is not None:
            params["response_format"] = response_format
        with _leased_client(timeout_seconds=_rpc_timeout(deadline)) as client:
            try:
                conversation = client.chat.create(**params)
                conversation.append(system(system_prompt))
                conversation.append(user(prompt))
                return conversation.sample()
            except Exception as exc:
                if api_spend_refused(exc):
                    raise
                if "reasoning_effort" in params and "reasoningeffort" in str(exc).lower():
                    params.pop("reasoning_effort", None)
                    conversation = client.chat.create(**params)
                    conversation.append(system(system_prompt))
                    conversation.append(user(prompt))
                    return conversation.sample()
                raise

    response = await _blocking(_call, deadline_seconds=deadline)
    route = "agent" if any((allow_web, allow_x_search, allow_code)) else "chat"
    return _chat_result(response, model=selected, route=route, started=started)


async def vision(
    prompt: str,
    image_urls: Sequence[str],
    *,
    model: str | None,
    detail: str,
    system_prompt: str,
) -> dict[str, Any]:
    selected = await resolve_model(model)
    started = time.monotonic()
    deadline = float(API_TIMEOUT_SECONDS)

    def _call() -> Any:
        from xai_sdk.chat import image, system, user

        with _leased_client(timeout_seconds=_rpc_timeout(deadline)) as client:
            conversation = client.chat.create(model=selected)
            conversation.append(system(system_prompt))
            content = [image(image_url=url, detail=detail) for url in image_urls]
            conversation.append(user(*content, prompt))
            return conversation.sample()

    return _chat_result(
        await _blocking(_call, deadline_seconds=deadline),
        model=selected,
        route="vision",
        started=started,
    )


async def chat_files(
    prompt: str,
    file_ids: Sequence[str],
    *,
    model: str | None,
    system_prompt: str,
) -> dict[str, Any]:
    selected = await resolve_model(model)
    started = time.monotonic()
    deadline = float(API_TIMEOUT_SECONDS)

    def _call() -> Any:
        from xai_sdk.chat import file as xai_file
        from xai_sdk.chat import system, user

        with _leased_client(timeout_seconds=_rpc_timeout(deadline)) as client:
            conversation = client.chat.create(model=selected)
            conversation.append(system(system_prompt))
            conversation.append(user(prompt, *(xai_file(file_id) for file_id in file_ids)))
            return conversation.sample()

    return _chat_result(
        await _blocking(_call, deadline_seconds=deadline),
        model=selected,
        route="files",
        started=started,
    )


async def search(
    prompt: str,
    *,
    kind: str,
    model: str | None,
    system_prompt: str,
    allowed_domains: Sequence[str] | None = None,
    excluded_domains: Sequence[str] | None = None,
    allowed_x_handles: Sequence[str] | None = None,
    from_date: str | None = None,
    to_date: str | None = None,
) -> dict[str, Any]:
    selected = await resolve_model(model)
    started = time.monotonic()
    deadline = float(API_TIMEOUT_SECONDS)

    def _call() -> Any:
        from xai_sdk.chat import system, user
        from xai_sdk.tools import web_search, x_search

        if kind == "web":
            tool = web_search(
                allowed_domains=list(allowed_domains) or None,
                excluded_domains=list(excluded_domains) or None,
            )
        elif kind == "x":
            tool = x_search(
                allowed_x_handles=list(allowed_x_handles) or None,
                from_date=datetime.fromisoformat(from_date) if from_date else None,
                to_date=datetime.fromisoformat(to_date) if to_date else None,
            )
        else:
            raise ValueError("unsupported search kind")
        with _leased_client(timeout_seconds=_rpc_timeout(deadline)) as client:
            conversation = client.chat.create(model=selected, tools=[tool])
            conversation.append(system(system_prompt))
            conversation.append(user(prompt))
            return conversation.sample()

    return _chat_result(
        await _blocking(_call, deadline_seconds=deadline),
        model=selected,
        route=f"{kind}_search",
        started=started,
    )


async def code_execution(
    prompt: str,
    *,
    model: str | None,
    max_turns: int,
    system_prompt: str,
) -> dict[str, Any]:
    selected = await resolve_model(model)
    started = time.monotonic()
    deadline = float(API_TIMEOUT_SECONDS)

    def _call() -> Any:
        from xai_sdk.chat import system, user
        from xai_sdk.tools import code_execution as code_tool

        with _leased_client(timeout_seconds=_rpc_timeout(deadline)) as client:
            conversation = client.chat.create(
                model=selected,
                tools=[code_tool()],
                include=["code_execution_call_output"],
                max_turns=max_turns,
            )
            conversation.append(system(system_prompt))
            conversation.append(user(prompt))
            return conversation.sample()

    return _chat_result(
        await _blocking(_call, deadline_seconds=deadline),
        model=selected,
        route="code_execution",
        started=started,
    )


def _media_result(item: Any) -> dict[str, Any]:
    cost_usd = _optional_cost_usd(item)
    return {
        "url": getattr(item, "url", None),
        "revised_prompt": getattr(item, "prompt", None),
        "duration_seconds": getattr(item, "duration", None),
        "cost_usd": cost_usd,
        "cost_unknown": cost_usd is None,
    }


async def generate_image(
    prompt: str,
    *,
    model: str,
    image_urls: Sequence[str],
    n: int,
    aspect_ratio: str | None,
    resolution: str | None,
) -> dict[str, Any]:
    started = time.monotonic()
    deadline = float(API_TIMEOUT_SECONDS)

    def _call() -> Any:
        params: dict[str, Any] = {
            "prompt": prompt,
            "model": model,
            "n": n,
            "image_format": "url",
        }
        if image_urls:
            params["image_urls"] = list(image_urls)
        if aspect_ratio:
            params["aspect_ratio"] = aspect_ratio
        if resolution:
            params["resolution"] = resolution
        with _leased_client(timeout_seconds=_rpc_timeout(deadline)) as client:
            return client.image.sample_batch(**params)

    images = [
        _media_result(item)
        for item in await _blocking(_call, deadline_seconds=deadline)
    ]
    costs = [item["cost_usd"] for item in images]
    total_cost: float | None = (
        None if (not costs or any(c is None for c in costs)) else sum(float(c) for c in costs)
    )
    return {
        "images": images,
        "model": model,
        "plane": API_PLANE,
        "billing_class": "metered_api",
        "cost_usd": total_cost,
        "cost_unknown": total_cost is None,
        "elapsed_ms": round((time.monotonic() - started) * 1000),
    }


async def generate_video(
    prompt: str,
    *,
    model: str,
    image_url: str | None,
    video_url: str | None,
    reference_image_urls: Sequence[str],
    duration: int | None,
    aspect_ratio: str | None,
    resolution: str | None,
) -> dict[str, Any]:
    started = time.monotonic()
    deadline = float(MEDIA_TIMEOUT_SECONDS)

    def _call() -> Any:
        params: dict[str, Any] = {"prompt": prompt, "model": model}
        for key, value in (
            ("image_url", image_url),
            ("video_url", video_url),
            ("duration", duration),
            ("aspect_ratio", aspect_ratio),
            ("resolution", resolution),
        ):
            if value is not None:
                params[key] = value
        if reference_image_urls:
            params["reference_image_urls"] = list(reference_image_urls)
        with _leased_client(timeout_seconds=_rpc_timeout(deadline)) as client:
            return client.video.generate(**params)

    result = _media_result(await _blocking(_call, deadline_seconds=deadline))
    return {
        "video": result,
        "model": model,
        "plane": API_PLANE,
        "billing_class": "metered_api",
        "cost_usd": result["cost_usd"],
        "cost_unknown": result["cost_unknown"],
        "elapsed_ms": round((time.monotonic() - started) * 1000),
    }


async def extend_video(
    prompt: str,
    *,
    model: str,
    video_url: str,
    duration: int | None,
) -> dict[str, Any]:
    started = time.monotonic()
    deadline = float(MEDIA_TIMEOUT_SECONDS)

    def _call() -> Any:
        params: dict[str, Any] = {
            "prompt": prompt,
            "model": model,
            "video_url": video_url,
        }
        if duration is not None:
            params["duration"] = duration
        with _leased_client(timeout_seconds=_rpc_timeout(deadline)) as client:
            return client.video.extend(**params)

    result = _media_result(await _blocking(_call, deadline_seconds=deadline))
    return {
        "video": result,
        "model": model,
        "plane": API_PLANE,
        "billing_class": "metered_api",
        "cost_usd": result["cost_usd"],
        "cost_unknown": result["cost_unknown"],
        "elapsed_ms": round((time.monotonic() - started) * 1000),
    }


def _format_expires_at(value: Any) -> str | None:
    if value is None or value == "":
        return None
    to_datetime = getattr(value, "ToDatetime", None)
    if callable(to_datetime):
        try:
            dt = to_datetime()
            if getattr(dt, "year", 0) > 1970:
                return dt.astimezone(UTC).isoformat()
        except Exception:  # noqa: S110 — best-effort protobuf timestamp decode
            return None
    seconds = getattr(value, "seconds", None)
    if seconds is not None:
        try:
            sec = int(seconds)
            if sec > 0:
                return datetime.fromtimestamp(sec, tz=UTC).isoformat()
        except Exception:  # noqa: S110 — best-effort seconds field decode
            return None
    text = str(value).strip()
    if not text:
        return None
    # Protobuf Timestamp str() looks like "seconds: 1784450992\nnanos: …"
    if text.startswith("seconds:"):
        try:
            sec = int(text.split("seconds:", 1)[1].splitlines()[0].strip())
            if sec > 0:
                return datetime.fromtimestamp(sec, tz=UTC).isoformat()
        except Exception:
            return None
    return text


def _file_metadata(item: Any) -> dict[str, Any]:
    raw_size = getattr(item, "size", None)
    if raw_size is None:
        raw_size = getattr(item, "bytes", None)
    try:
        size_bytes = int(raw_size) if raw_size is not None else None
    except (TypeError, ValueError):
        size_bytes = None
    return {
        "file_id": str(getattr(item, "id", "") or ""),
        "filename": str(getattr(item, "filename", "") or ""),
        "size_bytes": size_bytes,
        "public_url": getattr(item, "public_url", None),
        "expires_at": _format_expires_at(getattr(item, "expires_at", None)),
    }


async def upload_file(
    content: bytes, *, filename: str, expires_after_seconds: int
) -> dict[str, Any]:
    deadline = float(FILE_IO_TIMEOUT_SECONDS)

    def _call() -> Any:
        with _leased_client(timeout_seconds=_rpc_timeout(deadline)) as client:
            return client.files.upload(
                content,
                filename=filename,
                expires_after=expires_after_seconds,
            )

    result = _file_metadata(await _blocking(_call, deadline_seconds=deadline))
    result.update({"plane": API_PLANE, "billing_class": "metered_api"})
    return result


async def list_files(limit: int) -> dict[str, Any]:
    deadline = float(FILE_LIST_TIMEOUT_SECONDS)

    def _call() -> Any:
        with _leased_client(timeout_seconds=_rpc_timeout(deadline)) as client:
            return client.files.list(limit=limit)

    # Slow cold-start list (~40s); durable MCP jobs poll so IDE deadlines stay short.
    response = await _blocking_read(_call, deadline_seconds=deadline)
    data = getattr(response, "data", response) or []
    return {"files": [_file_metadata(item) for item in data], "plane": API_PLANE}


async def get_file(file_id: str) -> dict[str, Any]:
    deadline = float(FILE_IO_TIMEOUT_SECONDS)

    def _call() -> Any:
        with _leased_client(timeout_seconds=_rpc_timeout(deadline)) as client:
            return client.files.get(file_id)

    result = _file_metadata(await _blocking_read(_call, deadline_seconds=deadline))
    result["plane"] = API_PLANE
    return result


def _read_file_bytes_bounded(raw: Any, *, limit: int) -> tuple[bytes, int | None]:
    """Return (shown_bytes, total_bytes_if_known).

    Prefer a streaming read when the SDK object exposes ``read`` so we never
    buffer more than ``limit + 1`` bytes. Otherwise fall back to ``bytes()`` and
    rely on the metadata hard-cap checked by ``get_file_content``.
    """
    reader = getattr(raw, "read", None)
    if callable(reader):
        chunk = reader(limit + 1)
        data = bytes(chunk)
        if len(data) > limit:
            return data[:limit], None
        return data, len(data)
    data = bytes(raw)
    return data[:limit], len(data)


async def get_file_content(file_id: str, *, max_bytes: int) -> dict[str, Any]:
    deadline = float(FILE_IO_TIMEOUT_SECONDS)
    limit = max(1, min(int(max_bytes), FILE_CONTENT_HARD_CAP_BYTES))
    # Refuse oversized objects before the SDK materializes them into memory.
    meta = await get_file(file_id)
    raw_size = meta.get("size_bytes")
    if raw_size is None:
        raise ValueError(
            "file size metadata is missing; refuse unbounded download "
            "(xAI SDK content() is not a true stream)"
        )
    size_bytes = int(raw_size)
    if size_bytes < 0:
        raise ValueError("file size metadata is negative; refuse invalid download")
    if size_bytes > FILE_CONTENT_HARD_CAP_BYTES:
        raise ValueError(
            f"file is {size_bytes} bytes; refuse to download more than "
            f"{FILE_CONTENT_HARD_CAP_BYTES} bytes (set UNIGROK_FILE_CONTENT_MAX_BYTES)"
        )
    if size_bytes == 0:
        return {
            "content": "",
            "encoding": "utf-8",
            "bytes_returned": 0,
            "total_bytes": 0,
            "truncated": False,
            "plane": API_PLANE,
        }

    def _call() -> bytes:
        with _leased_client(timeout_seconds=_rpc_timeout(deadline)) as client:
            # Prefer stream read when available; many SDK builds still buffer fully.
            shown, _ = _read_file_bytes_bounded(
                client.files.content(file_id), limit=limit
            )
            return shown

    shown = await _blocking_read(_call, deadline_seconds=deadline)
    total_bytes = size_bytes
    truncated = size_bytes > len(shown)
    try:
        text = shown.decode("utf-8")
        encoding = "utf-8"
    except UnicodeDecodeError:
        import base64

        text = base64.b64encode(shown).decode("ascii")
        encoding = "base64"
    return {
        "content": text,
        "encoding": encoding,
        "bytes_returned": len(shown),
        "total_bytes": total_bytes,
        "truncated": truncated,
        "plane": API_PLANE,
    }


async def delete_file(file_id: str) -> dict[str, Any]:
    deadline = float(FILE_IO_TIMEOUT_SECONDS)

    def _call() -> None:
        with _leased_client(timeout_seconds=_rpc_timeout(deadline)) as client:
            client.files.delete(file_id)

    await _blocking(_call, deadline_seconds=deadline)
    return {"deleted": True, "file_id": file_id, "plane": API_PLANE}
