"""The browser's Projects view: one row per project handle, expandable into its sessions.

``P`` switches the session browser between its Sessions view and this one. The
rows reuse the ``ses project list`` ordering and scratch-folder rules from
``handles_cli``; the keys call the same HandleStore methods as the ``ses project``
commands, and a new session runs exactly what ``ses new TOOL --project H`` runs.
"""

from __future__ import annotations

import curses
import os
import shlex
from dataclasses import dataclass
from typing import Any, Iterable

from .handles_cli import (
    UNFILED_LABEL,
    UNFILED_NOTE,
    _when,
    is_agent_session,
    is_home_folder,
    project_folder_for,
    project_folders,
    project_summaries,
)
from .model import Session

ROLES = ("ses", "wrk", "rch", "mgr", "sup")
ROLE_LABELS = {
    "ses": "ses — an ordinary session",
    "wrk": "wrk — a worker",
    "rch": "rch — a researcher",
    "mgr": "mgr — a manager",
    "sup": "sup — a supervisor",
}
ENTER_KEYS = ("\n", "\r", curses.KEY_ENTER)
# Session-view keys that would act on a hidden session row while projects are shown.
SESSION_ONLY_KEYS = frozenset(
    ("t", "d", "s", "o", "v", "x", "i", "S", "f", "h", "z", "Z", "H", "R", "\t")
)
PROJECT_HELP = [
    ("P", "Projects", "Switch between the Sessions view and the Projects view"),
    (
        "Projects: Enter",
        "Expand/open",
        "Expand a project; on a session, resume it as Sessions does",
    ),
    ("Projects: Space/Right", "Expand", "Show the project's sessions; Left collapses"),
    ("Projects: n", "New session", "Start a session in the project: choose a harness and a role"),
    ("Projects: r", "Rename", "Rename the project handle; on a session row, rename the session"),
    (
        "Projects: a",
        "Add folder",
        "Add a folder to the selected project, or name a new project for it",
    ),
    ("Projects: m", "Move", "Move the selected session to another project"),
    (
        "Projects: A",
        "Agents",
        "Also show agent sessions and agent-only, temporary and internal projects",
    ),
    ("Projects: /", "Search", "Match project handles, folders and session titles"),
]


@dataclass(frozen=True, slots=True)
class ProjectRow:
    """A project row, or (with ``item``) one of its sessions shown under it."""

    row_id: str
    handle: str
    folder: str
    count: int
    updated: float
    title: str
    item: Session | None = None
    expanded: bool = False
    has_sessions: bool = False
    folders: tuple[str, ...] = ()
    agents: int = 0
    unfiled: bool = False

    @property
    def label(self) -> str:
        return UNFILED_LABEL if self.unfiled else self.handle

    @property
    def is_project(self) -> bool:
        return self.item is None


def project_row_id(handle: str) -> str:
    return "project:" + handle.casefold()


def _session_handle(item: Session) -> str:
    return item.handle or item.key


def _project_sessions(items: Iterable[Session]) -> list[Session]:
    """One session per handle, newest first, like ``ses list PROJECT``."""
    chosen: dict[str, Session] = {}
    for item in items:
        handle = _session_handle(item)
        current = chosen.get(handle)
        rank = (not item.superseded, item.updated)
        if current is None or rank > (not current.superseded, current.updated):
            chosen[handle] = item
    return sorted(chosen.values(), key=lambda item: (-item.updated, _session_handle(item)))


def _matches(words: tuple[str, ...], text: str) -> bool:
    text = text.casefold()
    return all(word in text for word in words)


def build_project_rows(
    projects: Iterable[dict[str, Any]],
    sessions: Iterable[Session],
    *,
    query: str = "",
    expanded: Iterable[str] = (),
    show_all: bool = False,
) -> tuple[tuple[ProjectRow, ...], int]:
    """Rows for the Projects view and how many projects were hidden.

    Like ``ses project list``, agent sessions and agent-only, temporary and
    internal projects are hidden unless ``show_all``. A query matches a project
    by its handle, its folders, or the titles and handles of its sessions; then
    the row names the newest matching session and expanding it lists only the
    matching ones.
    """
    sessions = list(sessions)
    expanded = set(expanded)
    words = tuple(query.casefold().split())
    by_project: dict[str, list[Session]] = {}
    for item in sessions:
        if item.project_handle and (show_all or not is_agent_session(item)):
            by_project.setdefault(item.project_handle.casefold(), []).append(item)
    summaries, hidden = project_summaries(projects, sessions, show_all=show_all)
    rows: list[ProjectRow] = []
    for updated, project, newest, people, agents in summaries:
        handle = str(project["handle"])
        folders = tuple(project_folders(project))
        folder = folders[0] if folders else ""
        unfiled = bool(project.get("unfiled"))
        members = _project_sessions(by_project.get(handle.casefold(), ()))
        shown = members
        if words:
            hits = [item for item in members if _matches(words, f"{item.title} {item.handle}")]
            if hits:
                shown = hits
                newest = hits[0]
            elif not _matches(
                words,
                " ".join(
                    [
                        handle,
                        UNFILED_LABEL if unfiled else "",
                        *folders,
                        *(f"{item.title} {item.handle}" for item in members),
                    ]
                ),
            ):
                continue
        row_id = project_row_id(handle)
        is_open = row_id in expanded and bool(shown)
        rows.append(
            ProjectRow(
                row_id=row_id,
                handle=handle,
                folder=folder,
                count=people,
                updated=updated,
                title=newest.title if newest else "",
                expanded=is_open,
                has_sessions=bool(shown),
                folders=folders,
                agents=agents,
                unfiled=unfiled,
            )
        )
        if is_open:
            rows.extend(
                ProjectRow(
                    row_id=f"{row_id}/session:{item.key}",
                    handle=handle,
                    folder=folder,
                    count=0,
                    updated=item.updated,
                    title=item.title,
                    item=item,
                    unfiled=unfiled,
                )
                for item in shown
            )
    return tuple(rows), hidden


def start_project_session(tool: str, project: str, role: str, config: Any, dry_run: bool) -> int:
    """Run ``ses new TOOL --project PROJECT [--role ROLE]`` with the browser's launch mode."""
    argv = [tool, "--project", project, *(["--role", role] if role else [])]
    extra = config.mode_args(tool)
    if extra:
        argv += ["--", *extra]
    if dry_run:
        print("sessions new " + shlex.join(argv))
        return 0
    from .new_session import main as new_main

    return new_main(argv)


def new_session_tools() -> list[Any]:
    """Harnesses that ``ses new`` can start, in registry order."""
    from .capabilities import Unsupported
    from .registry import REGISTRY

    return [
        adapter
        for adapter in REGISTRY.adapters()
        if callable(adapter.current_session)
        and not isinstance(adapter.native_executable, Unsupported)
    ]


class ProjectsView:
    """Browser methods for the Projects view; mixed into ``app.Browser``."""

    view = "sessions"

    # ----- state -------------------------------------------------------------

    def _projects_init(self) -> None:
        self.view = "sessions"
        self.project_expanded: set[str] = set()
        self._project_list: list[dict[str, Any]] | None = None
        self._project_rows_key: tuple[Any, ...] | None = None
        self._project_rows_value: tuple[tuple[ProjectRow, ...], int] = ((), 0)
        # ``A`` also shows agent sessions and agent-only or temporary projects.
        self.project_show_all = False
        # The other view's search, selection and scroll, restored by ``P``.
        self._other_view = ("", 0, 0)

    def projects(self) -> list[dict[str, Any]]:
        if self._project_list is None:
            try:
                self._project_list = list(self.state.handles.projects())
            except (OSError, ValueError) as error:
                self._project_list = []
                self.message = f"Could not read projects: {error}"
        return self._project_list

    def reload_projects(self) -> None:
        self._project_list = None
        self._project_rows_key = None
        # Sessions' handles change with the projects; reread them next loop.
        self._handle_stamp = None

    def _project_rows_and_hidden(self) -> tuple[tuple[ProjectRow, ...], int]:
        projects = self.projects()
        key = (
            self._rows_generation,
            id(self.sessions),
            len(self.sessions),
            id(projects),
            self.query,
            frozenset(self.project_expanded),
            self.project_show_all,
        )
        if key != self._project_rows_key:
            self._project_rows_value = build_project_rows(
                projects,
                self.sessions,
                query=self.query,
                expanded=self.project_expanded,
                show_all=self.project_show_all,
            )
            self._project_rows_key = key
        return self._project_rows_value

    def project_rows(self) -> tuple[ProjectRow, ...]:
        return self._project_rows_and_hidden()[0]

    def selected_project_row(self) -> ProjectRow | None:
        rows = self.project_rows()
        return rows[self.selected] if rows and 0 <= self.selected < len(rows) else None

    def keep_project_selection(self, previous_id: str = "") -> None:
        rows = self.project_rows()
        for candidate in (previous_id, previous_id.split("/session:", 1)[0]):
            if not candidate:
                continue
            for index, row in enumerate(rows):
                if row.row_id == candidate:
                    self.selected = index
                    return
        self.selected = min(self.selected, max(0, len(rows) - 1))

    def toggle_view(self) -> None:
        query, selected, offset = self._other_view
        self._other_view = (self.query, self.selected, self.offset)
        self.query, self.selected, self.offset = query, selected, offset
        self.searching = False
        if self.view == "projects":
            self.view = "sessions"
            self.message = "Sessions view. P shows projects."
        else:
            self.view = "projects"
            self.reload_projects()
            self.message = "Projects view: Enter shows a project's sessions; P returns to sessions."
        self.selected = min(self.selected, max(0, len(self._current_rows()) - 1))

    def _current_rows(self) -> tuple[Any, ...]:
        return self.project_rows() if self.view == "projects" else self.view_rows()

    # ----- keys --------------------------------------------------------------

    def handles_project_key(self, key: Any) -> bool:
        """Whether the Projects view owns ``key`` instead of the Sessions view."""
        if self.view != "projects":
            return False
        if key in ENTER_KEYS or key in ("	", curses.KEY_BTAB):
            return True
        return not self.searching and (
            key in (" ", curses.KEY_RIGHT, curses.KEY_LEFT, "r", "n", "a", "m", "A")
            or key in SESSION_ONLY_KEYS
        )

    def project_key(self, key: Any) -> Any:
        """Handle a Projects-view key; return an outcome for ``run`` to return, else None."""
        row = self.selected_project_row()
        if key in ENTER_KEYS:
            self.searching = False
            if row is None:
                return None
            if row.is_project:
                self.toggle_project(row)
                return None
            return self.open_project_session(row)
        if key in (" ", curses.KEY_RIGHT):
            if row is None:
                return None
            if row.is_project:
                self.toggle_project(row, expand_only=key == curses.KEY_RIGHT)
            else:
                self.message = "Enter resumes this session; Left collapses the project."
            return None
        if key == curses.KEY_LEFT:
            if row is not None and (row.expanded or not row.is_project):
                self.project_expanded.discard(project_row_id(row.handle))
                self.keep_project_selection(project_row_id(row.handle))
            else:
                self.message = "This project is not expanded."
            return None
        if key == "r":
            self.run_modal(self.rename_project_row)
        elif key == "n":
            outcome: list[Any] = []
            self.run_modal(lambda: outcome.append(self.new_project_session()))
            return outcome[0] if outcome else None
        elif key == "a":
            self.run_modal(self.add_project)
        elif key == "m":
            self.run_modal(self.move_project_session)
        elif key == "A":
            previous = row.row_id if row is not None else ""
            self.project_show_all = not self.project_show_all
            self.keep_project_selection(previous)
            self.message = (
                "Showing agent sessions and agent-only, temporary and internal projects; A hides them."
                if self.project_show_all
                else "Agent sessions and agent-only projects hidden; A shows them."
            )
        elif key in SESSION_ONLY_KEYS or key == curses.KEY_BTAB:
            self.message = "That key works in the Sessions view; P switches to it."
        return None

    def toggle_project(self, row: ProjectRow, *, expand_only: bool = False) -> None:
        if not row.has_sessions:
            self.message = f"{row.handle} has no sessions yet; n starts one."
            return
        if row.expanded and not expand_only:
            self.project_expanded.discard(row.row_id)
        else:
            self.project_expanded.add(row.row_id)
        self.keep_project_selection(row.row_id)

    def session_view_row(self, key: str) -> Any:
        """The Sessions view's row for one native session, ignoring the session filters."""
        from .app import build_view_rows

        if not any(item.key == key for item in self.sessions):
            return None
        for row in build_view_rows(self.sessions, visible_keys=[key]):
            if any(member.key == key for member in row.members):
                return row
        return None

    def open_project_session(self, row: ProjectRow) -> Session | None:
        key = row.item.key
        view_row = self.session_view_row(key)
        if view_row is not None and self.refresh is not None:
            try:
                checked = self.check_before_open(view_row)
            except Exception:
                checked = False
            if not checked:
                self.finish_refresh()
            view_row = self.session_view_row(key)
        if view_row is None:
            self.message = "That session is no longer in the index; Ctrl-R refreshes."
            return None
        if view_row.target is None and view_row.expandable:
            self.message = "Choose a copy of this conversation in the Sessions view (P)."
            return None
        return self.open_view_row(view_row)

    # ----- actions -----------------------------------------------------------

    def rename_project_row(self) -> None:
        from .app import rename_session

        row = self.selected_project_row()
        if row is None:
            self.message = "No project selected; a adds one."
            return
        if row.is_project and row.unfiled:
            self.message = f"{UNFILED_LABEL} is built in and cannot be renamed."
            return
        if not row.is_project:
            value = self.name_prompt(row.item)
            if value is None:
                return
            note = rename_session(self.state, row.item, value)
            self.state.apply(self.sessions)
            self.message = note or ("Name saved." if value else "Original name restored.")
            return
        value = self.text_prompt(
            "RENAME PROJECT",
            "Handle",
            row.handle,
            f"Folder: {row.folder}",
            "1-12 letters or digits · sessions' default handles follow · Esc cancel",
        )
        if value is None or value == row.handle:
            return
        try:
            new = self.state.handles.set_project(row.handle, value)
        except (OSError, ValueError) as error:
            self.message = f"Could not rename {row.handle}: {error}"
            return
        self.project_expanded = {
            project_row_id(new) if row_id == row.row_id else row_id
            for row_id in self.project_expanded
        }
        self.reload_projects()
        self.keep_project_selection(project_row_id(new))
        self.message = f"Renamed project {row.handle} to {new}."

    def add_project(self) -> None:
        row = self.selected_project_row()
        current = row.handle if row is not None and not row.unfiled else ""
        handle = self.text_prompt(
            "ADD FOLDER",
            "Project",
            current,
            "Add a folder to this project, or type a new handle (such as sc2) to create one",
            "Esc cancel",
        )
        if not handle:
            return
        directory = self.text_prompt(
            "ADD FOLDER",
            "Folder",
            os.getcwd(),
            f"Folder for {handle}",
            "A WSL folder such as \\\\wsl.localhost\\Ubuntu\\home\\me\\repo works · Esc cancel",
        )
        if not directory:
            return
        directory = os.path.expanduser(directory)
        if not directory.startswith("\\\\") and not os.path.isdir(directory):
            self.message = f"No such folder: {directory}"
            return
        if not directory.startswith("\\\\"):
            directory = os.path.abspath(directory)
        try:
            project = self.state.handles.add_project(handle, directory)
        except (OSError, ValueError) as error:
            self.message = f"Could not add {handle}: {error}"
            return
        self.query = ""
        self.reload_projects()
        name = str(project.get("handle") or handle)
        self.keep_project_selection(project_row_id(name))
        folder = project.get("folder") or directory
        if project.get("created", True):
            self.message = f"Project {name} created for {folder}."
        elif project.get("added", True):
            self.message = f"Added {folder} to {name}."
        else:
            self.message = f"{folder} is already a folder of {name}."
        if project.get("shared"):
            self.message += (
                f" It also belongs to {', '.join(project['shared'])}:"
                " new sessions there are Unfiled."
            )

    def move_project_session(self) -> None:
        row = self.selected_project_row()
        if row is None or row.is_project:
            self.message = "Select a session to move: Enter or Right shows a project's sessions."
            return
        item = row.item
        target = self.text_prompt(
            "MOVE SESSION",
            "To project",
            "",
            f"{_session_handle(item)} · {item.title}",
            "Project handle · see the list behind this box · Esc cancel",
        )
        if not target:
            return
        known = {
            str(project["handle"]).casefold(): str(project["handle"]) for project in self.projects()
        }
        if target.casefold() not in known:
            self.message = f"No project {target!r}; a adds one."
            return
        target = known[target.casefold()]
        current = item.session_role or "ses"
        roles = [("", f"Keep its role ({current})")] + [(role, ROLE_LABELS[role]) for role in ROLES]
        role = self.choice_picker("MOVE SESSION — ROLE", f"Moving to {target}", roles, "")
        if role is None:
            self.message = "Move cancelled."
            return
        old = _session_handle(item)
        try:
            self.state.handles.assign(item, target, role=role or None)
            self.state.handles.ensure([item])
            from .handle_titles import sync_quietly

            sync_quietly(self.state, [item])
        except (OSError, ValueError) as error:
            self.message = f"Could not move {old}: {error}"
            return
        self.project_expanded.add(project_row_id(target))
        self.reload_projects()
        self.invalidate_rows()
        self.keep_project_selection(f"{project_row_id(target)}/session:{item.key}")
        self.message = f"Moved {old} to {target} as {item.handle}."

    def new_project_session(self) -> tuple[str, tuple[str, str, str]] | None:
        row = self.selected_project_row()
        if row is None:
            self.message = "No project selected; a adds one."
            return None
        if row.unfiled:
            self.message = f"{UNFILED_LABEL} has no folder; choose a project to start a session in."
            return None
        folder = project_folder_for({"folders": list(row.folders)}, os.getcwd())
        if not folder:
            self.message = f"{row.handle} has no folder; a adds one."
            return None
        if not folder.startswith("\\\\") and not os.path.isdir(folder):
            self.message = f"{row.handle}'s folder {folder!r} does not exist."
            return None
        tools = new_session_tools()
        if not tools:
            self.message = "No installed harness can start a managed session."
            return None
        default = row.item.tool if row.item is not None else ""
        if not default:
            newest = next(
                (
                    item
                    for item in sorted(self.sessions, key=lambda item: -item.updated)
                    if item.project_handle.casefold() == row.handle.casefold()
                ),
                None,
            )
            default = newest.tool if newest is not None else tools[0].name
        tool = self.choice_picker(
            "NEW SESSION — CHOOSE A HARNESS",
            f"In {row.handle} · {folder} · launch mode {self.launch_config.mode}",
            [(adapter.name, adapter.label) for adapter in tools],
            default,
        )
        if not tool:
            self.message = "New session cancelled."
            return None
        role = self.choice_picker(
            "NEW SESSION — ROLE",
            f"{tool} in {row.handle}: the role picks its handle, such as {row.handle}-wrk-2",
            [(role, ROLE_LABELS[role]) for role in ROLES],
            "ses",
        )
        if role is None:
            self.message = "New session cancelled."
            return None
        return ("new", (tool, row.handle, "" if role == "ses" else role))

    # ----- prompts -----------------------------------------------------------

    def _box(self, heading: str, lines: int) -> tuple[int, int, int]:
        height, width = self.screen.getmaxyx()
        box_width = max(20, min(88, width - 2))
        top = max(0, min(height // 2 - lines // 2 - 1, height - lines - 2))
        left = max(0, (width - box_width) // 2)
        self.add(top, left, "┌" + "─" * (box_width - 2) + "┐", self.style("accent"), box_width)
        for y in range(top + 1, min(height - 1, top + lines + 1)):
            self.add(y, left, "│", self.style("accent"))
            self.add(y, left + box_width - 1, "│", self.style("accent"))
        self.add(
            top + lines + 1,
            left,
            "└" + "─" * (box_width - 2) + "┘",
            self.style("accent"),
            box_width,
        )
        self.add(top + 1, left + 2, heading, self.style("accent", curses.A_BOLD), box_width - 4)
        return top, left, box_width

    def text_prompt(
        self, heading: str, label: str, value: str, context: str, hint: str
    ) -> str | None:
        """A one-line text box like the rename prompt; None when cancelled."""
        from .app import ellipsize

        while True:
            self.screen.erase()
            top, left, box_width = self._box(heading, 6)
            inner = box_width - 4
            self.add(top + 2, left + 2, ellipsize(context, inner), self.style("muted"), inner)
            prefix = f"{label} › "
            shown = value[-max(1, inner - len(prefix) - 1) :]
            self.add(top + 4, left + 2, prefix + shown, curses.A_BOLD, inner)
            self.add(top + 6, left + 2, "Enter save · " + hint, self.style("muted"), inner)
            try:
                curses.curs_set(1)
                self.screen.move(top + 4, min(left + box_width - 3, left + 2 + len(prefix + shown)))
            except curses.error:
                pass
            self.screen.refresh()
            try:
                key = self.screen.get_wch()
            except curses.error:
                continue
            if key == "\x1b":
                return None
            if key in ENTER_KEYS:
                return " ".join(value.split()) if label != "Folder" else value.strip()
            if key in (curses.KEY_BACKSPACE, "\x7f", "\b"):
                value = value[:-1]
            elif key == "\x15":
                value = ""
            elif key == "\x17":
                value = value.rstrip().rsplit(" ", 1)[0] if " " in value.rstrip() else ""
            elif isinstance(key, str) and key.isprintable() and len(value) < 400:
                value += key

    def choice_picker(
        self, heading: str, context: str, options: list[tuple[str, str]], default: str
    ) -> str | None:
        """Choose one value like the supervisor harness picker; None when cancelled."""
        from .app import ellipsize

        selected = next((i for i, (value, _) in enumerate(options) if value == default), 0)
        while True:
            self.screen.erase()
            _height, width = self.screen.getmaxyx()
            box_width = min(70, max(20, width - 2))
            left = max(0, (width - box_width) // 2)
            self.add(1, left, heading, self.style("accent", curses.A_BOLD), box_width)
            self.add(3, left, ellipsize(context, box_width), self.style("muted"), box_width)
            self.add(
                4, left, "↑/↓ choose · Enter accept · Esc cancel", self.style("muted"), box_width
            )
            for row, (value, label) in enumerate(options):
                marker = "›" if row == selected else " "
                suffix = " (default)" if value == default else ""
                self.add(
                    6 + row,
                    left,
                    f"{marker} {label}{suffix}",
                    self.style("primary", curses.A_BOLD, selected=row == selected),
                    box_width,
                )
            self.screen.refresh()
            try:
                key = self.screen.get_wch()
            except curses.error:
                continue
            if key == "\x1b":
                return None
            if key in (curses.KEY_UP, "k"):
                selected = max(0, selected - 1)
            elif key in (curses.KEY_DOWN, "j"):
                selected = min(len(options) - 1, selected + 1)
            elif key in ENTER_KEYS:
                return options[selected][0]

    # ----- drawing -----------------------------------------------------------

    def draw_projects(self) -> None:
        from .app import (
            column_cell,
            ellipsize,
            exact_time,
            short_path,
            tool_label,
            updated_age,
        )

        self.screen.erase()
        height, width = self.screen.getmaxyx()
        if height < 12 or width < 40:
            self.add(0, 0, "Terminal too small", self.style("warning", curses.A_BOLD))
            self.add(2, 0, "Resize to at least 40 columns × 12 rows.")
            self.screen.refresh()
            return
        rows, hidden = self._project_rows_and_hidden()
        project_count = sum(row.is_project for row in rows)
        self.add(0, 1, "AI PROJECTS", self.style("accent", curses.A_BOLD))
        mode_style = "warning" if self.launch_config.mode == "dangerous" else "success"
        self.add(
            0,
            14,
            f"Launch: {self.launch_config.mode.upper()}",
            self.style(mode_style, curses.A_BOLD),
        )
        refresh_text = " · refreshing" if self.refresh is not None else ""
        count_room = width - 34
        count_text = f"{project_count} projects{refresh_text}"
        if self.project_show_all:
            extra = " · all shown (A hides agents)"
        elif hidden:
            extra = f" · {hidden} hidden (A shows)"
        else:
            extra = ""
        if extra and len(count_text) + len(extra) <= count_room:
            count_text += extra
        count_text = ellipsize(count_text, count_room)
        self.add(0, width - len(count_text) - 2, count_text, self.style("muted"))
        self.add(
            1,
            1,
            "Projects view · newest first · P back to sessions",
            self.style("muted"),
            width - 2,
        )
        prompt_style = self.style("accent" if self.searching else "primary", curses.A_BOLD)
        prompt = "Search › " + self.query
        if not self.query and not self.searching:
            prompt += "/ to search projects, folders and titles"
        self.add(2, 1, prompt, prompt_style, width - 2)

        detail_height = min(7, height - 7)
        list_top = 4
        detail_top = height - detail_height - 1
        visible_rows = max(1, detail_top - list_top)
        self.selected = min(self.selected, max(0, len(rows) - 1))
        if self.selected < self.offset:
            self.offset = self.selected
        if self.selected >= self.offset + visible_rows:
            self.offset = self.selected - visible_rows + 1
        self.offset = min(self.offset, max(0, len(rows) - visible_rows))

        longest = max(
            (
                len(row.label if row.is_project else "↳ " + _session_handle(row.item))
                for row in rows
            ),
            default=7,
        )
        handle_width = min(19, max(9, longest + 1), max(9, width // 3))
        count_width = 9 if width >= 60 else 0
        date_width = 11 if width >= 60 else 0
        if width - 5 - handle_width - count_width - date_width < 24:
            count_width = 0
        if width - 5 - handle_width - count_width - date_width < 20:
            date_width = 0
        title_width = width - 5 - handle_width - count_width - date_width
        heading = "   " + "".join(
            column_cell(label, cell)
            for label, cell in (
                ("PROJECT", handle_width),
                ("SESSIONS", count_width),
                ("LAST USED", date_width),
                ("NEWEST SESSION", title_width),
            )
        )
        self.add(3, 1, heading, self.style("muted", curses.A_BOLD), width - 2)

        if not rows:
            if self.refresh is not None and not self.sessions:
                text, hint = "Loading sessions…", "Projects appear as sessions load."
            elif self.query:
                text, hint = f"No project mentions {self.query!r}.", "Esc clears the search."
            else:
                text, hint = "No projects yet.", "a adds a folder as a project."
            self.add(list_top + 1, 3, text, self.style("warning"), width - 4)
            self.add(list_top + 3, 3, hint, self.style("muted"), width - 4)
        for offset, row in enumerate(rows[self.offset : self.offset + visible_rows]):
            index = self.offset + offset
            y = list_top + offset
            selected = index == self.selected
            x = 1

            def segment(value: str, color: str = "primary", attrs: int = 0) -> None:
                nonlocal x
                self.add(y, x, value, self.style(color, attrs, selected=selected))
                x += len(value)

            marker = "›" if selected else " "
            if row.is_project:
                expander = "▾" if row.expanded else ("▸" if row.has_sessions else " ")
                segment(f"{marker}{expander} ", "primary", curses.A_BOLD)
                segment(column_cell(row.label, handle_width), "accent", curses.A_BOLD)
                count = f"{row.count}+{row.agents}" if row.agents else str(row.count)
                segment(column_cell(count, count_width), "muted")
                segment(column_cell(_when(row.updated) or "never", date_width), "timestamp")
                title = row.title or "(no sessions yet)"
                segment(column_cell(" ".join(title.split()), title_width), "primary", curses.A_BOLD)
            else:
                item = row.item
                segment(f"{marker}  ", "primary", curses.A_BOLD)
                segment(column_cell("↳ " + _session_handle(item), handle_width), "accent")
                segment(column_cell(tool_label(item.tool), count_width), item.tool, curses.A_BOLD)
                segment(column_cell(_when(item.updated), date_width), "timestamp")
                if item.is_open:
                    segment("● ", "success", curses.A_BOLD)
                    room = max(0, title_width - 2)
                else:
                    room = title_width
                segment(column_cell(" ".join((item.title or "").split()), room))

        for x in range(1, width - 1):
            self.add(detail_top, x, "─", self.style("muted", curses.A_DIM))
        row = rows[self.selected] if rows else None
        inner = width - 4
        if row is not None and row.is_project:
            sessions = f"{row.count} session" + ("" if row.count == 1 else "s")
            if row.agents:
                sessions += f" (+{row.agents} agent)"
            used = f"last used {updated_age(row.updated)}" if row.updated else "no sessions yet"
            name = f"{UNFILED_LABEL} ({row.handle})" if row.unfiled else f"Project {row.handle}"
            self.add(
                detail_top + 1,
                2,
                f"{name} · {sessions} · {used}",
                self.style("accent", curses.A_BOLD),
                inner,
            )
            missing = [
                folder
                for folder in row.folders
                if not folder.startswith("\\\\") and not os.path.isdir(folder)
            ]
            if row.unfiled:
                label, style = UNFILED_NOTE, "muted"
            elif not row.folders:
                label, style = "(none: a adds one)", "warning"
            else:
                shown = []
                for folder in row.folders:
                    text = short_path(folder)
                    if folder in missing:
                        text += " [missing]"
                    elif is_home_folder(folder):
                        text += " (home folder)"
                    shown.append(text)
                label, style = " · ".join(shown), "warning" if missing else "primary"
            heading = "Folders    " if len(row.folders) > 1 else "Folder     "
            self.add(detail_top + 2, 2, heading + label, self.style(style), inner)
            if row.title:
                self.add(detail_top + 3, 2, "Newest     " + row.title, self.style("primary"), inner)
            self.add(
                detail_top + 4,
                2,
                "Enter sessions · m files a session into a project"
                if row.unfiled
                else "Enter sessions · n new session here · a add folder · r rename",
                self.style("muted"),
                inner,
            )
        elif row is not None:
            item = row.item
            state = "OPEN now" if item.is_open else "not open"
            self.add(
                detail_top + 1,
                2,
                f"Session {_session_handle(item)} · {tool_label(item.tool)} · {state} · "
                f"project {row.label}",
                self.style(item.origin, curses.A_BOLD),
                inner,
            )
            self.add(
                detail_top + 2,
                2,
                f"Updated    {exact_time(item.updated)}  ·  Started {exact_time(item.created)}",
                self.style("timestamp"),
                inner,
            )
            self.add(
                detail_top + 3,
                2,
                "Directory  " + short_path(item.cwd),
                self.style("primary"),
                inner,
            )
            self.add(
                detail_top + 4, 2, "Title      " + (item.title or ""), self.style("primary"), inner
            )
            self.add(
                detail_top + 5,
                2,
                "Enter resume · m move to another project · r rename",
                self.style("muted"),
                inner,
            )

        footer = self.message or (
            "Enter expand/open  n new  r rename  a add  m move  A agents  P sessions  / search  ? help"
        )
        if not self.message and len(footer) > width - 2:
            footer = "Enter open  n new  r rename  a add  m move  P sessions  ? help"
            if len(footer) > width - 2:
                footer = "Enter open n new P sessions ? help q"
        self.add(height - 1, 1, footer, self.style("accent", curses.A_BOLD), width - 2)
        try:
            if self.searching:
                curses.curs_set(1)
                self.screen.move(2, min(width - 2, len("Search › ") + len(self.query) + 1))
            else:
                curses.curs_set(0)
        except curses.error:
            pass
        self.screen.refresh()
