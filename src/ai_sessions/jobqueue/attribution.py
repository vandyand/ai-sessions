"""Which agent session owns a process: used by the watchdog where ai-sessions is installed.

The watchdog first reads the session ids a harness puts in its children's
environment. When those are missing, it asks here: the harness adapter maps a
running harness process (pid and start time) to its native session, the same
check ``ses whoami`` uses for the current session.
"""

from __future__ import annotations

from ..capabilities import Unsupported
from ..registry import REGISTRY
from .identity import handle_and_role


def address_for_harness(pid: int, started: float) -> str:
    """harness:session-id for a running harness process, or "" when it cannot be told."""
    import psutil

    try:
        name = psutil.Process(pid).name().casefold()
    except psutil.Error:
        return ""
    for adapter in REGISTRY.adapters():
        if name not in adapter.liveness_executables:
            continue
        if isinstance(adapter.current_session, Unsupported):
            return ""
        ref = adapter.current_session(pid, started)
        return f"{adapter.name}:{ref.session_id}" if ref is not None else ""
    return ""


def handle_for(address: str) -> str:
    return handle_and_role(address)[0]
