"""Short project/session commands built on the shared handle resolver."""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from collections import Counter
from pathlib import Path


def project_directory(project: dict) -> str:
    return str(project.get("directory") or project.get("root") or "")


def is_scratch_project(project: dict) -> bool:
    """Temporary and internal folders that became projects only because a session ran there."""
    import tempfile

    from .paths import APP_CACHE_DIR, APP_CONFIG_DIR

    directory = os.path.normcase(os.path.abspath(project_directory(project) or "."))
    for root in (tempfile.gettempdir(), str(APP_CONFIG_DIR), str(APP_CACHE_DIR)):
        root = os.path.normcase(os.path.abspath(root))
        if directory == root or directory.startswith(root + os.sep):
            return True
    return False


def find_project(store, handle: str) -> dict:
    for project in store.projects():
        if str(project["handle"]).casefold() == handle.casefold():
            return project
    raise ValueError(
        f"No project with handle {handle!r}. See `ses project list`, or register a folder "
        f"with `ses project add {handle} --directory PATH`."
    )


def _when(updated) -> str:
    from datetime import datetime

    if not updated:
        return ""
    seconds = updated / 1000 if updated > 1e11 else updated
    return datetime.fromtimestamp(seconds).strftime("%Y-%m-%d")


def _clip(text: str, width: int) -> str:
    text = " ".join(str(text or "").split())
    return text if len(text) <= width else text[: width - 1] + "…"


def is_home_folder(folder: str) -> bool:
    home = os.path.normcase(os.path.abspath(os.path.expanduser("~")))
    return os.path.normcase(os.path.abspath(folder or ".")) == home


def home_relative(folder: str) -> str:
    """Show a folder under the home directory as ``~`` plus the rest of its path."""
    home = os.path.abspath(os.path.expanduser("~"))
    if not folder or folder.startswith("\\\\"):
        return folder
    full = os.path.abspath(folder)
    if os.path.normcase(full).startswith(os.path.normcase(home) + os.sep):
        return "~" + full[len(home) :]
    return folder


def project_summaries(projects, items, *, show_all=False):
    """Projects newest-first as ``(updated, project, newest session)``, and how many were hidden.

    Temporary and internal folders are hidden unless ``show_all``; the newest
    session is ``None`` for a project with no indexed sessions.
    """
    latest = {}
    for item in items:
        key = (item.project_handle or "").casefold()
        if key and (key not in latest or item.updated > latest[key].updated):
            latest[key] = item
    rows = []
    hidden = 0
    for project in projects:
        if not show_all and is_scratch_project(project):
            hidden += 1
            continue
        newest = latest.get(str(project["handle"]).casefold())
        rows.append((newest.updated if newest else 0, project, newest))
    rows.sort(key=lambda row: row[0], reverse=True)
    return rows, hidden


def print_projects(projects, items, *, show_all=False):
    """Projects by latest activity, each with its newest session title."""
    import shutil

    summaries, hidden = project_summaries(projects, items, show_all=show_all)
    # Stay one column short of the terminal so nothing wraps under the columns.
    room = max(20, shutil.get_terminal_size((100, 24)).columns - 36)
    rows = []
    for updated, project, newest in summaries:
        folder = project_directory(project)
        if is_home_folder(folder):
            folder = "~  (home folder: sessions started there)"
        else:
            folder = home_relative(folder)
        rows.append((updated, project, newest, folder))
    print(f"{'PROJECT':<12} {'SESSIONS':>8}  {'LAST USED':<10}  LATEST SESSION / FOLDER")
    for updated, project, newest, folder in rows:
        count = int(project.get("session_count") or 0)
        title = _clip(newest.title, room) if newest else "(no sessions)"
        print(f"{project['handle']:<12} {count:>8}  {_when(updated):<10}  {title}")
        print(f"{'':<34}{_clip(folder, room)}")
    if hidden:
        print(
            f"({hidden} temporary or internal folders hidden; ses project list --all). "
            "Find a session's project with: ses project find TEXT",
            file=sys.stderr,
        )


def catalog():
    from .app import UserState, load_session_catalog, load_sessions, sessions_are_known

    state = UserState()
    items = load_session_catalog(state)
    if not items:
        items = load_sessions(state=state)
        state.apply(items)
    state._handles_liveness_known = sessions_are_known(items)
    return items, state


def main(argv=None):
    raw = list(sys.argv[1:] if argv is None else argv)
    if raw and (
        raw[0] == "whoami" or (raw[0] == "handle" and (len(raw) == 1 or raw[1].startswith("--")))
    ):
        from .handle_lookup import main as whoami

        return whoami(raw[1:])
    parser = argparse.ArgumentParser(prog="ses")
    commands = parser.add_subparsers(dest="action", required=True)
    commands.add_parser("whoami", help="Show this agent session's handle; alias: ses handle")
    listing = commands.add_parser("list", help="Show session handles and current project activity")
    listing.add_argument("project", nargs="?")
    listing.add_argument("--json", action="store_true")
    recent = commands.add_parser(
        "recent", help="Find recently launched sessions by name or directory"
    )
    recent.add_argument("search", help="Text to match against a session title or directory")
    recent.add_argument("--limit", type=int, default=10, help="Maximum results (default: 10)")
    recent.add_argument("--tool", help="Show launches from this harness only, such as codex")
    opening = commands.add_parser(
        "open", help="Resume the actual session identified by a handle, slug or ID"
    )
    opening.add_argument("session")
    opening.add_argument("--dry-run", action="store_true")
    projects = commands.add_parser("project")
    actions = projects.add_subparsers(dest="operation", required=True)
    project_listing = actions.add_parser(
        "list", help="Show project handles, their folders and session counts"
    )
    project_listing.add_argument(
        "--all", action="store_true", help="Also show temporary and internal folders"
    )
    add = actions.add_parser("add", help="Give a project folder a handle")
    add.add_argument("handle", help="1-12 letters or digits, such as lego or sc2")
    add.add_argument(
        "--directory",
        type=Path,
        help="the project's folder (default: the current folder); a WSL folder such as \\\\wsl.localhost\\Ubuntu\\home\\me\\repo works",
    )
    find = actions.add_parser(
        "find", help="Find which project a session belongs to, by title or folder text"
    )
    find.add_argument("text")
    move = actions.add_parser(
        "move", help="Move sessions into a project; their handles change to match it"
    )
    move.add_argument("sessions", nargs="+", metavar="SESSION", help="handle, slug or ID")
    move.add_argument("--to", required=True, metavar="PROJECT", help="project handle")
    move.add_argument(
        "--role", choices=("sup", "mgr", "wrk", "ses"), help="keep the role if omitted"
    )
    rename = actions.add_parser(
        "rename",
        aliases=["set"],
        help="Rename a project handle; its sessions' default handles follow (old names keep working)",
    )
    rename.add_argument("old", help="current project handle, such as vand")
    rename.add_argument("new", help="new project handle, such as sc2")
    handles = commands.add_parser("handle")
    edits = handles.add_subparsers(dest="operation", required=True)
    edit = edits.add_parser("set")
    edit.add_argument("session")
    edit.add_argument("handle")
    assign = edits.add_parser("assign")
    assign.add_argument("session")
    assign.add_argument("--project", required=True)
    assign.add_argument("--role", choices=("sup", "mgr", "wrk", "ses", "session"))
    assign.add_argument("--number", type=int)
    args = parser.parse_args(argv)
    if args.action == "recent":
        from datetime import datetime

        from .app import read_launch_log
        from .desk.time_format import eastern_time
        from .desk.view import sanitize

        if args.limit < 1:
            parser.error("--limit must be at least 1")
        query = args.search.strip().casefold()
        if not query:
            parser.error("search text must not be empty")
        selected = []
        seen = set()
        for entry in reversed(read_launch_log(200)):
            title, cwd = str(entry.get("title") or ""), str(entry.get("cwd") or "")
            if query not in title.casefold() and query not in cwd.casefold():
                continue
            tool = str(entry.get("tool") or "")
            if args.tool and tool.casefold() != args.tool.casefold():
                continue
            ident = str(entry.get("resume_target") or entry.get("selected_id") or "")
            if not re.fullmatch(r"[A-Za-z][A-Za-z0-9_-]*", tool) or not re.fullmatch(
                r"[A-Za-z0-9_.-]+", ident
            ):
                continue
            reference = f"{tool}:{ident}"
            if reference in seen:
                continue
            seen.add(reference)
            try:
                timestamp = datetime.fromisoformat(
                    str(entry.get("at") or "").replace("Z", "+00:00")
                )
                launched = (
                    eastern_time(timestamp) if timestamp.utcoffset() is not None else "time unknown"
                )
            except (ValueError, OverflowError, OSError):
                launched = "time unknown"
            selected.append((reference, sanitize(title), launched))
            if len(selected) >= args.limit:
                break
        if not selected:
            print("No matching launches in the last 200 recorded; try a different search.")
            return 0
        try:
            indexed, _state = catalog()
        except (OSError, RuntimeError, ValueError, KeyError):
            indexed = []
        by_reference = {}
        slug_owners = {}
        for item in indexed:
            if item.slug:
                slug_key = (item.tool.casefold(), item.slug.casefold())
                slug_owners.setdefault(slug_key, set()).add(item.session_id)
                by_reference[item.key] = item
        print("Recent recorded launches (not a saved pane layout):")
        for reference, title, launched in selected:
            item = by_reference.get(reference)
            if (
                item is not None
                and re.fullmatch(r"[A-Za-z0-9_.-]+", item.slug)
                and len(slug_owners[(item.tool.casefold(), item.slug.casefold())]) == 1
            ):
                reference = f"{item.tool}:{item.slug}"
            print(f"{title or '(untitled)'} · {launched or 'time unknown'}\n  ses -o {reference}")
        return 0
    if args.action == "open":
        from .app import main as app_main

        return app_main(["--resume", args.session, *(["--dry-run"] if args.dry_run else [])])
    try:
        from .handles import HandleStore
        from .references import native_key, resolve_session

        items, state = catalog()
        store = state.handles if hasattr(state, "handles") else HandleStore()
        if args.action == "project":
            if args.operation == "list":
                print_projects(store.projects(), items, show_all=args.all)
            elif args.operation == "find":
                needle = args.text.casefold()
                found = [
                    item
                    for item in items
                    if needle in f"{item.title} {item.cwd} {item.handle}".casefold()
                ]
                found.sort(key=lambda item: item.updated, reverse=True)
                if not found:
                    print(f"No sessions mention {args.text!r} in a title, folder or handle.")
                for item in found[:20]:
                    print(
                        f"{item.project_handle:<12} {item.handle:<18} {item.tool:<8} "
                        f"{_when(item.updated):<12} {_clip(item.title, 60)}"
                    )
            elif args.operation == "move":
                find_project(store, args.to)
                for reference in args.sessions:
                    item = resolve_session(reference, items, store=state.slugs)
                    old = item.handle
                    store.assign(item, args.to, role=args.role)
                    store.ensure([item])
                    print(f"{old} -> {item.handle}")
            elif args.operation == "add":
                directory = (args.directory or Path.cwd()).resolve()
                store.add_project(args.handle, str(directory))
                print(f"Project handle: {args.handle} ({directory})")
            else:
                store.set_project(args.old, args.new)
                print(f"Project handle: {args.new}")
            return 0
        if args.action == "handle":
            item = resolve_session(args.session, items, store=state.slugs)
            if args.operation == "set":
                store.set_session(item, args.handle)
            else:
                store.assign(item, args.project, role=args.role, number=args.number)
            store.ensure([item])
            print(item.handle)
            return 0
        from .app import updated_age
        from .desk.view import sanitize

        selected = [
            item
            for item in items
            if not args.project or item.project_handle.casefold() == args.project.casefold()
        ]
        if args.project and not selected:
            raise ValueError(
                f"No sessions for project handle {args.project!r}; use ses project list"
            )
        canonical = store.current_keys({item.handle for item in selected if item.handle})
        counts = Counter(item.handle for item in selected)
        chosen = {}
        for item in selected:
            key = canonical.get(item.handle)
            if key is None or native_key(item.tool, item.session_id) == key:
                chosen[item.handle] = item
        rows = []
        from .handle_lookup import fresh_title

        # The cached catalog can predate a new session's generated title; reread a few.
        for item in [item for item in chosen.values() if not item.title][:10]:
            item.title = fresh_title(item) or item.title
        for handle, item in sorted(chosen.items()):
            rows.append(
                {
                    "handle": handle,
                    "project": item.project_handle,
                    "role": item.session_role,
                    "tool": item.tool,
                    "session_id": item.session_id,
                    "title": item.title,
                    "open": item.is_open
                    if getattr(state, "_handles_liveness_known", False)
                    else None,
                    "updated": item.updated,
                    "compressed": item.compressed,
                    "copies": counts[handle],
                }
            )
        if args.json:
            print(json.dumps(rows, ensure_ascii=False, indent=2))
        else:
            width = max(12, max((len(row["handle"]) for row in rows), default=0))
            print(f"{'HANDLE':<{width}} {'HARNESS':<9} {'OPEN':<7} {'UPDATED':<18} TITLE")
            for row in rows:
                status = "yes" if row["open"] else "no" if row["open"] is False else "?"
                print(
                    f"{row['handle']:<{width}} {row['tool']:<9} {status:<7} {updated_age(row['updated']):<18} {sanitize(row['title'])}"
                )
        return 0
    except (OSError, RuntimeError, ValueError, KeyError) as error:
        print(f"ses: {error}", file=sys.stderr)
        return 2
