import json
from contextlib import contextmanager
from pathlib import Path

import pytest

from ai_sessions.harnesses import desk_observer

SCHEMA = {
    "type": "object",
    "properties": {"answer": {"type": "string"}},
    "required": ["answer"],
    "additionalProperties": False,
}


@pytest.mark.parametrize("unverified", [False, True])
def test_desk_opencode_warms_its_model_and_checks_policy_before_generation(monkeypatch, unverified):
    from ai_sessions.harnesses import opencode_inference

    monkeypatch.setenv("AI_SESSIONS_DESK_BACKEND", "opencode")
    monkeypatch.delenv("AI_SESSIONS_DESK_MODEL", raising=False)
    monkeypatch.setenv("OPENROUTER_API_KEY", "synthetic-key")
    monkeypatch.setenv("OPENCODE_CONFIG_CONTENT", '{"plugins":["unsafe-test-plugin"]}')
    monkeypatch.setattr(opencode_inference, "native_executable", lambda: "test-opencode")
    observed = {}

    @contextmanager
    def fake_server(executable, cwd, env):
        assert executable == "test-opencode"
        assert env["OPENCODE_DB"] == ":memory:"
        assert "OPENCODE_CONFIG_CONTENT" not in env
        assert env["OPENROUTER_API_KEY"] == "synthetic-key"
        config = Path(env["XDG_CONFIG_HOME"]) / "opencode/opencode.json"
        assert config.is_relative_to(cwd)
        observed["config"] = json.loads(config.read_text(encoding="utf-8"))
        yield "http://127.0.0.1:30001", "test-password", None, env
        observed["closed"] = True

    requests = []
    model_id = "qwen/qwen4-35b-a3b"

    def fake_request(endpoint, password, path, payload, **limits):
        assert endpoint == "http://127.0.0.1:30001"
        assert password == "test-password"
        requests.append((path, payload))
        if payload is None:
            assert path.startswith("/api/model?location%5Bdirectory%5D=")
            if len(requests) == 1:
                return {"data": []}
            model = observed["config"]["providers"]["openrouter"]["models"][model_id]
            settings = {"baseURL": "https://wrong.invalid"} if unverified else model["settings"]
            return {
                "data": [
                    dict(
                        model, providerID="openrouter", id=model_id, enabled=True, settings=settings
                    )
                ]
            }
        assert path == "/api/experimental/generate/text"
        assert payload == {
            "model": {"providerID": "openrouter", "id": model_id},
            "prompt": "Use the source.\nSynthetic evidence",
        }
        return {"data": {"text": '{"answer":"native"}'}}

    monkeypatch.setattr(opencode_inference, "launch_server", fake_server)
    monkeypatch.setattr(opencode_inference, "_request", fake_request)

    def run():
        return desk_observer.run_model(
            "Synthetic evidence",
            max_output_bytes=1024,
            timeout=5,
            system="Use the source.",
            output_schema=SCHEMA,
        )

    if unverified:
        with pytest.raises(ValueError, match="OpenCode model configuration"):
            run()
        assert len(requests) == 2
    else:
        assert json.loads(run()) == {"answer": "native"}
        assert len(requests) == 3 and observed["closed"]
    overlay = observed["config"]["providers"]["openrouter"]["models"][model_id]["body"]
    assert overlay["max_tokens"] > 0
    assert overlay["response_format"]["json_schema"]["schema"] == SCHEMA
    assert observed["config"]["automations"] is False
