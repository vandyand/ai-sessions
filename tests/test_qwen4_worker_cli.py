import json
import sys
from pathlib import Path
from unittest.mock import Mock
from uuid import UUID

import pytest

from ai_sessions import new_session, qwen4_worker


@pytest.mark.parametrize(
    ("project_name", "relay_name", "ensure", "release", "scenario"),
    [
        ("aise", "ai-sessions", False, True, "alive"),
        ("demo", "demo", True, False, "closed"),
        ("demo", "demo", True, False, "gone"),
        ("demo", "demo", False, False, "arbitrary_release"),
        ("demo", "demo", False, False, "closed_no_restart"),
        ("demo", "demo", False, True, "bad_proof"),
        ("demo", "demo", False, True, "bad_root"),
        ("demo", "demo", False, False, "alive"),
        ("demo", "demo", True, False, "refused"),
    ],
)
def test_worker_command_manages_public_restart_and_only_ensures_explicitly(
    monkeypatch, tmp_path, capsys, project_name, relay_name, ensure, release, scenario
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
    (tmp_path / "scenario").write_text(scenario, encoding="utf8")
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
scenario = Path(__file__).with_name("scenario").read_text()
pool = Path(os.environ["ENDPOINT2_HOME"])
member = pool / "pool-1" if "--ensure" in args else pool
with Path(__file__).with_name("calls.jsonl").open("a") as file:
    file.write(json.dumps({
        "args": args, "root": str(root),
        "has_token": "ANTHROPIC_AUTH_TOKEN" in os.environ,
        "home": os.environ["ENDPOINT2_HOME"],
        "minutes": os.environ.get("ENDPOINT2_MINUTES"),
    }) + "\\n")
meta = Path(get("--meta-file"))
def write_meta(data):
    temporary = meta.with_suffix(".tmp")
    temporary.write_text(json.dumps(data), encoding="utf8")
    temporary.replace(meta)

if "--ensure" in args:
    write_meta(dict(schema=1, project=get("--project"), slug=slug,
        address=address, session_id=address.split(":")[1], cwd=str(root),
        state="waiting_for_endpoint", phase="checking", generation=None, child_pid=999,
        elapsed=0, detail="not for the console"))
    time.sleep(0.65)
    if scenario == "refused":
        write_meta(dict(schema=1, project=get("--project"), slug=slug,
            state="refused", error="no_capacity", worktree_removed=True))
        sys.exit(5)
if not is_restart:
    (member / "leases.jsonl").write_text(json.dumps(dict(
        lease_id="lease1", generation="generation-1", root=str(root))) + chr(10), encoding="utf8")
    if scenario in {"closed", "closed_no_restart"}:
        (member / "state.json").write_text('{"generation":"generation-1","state":"closed"}')
    if scenario == "gone":
        (member / "state.json").unlink()
row = dict(schema=1, project=get("--project"), project_path=get("--project-path"),
           address=address, slug=slug, cwd=str(root),
           session_id=address.split(":")[1], generation="generation-1",
           resumed_from=get("--resume-lease") if is_restart else None,
           lease_id="lease2" if is_restart else "lease1", state="running",
           child_pid=os.getpid(), released=False)
if is_restart and scenario in {"closed", "gone", "bad_proof", "bad_root"}:
    row.update(generation="generation-2", resumed_on_new_generation=dict(
        from_generation="generation-1", from_lease="other" if scenario == "bad_proof" else "lease1",
        to_generation="generation-2"))
    if scenario == "bad_root":
        row["cwd"] = str(root.parent)
write_meta(row)
time.sleep(0.65)
released = is_restart or not Path(__file__).with_name("refuse_release").exists()
errors = {"closed": "not_ready", "gone": "generation_mismatch", "closed_no_restart": "not_ready",
          "arbitrary_release": "gateway_down"}
row.update(state="exited", released=released, exit=0)
if not released:
    row["release_error"] = errors.get(scenario, "release_failed")
write_meta(row)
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
    monkeypatch.setattr(
        new_session,
        "_closed",
        Mock(side_effect=[None if scenario == "closed_no_restart" else "", None]),
    )
    monkeypatch.setattr(new_session, "_interactive_executable", lambda _: sys.executable)
    monkeypatch.setattr(qwen4_worker, "record_backend", Mock())
    monkeypatch.setenv("ANTHROPIC_AUTH_TOKEN", "unrelated-parent-value")
    monkeypatch.setenv("ENDPOINT2_MINUTES", "999")
    monkeypatch.setattr(
        "ai_sessions.handles_cli.find_project",
        lambda *_: {"handle": project_name, "folders": [str(repo)]},
    )
    command = ["claude-qwen4", "--project", project_name, "--role", "wrk"]
    if ensure:
        command += ["--ensure", "--base-ref", "origin/demo", "--sandbox-env", "demo-tools"]
    code = new_session.main(command)
    launches = [json.loads(line) for line in calls.read_text().splitlines()]
    if ensure:
        err = capsys.readouterr().err
        assert "checking" in err
        assert "not for the console" not in err
        assert all(call.args[2] != 999 for call in remember.call_args_list)
    assert [launch["minutes"] for launch in launches] == [
        "180" if ensure and index == 0 else None for index in range(len(launches))
    ]
    if scenario == "refused":
        assert code == 5
        assert "no_capacity" in err
        remember.assert_not_called()
        return
    if scenario in {"bad_proof", "bad_root"}:
        assert code == 2
        assert len(launches) == 2
        assert remember.call_count == 1
        return
    if not release and scenario not in {"closed", "gone"}:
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
    assert second["home"] == str(state)
    assert initial[-3:] == ["--", "--session-id", sid]
    assert restart[-3:] == ["--", "--resume", sid]
    assert initial[initial.index("--address") + 1] == restart[restart.index("--address") + 1]
    assert restart[restart.index("--resume-lease") + 1] == "lease1"
    assert "--generation" not in restart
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


def test_restart_refuses_conflicting_or_relative_ledger_root(tmp_path):
    pool = tmp_path / "pool"
    pool.mkdir()
    root = tmp_path / "worktrees" / "worker"
    root.mkdir(parents=True)
    ledger = pool / "leases.jsonl"
    old = {"generation": "g-old", "lease_id": "l-old"}
    other = pool / "pool-1"
    other.mkdir()
    (other / "leases.jsonl").write_text(json.dumps({**old, "root": str(root)}), encoding="utf8")
    for bad_root in ("worktrees/worker", str(root.parent)):
        ledger.write_text(json.dumps({**old, "root": bad_root}), encoding="utf8")
        with pytest.raises(ValueError, match="ledger"):
            qwen4_worker._verify_resume_ledger(pool, root, old)


@pytest.mark.parametrize("state", ["running", "exited"])
def test_metadata_rejects_generation_change_without_exact_proof(tmp_path, state):
    path = tmp_path / "worker.json"
    address = "claude:worker"
    root = tmp_path / "root"
    old = {"lease_id": "prior", "generation": "g-old"}
    row = dict(
        schema=1,
        project="demo",
        project_path=str(tmp_path),
        address=address,
        slug="worker",
        cwd=str(root),
        session_id="worker",
        state=state,
        child_pid=123,
        lease_id="new",
        generation="g-new",
        resumed_from="prior",
    )
    proof = {"from_lease": "prior", "from_generation": "g-old", "to_generation": "g-new"}
    for invalid in (None, {**proof, "to_generation": "g-other"}, {**proof, "extra": True}):
        path.write_text(json.dumps({**row, "resumed_on_new_generation": invalid}), encoding="utf8")
        with pytest.raises(ValueError, match="lease transition"):
            qwen4_worker._metadata(path, "demo", tmp_path, address, "worker", root, old)
    path.write_text(json.dumps({**row, "resumed_on_new_generation": proof}), encoding="utf8")
    assert (
        qwen4_worker._metadata(path, "demo", tmp_path, address, "worker", root, old)["lease_id"]
        == "new"
    )


def test_progress_limits_untrusted_fields_and_never_returns_child_identity(tmp_path):
    path = tmp_path / "worker.json"
    address = "claude:worker"
    row = dict(
        schema=1,
        project="demo",
        address=address,
        slug="worker",
        cwd=str(tmp_path),
        session_id="worker",
        state="waiting_for_endpoint",
        phase=["invalid"],
        elapsed=float("inf"),
        detail="untrusted",
        child_pid=123,
        lease_id="not-yet",
    )
    path.write_text(json.dumps(row), encoding="utf8")
    assert qwen4_worker._metadata(path, "demo", tmp_path, address, "worker", tmp_path, None) == {
        "state": "waiting_for_endpoint",
        "phase": "waiting",
        "elapsed": None,
    }
    path.write_text(
        json.dumps({**row, "detail": "a" * qwen4_worker.METADATA_LIMIT}), encoding="utf8"
    )
    with pytest.raises(ValueError, match="oversized"):
        qwen4_worker._metadata(path, "demo", tmp_path, address, "worker", tmp_path, None)
