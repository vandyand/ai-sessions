"""Sessions are titled with their handle, so each harness shows it in its own tab.

The title a session had before (its own generated title, or one a person
chose) is kept in the handle registry's title history and shown as the
session's description wherever a list would otherwise show only handles.
"""

from __future__ import annotations

import os
from collections.abc import Iterable

# (tool, session_id) -> description, filled whenever a catalog is applied.
DESCRIPTIONS: dict[tuple[str, str], str] = {}


def description(item) -> str:
    return DESCRIPTIONS.get((item.tool, item.session_id), "")


def load_descriptions(store) -> None:
    try:
        found = store.descriptions()
    except (OSError, ValueError):
        return
    DESCRIPTIONS.clear()
    DESCRIPTIONS.update(found)


def _is_agent(item) -> bool:
    """Subagents and SDK or non-interactive runs. Hidden sessions are still people's."""
    from .model import SourceKind

    return bool(getattr(item, "parent_id", "")) or (
        getattr(item, "source", SourceKind.INTERACTIVE) != SourceKind.INTERACTIVE
    )


def enabled() -> bool:
    return os.environ.get("AI_SESSIONS_HANDLE_TITLES", "1") != "0"


def titled_by_handle(item) -> bool:
    """Whether ``item`` should carry its handle as its title in its harness."""
    return bool(
        enabled()
        and getattr(item, "handle", "")
        and not getattr(item, "compressed", False)
        and not _is_agent(item)
    )


def keep_published(state, items: Iterable) -> None:
    """Show a published handle even while a cached catalog has the old harness title.

    ``apply_choices`` lets a differing harness title win over a saved name, since
    that usually means a rename made in the harness. For a handle we published,
    a stale catalog is the likelier cause, and letting it win would put the old
    title back on the next launch.
    """
    for item in items:
        handle = getattr(item, "handle", "")
        if (
            handle
            and item.title != handle
            and state.names.get(state.stable_key(item.key)) == handle
        ):
            item.title = handle
            item.named = item.renamed = True


def launch_title(item, title: str) -> str:
    """The name a launch gives ``item``: its handle when it is titled by handle."""
    return item.handle if titled_by_handle(item) else title


def wants_handle_title(item, state=None) -> bool:
    """Human-facing sessions with a handle whose title is not that handle yet.

    A handle already published is not published again: a cached catalog keeps
    the harness's old title until it is rediscovered, and must not cause a
    rename on every load.
    """
    if state is not None and state.names.get(state.stable_key(item.key)) == item.handle:
        return False
    return bool(
        item.handle
        and item.title != item.handle
        and not getattr(item, "compressed", False)
        and not _is_agent(item)
    )


def sync_titles(state, items: Iterable, *, dry_run: bool = False) -> list[tuple]:
    """Title every eligible session with its handle; return (item, old, note) per change.

    The old title is recorded first, so a failed rename loses nothing.
    """
    from .app import rename_session

    if not enabled():
        return []
    changed = []
    for item in list(items):
        if not wants_handle_title(item, state):
            continue
        old, handle = item.title, item.handle
        if dry_run:
            changed.append((item, old, ""))
            continue
        state.handles.record_title(item, old, handle)
        try:
            note = rename_session(state, item, handle)
        except (OSError, ValueError) as error:
            note = str(error)
        # Grok's publisher answers with the name itself; that is not a problem.
        note = "; ".join(part for part in note.split("; ") if part.rsplit(": ", 1)[-1] != handle)
        for target in [item, *state.conversation_copies(item)]:
            target.title, target.named = handle, True
        changed.append((item, old, note))
    if changed and not dry_run:
        load_descriptions(state.handles)
    return changed


def sync_quietly(state, items: Iterable) -> str:
    """``sync_titles`` for code paths that must not fail; returns a short note."""
    try:
        changed = sync_titles(state, items)
    except Exception as error:  # noqa: BLE001 - titles are a convenience, never a blocker
        return f"could not set handle titles: {error}"
    notes = [note for _, _, note in changed if note]
    return "; ".join(notes[:3])
