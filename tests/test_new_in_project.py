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
