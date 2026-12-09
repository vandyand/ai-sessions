import json
from contextlib import ExitStack
from dataclasses import replace

import pytest

from ai_sessions import handle_titles
from ai_sessions.app import Session, UserState, display_title
from ai_sessions.harnesses import codex
from ai_sessions.registry import REGISTRY


@pytest.fixture
def world(tmp_path, monkeypatch):
    monkeypatch.setenv("AI_SESSIONS_HANDLE_TITLES", "1")
    monkeypatch.setattr(codex, "_thread_set_name", lambda *a: pytest.fail("codex rename"))
    with ExitStack() as stack:
        for name in ("claude", "codex"):
            home = tmp_path / name
            home.mkdir()
            stack.enter_context(REGISTRY.temporary(replace(REGISTRY.get(name), home=home)))
        transcript = tmp_path / "s.jsonl"
        transcript.write_text("", encoding="utf-8")
        state = UserState(tmp_path / "state.json")
        item = Session(
            "claude", "s1", "Fix the LEGO viewer", str(tmp_path), 2, 1, "", True, str(transcript)
        )
        agent = Session(
            "claude",
            "a1",
            "Explore files",
            str(tmp_path),
            2,
            1,
            "",
            True,
            str(transcript),
            parent_id="s1",
        )
        state.apply([item, agent])
        handle_titles.DESCRIPTIONS.clear()
        yield state, item, agent, transcript


def _custom_titles(transcript):
    rows = [json.loads(line) for line in transcript.read_text(encoding="utf-8").splitlines()]
    return [row["customTitle"] for row in rows if row.get("type") == "custom-title"]


def test_title_becomes_handle_and_old_title_is_kept(world):
    state, item, agent, transcript = world
    handle = item.handle
    changed = handle_titles.sync_titles(state, [item, agent])
    assert [entry[0] for entry in changed] == [item]
    assert item.title == handle and _custom_titles(transcript) == [handle]
    assert handle_titles.description(item) == "Fix the LEGO viewer"
    assert display_title(item) == "Fix the LEGO viewer"
    history = state.handles.title_history(item)
    assert [(row["from"], row["to"]) for row in history] == [("Fix the LEGO viewer", handle)]
    assert handle_titles.sync_titles(state, [item]) == []


def test_handle_change_retitles_without_losing_description(world):
    state, item, _, transcript = world
    first = item.handle
    handle_titles.sync_titles(state, [item])
    state.handles.set_session(item, "lego-viewer")
    state.handles.ensure([item])
    handle_titles.sync_titles(state, [item])
    assert item.title == "lego-viewer" and _custom_titles(transcript)[-1] == "lego-viewer"
    assert handle_titles.description(item) == "Fix the LEGO viewer"
    history = state.handles.title_history(item)
    assert [row["to"] for row in history] == [first, "lego-viewer"]


def test_dry_run_and_switch_change_nothing(world, monkeypatch):
    state, item, _, transcript = world
    assert len(handle_titles.sync_titles(state, [item], dry_run=True)) == 1
    monkeypatch.setenv("AI_SESSIONS_HANDLE_TITLES", "0")
    assert handle_titles.sync_titles(state, [item]) == []
    assert _custom_titles(transcript) == [] and item.title == "Fix the LEGO viewer"


def test_published_handle_is_not_republished_from_a_stale_catalog(world):
    state, item, _, transcript = world
    handle_titles.sync_titles(state, [item])
    item.title = "Fix the LEGO viewer"  # a cached catalog still shows the old title
    assert handle_titles.sync_titles(state, [item]) == []
    assert _custom_titles(transcript) == [item.handle]


def test_hidden_session_is_still_titled(world):
    state, item, agent, transcript = world
    state.set_hidden(item, True)
    state.apply([item, agent])
    assert item.hidden
    assert [entry[0] for entry in handle_titles.sync_titles(state, [item, agent])] == [item]


def test_launch_names_session_by_handle_despite_stale_catalog(world):
    from ai_sessions.app import resume_name_args

    state, item, agent, transcript = world
    handle = item.handle
    handle_titles.sync_titles(state, [item, agent])
    # A cached catalog still carries the harness title from before the rename.
    stale = replace(item, provider_title="Supervisor: old", title="Supervisor: old")
    state.apply([stale])
    assert stale.title == handle
    assert resume_name_args(stale, "claude") == ["--name", handle]
    other = replace(item, title="Picked in the harness", named=True, provider_title="")
    assert resume_name_args(other, "claude") == ["--name", handle]
    assert resume_name_args(agent, "claude") == ["--name", "Explore files"]
