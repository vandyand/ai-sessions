from unittest.mock import patch

import pytest

from ai_sessions import app
from ai_sessions.config import LaunchConfig


def test_main_help_shows_account_switch_example():
    help_text = app.build_parser().format_help()
    assert "ses claude-auth NAME_OR_EMAIL" in help_text
    assert "switch Claude account" in help_text


def test_claude_auth_help_explains_gmail_shorthand(capsys):
    with pytest.raises(SystemExit) as error:
        app.main(["claude-auth", "--help"])
    assert error.value.code == 0
    assert "@gmail.com" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("account", "email"),
    [("example.switch", "example.switch@gmail.com"), ("dev@example.com", "dev@example.com")],
)
def test_claude_auth_runs_native_subscription_sign_in(account, email):
    with (
        patch.object(
            LaunchConfig, "load", return_value=LaunchConfig(claude_command=["claude-fixture"])
        ),
        patch("shutil.which", return_value="resolved-claude") as find,
        patch("subprocess.call", return_value=7) as run,
    ):
        assert app.main(["claude-auth", account]) == 7
    find.assert_called_once_with("claude-fixture")
    run.assert_called_once_with(
        ["resolved-claude", "auth", "login", "--claudeai", "--email", email]
    )


def test_claude_auth_rejects_an_unknown_account_without_signing_in():
    with patch("subprocess.call") as run, pytest.raises(SystemExit) as error:
        app.main(["claude-auth", "two words"])
    assert error.value.code == 2
    run.assert_not_called()
