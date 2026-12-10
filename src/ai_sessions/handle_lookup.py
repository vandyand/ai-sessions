"""Current-session handle lookup; never launches or stops a native harness."""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
from pathlib import Path

from .capabilities import Unsupported
from .registry import REGISTRY


def strip_extended_prefix(value: str) -> str:
    from .app import strip_extended_prefix as strip

    return strip(value)


def catalog():
    from .app import UserState, load_session_catalog

    state = UserState()
    return load_session_catalog(state) or [], state


def _managed_native_session():
    from .detached import running_here

    found = running_here()
    # The remembered launcher can be cmd.exe rather than the native harness.
    # Prefer the nearest actual harness's generation-checked identity, including
    # native sessions started outside a managed launcher.
    import psutil

    try:
        for process in psutil.Process().parents():
            name = process.name().casefold()
            for adapter in REGISTRY.adapters():
                if name in adapter.liveness_executables and not isinstance(
                    adapter.current_session, Unsupported
                ):
                    ref = adapter.current_session(process.pid, process.create_time())
                    if ref is not None:
                        return adapter.name, ref
                    return adapter.name, None
    except psutil.Error:
        pass
    if found is not None:
        _, entry = found
        adapter = REGISTRY.get(str(entry.get("tool", "")))
        if not isinstance(adapter.current_session, Unsupported):
            ref = adapter.current_session(int(entry["pid"]), float(entry["started"]))
            if ref is not None:
                return adapter.name, ref
        # A remembered launch is harness evidence, not proof of the current
        # thread after an in-process session switch.
        return adapter.name, None
    return None


def managed_session():
    found = _managed_native_session()
    return (found[0], found[1].session_id if found[1] else "") if found else None


def fresh_title(item) -> str:
    """Reread one session's title from its harness; empty when unavailable."""
    from .app import session_from_native
    from .discovery import HarnessContext
    from .model import NativeRef

    adapter = REGISTRY.get(item.tool)
    if isinstance(adapter.rediscover, Unsupported):
        return ""
    try:
        rows = adapter.rediscover(
            HarnessContext.create(use_cache=False), [NativeRef(item.session_id, item.storage)]
        )
    except (OSError, ValueError):
        return ""
    for row in rows:
        if row.session_id == item.session_id:
            return session_from_native(row).title
    return ""


def register_current(tool, ident, items, state):
    """Reread one process-verified native file; never pick a copy by title or age."""
    from .app import load_session_catalog, save_session_catalog, session_from_native
    from .discovery import HarnessContext

    found = _managed_native_session()
    if not found or found[0] != tool or found[1] is None or found[1].session_id != ident:
        return []
    ref = found[1]
    adapter = REGISTRY.get(tool)
    if isinstance(adapter.rediscover, Unsupported):
        return []
    context = HarnessContext.create(use_cache=False)
    rows = [
        row
        for row in adapter.rediscover(context, [ref])
        if row.tool == tool and row.session_id == ident
    ]
    if len(rows) > 1:
        raise ValueError("More than one native home matches this identity; registration refused.")
    if not rows or Path(rows[0].storage).resolve() != Path(ref.storage).resolve():
        return []
    item = session_from_native(rows[0])
    # Recheck the catalog before merging; never discard other cached harnesses.
    latest = load_session_catalog()
    merged = {(row.tool, row.session_id, row.storage): row for row in [*items, *latest]}
    conflicts = [row for row in merged.values() if row.tool == tool and row.session_id == ident]
    if any(Path(row.storage).resolve() != Path(ref.storage).resolve() for row in conflicts):
        raise ValueError("More than one native home matches this identity; registration refused.")
    state.apply([item], check_copies=False)
    merged[(item.tool, item.session_id, item.storage)] = item
    save_session_catalog(merged.values())
    # The menu's cache writer is best-effort; whoami must not claim registration
    # succeeded if the next assign/open command still cannot find this session.
    persisted = [
        row for row in load_session_catalog() if row.tool == tool and row.session_id == ident
    ]
    if len(persisted) != 1 or Path(persisted[0].storage).resolve() != Path(ref.storage).resolve():
        raise RuntimeError("Could not persist this session's catalog registration; retry whoami.")
    return [item]


def terminal_session():
    """The session this Windows Terminal window last recorded, if any."""
    from .detached import remembered, terminal_id

    terminal = terminal_id()
    if not terminal:
        return None
    return terminal, remembered().get(terminal)


def current_identity():
    candidates = set()
    for adapter in REGISTRY.adapters():
        key = adapter.messaging.sender_environment if adapter.messaging else ""
        ident = os.environ.get(key, "") if key else ""
        if ident:
            candidates.add((adapter.name, ident))
    managed = managed_session()
    if managed is not None:
        # Switching harnesses can leave the previous harness's environment in
        # the process tree. A verified current harness takes precedence. Its
        # native per-turn ID can in turn supersede its remembered launch ID.
        same_harness = [entry for entry in candidates if entry[0] == managed[0]]
        if len(same_harness) == 1:
            return same_harness[0]
        if managed[1]:
            return managed
    elif len(candidates) == 1:
        return next(iter(candidates))
    raise ValueError(
        'Run ! ses whoami inside an agent session; from a separate shell, use ses -q "session title".'
    )


def _terminal_state(entry: dict) -> str:
    """Whether the harness a tab record names still runs, exited, or was lost."""
    if entry.get("closed"):
        return "closed"
    from .detached import _same_process

    if _same_process(int(entry.get("pid", 0) or 0), float(entry.get("started", 0) or 0)):
        return "running"
    return "detached" if entry.get("detached") else "lost"


_STATE_TEXT = {
    "running": "running",
    "closed": "closed; sessions --reopen opens it here",
    "detached": "detached; sessions --reattach brings it back",
    "lost": "lost its terminal; sessions --reattach brings it back",
}


def same_entry(entry, tool, ident) -> bool:
    return bool(entry) and entry.get("tool") == tool and entry.get("session_id") == ident


def _native_item(tool, ident, cwd, state):
    """One session read from its harness, with the state a catalog row would carry."""
    if tool not in REGISTRY:
        return []
    adapter = REGISTRY.get(tool)
    if isinstance(adapter.resolve, Unsupported):
        return []
    from .new_session import _from_ref

    try:
        ref = adapter.resolve(ident)
        item = _from_ref(adapter, ref, cwd) if ref is not None else None
    except (OSError, ValueError):
        return []
    if item is None:
        return []
    state.apply([item], check_copies=False)
    return [item]


def resolve_identity() -> dict:
    """This session's identity, the same from inside an agent or from its terminal.

    Inside an agent session the harness's own identity wins.  From a plain
    shell, the session this Windows Terminal tab last ran is used instead.
    """
    recorded = terminal_session()
    terminal, entry = recorded if recorded is not None else ("", None)
    try:
        tool, ident = current_identity()
        inside = True
    except ValueError:
        if not entry:
            if terminal:
                raise ValueError(
                    f"No session is recorded for this terminal ({terminal}), and this shell "
                    'is not inside an agent session. Find one with ses -q "session title".'
                ) from None
            raise
        tool, ident = str(entry.get("tool") or ""), str(entry.get("session_id") or "")
        inside = False
    items, state = catalog()
    matches = [item for item in items if item.tool == tool and item.session_id == ident]
    if not matches and inside:
        matches = register_current(tool, ident, items, state)
    elif not matches and same_entry(entry, tool, ident):
        # A session started moments ago is not in the cached catalog yet; its
        # handle was filed when it started, so read the session itself.
        matches = _native_item(tool, ident, str(entry.get("cwd") or ""), state)
    if len(matches) > 1:
        raise ValueError("More than one native home matches this identity; use the sessions menu.")
    if not matches and inside:
        raise ValueError(
            "This session is not indexed yet and its transcript could not be verified; retry after its first message."
        )
    item = matches[0] if matches else None
    if item is not None:
        if not item.handle:
            state.handles.ensure([item])
        if not item.title:
            # The cached catalog can predate the harness's generated title.
            item.title = fresh_title(item) or item.title
        from .handle_titles import description, load_descriptions, sync_quietly

        if inside:
            sync_quietly(state, [item])
        load_descriptions(state.handles)
        history = state.handles.title_history(item)
    same = same_entry(entry, tool, ident)
    if inside:
        status = "running"
    elif same:
        status = _terminal_state(entry)
    else:
        status = ""
    return {
        "handle": item.handle if item else "",
        "description": description(item) if item else "",
        "title_history": history if item else [],
        "title": (item.title if item else "") or ((entry or {}).get("title", "") if same else ""),
        "project": item.project_handle if item else "",
        "tool": tool,
        "session_id": ident,
        "cwd": strip_extended_prefix(
            (item.cwd if item else "") or ((entry or {}).get("cwd", "") if same else "")
        ),
        "terminal": terminal,
        "state": status,
        "pid": int((entry or {}).get("pid", 0) or 0) if same else 0,
    }


def _show(prog: str, description: str, argv) -> int:
    parser = argparse.ArgumentParser(prog=prog, description=description)
    output = parser.add_mutually_exclusive_group()
    output.add_argument("--short", action="store_true", help="Print only the handle")
    output.add_argument("--json", action="store_true", help="Print structured identity")
    args = parser.parse_args(argv)
    try:
        row = resolve_identity()
    except (OSError, RuntimeError, ValueError, KeyError) as error:
        print(f"ses: {error}", file=sys.stderr)
        return 2
    if args.short:
        print(row["handle"] or row["session_id"])
        return 0
    if args.json:
        print(json.dumps(row, ensure_ascii=False))
        return 0
    from .app import ellipsize
    from .desk.view import sanitize

    width = max(12, shutil.get_terminal_size((100, 24)).columns - 13)
    tool = row["tool"]
    lines = [
        ("Handle", row["handle"] or "(none yet)"),
        ("Title", ellipsize(sanitize(row["title"]), width)),
        ("Description", ellipsize(sanitize(row["description"]), width)),
        ("Project", row["project"]),
        ("Harness", REGISTRY.get(tool).label if tool in REGISTRY else tool),
        ("Session", row["session_id"]),
        ("Directory", row["cwd"]),
        ("Terminal", row["terminal"] or "(not Windows Terminal)"),
        ("State", _STATE_TEXT.get(row["state"], row["state"])),
    ]
    print("\n".join(f"{name + ':':<13}{value}" for name, value in lines if value))
    return 0


def identify(argv=None) -> int:
    """Same as ``ses whoami``: one identity wherever it runs."""
    return _show(
        "sessions identify",
        "Show this session's handle, title, project, folder and terminal. Same as ses whoami.",
        argv,
    )


def main(argv=None):
    return _show(
        "ses whoami",
        "Show this session's handle, title, project, folder and terminal. Same as sessions identify.",
        argv,
    )
