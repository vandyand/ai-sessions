"""Projects that own several folders, the built-in Unfiled project, and agent-session hiding."""

import os
import sqlite3
from types import SimpleNamespace
from unittest.mock import patch

import pytest

import ai_sessions.handles as handles
from ai_sessions import handles_cli, new_session
from ai_sessions.handles import UNFILED_ID, HandleStore
from ai_sessions.model import Session, SourceKind
from ai_sessions.projects_view import build_project_rows
from ai_sessions.references import NativeKey

GIT = "." + "git"


def session(ident, cwd, title="ordinary", **kwargs):
    return Session("test", ident, title, str(cwd), 1, 1, "", True, "", **kwargs)


def repo(path):
    (path / GIT).mkdir(parents=True)
    return path


@pytest.fixture
def store(tmp_path, monkeypatch):
    monkeypatch.setattr(handles, "native_key", lambda tool, ident: NativeKey(tool, ident, tmp_path))
    monkeypatch.setattr(
        "ai_sessions.references.native_key", lambda tool, ident: NativeKey(tool, ident, tmp_path)
    )
    monkeypatch.setattr(handles.Path, "home", classmethod(lambda cls: tmp_path / "home"))
    return HandleStore(tmp_path / "registry.sqlite3")


def rows(store, query, *args):
    with sqlite3.connect(store.path) as connection:
        return connection.execute(query, args).fetchall()


def by_handle(store, handle):
    return next(project for project in store.projects() if project["handle"] == handle)


# ----- storage and migration ---------------------------------------------------


def test_existing_folders_migrate_idempotently_and_keep_the_legacy_column(store, tmp_path):
    lego = repo(tmp_path / "lego")
    first = session("a", lego)
    store.ensure([first])
    folder = handles._directory(lego)
    # Rebuild what an older release left behind: no folder table, no Unfiled.
    with sqlite3.connect(store.path) as connection:
        connection.execute("DROP TABLE handle_project_folders")
        connection.execute("DELETE FROM handle_projects WHERE id=?", (UNFILED_ID,))
        connection.execute("DELETE FROM handle_project_claims WHERE project_id=?", (UNFILED_ID,))
    # Read-only listing of an unmigrated registry still shows the folder.
    assert by_handle(store, "lego")["folders"] == [folder]
    for _ in range(2):
        HandleStore(store.path).add_project("extra", tmp_path / "extra")
    assert rows(
        store, "SELECT directory FROM handle_project_folders WHERE directory=?", folder
    ) == [(folder,)]
    project = by_handle(store, "lego")
    assert project["folders"] == [folder] and project["directory"] == folder
    assert rows(store, "SELECT directory FROM handle_projects WHERE handle='lego'") == [(folder,)]
    assert [p["handle"] for p in store.projects() if p["unfiled"]] == ["unf"]


def test_added_folders_keep_the_first_in_the_legacy_column(store, tmp_path):
    lego, docs = repo(tmp_path / "lego"), tmp_path / "docs"
    created = store.add_project("lego", lego)
    assert created["created"] and created["folders"] == [handles._directory(lego)]
    added = store.add_project("LEGO", docs)
    assert not added["created"] and added["added"] and not added["shared"]
    assert added["folders"] == [handles._directory(lego), handles._directory(docs)]
    again = store.add_project("lego", docs)
    assert not again["added"]
    # Older releases look projects up by handle_projects.directory.
    assert rows(store, "SELECT directory FROM handle_projects WHERE handle='lego'") == [
        (handles._directory(lego),)
    ]
    worker = session("w", docs / "notes")
    store.ensure([worker])
    assert worker.project_handle == "lego"


def test_a_shared_folder_files_new_sessions_as_unfiled(store, tmp_path):
    shared = tmp_path / "shared"
    store.add_project("one", shared)
    result = store.add_project("two", shared)
    assert result["created"] and result["shared"] == ["one"]
    # The second owner cannot hold the UNIQUE legacy column too.
    assert rows(store, "SELECT directory FROM handle_projects WHERE handle='two'")[0][0].startswith(
        "<"
    )
    exact, below = session("x", shared), session("y", shared / "deeper")
    store.ensure([exact, below])
    assert exact.project_handle == below.project_handle == "unf"
    assert exact.handle == "unf-ses-1"
    store.remove_folder("one", shared)
    assert rows(store, "SELECT directory FROM handle_projects WHERE handle='two'") == [
        (handles._directory(shared),)
    ]
    later = session("z", shared)
    store.ensure([later])
    assert later.project_handle == "two"
    # Existing sessions keep their project; filing one uses the move path.
    store.assign(exact, "two")
    assert exact.handle == "two-ses-2"


def test_new_sessions_follow_git_roots_and_unfile_everything_else(store, tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    plain, tracked = session("p", tmp_path / "loose"), session("g", repo(tmp_path / "game") / "src")
    at_home, home_repo = session("h", home), session("r", home)
    store.ensure([plain, tracked])
    assert plain.project_handle == "unf" and tracked.project_handle == "game"
    store.ensure([at_home])
    assert at_home.project_handle == "unf"
    repo(home / "dotfiles")
    home_repo.cwd = str(home)
    (home / GIT).mkdir()
    store.ensure([home_repo])
    assert home_repo.project_handle == "unf"  # The home folder never gets its own project.
    assert {p["handle"] for p in store.projects()} == {"game", "unf"}


def test_unfiled_is_reserved(store, tmp_path):
    store.add_project("lego", tmp_path / "lego")
    for action in (
        lambda: store.set_project("unf", "inbox"),
        lambda: store.add_project("unf", tmp_path),
        lambda: store.remove_folder("unf", tmp_path),
        lambda: store.dissolve("unf"),
    ):
        with pytest.raises(ValueError, match="Unfiled"):
            action()
    unfiled = by_handle(store, "unf")
    assert unfiled["unfiled"] and unfiled["folders"] == [] and unfiled["directory"] == ""


def test_unfiled_takes_another_handle_when_unf_is_already_a_project(store, tmp_path):
    with sqlite3.connect(store.path) as connection:
        connection.execute("CREATE TABLE handle_project_claims (name TEXT PRIMARY KEY, project_id)")
        connection.execute("INSERT INTO handle_project_claims VALUES ('unf','someone')")
    store.add_project("lego", tmp_path / "lego")
    assert [p["handle"] for p in store.projects() if p["unfiled"]] == ["unfiled"]


def test_dissolve_moves_sessions_to_unfiled_and_frees_the_handle(store, tmp_path):
    lego = repo(tmp_path / "lego")
    worker, custom = session("w", lego, "Worker 2"), session("c", lego)
    store.ensure([worker, custom])
    store.set_session(custom, "my-review")
    store.add_project("lego", tmp_path / "docs")
    moved = store.dissolve("lego")
    assert sorted(moved) == [("lego-wrk-2", "unf-wrk-1"), ("my-review", "my-review")]
    store.ensure([worker, custom])
    assert (worker.handle, worker.project_handle) == ("unf-wrk-1", "unf")
    assert custom.handle == "my-review" and custom.project_handle == "unf"
    assert "lego" not in {p["handle"] for p in store.projects()}
    assert rows(store, "SELECT * FROM handle_project_folders WHERE directory LIKE '%lego'") == []
    with pytest.raises(ValueError, match="retired"):
        store.resolve("lego-wrk-2", [worker])
    assert store.add_project("lego", lego)["created"]


# ----- listing: agent sessions hidden by default ------------------------------


def listed(project, ident, updated, title, **kwargs):
    item = Session("claude", ident, title, "/work", updated, updated, "", True, "", **kwargs)
    item.project_handle = project
    item.handle = f"{project}-ses-{ident}"
    return item


def listing_items():
    return [
        listed("lego", "1", 2_000_000_000, "brick guide"),
        listed("lego", "2", 2_100_000_000, "explore subagent", parent_id="1"),
        listed("lego", "3", 2_050_000_000, "sdk run", source=SourceKind.SDK),
        listed("bots", "4", 2_200_000_000, "only agents", source=SourceKind.SUBAGENT),
        listed("unf", "5", 1_000, "stray"),
    ]


@pytest.fixture
def real_folders(monkeypatch):
    """tmp_path is a temporary folder; treat it as a real project folder here."""
    monkeypatch.setattr(handles_cli, "is_scratch_project", lambda project: False)


def listing_projects(tmp_path):
    return [
        {"handle": "lego", "folders": [str(tmp_path / "lego"), str(tmp_path / "docs")]},
        {"handle": "bots", "folders": [str(tmp_path / "bots")]},
        {"handle": "empty", "folders": [str(tmp_path / "empty")]},
        {"handle": "unf", "folders": [], "unfiled": True},
    ]


def test_project_list_counts_people_and_hides_agent_only_projects(
    capsys, tmp_path, real_folders, monkeypatch
):
    monkeypatch.setattr(
        "shutil.get_terminal_size", lambda fallback=None: os.terminal_size((240, 24))
    )
    handles_cli.print_projects(listing_projects(tmp_path), listing_items())
    captured = capsys.readouterr()
    out = captured.out
    assert "bots" not in out
    lines = out.splitlines()
    assert lines[1].split()[:4] == ["lego", "1", "(+2", "agent)"] and "brick guide" in lines[1]
    assert [line.strip()[-4:] for line in lines[2:4]] == ["lego", "docs"]
    assert lines[-2].startswith("unf") and "Unfiled" in lines[-1]
    assert "empty" in out
    assert "1 temporary, internal or agent-only projects hidden" in captured.err
    assert "explore subagent" not in out
    handles_cli.print_projects(listing_projects(tmp_path), listing_items(), show_all=True)
    out = capsys.readouterr().out
    assert "1 (+2 agent)" in out and "explore subagent" in out
    assert "0 (+1 agent)" in out and "bots" in out


def test_projects_view_rows_hide_agents_until_show_all(tmp_path, real_folders):
    projects, items = listing_projects(tmp_path), listing_items()
    rows, hidden = build_project_rows(projects, items, expanded={"project:lego"})
    assert [row.label for row in rows if row.is_project] == ["lego", "empty", "Unfiled"]
    assert hidden == 1
    lego = rows[0]
    assert (lego.count, lego.agents, lego.title) == (1, 2, "brick guide")
    assert lego.folders == (str(tmp_path / "lego"), str(tmp_path / "docs"))
    assert [row.item.title for row in rows if not row.is_project] == ["brick guide"]
    rows, hidden = build_project_rows(projects, items, expanded={"project:lego"}, show_all=True)
    assert hidden == 0 and "bots" in [row.handle for row in rows]
    assert [row.item.title for row in rows if not row.is_project] == [
        "explore subagent",
        "sdk run",
        "brick guide",
    ]
    rows, _ = build_project_rows(projects, items, query="docs")
    assert [row.handle for row in rows] == ["lego"]


# ----- CLI -------------------------------------------------------------------


@pytest.fixture
def cli(store, monkeypatch):
    items = []
    monkeypatch.setattr(
        handles_cli, "catalog", lambda: (items, SimpleNamespace(handles=store, slugs=None))
    )
    return items


def test_cli_folders_remove_and_dissolve(store, cli, tmp_path, capsys):
    lego, docs = repo(tmp_path / "lego"), tmp_path / "docs"
    docs.mkdir()
    assert handles_cli.main(["project", "add", "lego", "--directory", str(lego)]) == 0
    assert handles_cli.main(["project", "add", "lego", "--directory", str(docs)]) == 0
    assert handles_cli.main(["project", "add", "two", "--directory", str(docs)]) == 0
    captured = capsys.readouterr()
    assert "Project lego created" in captured.out and "Added" in captured.out
    assert "also belongs to lego" in captured.err
    assert handles_cli.main(["project", "folders", "lego"]) == 0
    out = capsys.readouterr().out.splitlines()
    assert out[0].endswith("(new sessions start here by default)") and len(out) == 2
    assert handles_cli.main(["project", "remove-folder", "lego", str(docs)]) == 0
    assert by_handle(store, "lego")["folders"] == [handles._directory(lego)]
    assert handles_cli.main(["project", "remove-folder", "lego", str(docs)]) == 2
    worker = session("w", lego)
    store.ensure([worker])
    cli.append(worker)
    capsys.readouterr()
    assert handles_cli.main(["project", "dissolve", "lego"]) == 0
    assert "Would dissolve lego" in capsys.readouterr().out
    assert worker.project_handle == "lego" and "lego" in {p["handle"] for p in store.projects()}
    assert handles_cli.main(["project", "dissolve", "lego", "--yes"]) == 0
    assert "lego-ses-1 -> unf-ses-1" in capsys.readouterr().out
    assert handles_cli.main(["project", "dissolve", "unf", "--yes"]) == 2
    assert "cannot be dissolved" in capsys.readouterr().err


def test_ses_list_project_hides_agent_sessions(store, cli, tmp_path, capsys):
    lego = repo(tmp_path / "lego")
    person = session("p", lego, "planning")
    agent = session("a", lego, "subagent work", parent_id="p")
    store.ensure([person, agent])
    cli.extend([person, agent])
    assert handles_cli.main(["list", "lego"]) == 0
    captured = capsys.readouterr()
    assert "planning" in captured.out and "subagent work" not in captured.out
    assert "1 agent sessions hidden" in captured.err
    assert handles_cli.main(["list", "lego", "--all"]) == 0
    assert "subagent work" in capsys.readouterr().out


# ----- ses new --project ------------------------------------------------------


class Store:
    def __init__(self, projects):
        self._projects = projects

    def projects(self):
        return self._projects


def start_in(monkeypatch, project, cwd):
    monkeypatch.setattr("ai_sessions.handles.HandleStore", lambda *a, **k: Store([project]))
    monkeypatch.chdir(cwd)
    seen = {}

    def fake_run(tool, native):
        seen["cwd"] = os.getcwd()
        return 0

    with patch.object(new_session, "run", side_effect=fake_run):
        code = new_session.main(["claude", "-p", project["handle"]])
    new_session._assignment = None
    return code, seen.get("cwd")


def test_new_session_starts_in_the_folder_holding_the_current_one(monkeypatch, tmp_path):
    first, second = tmp_path / "first", tmp_path / "second"
    (second / "deep").mkdir(parents=True)
    first.mkdir()
    project = {"handle": "lego", "folders": [str(first), str(second)]}
    code, cwd = start_in(monkeypatch, project, second / "deep")
    assert code == 0 and os.path.samefile(cwd, second)
    code, cwd = start_in(monkeypatch, project, tmp_path)
    assert code == 0 and os.path.samefile(cwd, first)


def test_new_session_refuses_a_project_without_folders(monkeypatch, tmp_path, capsys):
    project = {"handle": "unf", "folders": [], "unfiled": True}
    assert start_in(monkeypatch, project, tmp_path)[0] == 2
    assert "has no folder" in capsys.readouterr().err


def test_hidden_sessions_count_as_background():
    from types import SimpleNamespace

    from ai_sessions.handles_cli import is_agent_session
    from ai_sessions.model import SourceKind

    person = SimpleNamespace(source=SourceKind.INTERACTIVE, parent_id="", hidden=False)
    assert not is_agent_session(person)
    person.hidden = True
    assert is_agent_session(person)
