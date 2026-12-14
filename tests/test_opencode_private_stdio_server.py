import os
import subprocess
import sys

from ai_sessions.harnesses import messaging_opencode


def test_launch_server_preserves_environment_and_closes_its_stdio_lease(monkeypatch, tmp_path):
    environment = {"PROBE": "fixture", "OPENCODE_PASSWORD": "previous"}
    if os.name == "nt":
        environment["SystemRoot"] = os.environ["SystemRoot"]
    popen = subprocess.Popen

    def fake_native(argv, **kwargs):
        assert argv == [
            "fake-opencode",
            "serve",
            "--stdio",
            "--hostname",
            "127.0.0.1",
            "--port",
            "0",
        ]
        return popen(
            [
                sys.executable,
                "-I",
                "-S",
                "-c",
                """
import os
import sys

assert os.environ["PROBE"] == "fixture"
assert len(os.environ["OPENCODE_PASSWORD"]) >= 32
assert "OPENCODE_SESSION_ID" not in os.environ
print('{"url":"http://127.0.0.1:12345/"}', flush=True)
assert sys.stdin.buffer.read() == b""
""",
            ],
            **kwargs,
        )

    monkeypatch.setattr(messaging_opencode.subprocess, "Popen", fake_native)
    with messaging_opencode.launch_server("fake-opencode", tmp_path, environment) as server:
        endpoint, password, process, env = server
        assert endpoint == "http://127.0.0.1:12345"
        assert env is not environment
        assert env["OPENCODE_PASSWORD"] == password != "previous"
        assert "OPENCODE_SESSION_ID" not in env
        assert process.poll() is None

    assert process.returncode == 0
    assert environment["OPENCODE_PASSWORD"] == "previous"
