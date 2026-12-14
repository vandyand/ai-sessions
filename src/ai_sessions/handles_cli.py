"""Short project/session commands built on the shared handle resolver."""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from collections import Counter
from pathlib import Path
from typing import Any, NamedTuple

UNFILED_LABEL = "Unfiled"
UNFILED_NOTE = "sessions in no single project; ses project move files them"


def project_directory(project: dict) -> str:
    """A project's first folder, or "" for Unfiled and projects without one."""
    folders = project_folders(project)
    return folders[0] if folders else ""


def project_folders(project: dict) -> list[str]:
    """All of a project's folders, oldest first."""
    if project.get("unfiled"):
        return []
    folders = [str(folder) for folder in project.get("folders") or () if folder]
    if not folders and "folders" not in project:
        folder = str(project.get("directory") or project.get("root") or "")
        folders = [folder] if folder else []
    return folders


def project_folder_for(project: dict, cwd: str = "") -> str:
    """The folder a new session in the project starts in.

    The folder holding ``cwd`` (the deepest, if several) when there is one,
    else the folder added first.
    """
    folders = project_folders(project)
    if cwd and not cwd.startswith("\\\\"):
        here = os.path.normcase(os.path.abspath(cwd))
        holding = [
            folder
            for folder in folders
            if not folder.startswith("\\\\")
            and (
                here == os.path.normcase(os.path.abspath(folder))
                or here.startswith(
                    os.path.normcase(os.path.abspath(folder)).rstrip(os.sep) + os.sep
                )
            )
        ]
        if holding:
            return max(holding, key=len)
    return folders[0] if folders else ""


def is_scratch_project(project: dict) -> bool:
    """Temporary and internal folders that became projects only because a session ran there."""
    import tempfile

    from .paths import APP_CACHE_DIR, APP_CONFIG_DIR

    folders = project_folders(project)
    if not folders:
        return False
    roots = [
        os.path.normcase(os.path.abspath(root))
        for root in (tempfile.gettempdir(), str(APP_CONFIG_DIR), str(APP_CACHE_DIR))
    ]
    for folder in folders:
        directory = os.path.normcase(os.path.abspath(folder))
        if not any(directory == root or directory.startswith(root + os.sep) for root in roots):
            return False
    return True


def is_agent_session(item) -> bool:
    """Subagents, SDK and non-interactive runs, plus sessions hidden in the browser."""
    from .model import SourceKind

    return bool(getattr(item, "hidden", False) or getattr(item, "parent_id", "")) or (
        getattr(item, "source", SourceKind.INTERACTIVE) != SourceKind.INTERACTIVE
    )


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


class ProjectSummary(NamedTuple):
    updated: float
    project: dict
    newest: Any  # the newest shown session, or None
    people: int  # human-facing session handles
    agents: int  # agent-only session handles


def project_summaries(projects, items, *, show_all=False):
    """Projects newest-first as ``ProjectSummary`` rows, and how many were hidden.

    Counts are of session handles. By default only human-facing sessions count
    toward the newest session and last use, and temporary or internal folders
    and projects whose sessions are all agents are hidden; ``show_all`` shows
    everything. A project with no sessions at all stays listed, and Unfiled
    comes last.
    """
    people, agents, latest, latest_any = {}, {}, {}, {}
    for item in items:
        key = (item.project_handle or "").casefold()
        if not key:
            continue
        handle = getattr(item, "handle", "") or getattr(item, "key", "") or id(item)
        if is_agent_session(item):
            agents.setdefault(key, set()).add(handle)
        else:
            people.setdefault(key, set()).add(handle)
            if key not in latest or item.updated > latest[key].updated:
                latest[key] = item
        if key not in latest_any or item.updated > latest_any[key].updated:
            latest_any[key] = item
    rows = []
    hidden = 0
    for project in projects:
        key = str(project["handle"]).casefold()
        humans = people.get(key, set())
        machine = agents.get(key, set()) - humans
        if not show_all and (is_scratch_project(project) or (machine and not humans)):
            hidden += 1
            continue
        if not show_all and project.get("unfiled") and not humans:
            continue
        newest = (latest_any if show_all else latest).get(key)
        rows.append(
            ProjectSummary(
                newest.updated if newest else 0, project, newest, len(humans), len(machine)
            )
        )
    rows.sort(key=lambda row: (bool(row.project.get("unfiled")), -row.updated))
    return rows, hidden


def count_text(people: int, agents: int) -> str:
    """``12`` or ``12 (+340 agent)``."""
    return f"{people} (+{agents} agent)" if agents else str(people)


def folder_text(folder: str) -> str:
    if is_home_folder(folder):
        return "~  (home folder: sessions started there)"
    return home_relative(folder)


def print_projects(projects, items, *, show_all=False):
    """Projects by latest activity, each with its newest session title."""
    import shutil

    summaries, hidden = project_summaries(projects, items, show_all=show_all)
    counts = [count_text(row.people, row.agents) for row in summaries]
    count_width = max([8, *(len(text) for text in counts)])
    indent = 12 + 1 + count_width + 2 + 10 + 2
    # Stay one column short of the terminal so nothing wraps under the columns.
    room = max(20, shutil.get_terminal_size((100, 24)).columns - indent - 2)
    print(
        f"{'PROJECT':<12} {'SESSIONS':>{count_width}}  {'LAST USED':<10}  LATEST SESSION / FOLDER"
    )
    for row, count in zip(summaries, counts):
        project = row.project
        title = _clip(row.newest.title, room) if row.newest else "(no sessions)"
        print(f"{project['handle']:<12} {count:>{count_width}}  {_when(row.updated):<10}  {title}")
        folders = project_folders(project)
        if project.get("unfiled"):
            lines = [f"({UNFILED_LABEL}: {UNFILED_NOTE})"]
        elif not folders:
            lines = ["(no folder: ses project add HANDLE --directory PATH)"]
        else:
            lines = [folder_text(folder) for folder in folders[:3]]
            if len(folders) > 3:
                lines.append(f"(+{len(folders) - 3} more: ses project folders {project['handle']})")
        for line in lines:
            print(f"{'':<{indent}}{_clip(line, room)}")
    notes = []
    if hidden:
        notes.append(f"{hidden} temporary, internal or agent-only projects hidden")
    if notes:
        print(
            f"({'; '.join(notes)}; ses project list --all shows them). "
            "Find a session's project with: ses project find TEXT",
            file=sys.stderr,
        )


def _retitle(store, items, state):
    """Handles just changed: keep each session's title equal to its handle."""
    from .handle_titles import sync_quietly

    store.ensure(items)
    note = sync_quietly(state, items)
    if note:
        print(f"ses: {note}", file=sys.stderr)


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
    listing.add_argument(
        "--all",
        action="store_true",
        help="with PROJECT, also list agent sessions (subagents, SDK and non-interactive runs)",
    )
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
    from .registry import REGISTRY

    harnesses = opening.add_mutually_exclusive_group()
    harnesses.add_argument("--launch-tool", choices=REGISTRY.names(), help="open in this harness")
    for name in REGISTRY.names():
        harnesses.add_argument(
            f"--{name}",
            dest="launch_tool",
            action="store_const",
            const=name,
            help=f"same as --launch-tool {name}",
        )
    projects = commands.add_parser("project", help="List, add, move and rename projects")
    actions = projects.add_subparsers(dest="operation", required=True)
    project_listing = actions.add_parser(
        "list", help="Show project handles, their folders and session counts"
    )
    project_listing.add_argument(
        "--all",
        action="store_true",
        help="Also count agent sessions and show agent-only, temporary and internal projects",
    )
    add = actions.add_parser(
        "add", help="Add a folder to a project, creating the project if the handle is new"
    )
    add.add_argument("handle", help="1-12 letters or digits, such as lego or sc2")
    add.add_argument(
        "--directory",
        type=Path,
        help="the folder (default: the current folder); a WSL folder such as \\\\wsl.localhost\\Ubuntu\\home\\me\\repo works",
    )
    add.add_argument(
        "--no-cuebook",
        action="store_true",
        help="do not create the project's Cuebook space now (it is created when a session "
        "first starts there)",
    )
    folders = actions.add_parser("folders", help="Show a project's folders")
    folders.add_argument("handle")
    remove_folder = actions.add_parser(
        "remove-folder", help="Remove a folder from a project; its sessions stay in the project"
    )
    remove_folder.add_argument("handle")
    remove_folder.add_argument("directory", help="the folder, as ses project folders shows it")
    dissolve = actions.add_parser(
        "dissolve", help="Move a project's sessions to Unfiled and remove the project"
    )
    dissolve.add_argument("handle")
    dissolve.add_argument(
        "--yes", action="store_true", help="do it; without --yes, only show what would happen"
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
        "--role",
        choices=("sup", "mgr", "wrk", "rch", "researcher", "ses", "desk"),
        help="keep the role if omitted",
    )
    rename = actions.add_parser(
        "rename",
        aliases=["set"],
        help="Rename a project handle; its sessions' default handles follow (old names keep working)",
    )
    rename.add_argument("old", help="current project handle, such as vand")
    rename.add_argument("new", help="new project handle, such as sc2")
    handles = commands.add_parser("handle", help="Set, assign and title session handles")
    edits = handles.add_subparsers(dest="operation", required=True)
    edit = edits.add_parser("set", help="Give one session a handle of your choice")
    edit.add_argument("session")
    edit.add_argument("handle")
    titles = edits.add_parser(
        "titles",
        help="Title every human-facing session with its handle; earlier titles are kept as descriptions",
    )
    titles.add_argument("--dry-run", action="store_true", help="show what would change")
    assign = edits.add_parser(
        "assign", help="Give a session the next handle for a project and role"
    )
    assign.add_argument("session")
    assign.add_argument("--project", required=True)
    assign.add_argument(
        "--role", choices=("sup", "mgr", "wrk", "rch", "researcher", "ses", "session", "desk")
    )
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

        launch = ["--resume", args.session]
        if args.launch_tool:
            launch += ["--launch-tool", args.launch_tool]
        if args.dry_run:
            launch.append("--dry-run")
        return app_main(launch)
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
                result = store.add_project(args.handle, str(directory))
                handle, folder = result["handle"], result["folder"]
                if result["created"]:
                    print(f"Project {handle} created for {folder}")
                    if not args.no_cuebook:
                        from .cuebook.provision import provision_quietly

                        print(provision_quietly(handle))
                elif result["added"]:
                    print(
                        f"Added {folder} to {handle} "
                        f"({len(result['folders'])} folders; ses project folders {handle})"
                    )
                else:
                    print(f"{folder} is already a folder of {handle}")
                if result["shared"]:
                    print(
                        f"This folder also belongs to {', '.join(result['shared'])}: new sessions "
                        f"there are Unfiled until one project keeps it "
                        f"(ses project remove-folder HANDLE {folder}).",
                        file=sys.stderr,
                    )
            elif args.operation == "folders":
                project = find_project(store, args.handle)
                folders = project_folders(project)
                if project.get("unfiled"):
                    print(f"{project['handle']} ({UNFILED_LABEL}) has no folders: {UNFILED_NOTE}.")
                elif not folders:
                    print(
                        f"{project['handle']} has no folders. "
                        f"Add one: ses project add {project['handle']} --directory PATH"
                    )
                for index, folder in enumerate(folders):
                    note = "  (new sessions start here by default)" if index == 0 else ""
                    print(f"{folder}{note}")
            elif args.operation == "remove-folder":
                removed = store.remove_folder(args.handle, args.directory)
                print(f"Removed {removed} from {args.handle}; its sessions stay in the project.")
            elif args.operation == "dissolve":
                project = find_project(store, args.handle)
                if project.get("unfiled"):
                    raise ValueError(f"{UNFILED_LABEL} ({project['handle']}) cannot be dissolved")
                members = {
                    item.handle or item.key: item
                    for item in items
                    if (item.project_handle or "").casefold() == args.handle.casefold()
                }
                agents = sum(is_agent_session(item) for item in members.values())
                unfiled = next((row["handle"] for row in store.projects() if row["unfiled"]), "unf")
                if not args.yes:
                    print(
                        f"Would dissolve {project['handle']}: move its "
                        f"{int(project.get('session_count') or 0)} sessions "
                        f"({len(members) - agents} human-facing, {agents} agent) to "
                        f"{UNFILED_LABEL} ({unfiled}) and forget its "
                        f"{len(project_folders(project))} folders."
                    )
                    for folder in project_folders(project):
                        print(f"  {folder}")
                    print(
                        f"Generated handles become {unfiled}-ROLE-N; custom handles stay. "
                        f"Run again with --yes: ses project dissolve {project['handle']} --yes"
                    )
                    return 0
                moved = store.dissolve(args.handle)
                for old, new in moved:
                    if old != new:
                        print(f"{old} -> {new}")
                print(
                    f"Dissolved {project['handle']}: {len(moved)} sessions moved to "
                    f"{UNFILED_LABEL} ({unfiled})."
                )
            else:
                store.set_project(args.old, args.new)
                print(f"Project handle: {args.new}")
            if args.operation in ("move", "dissolve", "rename", "set"):
                _retitle(store, items, state)
            return 0
        if args.action == "handle" and args.operation == "titles":
            from .handle_titles import sync_titles

            changed = sync_titles(state, items, dry_run=args.dry_run)
            for item, old, note in changed:
                print(f"{item.handle:<18} {_clip(old or '(untitled)', 60)}")
                if note:
                    print(f"  {note}")
            verb = "Would retitle" if args.dry_run else "Retitled"
            print(f"{verb} {len(changed)} session{'s' if len(changed) != 1 else ''}.")
            return 0
        if args.action == "handle":
            item = resolve_session(args.session, items, store=state.slugs)
            if args.operation == "set":
                store.set_session(item, args.handle)
            else:
                store.assign(item, args.project, role=args.role, number=args.number)
            store.ensure([item])
            print(item.handle)
            _retitle(store, items, state)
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
        hidden_agents = 0
        if args.project and not args.all:
            people = {item.handle for item in selected if not is_agent_session(item)}
            hidden_agents = len({item.handle for item in selected} - people)
            selected = [item for item in selected if item.handle in people]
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
        if hidden_agents:
            print(
                f"({hidden_agents} agent sessions hidden; ses list {args.project} --all shows them)",
                file=sys.stderr,
            )
        return 0
    except (OSError, RuntimeError, ValueError, KeyError) as error:
        print(f"ses: {error}", file=sys.stderr)
        return 2
