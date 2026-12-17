import json
import sys
from pathlib import Path
from unittest.mock import Mock
from uuid import UUID

import pytest

from ai_sessions import new_session, qwen4_worker


@pytest.mark.parametrize(
    ("project_name", "relay_name", "ensure", "release"),
    [
        ("aise", "ai-sessions", False, True),
        ("demo", "demo", True, True),
        ("demo", "demo", False, False),
    ],
)
def test_worker_command_manages_public_restart_and_only_ensures_explicitly(
    monkeypatch, tmp_path, project_name, relay_name, ensure, release
):
    repo = tmp_path / relay_name
    repo.mkdir()
    roots = tmp_path / "worktrees"
    roots.mkdir()
    state = tmp_path / "state"
    state.mkdir()
    member = state / "pool-1" if ensure else state
    member.mkdir(exist_ok=True)
    (member / "state.json").write_text('{"generation":"generation-1","state":"ready"}')
    script = tmp_path / "fake_worker.py"
    calls = tmp_path / "calls.jsonl"
    if not release:
        (tmp_path / "refuse_release").touch()
    script.write_text(
        """
import json, os, sys, time
from pathlib import Path

args = sys.argv[2:]
get = lambda key: args[args.index(key) + 1]
address, slug = get("--address"), get("--slug")
root = Path(os.environ["QWEN4_WORKTREES"]) / slug
root.mkdir(exist_ok=True)
is_restart = "--resume-lease" in args
with Path(__file__).with_name("calls.jsonl").open("a") as file:
    file.write(json.dumps({
        "args": args, "root": str(root),
        "has_token": "ANTHROPIC_AUTH_TOKEN" in os.environ,
        "home": os.environ["ENDPOINT2_HOME"],
    }) + "\\n")
meta = Path(get("--meta-file"))
row = dict(schema=1, project=get("--project"), project_path=get("--project-path"),
           address=address, slug=slug, cwd=str(root),
           session_id=address.split(":")[1], generation="generation-1",
           resumed_from=get("--resume-lease") if is_restart else None,
           lease_id="lease2" if is_restart else "lease1", state="running",
           child_pid=os.getpid(), released=False)
meta.write_text(json.dumps(row), encoding="utf8")
time.sleep(0.5)
row.update(state="exited",
           released=not Path(__file__).with_name("refuse_release").exists(), exit=0)
meta.write_text(json.dumps(row), encoding="utf8")
""",
        encoding="utf8",
    )
    options = qwen4_worker.WorkerRuntime(script, state, roots, Path(sys.executable))
    monkeypatch.setattr(qwen4_worker, "worker_runtime", lambda: options)
    monkeypatch.setattr(qwen4_worker, "AISE_REPO", tmp_path / "ai-sessions")
    monkeypatch.setattr(new_session, "_assignment", None)
    monkeypatch.setattr(new_session, "_backend", None)
    monkeypatch.setattr(new_session, "_number", None)
    monkeypatch.setattr(new_session, "_description", None)
    monkeypatch.setattr(qwen4_worker, "_git", lambda *_: Mock(returncode=0, stdout=str(repo)))
    monkeypatch.setattr(qwen4_worker, "supervisor_address", lambda *_: "codex:supervisor")
    monkeypatch.setattr(new_session, "_started", lambda _: 100.0)
    remember = Mock()
    monkeypatch.setattr(new_session, "_remember", remember)
    monkeypatch.setattr(new_session, "_closed", Mock(side_effect=["", None]))
    monkeypatch.setattr(new_session, "_interactive_executable", lambda _: sys.executable)
    monkeypatch.setattr(qwen4_worker, "record_backend", Mock())
    monkeypatch.setenv("ANTHROPIC_AUTH_TOKEN", "unrelated-parent-value")
    monkeypatch.setattr(
        "ai_sessions.handles_cli.find_project",
        lambda *_: {"handle": project_name, "folders": [str(repo)]},
    )
    command = ["claude-qwen4", "--project", project_name, "--role", "wrk"]
    if ensure:
        command += ["--ensure", "--base-ref", "origin/demo", "--sandbox-env", "demo-tools"]
    code = new_session.main(command)
    launches = [json.loads(line) for line in calls.read_text().splitlines()]
    if not release:
        assert code == 2
        assert len(launches) == 1
        return
    assert code == 0
    first, second = launches
    initial, restart = first["args"], second["args"]
    sid = initial[-1]
    assert str(UUID(sid)) == sid
    assert initial[:4] == ["--project", relay_name, "--project-path", str(repo)]
    assert restart[:4] == initial[:4]
    expected_ref = "origin/demo" if ensure else "origin/main"
    for args in (initial, restart):
        assert args[args.index("--base-ref") + 1] == expected_ref
        assert "--no-fetch" in args
        if ensure:
            assert args[args.index("--sandbox-env") + 1] == "demo-tools"
        else:
            assert "--sandbox-env" not in args
    assert first["home"] == str(state)
    assert second["home"] == str(member)
    assert initial[-3:] == ["--", "--session-id", sid]
    assert restart[-3:] == ["--", "--resume", sid]
    assert initial[initial.index("--address") + 1] == restart[restart.index("--address") + 1]
    assert restart[restart.index("--resume-lease") + 1] == "lease1"
    assert restart[restart.index("--generation") + 1] == "generation-1"
    assert first["root"] == second["root"]
    assert ("--ensure" in initial) is ensure
    assert "--ensure" not in restart
    assert not first["has_token"] and not second["has_token"]
    assert "unrelated-parent-value" not in calls.read_text()
    assert initial[initial.index("--allowed-to") + 1] == "codex:supervisor"
    assert Path(initial[initial.index("--sessions-bin") + 1]).is_absolute()
    assert remember.call_count == 2


def test_registered_repo_refuses_ambiguous_or_nested_roots(monkeypatch, tmp_path):
    one = tmp_path / "one"
    two = tmp_path / "two"
    sub = one / "sub"
    sub.mkdir(parents=True)
    two.mkdir()
    monkeypatch.setattr(
        qwen4_worker,
        "_git",
        lambda path, *_: Mock(returncode=0, stdout=str(one if path == sub else path)),
    )
    with pytest.raises(ValueError, match="exactly one"):
        qwen4_worker.registered_repo({"folders": [str(one), str(two)]}, "origin/main")
    with pytest.raises(ValueError, match="exactly one"):
        qwen4_worker.registered_repo({"folders": [str(sub)]}, "origin/main")
    assert qwen4_worker.registered_repo({"folders": [str(one), str(sub)]}, "origin/main") == one


def test_supervisor_must_match_the_unique_live_native_home(monkeypatch, tmp_path):
    from ai_sessions.references import native_key

    key = native_key("codex", "sup-id", tmp_path)
    store = Mock()
    store.display_handles.return_value = {"a": "demo-sup-1", "b": "demo-sup-2", "c": "other-sup-1"}
    store.current_key.return_value = key
    receivers = [{"tool": key.tool, "session_id": key.session_id, "home": key.home}]
    monkeypatch.setattr("ai_sessions.handles.HandleStore", lambda: store)
    monkeypatch.setattr("ai_sessions.messaging.cli.reachable", lambda **_: receivers)
    project = {"handle": "demo"}
    with pytest.raises(ValueError, match="Choose one"):
        qwen4_worker.supervisor_address(project, None)
    assert qwen4_worker.supervisor_address(project, "demo-sup-2") == "codex:sup-id"
    store.current_key.assert_called_once_with("demo-sup-2")
    receivers.append({**receivers[0], "home": str(tmp_path / "other")})
    with pytest.raises(ValueError, match="unambiguous"):
        qwen4_worker.supervisor_address(project, "demo-sup-2")
