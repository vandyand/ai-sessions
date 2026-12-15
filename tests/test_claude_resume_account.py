import json
from unittest.mock import patch

import pytest

from ai_sessions import app
from ai_sessions.config import LaunchConfig
from ai_sessions.harnesses import claude
from ai_sessions.model import Session


def _fixture(tmp_path, monkeypatch):
    account = tmp_path / ".claude.json"
    transcript = tmp_path / "original.jsonl"
    transcript.write_text(
        json.dumps(
            {
                "type": "session-owner",
                "sessionId": "original",
                "accountUuid": "original-account",
                "organizationUuid": "org",
            }
        )
        + "\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(claude, "HOME", tmp_path)
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    for name in claude.AUTH_OVERRIDE_VARS:
        monkeypatch.delenv(name, raising=False)
    return account, transcript


def test_mismatched_account_requests_native_fork(tmp_path, monkeypatch):
    account, transcript = _fixture(tmp_path, monkeypatch)
    account.write_text(json.dumps({"oauthAccount": {"accountUuid": "other-account"}}))
    session = Session(
        "claude", "original", "worker", str(tmp_path), 0, 0, "", True, str(transcript)
    )
    assert app._resume_preflight(session, "claude")
    assert session._resume_account_args == ("--fork-session",)
    assert transcript.exists()


def test_matching_account_does_not_fork(tmp_path, monkeypatch):
    account, transcript = _fixture(tmp_path, monkeypatch)
    account.write_text(
        json.dumps({"oauthAccount": {"accountUuid": "original-account", "organizationUuid": "org"}})
    )
    session = Session(
        "claude", "original", "worker", str(tmp_path), 0, 0, "", True, str(transcript)
    )
    assert app._resume_preflight(session, "claude")
    assert not session._resume_account_args


def test_adopts_verified_account_copy_and_preserves_handle(tmp_path, monkeypatch):
    from ai_sessions.handles import HandleStore

    source = Session("claude", "old", "worker", str(tmp_path), 0, 0, "", True, "old.jsonl")
    copied = tmp_path / "new.jsonl"
    copied.write_text('{"forkedFrom":{"sessionId":"old","messageUuid":"1"}}\n')
    ref = claude.NativeRef("new", str(copied))
    adapter = app.REGISTRY.get("claude")
    store = HandleStore(tmp_path / "handles.sqlite")
    store.ensure([source])
    with (
        patch.object(app.REGISTRY, "get", return_value=adapter),
        patch.object(claude, "current_session", return_value=ref),
        patch("ai_sessions.handles.HandleStore", return_value=store),
        patch("ai_sessions.detached.remember") as remember,
    ):
        # Adapter captures the callable at registration, so replace it in the fixture.
        from dataclasses import replace

        app.REGISTRY.get.return_value = replace(adapter, current_session=lambda *_: ref)
        result = app._adopt_account_copy(source, "claude", 41, 5.0)
    assert result.session_id == "new"
    assert result.handle == source.handle
    remember.assert_called_once()


def test_does_not_adopt_unrelated_native_session(tmp_path):
    from dataclasses import replace

    source = Session("claude", "old", "worker", str(tmp_path), 0, 0, "", True, "old.jsonl")
    copied = tmp_path / "other.jsonl"
    copied.write_text('{"forkedFrom":{"sessionId":"unrelated"}}\n')
    ref = claude.NativeRef("new", str(copied))
    adapter = replace(app.REGISTRY.get("claude"), current_session=lambda *_: ref)
    with (
        patch.object(app.REGISTRY, "get", return_value=adapter),
        patch("ai_sessions.detached.remember") as remember,
    ):
        assert app._adopt_account_copy(source, "claude", 41, 5.0) is source
    remember.assert_not_called()


def test_fork_option_reaches_native_launch(tmp_path, monkeypatch):
    account, transcript = _fixture(tmp_path, monkeypatch)
    account.write_text(json.dumps({"oauthAccount": {"accountUuid": "other-account"}}))
    session = Session(
        "claude", "original", "worker", str(tmp_path), 0, 0, "", True, str(transcript)
    )
    with (
        patch.object(app, "IS_WINDOWS", True),
        patch.object(app, "prepare_launch", return_value=(session, "")),
        patch.object(app, "make_room", return_value=True),
        patch.object(app, "note_opened"),
        patch.object(app, "upgrade_native_storage", return_value=[]),
        patch.object(app, "tidy_launched_title"),
        patch.object(app, "command_for", return_value=["claude", "--resume", "original"]),
        patch.object(app, "which_with_retry", return_value="claude"),
        patch.object(app, "trust_launch"),
        patch.object(app, "record_launch"),
        patch("ai_sessions.session_rules.attach_rules"),
        patch.object(app, "run_harness", return_value=0) as run,
        patch.object(app.os, "chdir"),
    ):
        assert app.launch(session, LaunchConfig()) == 0
    assert "--fork-session" in run.call_args.args[1]
    assert transcript.exists()


def test_owned_resume_requires_matching_account_but_legacy_has_no_binding(tmp_path, monkeypatch):
    account, transcript = _fixture(tmp_path, monkeypatch)
    ref = claude.NativeRef("original", str(transcript))
    with pytest.raises(ValueError, match="verify the active Claude account"):
        claude.guard_resume_account(ref)
    account.write_text(
        json.dumps({"oauthAccount": {"accountUuid": "original-account", "organizationUuid": "org"}})
    )
    claude.guard_resume_account(ref)
    transcript.write_text('{"type":"user"}\n', encoding="utf-8")
    account.unlink()
    claude.guard_resume_account(ref)
