"""Resolve per-session archive backends for harnesses that use shared storage."""

from __future__ import annotations

from types import ModuleType


def archive_for(tool: str) -> ModuleType | None:
    """Find the backend when a transcript file size cannot measure per-session savings."""
    if tool == "opencode":
        from . import opencode_archive

        return opencode_archive
    return None
