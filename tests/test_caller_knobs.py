from __future__ import annotations

from unigrok_public.caller_knobs import (
    EFFORT_BAND_PROJECTION,
    EFFORT_BANDS,
    FREE_LOCAL_COST_TIERS,
    apply_to_instructions,
    collect_caller_suggestions,
    normalize_effort_band,
    project_effort_band,
)


def test_disable_tools_is_a_suggestion_not_a_force() -> None:
    bits = collect_caller_suggestions(disable_tools=["web", "x_search"])
    assert bits
    joined = " ".join(bits)
    assert "web" in joined
    assert "suggestion" in joined
    assert "tools stay available" in joined


def test_empty_knobs_leave_instructions_unchanged() -> None:
    assert apply_to_instructions("Stay concise", []) == "Stay concise"


def test_suggestions_prepend_without_dropping_caller_text() -> None:
    text = apply_to_instructions(
        "Stay concise",
        collect_caller_suggestions(disable_tools=["web"]),
    )
    assert "Stay concise" in text
    assert "CALLER-SUGGESTIONS" in text
    assert "not an order" in text


def test_seven_band_effort_continuum_projection_and_free_local() -> None:
    assert EFFORT_BANDS == (
        "none",
        "minimal",
        "low",
        "medium",
        "high",
        "extra-high",
        "max",
    )
    assert "free_local" in FREE_LOCAL_COST_TIERS
    assert set(EFFORT_BAND_PROJECTION.keys()) == set(EFFORT_BANDS)

    p_none = project_effort_band("none")
    assert p_none["effort_band"] == "none"
    assert p_none["cost_tier"] == "free_local"
    assert p_none["prefer_local"] is True
    assert p_none["disable_tools"] is True
    assert p_none["depth"] == "minimal"
    assert p_none["voters"] == 1

    p_min = project_effort_band("minimal")
    assert p_min["effort_band"] == "minimal"
    assert p_min["cost_tier"] == "free_local"
    assert p_min["prefer_local"] is True
    assert p_min["disable_tools"] is False
    assert p_min["depth"] == "minimal"
    assert p_min["voters"] == 1

    p_low = project_effort_band("low")
    assert p_low["level"] == "low"
    assert p_low["voters"] == 1
    assert p_low["prefer_local"] is False

    p_med = project_effort_band("medium")
    assert p_med["level"] == "medium"
    assert p_med["voters"] == 1

    p_high = project_effort_band("high")
    assert p_high["level"] == "high"
    assert p_high["depth"] == "deep"
    assert p_high["voters"] == 1

    p_xhigh = project_effort_band("extra-high")
    assert p_xhigh["level"] == "extra-high"
    assert p_xhigh["depth"] == "deep"
    assert p_xhigh["voters"] >= 2

    p_max = project_effort_band("max")
    assert p_max["level"] == "max"
    assert p_max["depth"] == "deep"
    assert p_max["voters"] >= 2


def test_effort_band_preserves_explicit_caller_overrides_and_plane() -> None:
    overridden = project_effort_band(
        "none",
        level="high",
        depth="deep",
        voters=4,
        plane="api",
    )
    assert overridden["effort_band"] == "none"
    assert overridden["level"] == "high"
    assert overridden["depth"] == "deep"
    assert overridden["voters"] == 4
    assert overridden["plane"] == "api"
    assert overridden["prefer_local"] is False

    assert normalize_effort_band(cost_tier="free_local", depth="minimal") == "none"
    assert normalize_effort_band(cost_tier="free_local", level="fast") == "minimal"
    assert normalize_effort_band(voters=3) == "max"
    assert normalize_effort_band(voters=2) == "extra-high"

