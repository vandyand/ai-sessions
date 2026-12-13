import json
import shutil
import subprocess
from contextlib import ExitStack, contextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest

from ai_sessions.harnesses import messaging_opencode, opencode_client, rule_arguments
from ai_sessions.messaging import install

DIRECTORY_VAR = "AI_SESSIONS_OPENCODE_SUPERVISOR_DIRECTORY"


def test_only_explicit_supervisor_launches_send_the_directory_to_the_owner(monkeypatch, tmp_path):
    monkeypatch.setattr(install, "settings", lambda: {"enabled": True})
    monkeypatch.setenv("AI_SESSIONS_SUPERVISOR", "supervisor-fixture")
    seen = []

    @contextmanager
    def launch_owner(executable, session_id, cwd, env):
        seen.append(env)
        yield SimpleNamespace(url="http://127.0.0.1:12345"), env

    monkeypatch.setattr(messaging_opencode, "launch_owner", launch_owner)
    session = SimpleNamespace(session_id="ses_fixture", cwd=str(tmp_path), session_role="ses")
    argv = ["opencode", "--standalone", "--session", session.session_id]
    folder = tmp_path / "ledger"
    folder.mkdir()
    with ExitStack() as resources:
        opencode_client.attach(
            "opencode", session, session.cwd, argv, {DIRECTORY_VAR: "inherited"}, resources
        )
        opencode_client.attach(
            "opencode", session, session.cwd, argv, {}, resources, supervisor_directory=folder
        )
    assert DIRECTORY_VAR not in seen[0]
    assert seen[1][DIRECTORY_VAR] == str(folder.resolve())
    assert seen[1]["AI_SESSIONS_OPENCODE_SUPERVISOR_SESSION"] == session.session_id


def test_native_hook_resolves_only_its_own_directory_prompt(monkeypatch, tmp_path):
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node is required to exercise the OpenCode server hook")
    folder = tmp_path / "ledger"
    folder.mkdir()
    monkeypatch.setenv(DIRECTORY_VAR, str(folder))
    monkeypatch.setenv("AI_SESSIONS_OPENCODE_SUPERVISOR_SESSION", "ses_own")
    monkeypatch.setenv("AI_SESSIONS_OPENCODE_PYTHON", "fixture")
    plugin = Path(rule_arguments.__file__).with_name("opencode_plugin") / "server.js"
    js = f"""
import assert from 'node:assert/strict'
import path from 'node:path'
import plugin from {json.dumps(plugin.as_uri())}
let check
let disposed = false
const dispose = await plugin.setup({{
  session: {{ hook: async () => ({{ dispose: async () => {{}} }}) }},
  permission: {{ hook: async (name, callback) => {{
    assert.equal(name, "evaluate")
    check = callback
    return {{ dispose: async () => {{ disposed = true }} }}
  }} }},
}})
const root = process.env.{DIRECTORY_VAR}
const event = {{ sessionID: "ses_own", effect: "ask", action: "external_directory",
                 resources: [path.join(root, "*")] }}
for (const [override, result] of [
  [{{}}, "allow"],
  [{{effect: "deny"}}, "deny"],
  [{{sessionID: "ses_other"}}, "ask"],
  [{{action: "shell"}}, "ask"],
  [{{action: "edit"}}, "ask"],
  [{{resources: []}}, "ask"],
  [{{resources: ["*"]}}, "ask"],
  [{{resources: [path.join(root, "*"), path.join(root + "-other", "*")]}}, "ask"],
]) {{
  const request = {{ ...event, ...override }}
  await check(request)
  assert.equal(request.effect, result)
}}
await dispose()
assert.equal(disposed, true)
"""
    run = subprocess.run(
        [node, "--input-type=module", "-"],
        input=js,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=15,
    )
    assert run.returncode == 0, run.stderr
