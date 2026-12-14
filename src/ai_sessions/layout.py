"""Open a Windows Terminal tab with one column per project.

Each column follows a profile: rows top to bottom, cells left to right. The
default ``team`` profile puts the project's Desk conversation on top, the
supervisor and the Desk view in the middle, and up to three workers at the
bottom. Other profiles show one session, a new session, a shell, or any mix
(``ses layout lego:solo sc2:"sup / wrk"``). Every pane opens its session
by handle, so after a reboot one command brings back both the shape and the
running sessions. Splits rely on Windows Terminal focusing the pane it creates
and on direction moves, never on pane numbers.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import textwrap
import time
import uuid
from dataclasses import dataclass, field

from . import __version__
from .config import DEFAULT_NEW_LAYOUT_HARNESS

ACTIVE_DAYS = 7

BUILTIN_PROFILES = {
    "team": "desk / sup view / wrk",
    "solo": "ses",
    "pair": "sup / wrk",
    "shell": "sh",
    "new": DEFAULT_NEW_LAYOUT_HARNESS,
}
TOKEN_HELP = {
    "sup": "the project's supervisor",
    "sup1, sup2, ...": "one specific supervisor (PROJECT-sup-1, ...)",
    "wrk": "one cell per recently active worker (up to --workers)",
    "w1, w2, ...": "one specific worker (PROJECT-wrk-1, ...)",
    "view": "the Desk view",
    "desk": "the Desk conversation",
    "claude, codex, grok, opencode": "a new session of that harness in the project folder",
    "ses": "the project's most recent session",
    "sh": "a plain shell in the project folder",
}


def harnesses() -> tuple[str, ...]:
    """Harnesses ses new can start, such as the ones TOKEN_HELP names."""
    from .launch_backends import variants
    from .registry import REGISTRY

    return (
        *(adapter.name for adapter in REGISTRY.adapters() if callable(adapter.current_session)),
        *variants(),
    )


def tokens() -> tuple[str, ...]:
    return ("sup", "wrk", "view", "desk", *harnesses(), "ses", "sh")


SPARE_PROMPT = "Add column (PROJECT[:PROFILE], blank = shell): "
SPARE_HINT = "Spare space. Type a project, such as mine or mine:solo, to add its column here."


def _registry():
    from .handles import HandleStore

    return HandleStore().path


def team(project: str, *, workers: int = 3, now: float | None = None) -> dict:
    """The newest desk, supervisor, recently active workers and newest session of a project."""
    now = time.time() if now is None else now
    path = _registry()
    with sqlite3.connect(f"file:{path}?mode=ro", uri=True) as db:
        rows = db.execute(
            "SELECT l.handle, l.role, MAX(COALESCE(a.updated, 0)), MIN(m.tool) "
            "FROM handle_logicals l JOIN handle_projects p ON p.id = l.project_id "
            "LEFT JOIN handle_members m ON m.logical_id = l.id "
            "LEFT JOIN handle_activity a ON a.tool = m.tool AND a.session_id = m.session_id "
            "AND a.home = m.home "
            "WHERE p.handle = ? COLLATE NOCASE "
            "GROUP BY l.id ORDER BY 3 DESC",
            (project,),
        ).fetchall()
    if not rows and not db_has_project(path, project):
        raise ValueError(f"no project named {project}")
    pick = {"desk": None, "sup": None, "wrk": [], "all_wrk": [], "newest": None, "harness": None}
    for handle, role, updated, tool in rows:
        if pick["newest"] is None and role != "desk":
            pick["newest"] = handle
        if pick["harness"] is None and role != "desk" and tool:
            pick["harness"] = tool
        if role == "wrk":
            pick["all_wrk"].append(handle)
            if len(pick["wrk"]) < workers and now - (updated or 0) <= ACTIVE_DAYS * 86400:
                pick["wrk"].append(handle)
        elif role in ("desk", "sup") and pick[role] is None:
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


# ---------------------------------------------------------------- profiles


def parse_profile(spec: str) -> list[list[str]]:
    """Rows top to bottom (split on /), cells left to right (split on spaces or +)."""
    rows = []
    valid = tokens()
    for text in spec.replace('"', "").replace("'", "").split("/"):
        cells = [
            "sup" if cell == "supervisor" else cell
            for cell in re.split(r"[\s+]+", text.strip().lower())
            if cell
        ]
        for cell in cells:
            if cell not in valid and not re.fullmatch(r"(?:sup|w)[1-9][0-9]?", cell):
                raise ValueError(
                    f"unknown cell {cell!r} in profile {spec!r}; valid cells: "
                    + ", ".join([*valid[:2], "sup1, sup2...", "w1, w2...", *valid[2:]])
                )
        if cells:
            rows.append(cells)
    if not rows:
        raise ValueError(f"profile {spec!r} has no cells")
    return rows


def _profiles_file():
    from .paths import APP_CONFIG_DIR, env_path

    return env_path("AI_SESSIONS_LAYOUT_PROFILES", APP_CONFIG_DIR / "layout-profiles.json")


def saved_profiles() -> dict[str, str]:
    try:
        data = json.loads(_profiles_file().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return {str(name): str(spec) for name, spec in data.items()} if isinstance(data, dict) else {}


def _write_profiles(profiles: dict[str, str]) -> None:
    path = _profiles_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(profiles, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    os.replace(temporary, path)


def set_profile(name: str, spec: str) -> None:
    name = name.lower()
    if not re.fullmatch(r"[a-z][a-z0-9_-]{0,23}", name):
        raise ValueError("a profile name is 1-24 letters, digits, - or _, starting with a letter")
    if name in BUILTIN_PROFILES:
        raise ValueError(f"{name} is a built-in profile and can't be changed")
    if name in tokens() or re.fullmatch(r"w[0-9]+", name):
        raise ValueError(f"{name} is a cell name; choose another profile name")
    parse_profile(spec)
    profiles = saved_profiles()
    profiles[name] = " ".join(spec.replace('"', "").split())
    _write_profiles(profiles)


def remove_profile(name: str) -> None:
    name = name.lower()
    if name in BUILTIN_PROFILES:
        raise ValueError(f"{name} is a built-in profile and can't be removed")
    profiles = saved_profiles()
    if name not in profiles:
        raise ValueError(f"no saved profile named {name}")
    del profiles[name]
    _write_profiles(profiles)


def resolve_profile(text: str) -> tuple[str, str]:
    """(name, spec) for a profile name or an inline spec; name is "" for inline specs."""
    key = text.strip().replace('"', "").lower()
    if key in BUILTIN_PROFILES:
        return key, BUILTIN_PROFILES[key]
    saved = saved_profiles()
    if key in saved:
        return key, saved[key]
    parse_profile(text)
    return "", " ".join(key.split())


def split_spec(text: str) -> tuple[str, str]:
    """PROJECT[:PROFILE] -> (project, profile or ""); a drive letter's colon is part of the path."""
    text = text.strip()
    start = 2 if re.match(r"^[A-Za-z]:[\\/]", text) else 0
    index = text.find(":", start)
    if index < 0:
        return text, ""
    return text[:index], text[index + 1 :]


def is_folder(project: str) -> bool:
    return bool(re.search(r"[\\/]", project) or project in (".", "..") or project.startswith("~"))


# ---------------------------------------------------------------- columns


@dataclass
class Cell:
    """One pane: a command to run, a plain shell, or a note when there is nothing to open."""

    label: str
    argv: list[str] | None = None  # e.g. ["ses", "open", "mine-sup-1"]
    cwd: str = ""
    shell: bool = False  # a plain shell (argv is None)

    @property
    def command(self) -> str | None:
        if not self.argv:
            return None
        return " ".join(
            token if re.fullmatch(r"[A-Za-z0-9_./:-]+", token) else f"'{_quote(token)}'"
            for token in self.argv
        )


@dataclass
class Column:
    project: str  # the handle, or the folder for a folder column
    name: str  # what the panes are labelled with
    profile: str  # profile name, "" for inline specs
    spec: str
    rows: list[list[Cell]] = field(default_factory=list)
    wrk_rows: set[int] = field(default_factory=set)  # rows that are exactly `wrk`
    members: dict | None = None

    def describe(self) -> list[str]:
        title = f"{self.profile}: {self.spec}" if self.profile else self.spec
        lines = [f"{self.name} ({title})"]
        if self.members and (self.members["desk"] or self.members["sup"]):
            members = self.members
            workers = ", ".join(members["wrk"]) or "none active in the last week"
            lines.append(
                f"  desk {members['desk'] or 'none'}; supervisor {members['sup'] or 'none'}; "
                f"workers {workers}"
            )
        elif self.project != self.name:
            lines.append(f"  folder {self.project} (no project)")
        for number, row in enumerate(self.rows, start=1):
            lines.append(f"  row {number}: " + " | ".join(_describe_cell(cell) for cell in row))
        return lines


def _describe_cell(cell: Cell) -> str:
    if cell.shell:
        return f"shell in {cell.cwd or 'the current folder'}"
    if not cell.argv:
        return f"{cell.label} (none)"
    where = f" in {cell.cwd}" if cell.cwd else ""
    return f"{cell.command}{where}"


def project_folder(project: str) -> str:
    """The folder a project's new sessions and shells start in, or ""."""
    try:
        from .handles import HandleStore
        from .handles_cli import find_project, project_folder_for

        return project_folder_for(find_project(HandleStore(), project))
    except (OSError, ValueError, sqlite3.Error):
        return ""


def project_for_folder(folder: str) -> str:
    """The handle of the project that has exactly this folder, or ""."""
    try:
        from .handles import HandleStore
        from .handles_cli import project_folders

        wanted = os.path.normcase(os.path.abspath(folder))
        for project in HandleStore().projects():
            for candidate in project_folders(project):
                if os.path.normcase(os.path.abspath(candidate)) == wanted:
                    return str(project["handle"])
    except (OSError, ValueError, sqlite3.Error):
        pass
    return ""


def column(
    text: str, *, workers: int = 3, harness: str | None = None, model: str | None = None
) -> Column:
    """Resolve one PROJECT[:PROFILE] column spec into rows of cells."""
    project, profile_text = split_spec(text)
    if not project:
        raise ValueError(f"no project in {text!r}; use PROJECT or PROJECT:PROFILE")
    folder = ""
    handle = project
    if is_folder(project):
        folder = os.path.abspath(os.path.expanduser(project))
        if not os.path.isdir(folder):
            raise ValueError(f"no folder {folder}")
        handle = project_for_folder(folder)
    explicit = resolve_profile(profile_text) if profile_text.strip() else None
    members = team(handle, workers=workers) if handle else None
    if explicit:
        name, spec = explicit
    elif members and (members["desk"] or members["sup"]):
        name, spec = "team", BUILTIN_PROFILES["team"]
    elif members:
        name, spec = "solo", BUILTIN_PROFILES["solo"]
    else:
        name, spec = "shell", BUILTIN_PROFILES["shell"]
    label = handle or os.path.basename(folder.rstrip("\\/")) or folder
    result = Column(
        project=handle or folder,
        name=label,
        profile=name,
        spec=spec,
        members=members,
    )
    home = folder or (project_folder(handle) if handle else "")
    empty = {"desk": None, "sup": None, "wrk": [], "all_wrk": [], "newest": None, "harness": None}
    members = dict(members or empty)
    members["harness"] = harness or members.get("harness") or DEFAULT_NEW_LAYOUT_HARNESS
    rows = parse_profile(spec)
    if handle and not members["sup"] and not any("sup" in row for row in rows):
        if any("view" in row or ("desk" in row and not members["desk"]) for row in rows):
            rows.append(["sup"])
    for tokens in rows:
        row: list[Cell] = []
        for token in tokens:
            row.extend(_cells(token, label, handle, home, folder, members, model, harness))
        if row:
            if tokens == ["wrk"]:
                result.wrk_rows.add(len(result.rows))
            result.rows.append(row)
    if not result.rows:
        result.rows.append([Cell(f"{label}: nothing for {spec}")])
    return result


def _cells(token, label, handle, home, folder, members, model, harness_override) -> list[Cell]:
    sup = members["sup"]
    harness = members["harness"]
    model_args = ["--model", model] if model is not None else []
    team_command = ["ses", "layout", "_team-pane", handle, token, "--harness", harness]
    if token == "sup":
        if sup:
            return [Cell(sup, ["ses", "open", sup])]
        return [Cell(f"{label} supervisor", [*team_command, *model_args] if handle else None)]
    if re.fullmatch(r"sup[1-9][0-9]?", token):
        reference = f"{handle}-sup-{token[3:]}"
        if handle:
            from .handles import HandleStore

            store = HandleStore()
            found = store.lookup_members(reference)
            if found:
                names = {row["handle"] for row in store.metadata_for(found).values()}
                if len(names) != 1:
                    raise ValueError(f"could not resolve the saved supervisor {reference!r}")
                name = names.pop()
                return [Cell(name, ["ses", "open", name])]
        if not handle:
            return [Cell(f"{label} supervisor {token[3:]}", None)]
        return [Cell(f"{reference} (new)", [*team_command, *model_args])]
    if token in ("desk", "view"):
        desk = members["desk"]
        if token == "desk" and desk:
            return [Cell(desk, ["ses", "open", desk])]
        if token == "view" and sup and desk:
            return [Cell(f"{sup} desk view", ["ses", "desk", "view", sup])]
        title = f"{sup or label} desk" + (" view" if token == "view" else "")
        command = ["ses", "layout", "_desk-pane", handle, token] if handle else None
        if command and token == "desk" and (harness_override or model_args):
            command += [f"--{harness}", *model_args]
        return [Cell(title, command)]
    if token == "wrk":
        return [Cell(worker, ["ses", "open", worker]) for worker in members["wrk"]]
    if re.fullmatch(r"w[0-9]+", token):
        suffix = f"-wrk-{token[1:]}"
        found = next((h for h in members["all_wrk"] if h.lower().endswith(suffix)), None)
        if found:
            return [Cell(found, ["ses", "open", found])]
        if not handle:
            return [Cell(f"{label}{suffix}", None)]
        return [Cell(f"{label}{suffix} (new)", [*team_command, *model_args])]
    if token == "ses":
        newest = members["newest"]
        return [Cell(newest or f"{label} session", newest and ["ses", "open", newest])]
    if token in harnesses():
        options = model_args if token == harness else []
        if folder:
            # A folder column starts in that folder; ses new files it under its project.
            return [Cell(f"{label} new {token}", ["ses", "new", token, *options], cwd=folder)]
        return [Cell(f"{label} new {token}", ["ses", "new", token, "-p", handle, *options])]
    return [Cell(f"{label} shell", None, cwd=home, shell=True)]


# ---------------------------------------------------------------- panes and steps


def _shell() -> str:
    return shutil.which("pwsh") or "powershell"


def _quote(text: str) -> str:
    return text.replace("'", "''")


def _pane(label: str, command: str | None, preview: bool) -> list[str]:
    shell = _shell()
    if preview or not command:
        text = label if command else f"{label} (none in this project)"
        return ["--title", label, shell, "-NoExit", "-Command", f"Write-Host '{_quote(text)}'"]
    return ["--title", label, shell, "-NoExit", "-Command", command]


def _cell_pane(cell: Cell, preview: bool) -> list[str]:
    where = ["-d", cell.cwd] if cell.cwd else []
    if cell.shell:
        if preview:
            return [*where, *_pane(cell.label, "shell", True)]
        return ["--title", cell.label, *where, _shell(), "-NoExit"]
    return [*where, *_pane(cell.label, cell.command, preview)]


def spare_command(*, workers: int = 3, preview: bool = False) -> str:
    """What the spare pane runs: a prompt that turns it into a column."""
    flags = (f" --workers {workers}" if workers != 3 else "") + (" --preview" if preview else "")
    return f"ses layout spare{flags}"


def _creates_pane(step: list[str]) -> bool:
    return bool(step) and step[0] in ("new-tab", "split-pane")


def number_spare(
    steps: list[list[str]],
    base: int,
    then: list[str] = (),
    *,
    harness: str | None = None,
    model: str | None = None,
) -> list[list[str]]:
    """Tell the spare pane its Windows Terminal pane id (panes are numbered per tab in
    the order they are created) and the tab's next id, so `ses layout` from another
    pane can hand it a column; ``then`` are column specs it adds as soon as it starts."""
    total = base + sum(1 for step in steps if _creates_pane(step))
    pane = base
    out = []
    for step in steps:
        step = list(step)
        if _creates_pane(step) and "--title" in step and step[step.index("--title") + 1] == "spare":
            index = step.index("-Command") + 1
            extra = f" --pane {pane} --next {total}"
            extra += "".join(f" --then '{_quote(spec)}'" for spec in then)
            if then:
                for option, value in (("harness", harness), ("model", model)):
                    if value is not None:
                        extra += f" --{option} '{_quote(value)}'"
            step[index] = step[index] + extra
        if _creates_pane(step):
            pane += 1
        out.append(step)
    return out


def _spare_pane(*, workers: int = 3, preview: bool = False) -> list[str]:
    command = spare_command(workers=workers, preview=preview)
    return ["--title", "spare", _shell(), "-NoExit", "-Command", command]


def _size(fraction: float, compact: bool) -> str:
    # Halves are written "0.5" except in worker rows; that keeps the default
    # team layout's commands exactly as they were before profiles.
    if compact and abs(fraction - 0.5) < 1e-9:
        return "0.5"
    return f"{fraction:.4f}"


def column_steps(col: Column, preview: bool) -> list[list[str]]:
    """Splits that build a column from its top-left pane, which has focus.

    Rows are split off top to bottom, each a full-width pane. Then cells are
    split into rows from the bottom up: "up" from a row always lands on the
    single, still unsplit pane of the row above.
    """
    rows = col.rows
    total = len(rows)
    steps: list[list[str]] = []
    for index in range(1, total):
        size = (total - index) / (total - index + 1)
        steps.append(
            ["split-pane", "-H", "-s", _size(size, True), *_cell_pane(rows[index][0], preview)]
        )
    wide = [index for index, row in enumerate(rows) if len(row) > 1]
    if not wide:
        return steps
    for index in range(total - 1, min(wide) - 1, -1):
        if index < total - 1:
            steps.append(["move-focus", "up"])
        cells = rows[index]
        for position in range(1, len(cells)):
            remaining = len(cells) - position
            size = remaining / (remaining + 1)
            steps.append(
                [
                    "split-pane",
                    "-V",
                    "-s",
                    _size(size, index not in col.wrk_rows),
                    *_cell_pane(cells[position], preview),
                ]
            )
    return steps


def plan(projects: list[str], *, workers: int = 3, preview: bool = False) -> list[list[str]]:
    """Windows Terminal subcommands for one tab, using no pane numbers."""
    return plan_columns(
        [column(spec, workers=workers) for spec in projects], workers=workers, preview=preview
    )


def plan_columns(
    columns: list[Column], *, workers: int = 3, preview: bool = False
) -> list[list[str]]:
    # The tab always has room for four columns; with fewer projects a spare
    # pane fills the unused width so each column keeps the same size.
    spare = max(0, FULL_WIDTH_COLUMNS - len(columns))
    weights = [1] * len(columns) + ([spare] if spare else [])
    steps: list[list[str]] = [["new-tab", *_cell_pane(columns[0].rows[0][0], preview)]]
    tops = [_cell_pane(col.rows[0][0], preview) for col in columns[1:]]
    if spare:
        tops.append(_spare_pane(workers=workers, preview=preview))
    for index, args in enumerate(tops, start=1):
        size = sum(weights[index:]) / sum(weights[index - 1 :])
        steps.append(["split-pane", "-V", "-s", f"{size:.4f}", *args])
    # With equal row counts the top rows line up, so columns are built left to
    # right, stepping across each built column's top row. Otherwise they are
    # built right to left, so focus only ever crosses unsplit columns.
    aligned = len({len(col.rows) for col in columns}) == 1
    order = range(len(columns)) if aligned else reversed(range(len(columns)))
    for position in order:
        built = column_steps(columns[position], preview)
        if not built:
            continue
        rights = sum(len(col.rows[0]) for col in columns[:position]) if aligned else position
        steps.append(["move-focus", "first"])
        steps.extend(["move-focus", "right"] for _ in range(rights))
        steps.extend(built)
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


def _window_cells() -> tuple[int, int] | None:
    """(columns, rows) of text the Windows Terminal window this runs in holds: its
    client area (it is the foreground window while you type) in character cells, or
    the size a new layout window gets."""
    if os.name == "nt":
        try:
            import ctypes
            from ctypes import wintypes

            user32 = ctypes.windll.user32
            hwnd = user32.GetForegroundWindow()
            rect = wintypes.RECT()
            if hwnd and user32.GetClientRect(hwnd, ctypes.byref(rect)):
                cols = int(rect.right / CELL[0])
                rows = int((rect.bottom - CHROME) / CELL[1])
                if cols >= 40 and rows >= 10:
                    return cols, rows
        except (AttributeError, OSError):
            pass
    size = _window_size()
    if "--size" not in size:
        return None
    cols, rows = size[size.index("--size") + 1].split(",")
    return int(cols), int(rows)


def pane_room(pane: tuple[int, int] | None = None, window=None) -> tuple[int, bool]:
    """(layout columns this pane is wide, whether it is the window's full height)."""
    window = window or _window_cells()
    if not window:
        return 1, False
    pane = pane or tuple(shutil.get_terminal_size((window[0] // FULL_WIDTH_COLUMNS, 40)))
    width = window[0] / FULL_WIDTH_COLUMNS
    return max(1, round(pane[0] / width)), pane[1] >= 0.8 * window[1]


def _spare_columns() -> int:
    """How many layout columns wide this pane is, judged from a four-column window."""
    return pane_room()[0]


def add_steps(
    project: str,
    *,
    workers: int,
    preview: bool,
    spare: int,
    harness: str | None = None,
    model: str | None = None,
) -> tuple[list, Cell, Column]:
    """Splits that build one column inside the current pane.

    Each split focuses the pane it creates, so the steps only move focus by
    direction. Returns the splits, the top-left cell this pane then becomes
    itself, and the resolved column.
    """
    col = column(project, workers=workers, harness=harness, model=model)
    steps: list[list[str]] = []
    if spare > 1:
        steps.append(
            [
                "split-pane",
                "-V",
                "-s",
                f"{(spare - 1) / spare:.4f}",
                *_spare_pane(workers=workers, preview=preview),
            ]
        )
        steps.append(["move-focus", "left"])
    steps.extend(column_steps(col, preview))
    return steps, col.rows[0][0], col


def print_plan(columns: list[Column], steps: list[list[str]], *, spare: int, here=None) -> None:
    for col in columns:
        for line in col.describe():
            print(line)
    if spare:
        print(
            f"spare ({spare} column{'s' if spare != 1 else ''} wide): prompts {SPARE_PROMPT.strip()}"
        )
    if here is not None:
        print(f"this pane becomes: {_describe_cell(here)}")
    print("steps:")
    for step in steps:
        print("  wt -w 0 " + subprocess.list2cmdline(step))


def become(cell: Cell, *, preview: bool) -> int:
    """Turn this pane into a column's top-left cell."""
    if preview or (not cell.argv and not cell.shell):
        print(cell.label if preview else f"{cell.label} (none in this project)")
        return 0
    cwd = cell.cwd if cell.cwd and os.path.isdir(cell.cwd) else None
    if cell.shell:
        return subprocess.call([_shell(), "-NoLogo"], cwd=cwd)
    return subprocess.call([sys.executable, "-m", "ai_sessions", *cell.argv[1:]], cwd=cwd)


def _in_terminal(prog: str) -> bool:
    if os.name != "nt" or not os.environ.get("WT_SESSION"):
        print(f"{prog}: run it inside a Windows Terminal pane", file=sys.stderr)
        return False
    return True


def add_column(
    spec: str,
    *,
    workers: int,
    preview: bool,
    columns: int | None,
    dry_run: bool,
    prog: str,
    next_pane: int | None = None,
    then: list[str] = (),
    harness: str | None = None,
    model: str | None = None,
) -> int:
    spare = columns or _spare_columns()
    steps, here, col = add_steps(
        spec, workers=workers, preview=preview, spare=spare, harness=harness, model=model
    )
    if next_pane is not None:
        steps = number_spare(steps, next_pane, then, harness=harness, model=model)
    if dry_run:
        print_plan([col], steps, spare=spare - 1, here=here)
        return 0
    if not _in_terminal(prog):
        return 2
    wt = shutil.which("wt") or "wt"
    for step in steps:
        subprocess.run([wt, "-w", "0", *_terminal_step(step)])
        time.sleep(0.5)
    return become(here, preview=preview)


SPEC_HELP = (
    textwrap.dedent(
        """
    How it fits together
      Each argument is one COLUMN, left to right. A column belongs to one
      project and is written PROJECT or PROJECT:PROFILE.
      PROJECT   a project handle from `ses project list` (lego and sc2 in the
                examples here stand for yours), or a folder path such as
                C:\\Users\\me\\workpad\\test1
      PROFILE   which panes the column has: a profile name (built in below,
                or saved with `ses layout profile set`), or a spec in quotes.
                Left out: team for projects with a desk or supervisor, solo
                for other projects, shell for folders that are not a project.

    Writing a profile spec
      / starts a new ROW (top to bottom). Within a row, spaces (or +) separate
      CELLS (left to right). Rows split the column evenly and cells split
      their row evenly; resize by hand with Shift+Alt+arrows. A row left
      empty (wrk with no active workers) is dropped.

      One column, four rows of two cells each:
        ses layout lego:"sup view / w1 w2 / w3 w4 / claude sh"

        +--------+--------+
        |  sup   |  view  |    row 1
        +--------+--------+
        |   w1   |   w2   |    row 2
        +--------+--------+
        |   w3   |   w4   |    row 3
        +--------+--------+
        | claude |   sh   |    row 4
        +--------+--------+

      Two such columns side by side take two arguments, one per project:
        ses layout lego:"sup / w1 w2" sc2:"sup / w1 w2"

    Cells:
    """
    )
    + "".join(f"  {name:<20} {text}\n" for name, text in TOKEN_HELP.items())
    + (
        "\nBuilt-in profiles:\n"
        + "".join(f"  {name:<8} {spec}\n" for name, spec in BUILTIN_PROFILES.items())
    )
)


def _launch_options(parser) -> None:
    parser.add_argument(
        "--harness",
        choices=harnesses(),
        help="harness for new team sessions (default: the project's most recent harness)",
    )
    parser.add_argument(
        "--model",
        metavar="MODEL",
        help="model for new sessions of the selected harness (OpenCode uses PROVIDER/MODEL[#VARIANT])",
    )


def add_main(argv) -> int:
    parser = argparse.ArgumentParser(
        prog="ses layout add",
        description=(
            "Run inside a spare pane: turn it into a project column, keeping any extra width "
            "spare. The spare pane's own prompt does the same when you type a spec into it."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=SPEC_HELP
        + textwrap.dedent(
            """
            Examples:
              ses layout add lego                    team column (or solo with no team)
              ses layout add lego:solo               the project's most recent session
              ses layout add lego:"sup / wrk"        supervisor over its workers
              ses layout add C:\\Users\\me\\workpad\\test1:new   new Claude session there
              ses layout add lego --dry-run          print the splits instead
            """
        ),
    )
    parser.add_argument("project", help="PROJECT[:PROFILE], such as lego or lego:solo")
    parser.add_argument("--workers", type=int, default=3, help="workers (default 3)")
    _launch_options(parser)
    parser.add_argument(
        "--preview", action="store_true", help="label the panes without opening any session"
    )
    parser.add_argument(
        "--columns", type=int, help="how many columns wide this pane is (default: measured)"
    )
    parser.add_argument(
        "--dry-run", action="store_true", help="print the plan instead of splitting this pane"
    )
    args = parser.parse_args(argv)
    try:
        return add_column(
            args.project,
            workers=args.workers,
            preview=args.preview,
            columns=args.columns,
            dry_run=args.dry_run,
            prog="ses layout add",
            harness=args.harness,
            model=args.model,
        )
    except ValueError as error:
        print(f"ses layout add: {error}", file=sys.stderr)
        return 2


def spare_main(argv, *, read=input) -> int:
    """The spare pane's prompt: type a column spec and the pane becomes that column."""
    parser = argparse.ArgumentParser(
        prog="ses layout spare",
        description=(
            "The prompt the spare pane runs. Type PROJECT[:PROFILE] to turn the pane into "
            "that column (any extra width becomes a new spare pane with its own prompt); a "
            "blank line or Ctrl+C leaves a normal shell."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=SPEC_HELP,
    )
    parser.add_argument("--workers", type=int, default=3, help="workers (default 3)")
    parser.add_argument(
        "--preview", action="store_true", help="label the panes without opening any session"
    )
    parser.add_argument(
        "--columns", type=int, help="how many columns wide this pane is (default: measured)"
    )
    parser.add_argument(
        "--dry-run", action="store_true", help="print the plan for the spec typed, then stop"
    )
    parser.add_argument("--pane", type=int, help=argparse.SUPPRESS)  # this pane's WT id
    parser.add_argument("--next", type=int, help=argparse.SUPPRESS)  # the tab's next pane id
    parser.add_argument("--then", action="append", default=[], help=argparse.SUPPRESS)
    _launch_options(parser)
    args = parser.parse_args(argv)
    queued = list(args.then)
    workers, harness, model = args.workers, args.harness, args.model
    spare = SpareSlot(args.pane, args.next, args.columns or _spare_columns(), args.workers)
    if queued:
        spare.focus()
    else:
        spare.register()
        print(SPARE_HINT)
    try:
        while True:
            if queued:
                text = queued.pop(0)
            else:
                try:
                    if read is input and spare.live():
                        text, request = _read_or_request(SPARE_PROMPT, spare)
                        if request:
                            spare.focus()
                            text, *queued = request.specs
                            workers, harness, model = (
                                request.workers,
                                request.harness,
                                request.model,
                            )
                    else:
                        text = read(SPARE_PROMPT)
                except (EOFError, KeyboardInterrupt):
                    print()
                    return 0
            spec = " ".join(text.replace('"', "").split())
            if not spec:
                return 0
            spare.unregister()
            try:
                return add_column(
                    spec,
                    workers=workers,
                    preview=args.preview,
                    columns=args.columns,
                    dry_run=args.dry_run,
                    prog="ses layout spare",
                    next_pane=args.next,
                    then=queued,
                    harness=harness,
                    model=model,
                )
            except ValueError as error:
                print(f"ses layout: {error}", file=sys.stderr)
                queued = []
                workers, harness, model = args.workers, None, None
                spare.register()
    finally:
        spare.unregister()


def _spares_dir():
    from .paths import APP_CONFIG_DIR, env_path

    root = env_path("AI_SESSIONS_LAYOUT_SPARES", APP_CONFIG_DIR / "layout-spares")
    executable = os.path.normcase(os.path.realpath(sys.executable))
    install = hashlib.sha256(os.fsencode(executable)).hexdigest()[:12]
    return root / f"{__version__}-{install}"


SPARE_FRESH_SECONDS = 10.0  # a spare that has not checked in for this long is gone
SPARE_ANSWER_SECONDS = 5.0  # how long `ses layout` waits for a spare to take a column


@dataclass
class SpareRequest:
    specs: list[str]
    workers: int
    harness: str | None
    model: str | None


@dataclass
class SpareSlot:
    """A spare pane's registration: `ses layout` in another pane of the window can hand
    it column specs instead of opening a new tab."""

    pane: int | None
    next: int | None
    columns: int
    workers: int
    generation: str = field(default_factory=lambda: uuid.uuid4().hex)

    def live(self) -> bool:
        return self.pane is not None and self.next is not None and os.name == "nt"

    @property
    def path(self):
        return _spares_dir() / f"{os.getpid()}.json"

    def register(self) -> None:
        if not self.live():
            return
        try:
            _spares_dir().mkdir(parents=True, exist_ok=True)
            data = dict(
                pid=os.getpid(),
                pane=self.pane,
                columns=self.columns,
                generation=self.generation,
                session=os.environ.get("WT_SESSION", ""),
                at=time.time(),
            )
            self.path.write_text(json.dumps(data), encoding="utf-8")
        except OSError:
            pass

    def beat(self) -> None:
        try:
            os.utime(self.path)
        except OSError:
            self.register()

    def take_request(self) -> SpareRequest | None:
        for path in self.path.parent.glob(f"{self.path.stem}-{self.generation}-*.request"):
            try:
                record = json.loads(path.read_text(encoding="utf-8"))
                if record["until"] <= time.monotonic():
                    path.unlink(missing_ok=True)
                    continue
                request = SpareRequest(**record["launch"])
                if not request.specs:
                    continue
                path.replace(path.with_suffix(".accepted"))
            except (OSError, ValueError, KeyError, TypeError):
                continue
            return request
        return None

    def focus(self) -> None:
        """Move Windows Terminal's focus to this pane, so the splits happen here."""
        if self.pane is None or os.name != "nt":
            return
        subprocess.run([shutil.which("wt") or "wt", "-w", "0", "focus-pane", "-t", str(self.pane)])
        time.sleep(0.5)

    def unregister(self) -> None:
        try:
            self.path.unlink(missing_ok=True)
        except OSError:
            pass


def _read_or_request(prompt: str, spare: SpareSlot, interval: float = 1.0):
    """(typed line, None) or (None, column specs another pane sent), whichever comes
    first. Reads keys one at a time so the request file can be checked in between."""
    import msvcrt

    sys.stdout.write(prompt)
    sys.stdout.flush()
    typed: list[str] = []
    while True:
        spare.beat()
        request = spare.take_request()
        if request:
            print()
            return None, request
        until = time.time() + interval
        while time.time() < until:
            if not msvcrt.kbhit():
                time.sleep(0.03)
                continue
            key = msvcrt.getwch()
            if key in ("\r", "\n"):
                print()
                return "".join(typed), None
            if key == "\x03":
                raise KeyboardInterrupt
            if key == "\x1a":
                raise EOFError
            if key in ("\x00", "\xe0"):
                msvcrt.getwch()  # arrow and function keys: ignored
                continue
            if key == "\x08":
                if typed:
                    typed.pop()
                    sys.stdout.write("\b \b")
                    sys.stdout.flush()
                continue
            typed.append(key)
            sys.stdout.write(key)
            sys.stdout.flush()


def live_spares(now: float | None = None) -> list[dict]:
    """Spare panes that checked in recently, newest first."""
    now = time.time() if now is None else now
    found = []
    try:
        paths = list(_spares_dir().glob("*.json"))
    except OSError:
        return []
    for path in paths:
        try:
            if now - path.stat().st_mtime > SPARE_FRESH_SECONDS:
                path.unlink()
                continue
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        data["path"] = path
        found.append(data)
    return sorted(found, key=lambda item: -float(item.get("at") or 0))


def send_to_spare(
    specs: list[str],
    *,
    wait: float = SPARE_ANSWER_SECONDS,
    workers: int = 3,
    harness: str | None = None,
    model: str | None = None,
) -> dict | None:
    """Hand the column specs to the newest spare pane with room for them; the spare it
    went to, or None (no spare, no room, or no answer) so the caller opens a tab."""
    for spare in live_spares():
        generation = spare.get("generation")
        if not isinstance(generation, str) or not re.fullmatch(r"[0-9a-f]{32}", generation):
            continue
        if int(spare.get("columns") or 1) < len(specs):
            continue
        slot = spare["path"]
        request = slot.with_name(f"{slot.stem}-{generation}-{uuid.uuid4().hex}.request")
        staged = request.with_suffix(".writing")
        accepted = request.with_suffix(".accepted")
        until = time.monotonic() + wait
        try:
            data = dict(specs=specs, workers=workers, harness=harness, model=model)
            staged.write_text(json.dumps({"launch": data, "until": until}), encoding="utf-8")
            staged.replace(request)
        except OSError:
            staged.unlink(missing_ok=True)
            continue
        while time.monotonic() < until and slot.exists() and not accepted.exists():
            time.sleep(0.2)
        # Acceptance and cancellation race on this request's own name. A
        # second sender cannot consume or delete its acknowledgement.
        request.unlink(missing_ok=True)
        if accepted.exists():
            accepted.unlink(missing_ok=True)
            return spare
    return None


def profile_main(argv) -> int:
    parser = argparse.ArgumentParser(
        prog="ses layout profile",
        description="List, save and remove layout profiles (how a project's column is split).",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=SPEC_HELP
        + textwrap.dedent(
            """
            Examples:
              ses layout profile list
              ses layout profile set review "sup view / wrk"
              ses layout profile set duo "claude codex"
              ses layout lego:review sc2:duo     use them like built-in profiles
              ses layout profile rm review

            Saved profiles live in layout-profiles.json in the ai-sessions config folder.
            """
        ),
    )
    actions = parser.add_subparsers(dest="action", required=True)
    actions.add_parser("list", help="built-in and saved profiles with their specs")
    setter = actions.add_parser("set", help="save a profile (replaces a saved one of that name)")
    setter.add_argument("name", help="profile name, such as review")
    setter.add_argument("spec", nargs="+", help='profile spec in quotes, such as "sup / wrk"')
    remover = actions.add_parser("rm", help="remove a saved profile")
    remover.add_argument("name")
    args = parser.parse_args(argv)
    try:
        if args.action == "set":
            spec = " ".join(args.spec)
            set_profile(args.name, spec)
            print(f"saved {args.name.lower()}: {saved_profiles()[args.name.lower()]}")
        elif args.action == "rm":
            remove_profile(args.name)
            print(f"removed {args.name.lower()}")
        else:
            for name, spec in BUILTIN_PROFILES.items():
                print(f"{name:<12} {spec:<28} built in")
            for name, spec in sorted(saved_profiles().items()):
                print(f"{name:<12} {spec:<28} saved")
    except ValueError as error:
        print(f"ses layout profile: {error}", file=sys.stderr)
        return 2
    return 0


def desk_pane(project: str, kind: str, options: list[str]) -> int:
    """Wait for the supervisor pane to register its session, then open the Desk."""
    from .desk.cli import main as desk_main
    from .desk.cli import resolve_desk_name
    from .desk.store import Store

    last_error = "the supervisor has not registered yet"
    deadline = time.monotonic() + 90
    while time.monotonic() < deadline:
        supervisor = team(project)["sup"]
        if supervisor:
            try:
                name = resolve_desk_name(Store(), supervisor, create=True)
            except (ValueError, KeyError) as error:
                last_error = str(error)
            else:
                if kind == "view":
                    return desk_main(["view", name])
                return desk_main([supervisor, *options])
        time.sleep(1)
    print(f"ses layout: could not open {kind} for {project}: {last_error}", file=sys.stderr)
    return 2


def team_pane(argv) -> int:
    """Create a missing team member, or resume it when Terminal replays the pane."""
    from .desk.runtime import serialized
    from .detached import live_entry
    from .handles import HandleStore

    parser = argparse.ArgumentParser(prog="ses layout team pane")
    parser.add_argument("project")
    parser.add_argument("cell")
    _launch_options(parser)
    args = parser.parse_args(argv)
    if args.cell != "sup" and not re.fullmatch(r"(?:sup|w)[1-9][0-9]?", args.cell):
        parser.error("expected sup, a numbered supervisor, or a numbered worker")
    if args.harness is None:
        parser.error("--harness is required")

    store = HandleStore()
    numbered_supervisor = re.fullmatch(r"sup([1-9][0-9]?)", args.cell)
    role = "sup" if args.cell == "sup" or numbered_supervisor else "wrk"
    handle = (
        f"{args.project}-sup-{numbered_supervisor[1]}"
        if numbered_supervisor
        else f"{args.project}-wrk-{args.cell[1:]}"
    )

    def existing():
        if args.cell == "sup":
            return team(args.project)["sup"]
        members = store.lookup_members(handle)
        if not members:
            return None
        names = {row["handle"] for row in store.metadata_for(members).values()}
        if len(names) != 1:
            raise ValueError(f"could not resolve the saved worker {handle!r}")
        return names.pop()

    def running(reference):
        if reference:
            key = store.current_key(reference)
            if key:
                entry = live_entry(key.tool, key.session_id)
                if entry:
                    return entry[1]["pid"], entry[1]["started"]
        return None

    slot = hashlib.sha256(f"{args.project.casefold()}:{args.cell}".encode()).hexdigest()
    lock = _registry().parent / "layout-panes" / (slot + ".lock")
    try:
        with serialized(lock, timeout=90, busy="the other pane is still starting this session"):
            current = existing()
            previous = running(current)
            if current:
                if previous and os.environ.get("AI_SESSIONS_TAKE_OVER") != "1":
                    print(f"sessions: {current!r} is already open.")
                    return 0
                launch = ["open", current]
            else:
                launch = ["new", args.harness, "-p", args.project, "--role", role]
                if args.cell != "sup":
                    number = numbered_supervisor[1] if numbered_supervisor else args.cell[1:]
                    launch += ["--number", number]
                if args.model is not None:
                    launch += ["--model", args.model]
            process = subprocess.Popen([sys.executable, "-m", "ai_sessions", *launch])
            # Publishing a handle can precede starting the native process.
            while process.poll() is None:
                active = running(current or existing())
                if active and active != previous:
                    break
                time.sleep(0.2)
        return process.wait()
    except (OSError, ValueError, RuntimeError) as error:
        print(f"ses layout: {error}", file=sys.stderr)
        return 2


def main(argv=None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv and argv[0] == "_team-pane":
        return team_pane(argv[1:])
    if len(argv) >= 3 and argv[0] == "_desk-pane":
        return desk_pane(argv[1], argv[2], argv[3:])
    if argv and argv[0] == "add":
        return add_main(argv[1:])
    if argv and argv[0] == "spare":
        return spare_main(argv[1:])
    if argv and argv[0] in ("profile", "profiles"):
        return profile_main(argv[1:])
    parser = argparse.ArgumentParser(
        prog="ses layout",
        usage="ses layout [OPTIONS] PROJECT[:PROFILE] ...\n"
        "       ses layout add PROJECT[:PROFILE]   (inside a spare pane)\n"
        "       ses layout profile list|set|rm",
        description=(
            "Open a Windows Terminal tab with one column per project. By default a column shows "
            "the Desk conversation on top, the supervisor and Desk view in the middle and "
            "workers at the bottom; a profile after the project picks other panes. With fewer "
            "than four columns the unused width is a spare pane whose prompt adds more columns."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=SPEC_HELP
        + textwrap.dedent(
            """
            Examples:
              ses layout lego sc2                     two team columns
              ses layout lego:solo sc2:pair           lego's latest session; sc2's
                                                      supervisor over its workers
              ses layout lego:"sup view / w1 w2 / w3 w4 / claude sh"
                                                      one column, 4 rows of 2 (above)
              ses layout lego:"claude codex"          new Claude and Codex side by side
              ses layout C:\\Users\\me\\workpad\\test1:new  new Claude session in a folder
              ses layout lego sc2 --dry-run           print who goes where, change nothing
              ses layout lego --new-window --take-over

            With fewer than four columns, the leftover width is a spare pane. Type a
            column spec such as sc2:pair at its prompt (or run ses layout add sc2:pair
            in it) to turn it into another column.
            """
        ),
    )
    parser.add_argument(
        "projects",
        nargs="+",
        metavar="PROJECT[:PROFILE]",
        help="columns left to right, such as mine lego:pair",
    )
    parser.add_argument("--workers", type=int, default=3, help="workers per column (default 3)")
    parser.add_argument(
        "--preview", action="store_true", help="label the panes without opening any session"
    )
    parser.add_argument(
        "--new-tab",
        action="store_true",
        help="open a new tab even when a spare pane has room for these columns",
    )
    parser.add_argument(
        "--new-window",
        action="store_true",
        help="open the layout in a new window instead of a new tab in this one",
    )
    _launch_options(parser)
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
        columns = [
            column(spec, workers=args.workers, harness=args.harness, model=args.model)
            for spec in args.projects
        ]
    except ValueError as error:
        print(f"ses layout: {error}", file=sys.stderr)
        return 2
    steps = number_spare(plan_columns(columns, workers=args.workers, preview=args.preview), 0)
    if args.take_over:
        steps = take_over(steps)
    if not (args.dry_run or args.new_tab or args.new_window or args.take_over or args.preview):
        if os.name == "nt":
            try:
                spare = send_to_spare(
                    list(args.projects),
                    workers=args.workers,
                    harness=args.harness,
                    model=args.model,
                )
            except OSError as error:
                print(
                    f"ses layout: could not confirm or cancel the spare pane request: {error}",
                    file=sys.stderr,
                )
                return 2
            if spare:
                names = ", ".join(col.name for col in columns)
                print(f"ses layout: added {names} to the spare pane (use --new-tab for a tab)")
                return 0
        if os.name == "nt" and os.environ.get("WT_SESSION") and len(args.projects) == 1:
            # Typed in leftover space (a full-height pane narrower than the window, such
            # as a shell beside other columns): build the column here.
            wide, tall = pane_room()
            if tall and wide < FULL_WIDTH_COLUMNS:
                return add_column(
                    args.projects[0],
                    workers=args.workers,
                    preview=False,
                    columns=wide,
                    dry_run=False,
                    prog="ses layout",
                    harness=args.harness,
                    model=args.model,
                )
    if args.dry_run:
        print_plan(columns, steps, spare=max(0, FULL_WIDTH_COLUMNS - len(columns)))
        return 0
    if os.name != "nt":
        print("ses layout: needs Windows Terminal", file=sys.stderr)
        return 2
    run(steps, new_window=args.new_window)
    return 0


_TAKE_OVER = "$env:AI_SESSIONS_TAKE_OVER='1'; "


def take_over(steps: list[list[str]]) -> list[list[str]]:
    """Have each pane move its session here from wherever it is open now."""
    changed = []
    for step in steps:
        step = list(step)
        for index, arg in enumerate(step[:-1]):
            if arg == "-Command" and step[index + 1].startswith(
                ("ses open ", "ses layout _team-pane ")
            ):
                step[index + 1] = _TAKE_OVER + step[index + 1]
        changed.append(step)
    return changed


def _terminal_step(step: list[str]) -> list[str]:
    """Run pane commands with this install, even when terminal PATH differs."""
    if step[-2:-1] != ["-Command"]:
        return step
    command = step[-1]
    invocation = command.removeprefix(_TAKE_OVER)
    if not invocation.startswith("ses "):
        return step
    prefix = command[: len(command) - len(invocation)]
    pinned_title = (
        ["--suppressApplicationTitle"] if _creates_pane(step) and "--title" in step else []
    )
    return [
        *step[:1],
        *pinned_title,
        *step[1:-1],
        f"{prefix}& '{_quote(sys.executable)}' -m ai_sessions {invocation[4:]}",
    ]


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
        subprocess.Popen([*argv, *_terminal_step(step)])
        time.sleep(pause * (4 if index == 0 else 1))
