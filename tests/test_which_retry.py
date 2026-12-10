from unittest.mock import patch

from ai_sessions import app


def test_which_retries_until_the_launcher_returns():
    answers = iter([None, None, "C:/npm/claude.cmd"])
    with patch.object(app.shutil, "which", lambda name: next(answers)):
        assert app.which_with_retry("claude", wait=5, step=0) == "C:/npm/claude.cmd"


def test_which_gives_up():
    with patch.object(app.shutil, "which", lambda name: None):
        assert app.which_with_retry("claude", wait=0.01, step=0.005) is None
