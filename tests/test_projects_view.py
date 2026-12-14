"""The browser's Projects view (P): rows, search, expansion, actions and narrow layout."""

import curses
import os
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from ai_sessions import app, handles_cli, projects_view
from ai_sessions.app import Browser, Session, UserState
from ai_sessions.config import LaunchConfig
from ai_sessions.projects_view import build_project_rows, start_project_session


def session(key, project, title, updated, *, handle="", tool="claude", is_open=False, cwd=""):
    item = Session(tool, key, title, cwd or "/work", updated, updated - 10, "", True, "s/" + key)
    item.project_handle = project
    item.handle = handle or f"{project}-ses-{key}"
    item.session_role = "ses"
    item.is_open = is_open
    return item


@pytest.fixture
def folders(tmp_path, monkeypatch):
    """Project folders that exist; tmp_path counts as scratch, so only *tempjunk* is."""
    monkeypatch.setattr(
        handles_cli,
        "is_scratch_project",
        lambda project: project.get("directory", "").endswith("tempjunk"),
    )
    for name in ("sc2", "lego", "quiet", "tempjunk"):
        (tmp_path / name).mkdir()
    return tmp_path


def projects_for(root):
    return [
        {"handle": "lego", "directory": str(root / "lego"), "session_count": 2},
        {"handle": "quiet", "directory": str(root / "quiet"), "session_count": 0},
        {"handle": "sc2", "directory": str(root / "sc2"), "session_count": 3},
        {"handle": "tmp1", "directory": str(root / "tempjunk"), "session_count": 1},
    ]


def sessions_for():
    return [
        session("a", "sc2", "Supervisor: starcraft ladder", 2_000_000_000, handle="sc2-sup-1"),
        session("b", "sc2", "bot build order", 1_900_000_000, handle="sc2-wrk-1"),
        # A second copy of sc2-wrk-1 (for example a bridged one): one row, newest copy.
        session("b2", "sc2", "bot build order (copy)", 1_950_000_000, handle="sc2-wrk-1"),
        session("c", "lego", "brick guide", 1_800_000_000, handle="lego-ses-1", tool="codex"),
        session("d", "tmp1", "throwaway", 2_100_000_000, handle="tmp1-ses-1"),
    ]


def test_rows_sort_by_last_use_and_hide_scratch_projects(folders):
    rows, hidden = build_project_rows(projects_for(folders), sessions_for())
    assert [row.handle for row in rows] == ["sc2", "lego", "quiet"]
    assert hidden == 1
    assert rows[0].title == "Supervisor: starcraft ladder"
    # Counts are session handles: sc2-wrk-1's two copies count once.
    assert rows[0].count == 2 and rows[0].has_sessions
    assert rows[2].title == "" and not rows[2].has_sessions


def test_expanding_lists_one_row_per_session_handle_newest_first(folders):
    rows, _ = build_project_rows(projects_for(folders), sessions_for(), expanded={"project:sc2"})
    assert [row.row_id for row in rows[:3]] == [
        "project:sc2",
        "project:sc2/session:claude:a",
        "project:sc2/session:claude:b2",
    ]
    assert rows[0].expanded
    assert rows[3].handle == "lego" and rows[3].is_project


def test_search_matches_handles_folders_and_session_titles(folders):
    projects, items = projects_for(folders), sessions_for()
    rows, _ = build_project_rows(projects, items, query="STARCRAFT", expanded={"project:sc2"})
    assert [row.handle for row in rows if row.is_project] == ["sc2"]
    assert [row.item.key for row in rows if not row.is_project] == ["claude:a"]
    rows, _ = build_project_rows(projects, items, query="build")
    assert rows[0].title == "bot build order (copy)"
    rows, _ = build_project_rows(projects, items, query="quiet")
    assert [row.handle for row in rows] == ["quiet"]
    rows, _ = build_project_rows(projects, items, query="lego brick")
    assert [row.handle for row in rows] == ["lego"]
    rows, _ = build_project_rows(projects, items, query="nothing-like-this")
    assert rows == ()


class FakeStore:
    def __init__(self, projects):
        self.rows = projects
        self.calls = []

    def projects(self):
        return [dict(row) for row in self.rows]

    def set_project(self, old, new):
        self.calls.append(("set_project", old, new))
        for row in self.rows:
            if row["handle"] == old:
                row["handle"] = new
        return new

    def add_project(self, handle, directory):
        self.calls.append(("add_project", handle, directory))
        row = {"handle": handle, "directory": directory, "session_count": 0}
        self.rows.append(row)
        return dict(row)

    def assign(self, item, project, role=None, number=None):
        self.calls.append(("assign", item.key, project, role))
        item.project_handle = project
        item.handle = f"{project}-{role or item.session_role}-1"
        return item.handle

    def ensure(self, items):
        self.calls.append(("ensure", [item.key for item in items]))

    def metadata_for(self, keys):
        return {}

    def inherit_projects(self, pairs):
        return None


class Screen:
    def __init__(self, keys, height=30, width=120):
        self.keys = list(keys)
        self.size = (height, width)
        self.lines = []
        self.frames = []
        self.erase()

    def keypad(self, _enabled):
        pass

    def getmaxyx(self):
        return self.size

    def erase(self):
        self.lines = [list(" " * self.size[1]) for _ in range(self.size[0])]

    def addnstr(self, y, x, value, length, _style):
        text = value[:length]
        assert x + len(text) <= self.size[1], (x, text)
        self.lines[y][x : x + len(text)] = text

    def move(self, _y, _x):
        pass

    def refresh(self):
        self.frames.append("\n".join("".join(line).rstrip() for line in self.lines))

    def get_wch(self):
        return self.keys.pop(0)

    def timeout(self, _milliseconds):
        pass


def make_browser(tmp_path, root, keys, *, height=30, width=120, mode="safe"):
    state = UserState(tmp_path / "state.json")
    store = FakeStore(projects_for(root))
    state.handles = store
    config = LaunchConfig(path=tmp_path / "config.toml")
    config.mode = mode
    browser = Browser(Screen(keys, height, width), sessions_for(), state, config)
    return browser, store


def run(browser):
    with patch.dict(os.environ, {"TERM": "dumb"}), patch.object(app.curses, "curs_set"):
        return browser.run()


def test_p_toggles_views_and_keeps_each_views_search(folders, tmp_path):
    browser, _ = make_browser(tmp_path, folders, ["P", "/", "s", "c", "2", "\x1b", "P", "q"])
    assert run(browser) is None
    frames = browser.screen.frames
    projects = next(frame for frame in frames if "AI PROJECTS" in frame)
    assert "Projects view" in projects and "NEWEST SESSION" in projects
    assert "1 hidden (A shows)" in projects
    assert "sc2" in projects and "Supervisor: starcraft ladder" in projects
    assert browser.view == "sessions" and browser.query == ""
    assert browser._other_view[0] == "sc2"
    assert "AI SESSIONS" in frames[-1] and "P shows projects" in frames[-1]


def test_enter_expands_and_resumes_through_the_sessions_path(folders, tmp_path):
    browser, _ = make_browser(tmp_path, folders, ["P", "\n", "j", "\n"])
    calls = []

    def opened(row):
        calls.append(row)
        return row.target

    with patch.object(Browser, "open_view_row", side_effect=opened, autospec=False):
        chosen = run(browser)
    assert chosen.key == "claude:a"
    assert calls and calls[0].target.key == "claude:a"
    expanded = browser.screen.frames[-1]
    assert "↳ sc2-sup-1" in expanded and "↳ sc2-wrk-1" in expanded


def test_left_collapses_from_a_session_row(folders, tmp_path):
    browser, _ = make_browser(tmp_path, folders, ["P", curses.KEY_RIGHT, "j", curses.KEY_LEFT, "q"])
    run(browser)
    assert browser.project_expanded == set()
    assert browser.project_rows()[browser.selected].row_id == "project:sc2"


def test_r_renames_the_project(folders, tmp_path):
    keys = ["P", "r", "\x15", *"starcraft", "\n", "q"]
    browser, store = make_browser(tmp_path, folders, keys)
    run(browser)
    assert ("set_project", "sc2", "starcraft") in store.calls
    assert "Renamed project sc2 to starcraft" in browser.screen.frames[-1]


def test_a_adds_a_project_for_a_folder(folders, tmp_path):
    keys = ["P", "a", "\x15", *"lab", "\n", "\x15", *str(folders / "lego"), "\n", "q"]
    browser, store = make_browser(tmp_path, folders, keys)
    run(browser)
    assert ("add_project", "lab", str(folders / "lego")) in store.calls


def test_a_adds_a_folder_to_the_selected_project(folders, tmp_path):
    keys = ["P", "a", "\n", "\x15", *str(folders / "quiet"), "\n", "q"]
    browser, store = make_browser(tmp_path, folders, keys)
    run(browser)
    assert ("add_project", "sc2", str(folders / "quiet")) in store.calls


def test_a_refuses_a_missing_folder(folders, tmp_path):
    keys = ["P", "a", "\x15", *"lab", "\n", "\x15", *str(folders / "nope"), "\n", "q"]
    browser, store = make_browser(tmp_path, folders, keys)
    run(browser)
    assert not [call for call in store.calls if call[0] == "add_project"]
    assert "No such folder" in browser.screen.frames[-1]


def test_m_moves_a_session_with_a_role(folders, tmp_path):
    # Expand sc2, select sc2-wrk-1, move it to lego as a worker (third role option).
    keys = ["P", "\n", "j", "j", "m", *"LEGO", "\n", "j", "j", "\n", "q"]
    browser, store = make_browser(tmp_path, folders, keys)
    run(browser)
    assert ("assign", "claude:b2", "lego", "wrk") in store.calls
    assert ("ensure", ["claude:b2"]) in store.calls
    assert "Moved sc2-wrk-1 to lego" in browser.screen.frames[-1]


def test_m_keeps_the_role_by_default_and_refuses_unknown_projects(folders, tmp_path):
    keys = ["P", "\n", "j", "m", *"nope", "\n", "m", *"lego", "\n", "\n", "q"]
    browser, store = make_browser(tmp_path, folders, keys)
    run(browser)
    assert ("assign", "claude:a", "lego", None) in store.calls
    assert any("No project 'nope'" in frame for frame in browser.screen.frames)


def test_m_on_a_project_row_explains_itself(folders, tmp_path):
    browser, store = make_browser(tmp_path, folders, ["P", "m", "q"])
    run(browser)
    assert not store.calls
    assert "Select a session to move" in browser.screen.frames[-1]


def test_n_starts_a_new_session_with_harness_and_role(folders, tmp_path):
    browser, _ = make_browser(tmp_path, folders, ["P", "n", "\n", "j", "\n"])
    outcome = run(browser)
    tool = outcome[1][0]
    # The newest sc2 session's harness is the default; the second role is wrk.
    assert outcome == ("new", (tool, "sc2", "wrk"))
    assert tool == "claude"


def test_project_view_exposes_researcher_role():
    from ai_sessions.projects_view import ROLE_LABELS, ROLES

    assert "rch" in ROLES
    assert ROLE_LABELS["rch"] == "rch — a researcher"


def test_new_session_runs_ses_new_with_the_launch_mode(capsys):
    config = SimpleNamespace(mode_args=lambda tool: ["--danger"])
    assert start_project_session("grok", "sc2", "wrk", config, True) == 0
    assert capsys.readouterr().out.strip() == (
        "sessions new grok --project sc2 --role wrk -- --danger"
    )
    with patch("ai_sessions.new_session.main", return_value=0) as new_main:
        start_project_session("grok", "sc2", "", SimpleNamespace(mode_args=lambda t: []), False)
    new_main.assert_called_once_with(["grok", "--project", "sc2"])


def test_dangerous_mode_args_come_from_the_harness(tmp_path):
    config = LaunchConfig(path=tmp_path / "config.toml")
    adapter = next(iter(app.REGISTRY.adapters()))
    assert config.mode_args(adapter.name) == []
    config.mode = "dangerous"
    assert config.mode_args(adapter.name) == list(adapter.dangerous_args)


def test_session_only_keys_do_not_act_in_projects(folders, tmp_path):
    browser, store = make_browser(tmp_path, folders, ["P", "h", "q"])
    with patch.object(Browser, "toggle_hidden") as hide:
        run(browser)
    hide.assert_not_called()
    assert "Sessions view" in browser.screen.frames[-1]


@pytest.mark.parametrize("width", [40, 60, 100])
def test_projects_view_fits_narrow_panes(folders, tmp_path, width):
    browser, _ = make_browser(tmp_path, folders, ["P", "\n", "q"], height=16, width=width)
    run(browser)
    frame = browser.screen.frames[-1].splitlines()
    assert "AI PROJECTS" in frame[0]
    assert "PROJECT" in frame[3] and "NEWEST SESSION" in frame[3]
    assert "sc2" in frame[4]
    assert "↳ sc2-sup-1" in frame[5]
    assert "? help" in frame[-1]
    if width >= 100:
        assert "SESSIONS" in frame[3] and "LAST USED" in frame[3]
        assert "Supervisor: starcraft ladder" in frame[5]
    if width == 40:
        assert "SESSIONS" not in frame[3]


def test_help_in_projects_view_starts_with_project_keys(folders, tmp_path):
    browser, _ = make_browser(tmp_path, folders, ["P", "?", "q", "q"])
    run(browser)
    help_frame = next(frame for frame in browser.screen.frames if "HELP" in frame)
    lines = help_frame.splitlines()
    assert lines[2].startswith("P")
    assert "Add project" in help_frame or "Add" in help_frame


def test_project_list_fits_80_columns_and_shortens_home_folders(capsys, monkeypatch, tmp_path):
    from ai_sessions.handles_cli import print_projects

    home = tmp_path / "home"
    folder = home / "contracting" / ("stevetrading-basilisp-" + "x" * 60)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setattr(
        "shutil.get_terminal_size", lambda fallback=None: os.terminal_size((80, 24))
    )
    projects = [{"handle": "steve", "directory": str(folder), "session_count": 4}]
    items = [SimpleNamespace(project_handle="steve", updated=2_000_000_000, title="t" * 200)]
    print_projects(projects, items, show_all=True)
    out = capsys.readouterr().out.splitlines()
    assert all(len(line) < 80 for line in out), out
    assert out[2].strip().startswith("~" + os.sep + "contracting")
    assert out[1].endswith("…") and out[2].endswith("…")


def test_project_list_keeps_folders_outside_home():
    from ai_sessions.handles_cli import home_relative

    outside = os.path.abspath(os.sep + "elsewhere")
    assert home_relative(outside) == outside
    assert (
        home_relative("\\\\wsl.localhost\\Ubuntu\\home\\me")
        == "\\\\wsl.localhost\\Ubuntu\\home\\me"
    )
    assert projects_view.project_row_id("SC2") == "project:sc2"
    assert Path(outside).name == "elsewhere"


def test_capital_a_shows_agent_sessions_and_agent_only_projects(folders, tmp_path):
    browser, store = make_browser(tmp_path, folders, ["P", "A", "q"])
    (folders / "bots").mkdir()
    store.rows.append({"handle": "bots", "directory": str(folders / "bots")})
    helper = session("z", "bots", "explore subagent", 2_300_000_000)
    helper.parent_id = "a"
    browser.sessions.append(helper)
    assert "bots" not in [row.handle for row in browser.project_rows()]
    run(browser)
    assert browser.project_show_all
    assert browser.project_rows()[0].handle == "bots"
    assert "Showing agent sessions" in browser.screen.frames[-1]


def test_unfiled_row_is_last_and_cannot_be_renamed_or_started_in(folders, tmp_path):
    browser, store = make_browser(tmp_path, folders, ["P", "G", "r", "n", "q"])
    store.rows.append({"handle": "unf", "folders": [], "unfiled": True})
    browser.sessions.append(session("u", "unf", "stray idea", 1_000))
    run(browser)
    rows = [row for row in browser.project_rows() if row.is_project]
    assert rows[-1].label == "Unfiled"
    assert not [call for call in store.calls if call[0] == "set_project"]
    assert "Unfiled has no folder" in browser.screen.frames[-1]
