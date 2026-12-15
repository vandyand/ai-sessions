import curses
from unittest.mock import patch

from test_display import ScriptedScreen

from ai_sessions import app
from ai_sessions.app import Browser, Session, UserState
from ai_sessions.config import LaunchConfig


def test_delete_key_uses_selected_exact_native_session_without_deleting(tmp_path):
    item = Session(
        "opencode",
        "test-id",
        "Old session",
        str(tmp_path),
        1700000000,
        1700000000,
        "",
        True,
        "storage",
    )
    screen = ScriptedScreen(curses.KEY_DC, "\x1b", "q")
    screen.move = lambda *_: None
    with (
        patch.object(app.curses, "curs_set"),
        patch.object(app.curses, "def_prog_mode"),
        patch.object(app.curses, "endwin"),
        patch.object(app.curses, "reset_prog_mode"),
        patch("ai_sessions.deletion.main", return_value=1) as delete,
        patch("builtins.input", return_value=""),
    ):
        browser = Browser(screen, [item], UserState(tmp_path / "state.json"), LaunchConfig())
        browser.searching = True
        browser.query = "Old"
        browser.run()
    delete.assert_called_once_with(["opencode:test-id"])


def test_help_advertises_delete(tmp_path):
    screen = ScriptedScreen("q", size=(80, 140))
    with patch.object(app.curses, "curs_set"):
        browser = Browser(screen, [], UserState(tmp_path / "state.json"), LaunchConfig())
        browser.help()
    assert "Delete" in "\n".join(screen.frames)


def test_delete_success_removes_only_selected_row_and_refreshes(tmp_path):
    first = Session(
        "opencode", "first", "First", str(tmp_path), 1700000001, 1700000000, "", True, "one"
    )
    second = Session(
        "opencode", "second", "Second", str(tmp_path), 1700000000, 1700000000, "", True, "two"
    )
    screen = ScriptedScreen()
    with (
        patch.object(app.curses, "curs_set"),
        patch.object(app.curses, "def_prog_mode"),
        patch.object(app.curses, "endwin"),
        patch.object(app.curses, "reset_prog_mode"),
        patch.object(Browser, "begin_refresh") as refresh,
        patch("ai_sessions.deletion.main", return_value=0) as delete,
        patch("builtins.input", return_value=""),
    ):
        browser = Browser(
            screen, [first, second], UserState(tmp_path / "state.json"), LaunchConfig()
        )
        browser.delete_selected()
    delete.assert_called_once_with(["opencode:first"])
    assert browser.sessions == [second]
    refresh.assert_called_once()


def test_delete_key_does_not_delete_a_project_row(tmp_path):
    screen = ScriptedScreen()
    with patch.object(app.curses, "curs_set"), patch("ai_sessions.deletion.main") as delete:
        browser = Browser(screen, [], UserState(tmp_path / "state.json"), LaunchConfig())
        browser.view = "projects"
        browser.delete_selected()
    delete.assert_not_called()
    assert "Select a session" in browser.message
