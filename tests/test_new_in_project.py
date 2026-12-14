import os
import tempfile
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

from ai_sessions import new_session
from ai_sessions.handles_cli import find_project, is_scratch_project


class Store:
    def __init__(self, projects):
        self._projects = projects
        self.assign = Mock()

    def projects(self):
        return self._projects


def test_project_starts_in_its_folder_and_files_the_session(tmp_path, monkeypatch):
    store = Store([{"handle": "lego", "directory": str(tmp_path), "session_count": 2}])
    monkeypatch.setattr("ai_sessions.handles.HandleStore", lambda *a, **k: store)
    seen = {}

    def fake_run(tool, native):
        seen["cwd"] = os.getcwd()
        item = SimpleNamespace(session_id="abc")
        new_session._assign(item)
        new_session._assign(item)  # Re-identification must not reassign.
        return 0

    monkeypatch.chdir(tempfile.gettempdir())
    with patch.object(new_session, "run", side_effect=fake_run) as run:
        assert new_session.main(["codex", "-p", "LEGO", "--role", "wrk", "--", "--model", "x"]) == 0
    run.assert_called_once_with("codex", ["--model", "x"])
    assert os.path.samefile(seen["cwd"], tmp_path)
    store.assign.assert_called_once()
    assert store.assign.call_args.args[1] == "lego"
    assert store.assign.call_args.kwargs == {"role": "wrk"}
    new_session._assignment = None


def test_researcher_long_role_is_accepted_and_normalized(tmp_path, monkeypatch):
    store = Store([{"handle": "lego", "directory": str(tmp_path), "session_count": 0}])
    monkeypatch.setattr("ai_sessions.handles.HandleStore", lambda *a, **k: store)

    def fake_run(tool, native):
        new_session._assign(SimpleNamespace(session_id="researcher"))
        return 0

    with patch.object(new_session, "run", side_effect=fake_run):
        assert new_session.main(["codex", "-p", "lego", "--role", "researcher"]) == 0
    assert store.assign.call_args.kwargs == {"role": "researcher"}
    new_session._assignment = None


def test_unknown_project_and_role_without_project_are_refused(monkeypatch, capsys):
    monkeypatch.setattr("ai_sessions.handles.HandleStore", lambda *a, **k: Store([]))
    with patch.object(new_session, "run") as run:
        assert new_session.main(["claude", "--project", "nope"]) == 2
        assert new_session.main(["claude", "--role", "wrk"]) == 2
    run.assert_not_called()
    err = capsys.readouterr().err
    assert "ses project add nope" in err and "--role needs --project" in err


def test_without_project_nothing_is_assigned(monkeypatch):
    new_session._assignment = None
    with patch.object(new_session, "run", return_value=0):
        assert new_session.main(["claude"]) == 0
    assert new_session._assignment is None


def test_find_project_is_case_insensitive():
    store = Store([{"handle": "Elev", "directory": "C:/x"}])
    assert find_project(store, "elev")["handle"] == "Elev"
    with pytest.raises(ValueError):
        find_project(store, "lego")


def test_scratch_projects_are_temp_and_app_folders(tmp_path):
    from ai_sessions.paths import APP_CONFIG_DIR

    assert is_scratch_project({"directory": os.path.join(tempfile.gettempdir(), "fixture")})
    assert is_scratch_project({"directory": str(APP_CONFIG_DIR / "supervisors" / "x")})
    assert not is_scratch_project({"directory": str(os.path.expanduser("~/lego"))})


def test_project_list_sorts_by_activity_and_names_latest_session(capsys, tmp_path):
    from ai_sessions.handles_cli import print_projects

    projects = [
        {"handle": "old", "directory": str(tmp_path / "old"), "session_count": 1},
        {"handle": "sc2", "directory": str(tmp_path / "sc2"), "session_count": 2},
    ]
    items = [
        SimpleNamespace(project_handle="old", updated=1_000, title="ancient"),
        SimpleNamespace(project_handle="sc2", updated=2_000_000_000, title="Supervisor: starcraft"),
        SimpleNamespace(project_handle="sc2", updated=1_900_000_000, title="older"),
    ]
    print_projects(projects, items, show_all=True)
    out = capsys.readouterr().out.splitlines()
    assert out[1].startswith("sc2") and "Supervisor: starcraft" in out[1]
    assert out[3].startswith("old")


def test_project_handles_allow_up_to_twelve_characters():
    from ai_sessions.handles import _validate

    assert _validate("starcraft2", True) == "starcraft2"
    with pytest.raises(ValueError):
        _validate("thirteenchars", True)


def test_wsl_project_folder_starts_here_but_files_the_session(monkeypatch, tmp_path):
    store = Store([{"handle": "sc2", "directory": r"\\wsl.localhost\Ubuntu\home\me\sc2"}])
    monkeypatch.setattr("ai_sessions.handles.HandleStore", lambda *a, **k: store)
    monkeypatch.chdir(tmp_path)
    with patch.object(new_session, "run", return_value=0):
        assert new_session.main(["claude", "-p", "sc2"]) == 0
    assert os.path.samefile(os.getcwd(), tmp_path)
    assert new_session._assignment[0] == "sc2"
    new_session._assignment = None


def test_project_add_defaults_to_current_folder(tmp_path, monkeypatch, capsys):
    import ai_sessions.handles_cli as cli
    from ai_sessions.handles import HandleStore

    store = HandleStore(tmp_path / "registry.sqlite3")
    monkeypatch.setattr(cli, "catalog", lambda: ([], object()))
    monkeypatch.setattr("ai_sessions.handles.HandleStore", lambda *a, **k: store)
    folder = tmp_path / "cueb"
    folder.mkdir()
    monkeypatch.chdir(folder)
    assert cli.main(["project", "add", "cueb"]) == 0
    assert "cueb" in capsys.readouterr().out
    assert any(row["handle"] == "cueb" for row in store.projects())


def _handle_store(handle):
    store = Store([])

    def assign(item, project, role=None):
        item.handle = handle
        return handle

    store.assign = Mock(side_effect=assign)
    return store


def test_codex_conversation_is_renamed_before_the_harness_opens_it(monkeypatch):
    """Codex titles its tab from the thread name it loads; renaming later is too late."""
    store = _handle_store("exp-ses-1")
    monkeypatch.setattr("ai_sessions.handles.HandleStore", lambda *a, **k: store)
    synced = []
    monkeypatch.setattr(
        "ai_sessions.handle_titles.sync_quietly", lambda s, items: synced.extend(items)
    )
    monkeypatch.setattr("ai_sessions.app.UserState", lambda *a, **k: object())
    new_session._assignment = ("exp", "ses", set())
    seeded = SimpleNamespace(session_id="thread")
    command = ["codex", "resume", "thread"]
    adapter = SimpleNamespace(name="codex", new_session_args=lambda **k: [])
    try:
        assert new_session._name_before_launch(adapter, command, seeded, {}, "C:/x") == command
        assert synced == [seeded]
        new_session._assign(seeded)  # The launch loop's own assignment is a no-op now.
        store.assign.assert_called_once()
    finally:
        new_session._assignment = None


def _claude_adapter():
    def args(*, session_id, name=""):
        return (["--session-id", session_id] if session_id else []) + (
            ["--name", name] if name else []
        )

    return SimpleNamespace(name="claude", label="Claude", new_session_args=args)


def test_claude_starts_with_its_handle_as_name_and_chosen_id(monkeypatch):
    store = _handle_store("exp-ses-2")
    monkeypatch.setattr("ai_sessions.handles.HandleStore", lambda *a, **k: store)
    monkeypatch.setattr(new_session, "_commands", lambda executable: frozenset({"mcp"}))
    new_session._assignment = ("exp", "ses", set())
    specs = {"--model": (True, False, False)}
    try:
        command = new_session._name_before_launch(
            _claude_adapter(), ["claude", "--model", "x", "hi"], None, specs, "C:/x"
        )
        assert command[:2] == ["claude", "--session-id"]
        native_id = command[2]
        assert command[3:] == ["--name", "exp-ses-2", "--model", "x", "hi"]
        assert new_session._prenamed[native_id] == "exp-ses-2"
        item = SimpleNamespace(session_id=native_id, named=False, title="Claude session")
        with patch("ai_sessions.detached.remember"):
            new_session._remember(item, "claude", 1, 1.0, "")
        assert item.title == "exp-ses-2"
        store.assign.assert_called_once()
    finally:
        new_session._assignment = None


@pytest.mark.parametrize(
    "arguments",
    [["--resume", "abc"], ["-c"], ["--name=mine"], ["--session-id", "x"], ["mcp", "list"]],
)
def test_claude_arguments_that_choose_a_conversation_are_left_alone(monkeypatch, arguments):
    store = _handle_store("exp-ses-3")
    monkeypatch.setattr("ai_sessions.handles.HandleStore", lambda *a, **k: store)
    monkeypatch.setattr(new_session, "_commands", lambda executable: frozenset({"mcp"}))
    specs = {
        "--resume": (True, False, True),
        "-c": (False, False, False),
        "--name": (True, False, False),
        "--session-id": (True, False, False),
    }
    new_session._assignment = ("exp", "ses", set())
    try:
        command = ["claude", *arguments]
        assert (
            new_session._name_before_launch(_claude_adapter(), command, None, specs, "C:/x")
            == command
        )
        store.assign.assert_not_called()
    finally:
        new_session._assignment = None


def test_a_harness_that_ignores_the_name_is_named_after_launch(monkeypatch):
    """Grok takes a chosen ID but not a name; its handle is still published later."""
    store = _handle_store("exp-ses-4")
    monkeypatch.setattr("ai_sessions.handles.HandleStore", lambda *a, **k: store)
    adapter = SimpleNamespace(
        name="grok",
        label="Grok",
        new_session_args=lambda *, session_id, name="": ["-s", session_id],
    )
    new_session._assignment = ("exp", "ses", set())
    try:
        assert new_session._name_before_launch(adapter, ["grok"], None, {}, "C:/x") == ["grok"]
        store.assign.assert_not_called()
    finally:
        new_session._assignment = None


def test_description_is_recorded_once_for_the_new_session(monkeypatch):
    store = Mock()
    monkeypatch.setattr("ai_sessions.handles.HandleStore", lambda *a, **k: store)
    new_session._described.clear()

    def fake_run(tool, native):
        item = SimpleNamespace(session_id="d1", handle="x-ses-1", title="")
        new_session._describe(item)
        new_session._describe(item)
        return 0

    with patch.object(new_session, "run", side_effect=fake_run):
        assert new_session.main(["claude", "--description", " pricing research "]) == 0
    store.record_title.assert_called_once()
    assert store.record_title.call_args.args[1] == "pricing research"
    new_session._description = None


def test_blank_description_is_refused(capsys):
    with patch.object(new_session, "run") as run:
        assert new_session.main(["claude", "-d", "  "]) == 2
    run.assert_not_called()
    assert "--description needs some text" in capsys.readouterr().err
