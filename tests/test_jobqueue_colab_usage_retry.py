import subprocess

from ai_sessions.jobqueue import colab_provider as c


def test_usage_retries_a_silent_failure(tmp_path, monkeypatch):
    monkeypatch.setenv("AI_SESSIONS_CLOUDWORK_DIR", str(tmp_path))
    results = [
        subprocess.CompletedProcess([], 1, "", ""),
        subprocess.CompletedProcess([], 0, "Current balance: 600.5 compute units\n", ""),
    ]
    monkeypatch.setattr(c, "run_cli", lambda *a, **k: results.pop(0))
    waits = []
    report = c.usage(max_age=0, profile="b", sleep=waits.append)
    assert report["balance"] == 600.5 and waits == [5.0]


def test_usage_names_an_empty_failure(tmp_path, monkeypatch):
    monkeypatch.setenv("AI_SESSIONS_CLOUDWORK_DIR", str(tmp_path))
    monkeypatch.setattr(c, "run_cli", lambda *a, **k: subprocess.CompletedProcess([], 1, "", ""))
    try:
        c.usage(max_age=0, profile="b", sleep=lambda s: None)
    except c.ColabError as error:
        assert "no output" in str(error)
    else:
        raise AssertionError("expected ColabError")
