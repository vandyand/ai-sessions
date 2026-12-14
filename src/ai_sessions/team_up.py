"""`ses team up`: turn a session into a project supervisor and open its team around it.

Typed inside a session (`! ses team up`), the session keeps its pane: it becomes the
project's supervisor, and the pane is split to add the Desk conversation, the Desk view
and workers beside it. Named from a plain shell (`ses team up lego-ses-4`), the session
becomes the supervisor and the whole team opens as a layout column.
"""

from __future__ import annotations

import argparse
import shutil
import subprocess
import sys
import time

EXAMPLES = """\
examples:
  ! ses team up                      inside a session: supervise its project, team beside it
  ! ses team up --project aise --workers 3
  ses team up lego-ses-4             from a shell: that session becomes lego's supervisor
  ses team up --dry-run              show what would open, change nothing

The team is the Desk conversation and Desk view on top and workers below. Missing
workers are created (PROJECT-wrk-1, -2, ...); existing ones are reopened. Workers use
the session's own harness unless --harness says otherwise.
"""


def team_spec(workers: int, desk: bool) -> str:
    rows = []
    if desk:
        rows.append("desk view")
    if workers:
        rows.append(" ".join(f"w{n}" for n in range(1, workers + 1)))
    return " / ".join(rows)


def _here():
    from .detached import running_here

    found = running_here()
    return found[1] if found else None


def _same(here, item) -> bool:
    return bool(here) and (here.get("tool"), here.get("session_id")) == (item.tool, item.session_id)


def _find(items, tool, session_id):
    return next((i for i in items if (i.tool, i.session_id) == (tool, session_id)), None)


def _by_handle(items, state, entry):
    """A session continued under a new ID (another harness) is found through its handle."""
    from .handles import HandleStore
    from .references import native_key

    try:
        key = native_key(entry["tool"], entry["session_id"])
    except (KeyError, ValueError):
        return None
    store = HandleStore()
    row = store.metadata_for([key]).get(key)
    if not row:
        return None
    # Any member of the same logical session stands for it (they share one handle).
    members = set(store.lookup_members(row["handle"]) or ())
    found = [
        i for i in items if (i.tool, i.session_id) in {(m.tool, m.session_id) for m in members}
    ]
    return max(found, key=lambda i: i.updated) if found else None


def in_place_steps(col) -> list[list[str]]:
    """Split the focused (supervisor) pane: the team takes the right half."""
    from .layout import _cell_pane, column_steps

    first = col.rows[0][0]
    return [["split-pane", "-V", "-s", "0.5", *_cell_pane(first, False)], *column_steps(col, False)]


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        prog="ses team up",
        description="Make a session its project's supervisor and open a team around it.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=EXAMPLES,
    )
    parser.add_argument(
        "session", nargs="?", help="handle, ID or slug (default: the session this runs in)"
    )
    parser.add_argument("--project", "-p", help="project to supervise (default: its own)")
    parser.add_argument("--workers", type=int, default=2, help="workers to open (default 2)")
    parser.add_argument("--no-desk", action="store_true", help="workers only, no Desk panes")
    parser.add_argument("--harness", help="harness for new workers (default: the session's)")
    parser.add_argument("--model", help="model for new workers")
    parser.add_argument("--dry-run", action="store_true", help="print the plan, change nothing")
    args = parser.parse_args(argv)
    if args.workers < 0 or args.workers > 9:
        parser.error("--workers must be 0 to 9")
    if args.no_desk and not args.workers:
        parser.error("nothing to open: --no-desk with --workers 0")

    from .handles import HandleStore
    from .handles_cli import _retitle, catalog, find_project
    from .layout import _in_terminal, _terminal_step, column, print_plan
    from .references import resolve_session

    try:
        items, state = catalog()
        here = _here()
        if args.session:
            item = resolve_session(args.session, items, store=state.slugs)
        elif here:
            item = _find(items, here.get("tool", ""), here.get("session_id", ""))
            if item is None:
                item = _by_handle(items, state, here)
            if item is None:
                raise ValueError("this session is not in the catalog yet; try again shortly")
        else:
            raise ValueError(
                "name a session (ses team up HANDLE), or run `! ses team up` inside one"
            )
        inside = bool(here) and not args.session or _same(here, item)
        store = HandleStore()
        project = args.project or item.project_handle
        if not project:
            raise ValueError(f"{item.handle or item.session_id} has no project; add --project")
        project = str(find_project(store, project)["handle"])
        becomes_sup = not (
            item.session_role == "sup" and item.project_handle.casefold() == project.casefold()
        )
        harness = args.harness or (here.get("tool") if inside and here else "") or item.tool
        spec = team_spec(args.workers, not args.no_desk)
        if not inside:
            spec = f"sup / {spec}"
        if args.dry_run:
            action = (
                f"assign {item.handle} as {project}'s supervisor"
                if becomes_sup
                else (f"{item.handle} already supervises {project}")
            )
            print(action)
        else:
            if becomes_sup:
                store.assign(item, project, role="sup")
                _retitle(store, [item], state)
                print(f"{item.handle} now supervises {project}")
        col = column(
            f"{project}:{spec}", workers=max(args.workers, 1), harness=harness, model=args.model
        )
        if not inside:
            from .layout import main as layout_main

            options = ["--harness", harness, *(["--model", args.model] if args.model else [])]
            return layout_main(
                [f"{project}:{spec}", *options, *(["--dry-run"] if args.dry_run else [])]
            )
        # This pane is the supervisor; never open it a second time.
        col.rows = [row for row in col.rows if any(not c.label.endswith("supervisor") for c in row)]
        steps = in_place_steps(col)
        if args.dry_run:
            print_plan([col], steps, spare=0)
            return 0
        if not _in_terminal("ses team up"):
            return 2
        wt = shutil.which("wt") or "wt"
        for step in steps:
            subprocess.run([wt, "-w", "0", *_terminal_step(step)])
            time.sleep(0.5)
        # The split leaves focus in the team; return it to the supervisor's pane.
        for _ in range(2):  # from the Desk view, past the Desk, to the supervisor
            subprocess.run([wt, "-w", "0", "move-focus", "left"])
        return 0
    except (OSError, ValueError, KeyError) as error:
        print(f"ses team up: {error}", file=sys.stderr)
        return 2


def dispatch(argv) -> int:
    if not argv or argv[0] in ("-h", "--help"):
        print("usage: ses team up [SESSION] [options]   (ses team up -h for details)")
        return 0 if argv else 2
    if argv[0] != "up":
        print(f"ses team: unknown command {argv[0]!r}; try ses team up", file=sys.stderr)
        return 2
    return main(argv[1:])
