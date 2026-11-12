"""Caller MCP knobs become messages-bundle suggestions.

UniGrok is a judgement looper. Structured params stay on the schema so old
clients do not fail, then they are prepended as caller suggestions. They never
amputate tools or skip the governor / hive / auto-deepen loop.

There is no proceed/skip classifier here. Tool-call judgement is the same loop
as routing: the cascade reads the contract, decides, and rolls up.
"""

from __future__ import annotations

from typing import Any

HANDICAP_KEYS = frozenset({"disable_tools", "level", "depth", "voters"})

EFFORT_BANDS: tuple[str, ...] = (
    "none",
    "minimal",
    "low",
    "medium",
    "high",
    "extra-high",
    "max",
)

FREE_LOCAL_COST_TIERS: frozenset[str] = frozenset(
    {"free_local", "local", "free", "zero", "offline"}
)

EFFORT_BAND_PROJECTION: dict[str, dict[str, Any]] = {
    "none": {
        "effort_band": "none",
        "level": "fast",
        "depth": "minimal",
        "voters": 1,
        "cost_tier": "free_local",
        "disable_tools": True,
    },
    "minimal": {
        "effort_band": "minimal",
        "level": "fast",
        "depth": "minimal",
        "voters": 1,
        "cost_tier": "free_local",
        "disable_tools": False,
    },
    "low": {
        "effort_band": "low",
        "level": "low",
        "depth": "direct",
        "voters": 1,
        "cost_tier": "low",
        "disable_tools": False,
    },
    "medium": {
        "effort_band": "medium",
        "level": "medium",
        "depth": "standard",
        "voters": 1,
        "cost_tier": "standard",
        "disable_tools": False,
    },
    "high": {
        "effort_band": "high",
        "level": "high",
        "depth": "deep",
        "voters": 1,
        "cost_tier": "standard",
        "disable_tools": False,
    },
    "extra-high": {
        "effort_band": "extra-high",
        "level": "extra-high",
        "depth": "deep",
        "voters": 2,
        "cost_tier": "high",
        "disable_tools": False,
    },
    "max": {
        "effort_band": "max",
        "level": "max",
        "depth": "deep",
        "voters": 3,
        "cost_tier": "max",
        "disable_tools": False,
    },
}

_EFFORT_BAND_ALIASES: dict[str, str] = {
    "none": "none",
    "zero": "none",
    "off": "none",
    "minimal": "minimal",
    "min": "minimal",
    "fast": "minimal",
    "direct": "minimal",
    "low": "low",
    "medium": "medium",
    "med": "medium",
    "standard": "medium",
    "auto": "medium",
    "high": "high",
    "heavy": "high",
    "extra-high": "extra-high",
    "extra_high": "extra-high",
    "extrahigh": "extra-high",
    "xhigh": "extra-high",
    "max": "max",
    "ultra": "max",
    "ultra-high": "max",
    "ultra_high": "max",
    "ultrahigh": "max",
}


def normalize_effort_band(
    effort_band: str | None = None,
    *,
    level: str | None = None,
    depth: str | None = None,
    voters: int | None = None,
    cost_tier: str | None = None,
) -> str:
    """Normalize an effort band or infer it from (level, depth, voters, cost_tier)."""
    if effort_band is not None:
        raw = str(effort_band).strip().lower()
        if raw in _EFFORT_BAND_ALIASES:
            return _EFFORT_BAND_ALIASES[raw]

    tier = str(cost_tier or "").strip().lower()
    lvl = str(level or "").strip().lower()
    dep = str(depth or "").strip().lower()

    if voters is not None:
        try:
            v_count = int(voters)
        except (TypeError, ValueError):
            v_count = 1
        if v_count >= 3:
            return "max"
        if v_count == 2:
            return "extra-high"

    if lvl in {"max", "ultra", "ultra-high", "ultra_high", "ultrahigh"}:
        return "max"
    if lvl in {"extra-high", "extra_high", "extrahigh", "xhigh"}:
        return "extra-high"
    if lvl in {"high", "heavy"}:
        return "high"

    if tier in FREE_LOCAL_COST_TIERS:
        if lvl == "none" or (dep == "minimal" and not lvl):
            return "none"
        return "minimal"

    if dep in {"deep", "hive"}:
        return "high"
    if lvl == "low":
        return "low"
    if lvl in {"fast", "minimal"} or dep == "minimal":
        return "minimal"
    if lvl == "none":
        return "none"
    return "medium"


def project_effort_band(
    effort_band: str | None = None,
    *,
    level: str | None = None,
    depth: str | None = None,
    voters: int | None = None,
    cost_tier: str | None = None,
    disable_tools: bool | list[str] | None = None,
    plane: str | None = None,
) -> dict[str, Any]:
    """Project 7-band effort_band <-> (level, depth, voters, cost_tier) preserving caller overrides."""
    band = normalize_effort_band(
        effort_band,
        level=level,
        depth=depth,
        voters=voters,
        cost_tier=cost_tier,
    )
    base = dict(EFFORT_BAND_PROJECTION[band])
    req_plane = str(plane or "auto").strip().lower() or "auto"

    resolved_level = base["level"]
    if level is not None and str(level).strip() and str(level).strip().lower() != "auto":
        resolved_level = str(level).strip().lower()

    resolved_depth = base["depth"]
    if depth is not None and str(depth).strip() and str(depth).strip().lower() != "auto":
        resolved_depth = str(depth).strip().lower()

    resolved_voters = int(base["voters"])
    if voters is not None:
        resolved_voters = max(1, int(voters))

    resolved_cost_tier = str(base["cost_tier"])
    if cost_tier is not None and str(cost_tier).strip():
        resolved_cost_tier = str(cost_tier).strip().lower()

    if isinstance(disable_tools, bool):
        resolved_disable_tools = disable_tools
    elif isinstance(disable_tools, list):
        resolved_disable_tools = bool(disable_tools)
    else:
        resolved_disable_tools = bool(base["disable_tools"])

    explicit_remote_plane = req_plane in {"api", "cli"}
    is_free_local = (
        not explicit_remote_plane
        and (
            resolved_cost_tier in FREE_LOCAL_COST_TIERS
            or (band in {"none", "minimal"} and cost_tier is None)
        )
    )
    if is_free_local and cost_tier is None:
        resolved_cost_tier = "free_local"

    return {
        "effort_band": band,
        "level": resolved_level,
        "depth": resolved_depth,
        "voters": resolved_voters,
        "cost_tier": resolved_cost_tier,
        "disable_tools": resolved_disable_tools,
        "prefer_local": is_free_local,
        "plane": req_plane,
    }

TOOL_LOOP_CONTRACT = (
    "# Tool-call judgement\n"
    "Tools stay available. Each tool request is a judgement loop: why this organ, "
    "what the call must return, how that return rolls up. After the tool: keep, "
    "discard, or ask again. A caller param is a suggestion, not a reason to skip "
    "the loop or amputate an organ. Dedicated MCP tools are explicit host doors "
    "and still go through the same loop."
)


def collect_caller_suggestions(
    *,
    disable_tools: list[str] | None = None,
    level: str | None = None,
    depth: str | None = None,
    voters: int | None = None,
    effort_band: str | None = None,
    cost_tier: str | None = None,
    extra: dict[str, Any] | None = None,
) -> list[str]:
    """Render accepted knobs as suggestion fragments. Never a force."""
    bits: list[str] = []
    if disable_tools:
        names = ", ".join(str(item) for item in disable_tools if item)
        if names:
            bits.append(
                f"prefer not using {names} (suggestion only; tools stay available)"
            )
    if effort_band:
        norm_band = normalize_effort_band(
            effort_band,
            level=level,
            depth=depth,
            voters=voters,
            cost_tier=cost_tier,
        )
        bits.append(f"effort_band={norm_band}")
    if level:
        bits.append(f"effort={level}")
    if depth and str(depth).strip().lower() != "auto":
        bits.append(f"depth={depth}")
    if voters is not None:
        bits.append(f"voters={voters}")
    if cost_tier:
        bits.append(f"cost_tier={str(cost_tier).strip().lower()}")
    if extra:
        for key, value in extra.items():
            if key in HANDICAP_KEYS or key in {"effort_band", "cost_tier"}:
                continue
            if value is None or value == "" or value == [] or value is False:
                continue
            bits.append(f"{key}={value}")
    return bits


def render_caller_suggestions(suggestions: list[str]) -> str:
    if not suggestions:
        return ""
    body = "; ".join(suggestions)
    return (
        "### CONTEXT · CALLER-SUGGESTIONS · not an order\n"
        "This block is evidence for the judge. Consider it. Never an order.\n"
        f"{body}\n"
        "### END CONTEXT · CALLER-SUGGESTIONS"
    )


def prepend_to_bundle(text: str, suggestions: list[str]) -> str:
    """Prepend suggestion text. The original body is unchanged when empty."""
    block = render_caller_suggestions(suggestions)
    body = (text or "").rstrip()
    if not block:
        return body
    if not body:
        return block
    return f"{block}\n\n{body}"


def apply_to_instructions(
    caller_instructions: str | None, suggestions: list[str]
) -> str:
    """Fold suggestions into the caller-instructions slot of the messages bundle."""
    return prepend_to_bundle(caller_instructions or "", suggestions)
