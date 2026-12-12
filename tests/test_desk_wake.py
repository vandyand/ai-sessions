import concurrent.futures

import pytest

from ai_sessions.desk.store import Store
from ai_sessions.desk.wake import (
    CodexWakeRuntime,
    CuebookHTTP,
    CuebookTracker,
    WakeStore,
    reconcile,
    run_configured,
)


@pytest.fixture
def wake(tmp_path):
    store = Store(tmp_path)
    store.create(
        "demo", [{"tool": "codex", "session_id": "supervisor", "storage": "fixture"}], "demo"
    )
    worker = WakeStore(store)
    worker.configure("demo", "supervisor", "generation-1", expires_at=2000)
    return worker


def test_duplicate_events_and_busy_or_paused_state_do_not_start_extra_turns(wake):
    wake.ingest("demo", "tracker", 1, "completion-1")
    wake.ingest("demo", "tracker", 1, "completion-1")
    assert wake.claim("demo", "generation-1", ready=["offline"], busy=True, now=100) is None
    wake.pause("demo", True)
    assert wake.claim("demo", "generation-1", ready=["offline"], busy=False, now=100) is None
    wake.pause("demo", False)
    claim = wake.claim("demo", "generation-1", ready=["offline"], busy=False, now=100)
    assert claim["events"] == ["completion-1"]
    assert wake.claim("demo", "generation-1", ready=["offline"], busy=False, now=100) is None


def test_stale_generation_no_ready_work_and_expiry_do_not_claim(wake):
    wake.ingest("demo", "tracker", 1, "completion-1")
    assert wake.claim("demo", "old", ready=["offline"], busy=False, now=100) is None
    assert wake.claim("demo", "generation-1", ready=[], busy=False, now=100) is None
    assert wake.claim("demo", "generation-1", ready=["offline"], busy=False, now=2001) is None


def test_coordinator_change_pauses_wake_even_if_original_returns(wake):
    initial = wake.store.get("demo")
    original = initial["sources"][0]
    wake.store.update_primary_source(
        "demo",
        initial["revision"],
        {"tool": "codex", "session_id": "other", "storage": "other.jsonl"},
    )
    changed = wake.store.get("demo")
    wake.store.update_primary_source("demo", changed["revision"], original)
    config = wake.status("demo")
    assert config["paused"] and config["coordinator_changed"]
    with pytest.raises(ValueError, match="reconfigur"):
        wake.pause("demo", False)
    wake.configure("demo", "supervisor", "generation-1", expires_at=2000)
    assert wake.status("demo")["paused"]
    wake.pause("demo", False)
    assert not wake.status("demo")["paused"]


def test_source_metadata_change_does_not_pause_wake(wake):
    current = wake.store.get("demo")
    wake.store.update_primary_source(
        "demo",
        current["revision"],
        {"tool": "codex", "session_id": "supervisor", "storage": "renamed.jsonl"},
    )
    assert not wake.status("demo")["paused"]
    assert not wake.status("demo").get("coordinator_changed")


def test_wake_setup_rejects_coordinator_changed_and_restored(wake):
    initial = wake.store.get("demo")
    original = initial["sources"][0]
    wake.store.update_primary_source(
        "demo",
        initial["revision"],
        {"tool": "codex", "session_id": "other", "storage": "other.jsonl"},
    )
    changed = wake.store.get("demo")
    wake.store.update_primary_source("demo", changed["revision"], original)
    with pytest.raises(ValueError, match="coordinator changed during wake setup"):
        wake.configure(
            "demo",
            "supervisor",
            "generation-1",
            expires_at=2000,
            expected_coordinator_epoch=initial["coordinator_epoch"],
        )
    assert wake.status("demo")["coordinator_changed"]


def test_wake_setup_allows_metadata_change(wake):
    initial = wake.store.get("demo")
    wake.store.update_primary_source(
        "demo",
        initial["revision"],
        {"tool": "codex", "session_id": "supervisor", "storage": "renamed.jsonl"},
    )
    wake.configure(
        "demo",
        "supervisor",
        "generation-1",
        expires_at=2000,
        expected_coordinator_epoch=initial["coordinator_epoch"],
    )


def test_crash_after_claim_is_uncertain_and_cannot_auto_retry(wake):
    wake.ingest("demo", "tracker", 1, "completion-1")
    claim = wake.claim("demo", "generation-1", ready=["offline"], busy=False, now=100)
    assert wake.begin_submission(
        "demo", claim["token"], "generation-1", ready=["offline"], busy=False, now=100
    )
    assert wake.claim("demo", "generation-1", ready=["offline"], busy=False, now=500) is None
    assert wake.status("demo")["claim"]["state"] == "uncertain"
    wake.record_started("demo", claim["token"], "turn-1")
    assert wake.status("demo")["claim"]["state"] == "submitted"
    wake.acknowledge("demo", claim["token"], "turn-1")
    assert wake.status("demo")["claim"]["state"] == "acknowledged"
    assert wake.claim("demo", "generation-1", ready=["offline"], busy=False, now=500) is None


def test_pause_between_claim_and_submission_preserves_pending_work(wake):
    wake.ingest("demo", "tracker", 1, "completion-1")
    claim = wake.claim("demo", "generation-1", ready=["offline"], busy=False, now=100)
    wake.pause("demo", True)
    assert not wake.begin_submission(
        "demo", claim["token"], "generation-1", ready=["offline"], busy=False, now=101
    )
    assert wake.status("demo")["claim"]["state"] == "canceled"
    wake.pause("demo", False)
    assert wake.claim("demo", "generation-1", ready=["offline"], busy=False, now=102)


def test_recover_prepared_claim_requires_pause_and_invalidates_old_token(wake):
    wake.ingest("demo", "tracker", 1, "completion-1")
    claim = wake.claim("demo", "generation-1", ready=["offline"], busy=False, now=100)
    with pytest.raises(ValueError, match="pause"):
        wake.cancel_prepared("demo")
    wake.pause("demo", True)
    wake.cancel_prepared("demo")
    with pytest.raises(ValueError, match="claim"):
        wake.begin_submission(
            "demo", claim["token"], "generation-1", ready=["offline"], busy=False, now=101
        )
    wake.pause("demo", False)
    assert wake.claim("demo", "generation-1", ready=["offline"], busy=False, now=102)


def test_recovery_never_discards_uncertain_submission(wake):
    wake.ingest("demo", "tracker", 1, "completion-1")
    claim = wake.claim("demo", "generation-1", ready=["offline"], busy=False, now=100)
    wake.begin_submission(
        "demo", claim["token"], "generation-1", ready=["offline"], busy=False, now=100
    )
    wake.pause("demo", True)
    with pytest.raises(ValueError, match="prepared"):
        wake.cancel_prepared("demo")
    assert wake.status("demo")["claim"]["state"] == "uncertain"


def test_tracker_page_and_cursor_advance_atomically(wake):
    wake.ingest_page("demo", "tracker", 0, 3, [(1, "one"), (3, "three")])
    assert wake.cursor("demo", "tracker") == 3
    with pytest.raises(ValueError, match="cursor"):
        wake.ingest_page("demo", "tracker", 0, 3, [(1, "one"), (3, "three")])
    with pytest.raises(ValueError, match="ordered"):
        wake.ingest_page("demo", "tracker", 3, 5, [(5, "five"), (4, "four")])
    assert wake.cursor("demo", "tracker") == 3
    wake.ingest_page("demo", "tracker", 3, 6, [(4, "four"), (6, "six")])
    claim = wake.claim("demo", "generation-1", ready=["offline"], busy=False, now=100)
    assert claim["events"] == ["one", "three", "four", "six"]


def test_concurrent_consumers_claim_one_wake(wake):
    wake.ingest("demo", "tracker", 1, "completion-1")

    def claim(_):
        return wake.claim("demo", "generation-1", ready=["offline"], busy=False, now=100)

    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as executor:
        claims = list(executor.map(claim, range(8)))
    assert sum(item is not None for item in claims) == 1


def test_two_consumers_cannot_advance_same_cursor(wake):
    def ingest(_):
        try:
            wake.ingest_page("demo", "tracker", 0, 2, [(2, "completion-2")])
            return "saved"
        except ValueError:
            return "conflict"

    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as executor:
        outcomes = list(executor.map(ingest, range(2)))
    assert sorted(outcomes) == ["conflict", "saved"]
    assert wake.cursor("demo", "tracker") == 2


def test_reconciler_wakes_once_and_waits_for_actual_acknowledgment(wake):
    class Tracker:
        def poll(self, cursor):
            return (
                {"next": 1, "events": [(1, "completion-1")]}
                if not cursor
                else {"next": 1, "events": []}
            )

        def ready(self):
            return ["offline"]

    class Runtime:
        starts = 0
        ack = False

        def observe(self, thread_id):
            assert thread_id == "supervisor"
            return {"generation": "generation-1", "state": "idle"}

        def start(self, thread_id, claim):
            self.starts += 1
            return "turn-1"

        def acknowledged(self, thread_id, turn_id, token):
            return self.ack

    tracker, runtime = Tracker(), Runtime()
    assert reconcile(wake, "demo", "tracker", tracker, runtime, now=100) == "submitted"
    assert reconcile(wake, "demo", "tracker", tracker, runtime, now=101) == "submitted"
    assert runtime.starts == 1
    runtime.ack = True
    assert reconcile(wake, "demo", "tracker", tracker, runtime, now=102) == "acknowledged"
    assert reconcile(wake, "demo", "tracker", tracker, runtime, now=103) == "idle"
    assert runtime.starts == 1


def test_wake_only_reports_tasks_still_ready_at_submission(wake):
    class Tracker:
        calls = 0

        def poll(self, cursor):
            return {"next": 1, "events": [(1, "completion-1")]}

        def ready(self):
            self.calls += 1
            return ["first", "second"] if self.calls == 1 else ["second"]

    class Runtime:
        def observe(self, thread_id):
            return {"generation": "generation-1", "state": "idle"}

        def start(self, thread_id, claim):
            assert claim["ready"] == ["second"]
            return "turn-1"

    assert reconcile(wake, "demo", "tracker", Tracker(), Runtime(), now=100) == "submitted"
    assert wake.status("demo")["claim"]["ready"] == ["second"]


def test_interrupted_turn_is_reported_without_retrying_or_consuming_event(wake):
    class Tracker:
        def poll(self, cursor):
            return {"next": 1, "events": [(1, "completion-1")]}

        def ready(self):
            return ["offline"]

    class Runtime:
        starts = 0

        def observe(self, thread_id):
            return {"generation": "generation-1", "state": "idle"}

        def start(self, thread_id, claim):
            self.starts += 1
            return "turn-1"

        def acknowledged(self, thread_id, turn_id, token):
            return False

        def terminal_status(self, thread_id, turn_id):
            return "interrupted"

    tracker, runtime = Tracker(), Runtime()
    assert reconcile(wake, "demo", "tracker", tracker, runtime, now=100) == "submitted"
    assert reconcile(wake, "demo", "tracker", tracker, runtime, now=101) == "not_acknowledged"
    assert reconcile(wake, "demo", "tracker", tracker, runtime, now=102) == "not_acknowledged"
    assert runtime.starts == 1
    assert wake.status("demo")["claim"]["state"] == "submitted"


def test_wake_status_explains_missing_acknowledgment(wake, capsys):
    from ai_sessions.desk import wake_cli

    wake.record_poll("demo", "not_acknowledged")
    assert wake_cli.main(["status", "demo"], store=wake.store) == 0
    text = capsys.readouterr().out
    assert "ended without acknowledgment" in text
    assert "review" in text


def test_reviewed_wake_requires_pause_and_exact_turn_and_does_not_retry(wake):
    wake.ingest("demo", "tracker", 1, "completion-1")
    claim = wake.claim("demo", "generation-1", ready=["offline"], busy=False, now=100)
    assert wake.begin_submission(
        "demo", claim["token"], "generation-1", ready=["offline"], busy=False, now=101
    )
    wake.record_started("demo", claim["token"], "turn-1")
    with pytest.raises(ValueError, match="pause"):
        wake.mark_reviewed("demo", "turn-1", "Inspected the interrupted test.")
    wake.pause("demo", True)
    with pytest.raises(ValueError, match="turn"):
        wake.mark_reviewed("demo", "different-turn", "Inspected the interrupted test.")
    wake.mark_reviewed("demo", "turn-1", "Inspected the interrupted test.")
    assert wake.status("demo")["claim"]["state"] == "reviewed"
    wake.pause("demo", False)
    assert wake.claim("demo", "generation-1", ready=["offline"], busy=False, now=102) is None


def test_uncertain_wake_can_be_discarded_only_after_explicit_paused_review(wake):
    wake.ingest("demo", "tracker", 1, "completion-1")
    claim = wake.claim("demo", "generation-1", ready=["offline"], busy=False, now=100)
    wake.begin_submission(
        "demo", claim["token"], "generation-1", ready=["offline"], busy=False, now=101
    )
    with pytest.raises(ValueError, match="pause"):
        wake.discard_uncertain("demo", claim["token"], "Reviewed the unknown outcome")
    wake.pause("demo", True)
    with pytest.raises(ValueError, match="changed"):
        wake.discard_uncertain("demo", "wrong-token", "Reviewed the unknown outcome")
    wake.discard_uncertain("demo", claim["token"], "Reviewed the unknown outcome")
    assert wake.status("demo")["claim"]["state"] == "reviewed"
    wake.pause("demo", False)
    assert wake.claim("demo", "generation-1", ready=["offline"], busy=False, now=102) is None


def test_uncertain_recovery_cli_demands_explicit_confirmation(wake, capsys):
    from ai_sessions.desk import wake_cli

    wake.ingest("demo", "tracker", 1, "event")
    claim = wake.claim("demo", "generation-1", ready=["offline"], busy=False, now=100)
    wake.begin_submission(
        "demo", claim["token"], "generation-1", ready=["offline"], busy=False, now=101
    )
    wake.pause("demo", True)
    assert wake_cli.main(["status", "demo"], store=wake.store) == 0
    assert claim["token"] in capsys.readouterr().out
    assert (
        wake_cli.main(
            ["discard-uncertain", "demo", "--token", claim["token"], "--reason", "inspected"],
            store=wake.store,
        )
        != 0
    )
    assert wake.status("demo")["claim"]["state"] == "uncertain"
    assert (
        wake_cli.main(
            [
                "discard-uncertain",
                "demo",
                "--token",
                claim["token"],
                "--reason",
                "inspected",
                "--confirm-no-send-in-flight",
            ],
            store=wake.store,
        )
        == 0
    )
    assert wake.status("demo")["claim"]["state"] == "reviewed"


def test_acknowledgment_and_manual_review_cannot_both_win(wake):
    wake.ingest("demo", "tracker", 1, "completion-1")
    claim = wake.claim("demo", "generation-1", ready=["offline"], busy=False, now=100)
    wake.begin_submission(
        "demo", claim["token"], "generation-1", ready=["offline"], busy=False, now=101
    )
    wake.record_started("demo", claim["token"], "turn-1")
    wake.pause("demo", True)

    def attempt(action):
        try:
            if action == "acknowledged":
                wake.acknowledge("demo", claim["token"], "turn-1")
            else:
                wake.mark_reviewed("demo", "turn-1", "Inspected the finished turn.")
            return action
        except ValueError:
            return "conflict"

    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as executor:
        outcomes = list(executor.map(attempt, ["acknowledged", "reviewed"]))
    assert outcomes.count("conflict") == 1
    assert wake.status("demo")["claim"]["state"] in {"acknowledged", "reviewed"}
    with wake.store._connect() as db:
        assert (
            db.execute(
                "SELECT state FROM desk_wake_events WHERE desk=? AND event_id=?",
                ("demo", "completion-1"),
            ).fetchone()[0]
            == "consumed"
        )


def test_review_command_refuses_a_live_turn_and_records_only_a_terminal_one(
    wake, monkeypatch, capsys
):
    from ai_sessions.desk import wake_cli

    wake.ingest("demo", "tracker", 1, "completion-1")
    claim = wake.claim("demo", "generation-1", ready=["offline"], busy=False, now=100)
    wake.begin_submission(
        "demo", claim["token"], "generation-1", ready=["offline"], busy=False, now=101
    )
    wake.record_started("demo", claim["token"], "turn-1")
    wake.pause("demo", True)

    class Runtime:
        status = None

        def __init__(self, home, generation):
            pass

        def terminal_status(self, thread_id, turn_id):
            return self.status

    monkeypatch.setattr("ai_sessions.desk.wake.CodexWakeRuntime", Runtime)
    args = ["review", "demo", "--turn", "turn-1", "--reason", "Verified no action occurred"]
    assert wake_cli.main(args, store=wake.store) == 2
    assert wake.status("demo")["claim"]["state"] == "submitted"
    Runtime.status = "interrupted"
    assert wake_cli.main(args, store=wake.store) == 0
    assert wake.status("demo")["claim"]["state"] == "reviewed"
    assert "not retried" in capsys.readouterr().out


def test_observer_survives_native_rpc_rejection_and_reports_unavailable(wake, monkeypatch):
    import threading

    from ai_sessions.desk import cli, observer
    from ai_sessions.harnesses.messaging_rpc import RPCError

    rejected = threading.Event()

    class Stop:
        stopped = False

        def is_set(self):
            return self.stopped

        def wait(self, delay):
            assert rejected.wait(10)
            self.stopped = True

    def reject(*args, **kwargs):
        rejected.set()
        raise RPCError(1, "private native error")

    monkeypatch.setattr(observer, "refresh", lambda *args, **kwargs: {"error": None})
    monkeypatch.setattr("ai_sessions.desk.wake.run_configured", reject)
    cli.watch(wake.store, "demo", 5, Stop())
    assert wake.status("demo")["last_poll"] == "unavailable"


def test_reconciler_pause_between_claim_and_submit_sends_nothing(wake):
    class Tracker:
        def poll(self, cursor):
            return {"next": 1, "events": [(1, "completion-1")]}

        def ready(self):
            return ["offline"]

    class Runtime:
        calls = 0

        def observe(self, thread_id):
            self.calls += 1
            if self.calls == 2:
                wake.pause("demo", True)
            return {"generation": "generation-1", "state": "idle"}

        def start(self, thread_id, claim):
            pytest.fail("paused coordinator was started")

    assert reconcile(wake, "demo", "tracker", Tracker(), Runtime(), now=100) == "canceled"


@pytest.mark.parametrize("failure", ["observe", "ready"])
def test_reconciler_recovers_pre_submission_check_failure(wake, failure):
    class Tracker:
        calls = 0

        def poll(self, cursor):
            return (
                {"next": 1, "events": [(1, "event")]} if not cursor else {"next": 1, "events": []}
            )

        def ready(self):
            self.calls += 1
            if failure == "ready" and self.calls == 2:
                raise OSError("temporary tracker failure")
            return ["offline"]

    class Runtime:
        calls = 0

        def observe(self, thread_id):
            self.calls += 1
            if failure == "observe" and self.calls == 2:
                raise OSError("temporary runtime failure")
            return {"generation": "generation-1", "state": "idle"}

        def start(self, thread_id, claim):
            return "turn-1"

    tracker, runtime = Tracker(), Runtime()
    with pytest.raises(OSError):
        reconcile(wake, "demo", "tracker", tracker, runtime, now=100)
    assert wake.status("demo")["claim"]["state"] == "canceled"
    assert reconcile(wake, "demo", "tracker", tracker, runtime, now=101) == "submitted"


def test_native_runtime_rechecks_pause_after_read(monkeypatch, tmp_path):
    from ai_sessions.desk.wake import WakeNotSubmitted
    from ai_sessions.harnesses import messaging_codex

    state = {"paused": False}

    class Client:
        def __init__(self, home):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def call(self, method, params):
            if method == "thread/loaded/list":
                return {"data": ["supervisor"], "nextCursor": None}
            if method == "thread/read":
                state["paused"] = True
                return {"thread": {"status": {"type": "idle"}}}
            pytest.fail("started after pause")

    monkeypatch.setattr(messaging_codex, "_generation", lambda home: "generation-1")
    runtime = CodexWakeRuntime(
        tmp_path, "generation-1", client_factory=Client, target_current=lambda: not state["paused"]
    )
    with pytest.raises(WakeNotSubmitted):
        runtime.start(
            "supervisor", {"token": "token", "generation": "generation-1", "ready": ["offline"]}
        )


def test_pause_cannot_complete_between_final_check_and_send(wake, monkeypatch, tmp_path):
    import threading

    from ai_sessions.harnesses import messaging_codex

    final_check = threading.Event()
    pause_started = threading.Event()
    release_send = threading.Event()
    events = []

    class Client:
        def __init__(self, home):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def call(self, method, params):
            if method == "thread/loaded/list":
                return {"data": ["supervisor"], "nextCursor": None}
            if method == "thread/read":
                return {"thread": {"status": {"type": "idle"}}}
            assert method == "turn/start"
            assert pause_started.wait(5)
            assert release_send.wait(5)
            events.append("send")
            return {"turn": {"id": "turn-1"}}

    checks = []

    def current():
        checks.append(True)
        if len(checks) == 2:
            final_check.set()
        return not wake.status("demo")["paused"]

    def pause():
        assert final_check.wait(5)
        pause_started.set()
        wake.pause("demo", True)
        events.append("paused")

    monkeypatch.setattr(messaging_codex, "_generation", lambda home: "generation-1")
    runtime = CodexWakeRuntime(
        tmp_path,
        "generation-1",
        client_factory=Client,
        target_current=current,
        dispatch_guard=lambda: wake.dispatch_guard("demo"),
    )
    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as executor:
        send = executor.submit(
            runtime.start,
            "supervisor",
            {"token": "token", "generation": "generation-1", "ready": ["offline"]},
        )
        paused = executor.submit(pause)
        assert pause_started.wait(5)
        assert not paused.done()
        release_send.set()
        assert send.result(timeout=5) == "turn-1"
        paused.result(timeout=5)
    assert events == ["send", "paused"]


def test_pause_uses_same_dispatch_lock_across_processes(wake):
    import subprocess
    import sys
    import threading

    script = (
        "import sys; from ai_sessions.desk.store import Store; "
        "from ai_sessions.desk.wake import WakeStore; "
        "wake = WakeStore(Store(sys.argv[1])); "
        "print('ready', flush=True); wake.pause('demo', True); print('paused', flush=True)"
    )
    with wake.dispatch_guard("demo"):
        process = subprocess.Popen(
            [sys.executable, "-c", script, str(wake.store.root)],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        try:
            ready = threading.Event()
            lines = []

            def read_ready():
                lines.append(process.stdout.readline().strip())
                ready.set()

            threading.Thread(target=read_ready, daemon=True).start()
            assert ready.wait(10) and lines == ["ready"]
            with pytest.raises(subprocess.TimeoutExpired):
                process.wait(timeout=0.5)
            assert not wake.status("demo")["paused"]
        except BaseException:
            process.terminate()
            process.wait(timeout=10)
            raise
    stdout, stderr = process.communicate(timeout=10)
    assert process.returncode == 0, stderr
    assert stdout.strip() == "paused"
    assert wake.status("demo")["paused"]


def test_coordinator_change_cannot_complete_between_final_check_and_send(
    wake, monkeypatch, tmp_path
):
    import threading

    from ai_sessions.harnesses import messaging_codex

    final_check = threading.Event()
    change_started = threading.Event()
    release_send = threading.Event()
    events = []
    snapshot = wake.store.get("demo")

    class Client:
        def __init__(self, home):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def call(self, method, params):
            if method == "thread/loaded/list":
                return {"data": ["supervisor"], "nextCursor": None}
            if method == "thread/read":
                return {"thread": {"status": {"type": "idle"}}}
            assert method == "turn/start"
            assert change_started.wait(5)
            assert release_send.wait(5)
            events.append("send")
            return {"turn": {"id": "turn-1"}}

    checks = []

    def current():
        checks.append(True)
        if len(checks) == 2:
            final_check.set()
        return not wake.status("demo")["paused"]

    def change():
        assert final_check.wait(5)
        change_started.set()
        wake.store.update_primary_source(
            "demo",
            snapshot["revision"],
            {"tool": "codex", "session_id": "new-supervisor", "storage": "fixture"},
        )
        events.append("changed")

    monkeypatch.setattr(messaging_codex, "_generation", lambda home: "generation-1")
    runtime = CodexWakeRuntime(
        tmp_path,
        "generation-1",
        client_factory=Client,
        target_current=current,
        dispatch_guard=lambda: wake.dispatch_guard("demo"),
    )
    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as executor:
        send = executor.submit(
            runtime.start,
            "supervisor",
            {"token": "token", "generation": "generation-1", "ready": ["offline"]},
        )
        changed = executor.submit(change)
        assert change_started.wait(5)
        try:
            with pytest.raises(concurrent.futures.TimeoutError):
                changed.result(timeout=0.3)
        finally:
            release_send.set()
        assert send.result(timeout=5) == "turn-1"
        changed.result(timeout=5)
    assert events == ["send", "changed"]


def test_observer_stop_during_reconciliation_prevents_a_wake(wake):
    import threading

    stop = threading.Event()

    class Tracker:
        def poll(self, cursor):
            return {"next": 1, "events": [(1, "completion-1")]}

        def ready(self):
            return ["offline"]

    class Runtime:
        calls = 0

        def observe(self, thread_id):
            self.calls += 1
            if self.calls == 2:
                stop.set()
            return {"generation": "generation-1", "state": "idle"}

        def start(self, thread_id, claim):
            pytest.fail("stopped observer started a turn")

    assert (
        reconcile(wake, "demo", "tracker", Tracker(), Runtime(), now=100, stop=stop) == "canceled"
    )


def test_reconciler_does_not_retry_ambiguous_runtime_failure(wake):
    class Tracker:
        def poll(self, cursor):
            return {"next": 1, "events": [(1, "completion-1")]}

        def ready(self):
            return ["offline"]

    class Runtime:
        starts = 0

        def observe(self, thread_id):
            return {"generation": "generation-1", "state": "idle"}

        def start(self, thread_id, claim):
            self.starts += 1
            raise TimeoutError()

    runtime = Runtime()
    assert reconcile(wake, "demo", "tracker", Tracker(), runtime, now=100) == "uncertain"
    assert reconcile(wake, "demo", "tracker", Tracker(), runtime, now=101) == "uncertain"
    assert runtime.starts == 1


def test_known_unsent_wake_can_retry_after_preflight_failure(wake):
    from ai_sessions.desk.wake import WakeNotSubmitted

    class Tracker:
        def poll(self, cursor):
            return (
                {"next": 1, "events": [(1, "event")]} if not cursor else {"next": 1, "events": []}
            )

        def ready(self):
            return ["offline"]

    class Runtime:
        starts = 0

        def observe(self, thread_id):
            return {"generation": "generation-1", "state": "idle"}

        def start(self, thread_id, claim):
            self.starts += 1
            if self.starts == 1:
                raise WakeNotSubmitted("became busy before submission")
            return "turn-1"

    runtime = Runtime()
    assert reconcile(wake, "demo", "tracker", Tracker(), runtime, now=100) == "canceled"
    assert wake.status("demo")["claim"]["state"] == "canceled"
    assert reconcile(wake, "demo", "tracker", Tracker(), runtime, now=101) == "submitted"
    assert runtime.starts == 2


def test_stop_after_reservation_cancels_only_the_unsent_wake(wake, monkeypatch):
    import threading

    stop = threading.Event()
    begin = wake.begin_submission

    def begin_then_stop(*args, **kwargs):
        result = begin(*args, **kwargs)
        stop.set()
        return result

    monkeypatch.setattr(wake, "begin_submission", begin_then_stop)

    class Tracker:
        def poll(self, cursor):
            return {"next": 1, "events": [(1, "event")]}

        def ready(self):
            return ["offline"]

    class Runtime:
        def observe(self, thread_id):
            return {"generation": "generation-1", "state": "idle"}

        def start(self, thread_id, claim):
            pytest.fail("stopped wake was submitted")

    assert reconcile(wake, "demo", "tracker", Tracker(), Runtime(), now=100, stop=stop) == "stopped"
    assert wake.status("demo")["claim"]["state"] == "canceled"


def test_uncertain_submission_is_reconciled_to_its_existing_turn(wake):
    class Runtime:
        def find_turn(self, thread_id, token):
            return "turn-confirmed"

        def acknowledged(self, thread_id, turn_id, token):
            return True

    wake.ingest("demo", "tracker", 1, "completion-1")
    claim = wake.claim("demo", "generation-1", ready=["offline"], busy=False, now=100)
    wake.begin_submission(
        "demo", claim["token"], "generation-1", ready=["offline"], busy=False, now=100
    )
    assert reconcile(wake, "demo", "tracker", None, Runtime(), now=101) == "submitted"
    assert wake.status("demo")["claim"]["turn_id"] == "turn-confirmed"
    assert reconcile(wake, "demo", "tracker", None, Runtime(), now=102) == "acknowledged"


def test_reconciler_rechecks_expiry_after_slow_tracker(wake):
    class Tracker:
        def poll(self, cursor):
            return {"next": 1, "events": [(1, "completion-1")]}

        def ready(self):
            return ["offline"]

    class Runtime:
        def observe(self, thread_id):
            return {"generation": "generation-1", "state": "idle"}

        def start(self, thread_id, claim):
            pytest.fail("expired wake was started")

    values = iter([100, 2001])
    assert (
        reconcile(wake, "demo", "tracker", Tracker(), Runtime(), now=lambda: next(values)) == "idle"
    )


def test_native_runtime_checks_generation_idle_and_agent_acknowledgment(monkeypatch, tmp_path):
    from ai_sessions.harnesses import messaging_codex

    class Client:
        def __init__(self, home):
            self.home = home

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def call(self, method, params):
            if method == "thread/loaded/list":
                return {"data": ["supervisor"], "nextCursor": None}
            if method == "thread/read":
                return {"thread": {"status": {"type": "idle"}}}
            if method == "turn/start":
                assert params["threadId"] == "supervisor"
                return {"turn": {"id": "turn-1"}}
            if method == "thread/turns/list":
                return {
                    "data": [
                        {
                            "id": "turn-1",
                            "status": "completed",
                            "items": [
                                {
                                    "type": "userMessage",
                                    "content": [{"text": "DESK_WAKE_ACK:token"}],
                                },
                                {"type": "agentMessage", "text": "DESK_WAKE_ACK:token"},
                            ],
                        }
                    ]
                }
            raise AssertionError(method)

    monkeypatch.setattr(messaging_codex, "_generation", lambda home: "generation-1")
    runtime = CodexWakeRuntime(tmp_path, "generation-1", client_factory=Client)
    assert runtime.observe("supervisor") == {"state": "idle", "generation": "generation-1"}
    claim = {"token": "token", "generation": "generation-1", "ready": ["offline"]}
    assert runtime.start("supervisor", claim) == "turn-1"
    assert runtime.acknowledged("supervisor", "turn-1", "token")
    assert not runtime.acknowledged("supervisor", "turn-1", "other")
    assert runtime.terminal_status("supervisor", "turn-1") == "completed"
    assert runtime.terminal_status("supervisor", "another-turn") is None
    assert runtime.find_turn("supervisor", "token") == "turn-1"


@pytest.mark.parametrize("failure", ["connect", "busy", "preflight", "submission"])
def test_native_runtime_distinguishes_unsent_preflight_from_ambiguous_submission(
    monkeypatch, tmp_path, failure
):
    from ai_sessions.desk.wake import WakeNotSubmitted
    from ai_sessions.harnesses import messaging_codex

    class Client:
        def __init__(self, home):
            pass

        def __enter__(self):
            if failure == "connect":
                raise TimeoutError()
            return self

        def __exit__(self, *args):
            pass

        def call(self, method, params):
            if method == "thread/loaded/list":
                return {"data": ["supervisor"], "nextCursor": None}
            if method == "thread/read":
                if failure == "preflight":
                    raise TimeoutError()
                return {"thread": {"status": {"type": "busy" if failure == "busy" else "idle"}}}
            assert method == "turn/start"
            raise TimeoutError()

    monkeypatch.setattr(messaging_codex, "_generation", lambda home: "generation-1")
    runtime = CodexWakeRuntime(tmp_path, "generation-1", client_factory=Client)
    claim = {"token": "token", "generation": "generation-1", "ready": ["offline"]}
    with pytest.raises(TimeoutError if failure == "submission" else WakeNotSubmitted):
        runtime.start("supervisor", claim)


def test_connection_cleanup_failure_after_start_stays_uncertain(wake, monkeypatch, tmp_path):
    from ai_sessions.harnesses import messaging_codex

    class Tracker:
        def poll(self, cursor):
            return {"next": 1, "events": [(1, "event")]}

        def ready(self):
            return ["offline"]

    class Client:
        def __init__(self, home):
            self.started = False

        def __enter__(self):
            return self

        def __exit__(self, *args):
            if self.started:
                raise OSError("fixture")

        def call(self, method, params):
            if method == "thread/loaded/list":
                return {"data": ["supervisor"], "nextCursor": None}
            if method == "thread/read":
                return {"thread": {"status": {"type": "idle"}}}
            assert method == "turn/start"
            self.started = True
            return {"turn": {"id": "turn-1"}}

    monkeypatch.setattr(messaging_codex, "_generation", lambda home: "generation-1")
    runtime = CodexWakeRuntime(tmp_path, "generation-1", client_factory=Client)
    assert reconcile(wake, "demo", "tracker", Tracker(), runtime, now=100) == "uncertain"
    assert wake.status("demo")["claim"]["state"] == "uncertain"


def test_cuebook_tracker_filters_changes_and_pages_ready_steps():
    paths = []

    def get(path, params):
        paths.append((path, params))
        if path.endswith("/events"):
            return {
                "next": 4,
                "events": [
                    {"seq": 2, "type": "node.written", "id": "team/completion"},
                    {"seq": 3, "type": "key.issued"},
                    {"seq": 4, "type": "due", "id": "other/schedule"},
                ],
            }
        if not params:
            return {
                "steps": [
                    {"depth": 0, "state": "ready", "version": {"id": "plan"}},
                    {"depth": 1, "state": "ready", "version": {"id": "work/a"}},
                ],
                "next": "cursor",
            }
        return {
            "steps": [
                {"depth": 1, "state": "waiting", "version": {"id": "work/b"}},
                {"depth": 1, "state": "ready", "version": {"id": "work/c"}},
            ]
        }

    tracker = CuebookTracker(get, "space", "plan", event_prefixes=["team/"], eligible=["work/a"])
    assert tracker.poll(1) == {"next": 4, "events": [(2, "2")]}
    assert tracker.ready() == ["work/a"]
    assert len(paths) == 3


def test_cuebook_http_requires_https_and_bounds_response():
    with pytest.raises(ValueError, match="HTTPS"):
        CuebookHTTP("http://example.com", lambda: "fixture")

    class Response:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def read(self, limit):
            return b'{"events":[],"next":0}'

    class Opener:
        def open(self, request, timeout):
            assert request.full_url == "https://cue.example/v1/spaces/s/events?after=0"
            assert timeout == 5
            return Response()

    client = CuebookHTTP("https://cue.example", lambda: "fixture", opener=Opener())
    assert client.get("/v1/spaces/s/events", {"after": 0}) == {"events": [], "next": 0}
    with pytest.raises(ValueError, match="path"):
        client.get("//other.example/steal", {})


def test_cuebook_truncated_plan_does_not_certify_readiness():
    def get(path, params):
        return {
            "steps": [
                {"depth": 1, "state": "ready", "version": {"id": "work/a"}, "truncated": True}
            ]
        }

    tracker = CuebookTracker(get, "space", "plan", event_prefixes=["team/"], eligible=["work/a"])
    with pytest.raises(ValueError, match="truncated"):
        tracker.ready()


def test_unconfigured_observer_never_connects_to_tracker(wake, monkeypatch):
    import ai_sessions.desk.wake as module

    monkeypatch.setattr(module, "CuebookHTTP", lambda *args, **kwargs: pytest.fail("network"))
    assert run_configured(wake.store, "demo", now=100) == "unconfigured"


def test_configured_observer_constructs_adapters_without_storing_credential(wake, monkeypatch):
    import ai_sessions.desk.wake as module
    from ai_sessions.references import native_key

    tracker = {
        "url": "https://cue.example",
        "space": "s",
        "plan": "p",
        "prefixes": ["team/"],
        "eligible": ["work/a"],
        "vault_name": "CUEBOOK_TEST",
    }
    wake.configure(
        "demo",
        "supervisor",
        "generation-1",
        expires_at=2000,
        home=native_key("codex", "supervisor").home,
        tracker=tracker,
    )
    observed = []
    monkeypatch.setattr(
        module, "CuebookHTTP", lambda url, provider: type("HTTP", (), {"get": lambda *args: None})()
    )
    monkeypatch.setattr(
        module, "reconcile", lambda *args, **kwargs: observed.append(args) or "idle"
    )
    assert run_configured(wake.store, "demo", now=100) == "idle"
    assert observed[0][2] == "cuebook:s:p"
    assert "fixture-secret" not in str(wake.status("demo"))


def test_configured_dispatch_rechecks_pause_after_coordinator_changes_and_returns(
    wake, monkeypatch
):
    import ai_sessions.desk.wake as module
    from ai_sessions.references import native_key

    tracker = {
        "url": "https://cue.example",
        "space": "s",
        "plan": "p",
        "prefixes": ["team/"],
        "eligible": ["work/a"],
        "vault_name": "CUEBOOK_TEST",
    }
    wake.configure(
        "demo",
        "supervisor",
        "generation-1",
        expires_at=2000,
        home=native_key("codex", "supervisor").home,
        tracker=tracker,
    )

    def change_during_reconcile(worker, name, source, adapter, runtime, **kwargs):
        assert runtime.target_current()
        initial = wake.store.get(name)
        original = initial["sources"][0]
        wake.store.update_primary_source(
            name,
            initial["revision"],
            {"tool": "codex", "session_id": "other", "storage": "other.jsonl"},
        )
        changed = wake.store.get(name)
        wake.store.update_primary_source(name, changed["revision"], original)
        assert not runtime.target_current()
        return "canceled"

    monkeypatch.setattr(module, "reconcile", change_during_reconcile)
    assert run_configured(wake.store, "demo", now=100) == "canceled"
    assert run_configured(wake.store, "demo", now=100) == "coordinator_changed"


@pytest.mark.parametrize("state", ["uncertain", "submitted"])
def test_inflight_wake_can_still_reconcile_after_coordinator_changes(wake, monkeypatch, state):
    import ai_sessions.desk.wake as module
    from ai_sessions.references import native_key

    tracker = {
        "url": "https://cue.example",
        "space": "s",
        "plan": "p",
        "prefixes": ["team/"],
        "eligible": ["work/a"],
        "vault_name": "CUEBOOK_TEST",
    }
    wake.configure(
        "demo",
        "supervisor",
        "generation-1",
        expires_at=2000,
        home=native_key("codex", "supervisor").home,
        tracker=tracker,
    )
    wake.ingest("demo", "tracker", 1, "event")
    claim = wake.claim("demo", "generation-1", ready=["work/a"], busy=False, now=100)
    wake.begin_submission(
        "demo", claim["token"], "generation-1", ready=["work/a"], busy=False, now=100
    )
    if state == "submitted":
        wake.record_started("demo", claim["token"], "turn-1")
    current = wake.store.get("demo")
    wake.store.update_primary_source(
        "demo",
        current["revision"],
        {"tool": "codex", "session_id": "other", "storage": "other.jsonl"},
    )
    assert wake.status("demo")["paused"]
    assert wake.status("demo")["claim"]["state"] == state

    def check(worker, name, source, adapter, runtime, **kwargs):
        assert not runtime.target_current()
        return state

    monkeypatch.setattr(module, "reconcile", check)
    assert run_configured(wake.store, "demo", now=101) == state


def test_configured_wake_refuses_changed_supervisor(wake, monkeypatch):
    import ai_sessions.desk.wake as module

    tracker = {
        "url": "https://cue.example",
        "space": "s",
        "plan": "p",
        "prefixes": ["team/"],
        "eligible": ["work/a"],
        "vault_name": "CUEBOOK_TEST",
    }
    wake.configure(
        "demo", "supervisor", "generation-1", expires_at=2000, home="home", tracker=tracker
    )
    original = wake.store.get("demo")
    original["sources"][0]["session_id"] = "different-supervisor"
    monkeypatch.setattr(wake.store, "get", lambda name: original)
    monkeypatch.setattr(module, "CuebookHTTP", lambda *args: pytest.fail("tracker contacted"))
    assert run_configured(wake.store, "demo", now=100) == "coordinator_changed"


def test_first_configuration_sets_baseline_without_replaying_history(wake):
    tracker = {
        "url": "https://cue.example",
        "space": "s",
        "plan": "p",
        "prefixes": ["team/"],
        "eligible": ["work/a"],
        "vault_name": "CUEBOOK_TEST",
    }
    wake.configure(
        "demo",
        "supervisor",
        "generation-1",
        expires_at=2000,
        home="home",
        tracker=tracker,
        baseline=37,
    )
    assert wake.cursor("demo", "cuebook:s:p") == 37
    wake.configure(
        "demo",
        "supervisor",
        "generation-1",
        expires_at=2000,
        home="home",
        tracker=tracker,
        baseline=45,
    )
    assert wake.cursor("demo", "cuebook:s:p") == 37


def test_cli_configures_exact_coordinator_and_uses_latest_baseline(wake, monkeypatch, capsys):
    from ai_sessions.desk import wake_cli
    from ai_sessions.harnesses import messaging_codex

    class HTTP:
        def __init__(self, url, provider):
            pass

        def get(self, path, params):
            if path.endswith("/events"):
                assert params["after"] == "latest"
                return {"next": 37, "events": []}
            return {"steps": []}

    class Runtime:
        def __init__(self, home, generation):
            pass

        def observe(self, thread_id):
            assert thread_id == "supervisor"
            return {"state": "idle"}

    monkeypatch.setattr(wake_cli, "CuebookHTTP", HTTP)
    monkeypatch.setattr("ai_sessions.desk.wake.CodexWakeRuntime", Runtime)
    monkeypatch.setattr(messaging_codex, "_generation", lambda home: "generation-1")
    started = []
    result = wake_cli.main(
        [
            "configure",
            "demo",
            "--url",
            "https://cue.example",
            "--space",
            "s",
            "--plan",
            "p",
            "--event-prefix",
            "team/",
            "--task",
            "work/a",
            "--vault-name",
            "CUEBOOK_TEST",
        ],
        store=wake.store,
        start_observer=lambda store, name: started.append(name),
    )
    assert result == 0
    assert started == ["demo"]
    assert wake.cursor("demo", "cuebook:s:p") == 37
    assert wake.status("demo")["thread_id"] == "supervisor"
    assert "enabled" in capsys.readouterr().out


def test_cli_rejects_coordinator_change_during_tracker_preflight(wake, monkeypatch, capsys):
    from ai_sessions.desk import wake_cli
    from ai_sessions.harnesses import messaging_codex

    class HTTP:
        def __init__(self, url, provider):
            pass

        def get(self, path, params):
            if path.endswith("/events"):
                initial = wake.store.get("demo")
                wake.store.update_primary_source(
                    "demo",
                    initial["revision"],
                    {"tool": "codex", "session_id": "other", "storage": "other.jsonl"},
                )
                changed = wake.store.get("demo")
                wake.store.update_primary_source("demo", changed["revision"], initial["sources"][0])
                return {"next": 37, "events": []}
            return {"steps": []}

    class Runtime:
        def __init__(self, home, generation):
            pass

        def observe(self, thread_id):
            return {"state": "idle"}

    monkeypatch.setattr(wake_cli, "CuebookHTTP", HTTP)
    monkeypatch.setattr("ai_sessions.desk.wake.CodexWakeRuntime", Runtime)
    monkeypatch.setattr(messaging_codex, "_generation", lambda home: "generation-1")
    started = []
    result = wake_cli.main(
        [
            "configure",
            "demo",
            "--url",
            "https://cue.example",
            "--space",
            "s",
            "--plan",
            "p",
            "--event-prefix",
            "team/",
            "--task",
            "work/a",
            "--vault-name",
            "CUEBOOK_TEST",
        ],
        store=wake.store,
        start_observer=lambda store, name: started.append(name),
    )
    assert result != 0
    assert not started
    assert wake.status("demo")["coordinator_changed"]
    assert "coordinator changed during wake setup" in capsys.readouterr().err
