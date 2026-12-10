"""Open a Windows Terminal tab with one column per project.

Each column has three rows: the project's Desk conversation on top, the
supervisor and the Desk view in the middle, and up to three workers at the
bottom. Every pane opens its session by handle, so after a reboot one command
brings back both the shape and the running sessions. Windows Terminal's own
restore replays saved splits and focus moves, which goes wrong in large
layouts; here every split targets a pane by its number, so the shape is exact.
"""

from __future__ import annotations

import argparse
import os
import shutil
import sqlite3
import subprocess
import sys
import time

ACTIVE_DAYS = 7


def _registry():
    from .handles import HandleStore

    return HandleStore().path


def team(project: str, *, workers: int = 3, now: float | None = None) -> dict:
    """The newest desk, supervisor and recently active workers of a project."""
    now = time.time() if now is None else now
    path = _registry()
    with sqlite3.connect(f"file:{path}?mode=ro", uri=True) as db:
        rows = db.execute(
            "SELECT l.handle, l.role, MAX(COALESCE(a.updated, 0)) "
            "FROM handle_logicals l JOIN handle_projects p ON p.id = l.project_id "
            "LEFT JOIN handle_members m ON m.logical_id = l.id "
            "LEFT JOIN handle_activity a ON a.tool = m.tool AND a.session_id = m.session_id "
            "AND a.home = m.home "
            "WHERE p.handle = ? COLLATE NOCASE AND l.role IN ('desk', 'sup', 'wrk') "
            "GROUP BY l.id ORDER BY 3 DESC",
            (project,),
        ).fetchall()
    if not rows and not db_has_project(path, project):
        raise ValueError(f"no project named {project}")
    pick = {"desk": None, "sup": None, "wrk": []}
    for handle, role, updated in rows:
        if role == "wrk":
            if len(pick["wrk"]) < workers and now - (updated or 0) <= ACTIVE_DAYS * 86400:
                pick["wrk"].append(handle)
        elif pick[role] is None:
            pick[role] = handle
    pick["wrk"].sort(key=lambda handle: (len(handle), handle))
    return pick


def db_has_project(path, project) -> bool:
    with sqlite3.connect(f"file:{path}?mode=ro", uri=True) as db:
        return bool(
            db.execute(
                "SELECT 1 FROM handle_projects WHERE handle = ? COLLATE NOCASE", (project,)
            ).fetchone()
        )


def _pane(label: str, command: str | None, preview: bool) -> list[str]:
    shell = shutil.which("pwsh") or "powershell"
    if preview or not command:
        text = label if command else f"{label} (none in this project)"
        return ["--title", label, shell, "-NoExit", "-Command", f"Write-Host '{text}'"]
    return ["--title", label, shell, "-NoExit", "-Command", command]


SPARE_HINT = "Spare space. Add a project column here: ses layout add PROJECT"


def _spare_pane() -> list[str]:
    shell = shutil.which("pwsh") or "powershell"
    return ["--title", "spare", shell, "-NoExit", "-Command", f"Write-Host '{SPARE_HINT}'"]


def plan(projects: list[str], *, workers: int = 3, preview: bool = False) -> list[list[str]]:
    """Windows Terminal subcommands for one tab, using no pane numbers.

    Pane numbers count across a whole window, so they break in a window that
    already has tabs. Instead every split relies on Windows Terminal focusing
    the pane it creates, and focus moves by direction: "first" is the tab's
    first pane, and the top row's desks sit side by side.
    """
    teams = [(project, team(project, workers=workers)) for project in projects]
    steps: list[list[str]] = []

    def desk_pane(project, members):
        handle = members["desk"]
        return _pane(handle or f"{project} desk", handle and f"ses open {handle}", preview)

    # The tab always has room for four columns; with fewer projects a spare
    # shell fills the unused width so each column keeps the same size.
    spare = max(0, FULL_WIDTH_COLUMNS - len(teams))
    weights = [1] * len(teams) + ([spare] if spare else [])
    first_project, first_team = teams[0]
    steps.append(["new-tab", *desk_pane(first_project, first_team)])
    columns = [desk_pane(p, m) for p, m in teams[1:]]
    if spare:
        columns.append(_spare_pane())
    for index, args in enumerate(columns, start=1):
        size = sum(weights[index:]) / sum(weights[index - 1 :])
        steps.append(["split-pane", "-V", "-s", f"{size:.4f}", *args])
    for position, (project, members) in enumerate(teams):
        steps.append(["move-focus", "first"])
        steps.extend(["move-focus", "right"] for _ in range(position))
        sup = members["sup"]
        steps.append(
            [
                "split-pane",
                "-H",
                "-s",
                "0.6667",
                *_pane(sup or f"{project} supervisor", sup and f"ses open {sup}", preview),
            ]
        )
        names = members["wrk"] or [None]
        steps.append(
            [
                "split-pane",
                "-H",
                "-s",
                "0.5",
                *_pane(
                    names[0] or f"{project} workers", names[0] and f"ses open {names[0]}", preview
                ),
            ]
        )
        for index, handle in enumerate(names[1:], start=1):
            remaining = len(names) - index
            steps.append(
                [
                    "split-pane",
                    "-V",
                    "-s",
                    f"{remaining / (remaining + 1):.4f}",
                    *_pane(handle, f"ses open {handle}", preview),
                ]
            )
        steps.append(["move-focus", "up"])
        steps.append(
            [
                "split-pane",
                "-V",
                "-s",
                "0.5",
                *_pane(f"{sup or project} desk view", sup and f"ses desk view {sup}", preview),
            ]
        )
    return steps


FULL_WIDTH_COLUMNS = 4
WINDOW_WIDTH = 2 / 3
# Windows Terminal cell size in pixels for the default font at 100% scale, and
# the height of its tab bar and borders; measured on this PC's terminal.
CELL = (9.0, 19.2)
CHROME = 45


def _window_size() -> list[str]:
    """Two-thirds of the screen's width and its full height, at the top left."""
    if os.name != "nt":
        return ["--maximized"]
    try:
        import ctypes
        from ctypes import wintypes

        area = wintypes.RECT()
        if not ctypes.windll.user32.SystemParametersInfoW(0x30, 0, ctypes.byref(area), 0):
            return ["--maximized"]
    except (AttributeError, OSError):
        return ["--maximized"]
    width, height = area.right - area.left, area.bottom - area.top
    cols = int(width * WINDOW_WIDTH / CELL[0])
    rows = int((height - CHROME) / CELL[1])
    if cols < 40 or rows < 20:
        return ["--maximized"]
    return ["--size", f"{cols},{rows}", "--pos", f"{area.left},{area.top}"]


def command(steps: list[list[str]], *, window: str = "new") -> list[str]:
    argv = [shutil.which("wt") or "wt", "-w", window]
    if window == "new":
        argv.extend(_window_size())
    for index, step in enumerate(steps):
        if index:
            argv.append(";")
        argv.extend(step)
    return argv


def _spare_columns() -> int:
    """How many layout columns wide this pane is, judged from a four-column window."""
    size = _window_size()
    if "--size" not in size:
        return 1
    window_cols = int(size[size.index("--size") + 1].split(",")[0])
    pane_cols = shutil.get_terminal_size((window_cols // FULL_WIDTH_COLUMNS, 40)).columns
    return max(1, round(pane_cols / (window_cols / FULL_WIDTH_COLUMNS)))


def add_steps(project: str, *, workers: int, preview: bool, spare: int) -> tuple[list, list]:
    """Splits that build one project column inside the current pane.

    Each split focuses the pane it creates, so the steps only move focus by
    direction. Returns the splits and the command this pane then runs itself.
    """
    members = team(project, workers=workers)
    steps: list[list[str]] = []
    if spare > 1:
        steps.append(["split-pane", "-V", "-s", f"{(spare - 1) / spare:.4f}", *_spare_pane()])
        steps.append(["move-focus", "left"])
    sup = members["sup"]
    steps.append(
        [
            "split-pane",
            "-H",
            "-s",
            "0.6667",
            *_pane(sup or f"{project} supervisor", sup and f"ses open {sup}", preview),
        ]
    )
    names = members["wrk"] or [None]
    steps.append(
        [
            "split-pane",
            "-H",
            "-s",
            "0.5",
            *_pane(names[0] or f"{project} workers", names[0] and f"ses open {names[0]}", preview),
        ]
    )
    for index, handle in enumerate(names[1:], start=1):
        remaining = len(names) - index
        steps.append(
            [
                "split-pane",
                "-V",
                "-s",
                f"{remaining / (remaining + 1):.4f}",
                *_pane(handle, f"ses open {handle}", preview),
            ]
        )
    steps.append(["move-focus", "up"])
    steps.append(
        [
            "split-pane",
            "-V",
            "-s",
            "0.5",
            *_pane(f"{sup or project} desk view", sup and f"ses desk view {sup}", preview),
        ]
    )
    desk = members["desk"]
    here = ["ses", "open", desk] if desk and not preview else []
    return steps, here


def add_main(argv) -> int:
    parser = argparse.ArgumentParser(
        prog="ses layout add",
        description="Run inside a spare pane: turn it into a project column, keeping any extra width spare.",
    )
    parser.add_argument("project", help="project handle, such as mine")
    parser.add_argument("--workers", type=int, default=3, help="workers (default 3)")
    parser.add_argument(
        "--preview", action="store_true", help="label the panes without opening any session"
    )
    parser.add_argument(
        "--columns", type=int, help="how many columns wide this pane is (default: measured)"
    )
    args = parser.parse_args(argv)
    if os.name != "nt" or not os.environ.get("WT_SESSION"):
        print("ses layout add: run it inside a Windows Terminal pane", file=sys.stderr)
        return 2
    try:
        steps, here = add_steps(
            args.project,
            workers=args.workers,
            preview=args.preview,
            spare=args.columns or _spare_columns(),
        )
    except ValueError as error:
        print(f"ses layout add: {error}", file=sys.stderr)
        return 2
    wt = shutil.which("wt") or "wt"
    for step in steps:
        subprocess.run([wt, "-w", "0", *step])
        time.sleep(0.5)
    if not here:
        print(f"{args.project} desk" + ("" if args.preview else " (none in this project)"))
        return 0
    executable = shutil.which("ses") or "ses"
    return subprocess.call([executable, *here[1:]])


def main(argv=None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv and argv[0] == "add":
        return add_main(argv[1:])
    parser = argparse.ArgumentParser(
        prog="ses layout",
        description=(
            "Open a Windows Terminal tab with one column per project: the Desk conversation on "
            "top, the supervisor and Desk view in the middle, workers at the bottom."
        ),
        epilog="Inside the spare pane, ses layout add PROJECT turns it into that project's column.",
    )
    parser.add_argument(
        "projects", nargs="+", help="project handles, left to right, such as mine lego"
    )
    parser.add_argument("--workers", type=int, default=3, help="workers per column (default 3)")
    parser.add_argument(
        "--preview", action="store_true", help="label the panes without opening any session"
    )
    parser.add_argument(
        "--new-window",
        action="store_true",
        help="open the layout in a new window instead of a new tab in this one",
    )
    parser.add_argument(
        "--take-over",
        action="store_true",
        help="move sessions that are open elsewhere (such as a scrambled tab) into this layout without asking",
    )
    parser.add_argument(
        "--dry-run", action="store_true", help="print the plan instead of opening it"
    )
    args = parser.parse_args(argv)
    if args.workers < 1:
        parser.error("--workers must be at least 1")
    try:
        steps = plan(args.projects, workers=args.workers, preview=args.preview)
    except ValueError as error:
        print(f"ses layout: {error}", file=sys.stderr)
        return 2
    if args.dry_run:
        for project in args.projects:
            members = team(project, workers=args.workers)
            workers = ", ".join(members["wrk"]) or "none active in the last week"
            print(
                f"{project}: desk {members['desk'] or 'none'}; supervisor {members['sup'] or 'none'}; "
                f"workers {workers}"
            )
        return 0
    if os.name != "nt":
        print("ses layout: needs Windows Terminal", file=sys.stderr)
        return 2
    if args.take_over:
        steps = take_over(steps)
    run(steps, new_window=args.new_window)
    return 0


def take_over(steps: list[list[str]]) -> list[list[str]]:
    """Have each pane move its session here from wherever it is open now."""
    changed = []
    for step in steps:
        step = list(step)
        for index, arg in enumerate(step[:-1]):
            if arg == "-Command" and step[index + 1].startswith("ses open "):
                step[index + 1] = "$env:AI_SESSIONS_TAKE_OVER='1'; " + step[index + 1]
        changed.append(step)
    return changed


def run(steps: list[list[str]], *, new_window: bool = False, pause: float = 0.4) -> None:
    """Send each step as its own Windows Terminal command, in order.

    One long command line runs its splits with unreliable focus, so steps go
    one at a time: to a new tab of the window this runs in, or to a new named
    window sized to two-thirds of the screen.
    """
    wt = shutil.which("wt") or "wt"
    window = f"ses-layout-{int(time.time())}" if new_window else "0"
    for index, step in enumerate(steps):
        argv = [wt, "-w", window]
        if index == 0 and new_window:
            argv.extend(_window_size())
        subprocess.Popen([*argv, *step])
        time.sleep(pause * (4 if index == 0 else 1))
