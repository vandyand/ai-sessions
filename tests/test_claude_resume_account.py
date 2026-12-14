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


def test_mismatched_account_blocks_launch_before_making_room(tmp_path, monkeypatch, capsys):
    account, transcript = _fixture(tmp_path, monkeypatch)
    account.write_text(json.dumps({"oauthAccount": {"accountUuid": "other-account"}}))
    session = Session(
        "claude", "original", "worker", str(tmp_path), 0, 0, "", True, str(transcript)
    )
    with (
        patch.object(app, "IS_WINDOWS", True),
        patch.object(app, "prepare_launch", return_value=(session, "")),
        patch.object(app, "make_room") as make_room,
        patch.object(app, "run_harness") as run,
    ):
        assert app.launch(session, LaunchConfig()) == 2
    make_room.assert_not_called()
    run.assert_not_called()
    message = capsys.readouterr().err
    assert "different Claude account" in message
    assert "other-account" not in message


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
