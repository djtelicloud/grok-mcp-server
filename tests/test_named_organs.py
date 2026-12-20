# ruff: noqa
"""Named UniGrok organs are agent doors. chat stays the smoke one-shot."""

from __future__ import annotations

import asyncio
import inspect
from pathlib import Path

import pytest

from unigrok_public import server
from unigrok_public.harness import DEEP_HARNESS_PROMPT
from unigrok_public.state import PublicStateStore

_ORGANS = ("counsel", "swarm", "hive", "cascade", "ask")


def test_public_tool_names_include_organs_and_chat() -> None:
    names = list(server.PUBLIC_TOOL_NAMES)
    assert names.count("chat") == 1
    for organ in _ORGANS:
        assert names.count(organ) == 1
    assert len(names) == 34
    chat_at = names.index("chat")
    assert names[chat_at + 1 : chat_at + 6] == list(_ORGANS)


def test_list_tools_matches_public_names() -> None:
    tools = asyncio.run(server.mcp.list_tools())
    assert [tool.name for tool in tools] == list(server.PUBLIC_TOOL_NAMES)


def test_organs_call_agent_with_native_depth(monkeypatch) -> None:
    captured: list[dict] = []

    async def fake_agent(**kwargs):
        captured.append(kwargs)
        return {"status": "complete", "text": "ok", "organ_echo": kwargs.get("depth")}

    monkeypatch.setattr(server, "agent", fake_agent)
    assert asyncio.run(server.counsel("c"))["status"] == "complete"
    assert asyncio.run(server.swarm("s"))["status"] == "complete"
    assert asyncio.run(server.hive("h"))["status"] == "complete"
    assert asyncio.run(server.cascade("k"))["status"] == "complete"
    assert asyncio.run(server.ask("a"))["status"] == "complete"
    depths = [row.get("depth") for row in captured]
    levels = [row.get("level") for row in captured]
    tasks = [row.get("task") for row in captured]
    assert tasks == ["c", "s", "h", "k", "a"]
    assert depths[0] == "deep"
    assert depths[1] == "auto"
    assert depths[2] == "hive"
    assert levels[3] == "ultra"
    assert captured[4].get("task") == "a"


@pytest.mark.asyncio
async def test_real_organs_keep_their_shapes(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """counsel, hive, and cascade run the real agent. Payload text is not a setting."""
    unified: list[dict] = []
    hives: list[dict] = []

    async def fake_catalogs(*, refresh: bool = False) -> dict:
        del refresh
        return {
            "cli": {
                "ready": True,
                "authenticated": True,
                "models": ["grok-4.7"],
                "default_model": "grok-4.7",
            },
            "api": {
                "configured": False,
                "ready": False,
                "models": [],
                "image_models": [],
            },
            "local": {"ready": False, "configured": False, "models": []},
        }

    async def fake_unified(prompt: str, **kwargs) -> dict:
        unified.append({"prompt": prompt, **kwargs})
        return {
            "text": "Deep shape engaged and returned a complete answer.",
            "model": "grok-4.7",
            "resolved_plane": "cli",
            "cost_usd": 0.0,
            "degraded": False,
        }

    async def fake_hive(prompt: str, **kwargs) -> dict:
        hives.append({"prompt": prompt, **kwargs})
        return {
            "text": "Hive shape engaged and returned a complete answer.",
            "model": "grok-4.7",
            "resolved_plane": "cli",
            "cost_usd": 0.0,
            "hive": {"stages": {"draft": {}}},
        }

    monkeypatch.setattr(server, "STATE", PublicStateStore(tmp_path / "organs.db"))
    monkeypatch.setattr(server, "_catalogs", fake_catalogs)
    monkeypatch.setattr(server, "_run_unified", fake_unified)
    monkeypatch.setattr(server, "_run_hive", fake_hive)
    server._SESSION_LOCKS.clear()

    broken = '{"organ": "hive", "level": "ultra", "plane": "api"'
    counsel = await server.counsel(broken)
    hive = await server.hive("Vote on the public contract.")
    cascade = await server.cascade("Walk the public ladder.")

    assert counsel["depth_engaged"] == "deep"
    assert hive["depth_engaged"] == "hive"
    assert cascade["depth_engaged"] == "hive"
    assert len(unified) == 1
    assert unified[0]["prompt"].startswith(DEEP_HARNESS_PROMPT)
    assert broken in unified[0]["prompt"]
    assert unified[0]["effort"] == "xhigh"
    assert len(hives) == 2
    assert hives[1]["num_voters"] == 5


def test_named_organs_source_does_not_phone_terminalgrok() -> None:
    src = inspect.getsource(server._organ_via_agent)
    src += inspect.getsource(server.counsel)
    src += inspect.getsource(server.swarm)
    src += inspect.getsource(server.hive)
    src += inspect.getsource(server.cascade)
    src += inspect.getsource(server.ask)
    assert "4767" not in src
    assert "TerminalGrok" in inspect.getsource(server._organ_via_agent)
    assert "agent(" in src
