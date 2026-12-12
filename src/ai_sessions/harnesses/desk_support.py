"""Native provider details for the project conversation launcher."""

from __future__ import annotations

import uuid

from ..capabilities import Unsupported

TOOLS = ("claude", "codex", "grok", "opencode")
DEFAULT_TOOL = "claude"
DEFAULT_WAKE_TOOL = "codex"
WAKE_TOOLS = (DEFAULT_WAKE_TOOL, "opencode")


def wake_requires_storage(tool):
    return tool == "opencode"


def wake_coordinator(source):
    tool = source["tool"]
    if tool not in WAKE_TOOLS:
        raise ValueError("wake supports Codex and managed OpenCode coordinators")
    if wake_requires_storage(tool):
        from .desk_wake_opencode import receiver_for

        receiver = receiver_for(source["session_id"], source.get("home"), source["storage"])
        if not receiver:
            raise ValueError("open the exact OpenCode coordinator with sessions messaging enabled")
        return {
            "tool": tool,
            "home": receiver["home"],
            "generation": receiver["generation"],
            "storage": receiver["storage"],
        }

    from .messaging_codex import _generation
    from .messaging_rpc import codex_home

    home = codex_home(source.get("home"))
    generation = _generation(home)
    if not generation:
        raise ValueError("the coordinator runtime is unavailable")
    return {"tool": tool, "home": str(home), "generation": generation}


def wake_runtime(config, **kwargs):
    tool = config.get("tool", DEFAULT_WAKE_TOOL)
    if tool == DEFAULT_WAKE_TOOL:
        from ..desk.wake import CodexWakeRuntime

        return CodexWakeRuntime(config.get("home"), config["generation"], **kwargs)
    if wake_requires_storage(tool):
        from .desk_wake_opencode import OpenCodeWakeRuntime

        return OpenCodeWakeRuntime(
            config["home"], config["generation"], config["storage"], **kwargs
        )
    raise ValueError("unsupported coordinator wake runtime")


def arguments(tool, session_id, *, fresh, prompt):
    if tool == "claude":
        return (
            ["--session-id", session_id, "--name", "Project conversation", prompt]
            if fresh
            else ["--resume", session_id, prompt]
        )
    if tool == "codex":
        return ["resume", session_id, prompt]
    if tool == "grok":
        return ["--session-id", session_id, prompt] if fresh else ["--resume", session_id, prompt]
    if tool == "opencode":
        return ["--session", session_id, "--prompt", prompt]
    raise ValueError(f"Unsupported Desk conversation harness: {tool}")


def missing_can_start(tool):
    return tool in ("claude", "grok")


def create_id(adapter, folder, name, *, model=None):
    if adapter.name in ("claude", "grok"):
        return str(uuid.uuid4())
    if isinstance(adapter.create_session, Unsupported):
        raise ValueError("This harness cannot create a persistent project conversation")
    options = {"model": model} if model is not None else {}
    return adapter.create_session(cwd=str(folder), name=f"Project: {name}", **options).session_id
