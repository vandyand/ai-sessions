"""Who is submitting a job, and the highest priority they may use."""

from __future__ import annotations

import os
import sqlite3

PRIVILEGED_ROLES = frozenset({"sup", "mgr", "desk"})
SESSION_MAX_PRIORITY = 7
MAX_PRIORITY = 10
# Set inside agent sessions; with none of them, the submitter is the user at a terminal.
SESSION_ENV = (
    "AI_SESSIONS_MESSAGE_FROM",
    "CLAUDECODE",
    "CLAUDE_CODE_SESSION_ID",
    "CODEX_THREAD_ID",
    "GROK_SESSION_ID",
    "OPENCODE_SESSION_ID",
)


def in_session() -> bool:
    return any(os.environ.get(key) for key in SESSION_ENV)


def current_address() -> str:
    """This session's harness:session-id address, or "" when it cannot be told."""
    if os.environ.get("AI_SESSIONS_MESSAGE_FROM"):
        return os.environ["AI_SESSIONS_MESSAGE_FROM"]
    try:
        from ..handle_lookup import current_identity

        tool, ident = current_identity()
        return f"{tool}:{ident}" if tool and ident else ""
    except Exception:
        return ""


def handle_and_role(address: str) -> tuple[str, str]:
    """(handle, role) from the handle registry, or ("", "") when unknown."""
    tool, _, session_id = (address or "").partition(":")
    if not tool or not session_id:
        return "", ""
    from ..handles import HandleStore

    try:
        with HandleStore()._connection(readonly=True) as connection:
            if connection is None:
                return "", ""
            row = connection.execute(
                "SELECT l.handle, l.role FROM handle_members m JOIN handle_logicals l "
                "ON l.id = m.logical_id WHERE m.tool = ? AND m.session_id = ? LIMIT 1",
                (tool, session_id),
            ).fetchone()
    except (OSError, sqlite3.Error):
        return "", ""
    return (row["handle"], row["role"]) if row else ("", "")


def max_priority(session: bool, role: str) -> int:
    """The user and sup/mgr/desk sessions may use 1-10; every other session 1-7."""
    return MAX_PRIORITY if not session or role in PRIVILEGED_ROLES else SESSION_MAX_PRIORITY
