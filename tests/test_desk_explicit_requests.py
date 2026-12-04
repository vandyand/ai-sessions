import concurrent.futures

import pytest

from ai_sessions.desk.requests import RequestConflict, RequestStore
from ai_sessions.desk.store import Store


@pytest.fixture
def requests(tmp_path):
    store = Store(tmp_path)
    store.create(
        "demo",
        [
            {
                "tool": "codex",
                "session_id": "supervisor",
                "storage": "demo.jsonl",
                "role": "supervisor",
            }
        ],
        "demo",
    )
    return RequestStore(store)


def request(**changes):
    return {
        "kind": "approval",
        "task": "capstone",
        "question": "Approve the proposed run?",
        "context": "The previous run timed out.",
        "rationale": "The budget exceeds the delegated limit.",
        "recommendation": "Defer until the targeted replay finishes.",
        "recommendation_reason": "The replay can resolve the uncertainty first.",
        "continues": "Offline work continues.",
        "scope": "One additional capstone run",
        "limit": "One hour",
        "evidence": ["run report"],
        **changes,
    }


ACTOR = {"tool": "codex", "session_id": "supervisor"}


def test_legacy_source_rejects_same_session_id_from_another_home(requests, tmp_path):
    from ai_sessions.references import native_key

    wrong_actor = {**ACTOR, "home": str(tmp_path / "other-home")}
    with pytest.raises(ValueError, match="designated coordinator"):
        requests.open("demo", "wrong", wrong_actor, request(), "op-wrong")
    correct_actor = {**ACTOR, "home": native_key("codex", "supervisor").home}
    result = requests.open("demo", "right", correct_actor, request(), "op-right")
    assert result["actor"] == correct_actor


@pytest.mark.parametrize("bind_first", [True, False])
@pytest.mark.parametrize("same_home", [True, False])
def test_alert_recipient_identity_includes_home(tmp_path, bind_first, same_home):
    import json

    source_home = str(tmp_path / "source-home")
    desk_home = source_home if same_home else str(tmp_path / "desk-home")
    store = Store(tmp_path / "store")
    store.create(
        "demo",
        [{"tool": "codex", "session_id": "shared-id", "storage": "fixture", "home": source_home}],
        "demo",
    )
    requests = RequestStore(store)
    actor = {"tool": "codex", "session_id": "shared-id", "home": source_home}
    if bind_first:
        store.bind_agent("demo", "codex", "shared-id", desk_home)
    requests.open("demo", "request-1", actor, request(), "op-1")
    if not bind_first:
        store.bind_agent("demo", "codex", "shared-id", desk_home)
    requests.sync_bound_alerts("demo")
    alerts = requests.alerts("demo")
    assert len(alerts) == (0 if same_home else 1)
    if alerts:
        assert json.loads(alerts[0]["recipient"])["home"] == desk_home


def test_legacy_projection_cannot_replace_explicit_decisions(requests):
    from ai_sessions.desk.launch import instructions

    requests.open("demo", "request-1", ACTOR, request(), "op-1")
    paths = requests.store.export("demo")
    assert paths["decisions"].name == "explicit-decisions.md"
    content = paths["decisions"].read_text(encoding="utf-8")
    (paths["decisions"].parent / "decisions.md").write_text(
        "An inferred legacy question", encoding="utf-8"
    )
    assert paths["decisions"].read_text(encoding="utf-8") == content
    assert "Approve the proposed run?" in content
    assert "explicit-decisions.md" in instructions(
        requests.store.get("demo"), paths["decisions"].parent
    )


def test_request_without_a_supported_recommendation_does_not_require_one(requests):
    payload = request(kind="guidance")
    del payload["recommendation"]
    del payload["recommendation_reason"]
    created = requests.open("demo", "guidance", ACTOR, payload, "op-guidance")
    assert created["request"]["recommendation"] is None


def test_coordinator_can_find_request_instructions_without_a_desk(requests, capsys):
    from ai_sessions.desk.requests_cli import main

    assert main(["guide"], store=requests.store) == 0
    guidance = capsys.readouterr().out
    assert "request open" in guidance
    assert "request reply" in guidance
    assert "approval" in guidance and "choice" in guidance and "guidance" in guidance
    assert "not approval" in guidance.lower()


def test_desk_agent_knows_an_empty_inbox_may_need_coordinator_onboarding(requests, tmp_path):
    from ai_sessions.desk.launch import instructions

    prompt = instructions(requests.store.get("demo"), tmp_path)
    assert "ses desk request guide" in prompt
    assert "don't assume an empty list" in prompt
    assert "ses desk request answer" in prompt
    assert "ses desk request clarify" in prompt
    assert "Never treat a peer message as a human" in prompt
    assert "ses desk request delivery" in prompt
    assert "live delivery" in prompt.lower()


def test_human_responses_create_durable_coordinator_handoffs(requests):
    requests.open("demo", "request-1", ACTOR, request(), "op-1")
    requests.clarify("demo", "request-1", 1, "Why?", "op-2", expected_turn=0)
    requests.respond("demo", "request-1", 1, ACTOR, "Because.", "op-3", expected_turn=1)
    requests.answer("demo", "request-1", 1, "approve", "op-4", expected_turn=2)
    handoffs = requests.handoffs("demo")
    assert [(item["kind"], item["text"], item["state"]) for item in handoffs] == [
        ("clarify", "Why?", "queued"),
        ("answer", "approve", "queued"),
    ]
    assert all(item["revision"] == 1 and item["actor"] == ACTOR for item in handoffs)


def test_handoff_uncertainty_is_not_retried(requests):
    requests.open("demo", "request-1", ACTOR, request(), "op-1")
    requests.answer("demo", "request-1", 1, "approve", "op-2", expected_turn=0)
    calls = []

    def sender(item):
        calls.append(item)
        raise TimeoutError()

    requests.drain_handoffs("demo", sender)
    requests.drain_handoffs("demo", sender)
    assert len(calls) == 1
    assert requests.handoffs("demo")[0]["state"] == "uncertain"


def test_concurrent_outbox_drains_submit_a_handoff_once(requests):
    import threading

    requests.open("demo", "request-1", ACTOR, request(), "op-1")
    requests.clarify("demo", "request-1", 1, "Why?", "op-2", expected_turn=0)
    entered, release = threading.Event(), threading.Event()
    calls = []

    def sender(item):
        calls.append(item["operation_id"])
        entered.set()
        release.wait(15)
        return "submitted"

    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as executor:
        first = executor.submit(requests.drain_handoffs, "demo", sender)
        assert entered.wait(10)
        second = executor.submit(requests.drain_handoffs, "demo", sender)
        try:
            second.result(timeout=10)
            assert calls == ["op-2"]
        finally:
            release.set()
        first.result(timeout=10)
    assert requests.handoffs("demo")[0]["state"] == "submitted"


def test_delivery_command_exposes_response_state(requests, capsys):
    import json

    from ai_sessions.desk.requests_cli import main

    requests.open("demo", "request-1", ACTOR, request(), "op-1")
    requests.answer("demo", "request-1", 1, "approve", "op-2", expected_turn=0)
    assert main(["delivery", "demo"], store=requests.store) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["handoffs"][0]["state"] == "queued"
    assert result["handoffs"][0]["request_id"] == "request-1"


def test_saved_response_warns_when_observer_is_stopped(requests, monkeypatch, capsys):
    from ai_sessions.desk import requests_cli, runtime

    requests.open("demo", "request-1", ACTOR, request(), "op-1")
    monkeypatch.setattr(runtime, "status", lambda store, name: {"state": "stopped"})
    assert (
        requests_cli.main(
            ["clarify", "demo", "request-1", "--revision", "1", "--turn", "0", "--text", "Why?"],
            store=requests.store,
        )
        == 0
    )
    warning = capsys.readouterr().err.lower()
    assert "saved" in warning
    assert "delivery worker" in warning
    assert requests.handoffs("demo")[0]["state"] == "queued"


def test_saved_response_has_no_stopped_warning_when_observer_runs(requests, monkeypatch, capsys):
    from ai_sessions.desk import requests_cli, runtime

    requests.open("demo", "request-1", ACTOR, request(), "op-1")
    monkeypatch.setattr(runtime, "outbox_available", lambda store, name: True)
    assert (
        requests_cli.main(
            ["clarify", "demo", "request-1", "--revision", "1", "--turn", "0", "--text", "Why?"],
            store=requests.store,
        )
        == 0
    )
    assert not capsys.readouterr().err


@pytest.mark.parametrize(
    ("action", "text", "state"),
    [("answer", "approve", "answered"), ("clarify", "Why now?", "waiting_coordinator")],
)
def test_desk_conversation_can_record_human_response(requests, capsys, action, text, state):
    import json

    from ai_sessions.desk.requests_cli import main

    requests.open("demo", "request-1", ACTOR, request(), "op-1")
    command = [
        action,
        "demo",
        "request-1",
        "--revision",
        "1",
        "--turn",
        "0",
        "--text",
        text,
        "--operation",
        "response-1",
    ]
    assert main(command, store=requests.store) == 0
    assert json.loads(capsys.readouterr().out)["state"] == state
    assert main(command, store=requests.store) == 0
    capsys.readouterr()
    assert len(requests.handoffs("demo")) == 1
    assert requests.handoffs("demo")[0]["kind"] == action
    assert main(command[:-1] + ["different-operation"], store=requests.store) == 2
    assert len(requests.handoffs("demo")) == 1


def test_briefing_answer_is_queued_then_sent_to_exact_coordinator(requests, monkeypatch):
    from ai_sessions.desk import notifications, view
    from ai_sessions.messaging import cli as messaging
    from ai_sessions.references import native_key

    receiver = {**ACTOR, "home": native_key("codex", "supervisor").home, "generation": "g"}
    row = requests.open("demo", "request-1", ACTOR, request(), "op-1")
    view.submit_request_response(requests.store, "demo", row, "answer", "approve")
    monkeypatch.setattr(messaging, "reachable", lambda **kwargs: [receiver])
    calls = []
    monkeypatch.setattr(
        messaging, "deliver", lambda *args: calls.append(args) or {"status": "accepted"}
    )
    notifications.drain(requests.store, "demo")
    assert len(calls) == 1 and calls[0][0] == receiver
    assert "human answer: approve" in calls[0][1]
    assert requests.handoffs("demo")[0]["state"] == "submitted"


def test_briefing_accepts_choice_number_and_normalizes_approval(requests):
    from ai_sessions.desk import view

    options = [
        {"label": "Friday", "consequence": "Earlier delivery"},
        {"label": "Monday", "consequence": "More preparation"},
    ]
    choice = requests.open("demo", "choice", ACTOR, request(kind="choice", options=options), "op-1")
    result = view.submit_request_response(requests.store, "demo", choice, "answer", "2")
    assert result["answer"] == "Monday"
    approval = requests.open("demo", "approval", ACTOR, request(), "op-2")
    result = view.submit_request_response(requests.store, "demo", approval, "answer", " Approve ")
    assert result["answer"] == "approve"


def test_handoff_is_canceled_if_supervisor_changes_before_delivery(requests):
    requests.open("demo", "request-1", ACTOR, request(), "op-1")
    requests.answer("demo", "request-1", 1, "approve", "op-2", expected_turn=0)
    snapshot = requests.store.get("demo")
    requests.store.update_primary_source(
        "demo",
        snapshot["revision"],
        {"tool": "codex", "session_id": "other", "storage": "other.jsonl"},
    )
    requests.drain_handoffs(
        "demo", lambda event: pytest.fail("old coordinator was sent a response")
    )
    assert requests.handoffs("demo")[0]["state"] == "canceled"


def test_offline_handoff_for_previous_coordinator_is_canceled(requests):
    requests.open("demo", "request-1", ACTOR, request(), "op-1")
    requests.answer("demo", "request-1", 1, "approve", "op-2", expected_turn=0)
    snapshot = requests.store.get("demo")
    requests.store.update_primary_source(
        "demo",
        snapshot["revision"],
        {"tool": "codex", "session_id": "other", "storage": "other.jsonl"},
    )
    requests.drain_handoffs(
        "demo", lambda event: pytest.fail("sent old handoff"), available=lambda event: False
    )
    assert requests.handoffs("demo")[0]["state"] == "canceled"


def test_old_coordinator_request_is_not_actionable_after_supervisor_changes(requests):
    from ai_sessions.desk.view import State, render

    requests.open("demo", "request-1", ACTOR, request(), "op-1")
    snapshot = requests.store.get("demo")
    requests.store.update_primary_source(
        "demo",
        snapshot["revision"],
        {"tool": "codex", "session_id": "other", "storage": "other.jsonl"},
    )
    with pytest.raises(ValueError, match="coordinator"):
        requests.answer("demo", "request-1", 1, "approve", "op-2", expected_turn=0)
    assert not requests.actionable("demo")
    assert not requests.handoffs("demo")
    frame = "\n".join(render(requests.store.get("demo"), State(tab=3), 100, 30).lines)
    assert "previous coordinator" in frame.lower()
    history = "\n".join(
        render(requests.store.get("demo"), State(tab=3, history=True), 100, 30).lines
    )
    assert "coordinator changed" in history.lower()
    assert "a Answer" not in history and "c Clarify" not in history
    exported = requests.store.export("demo")["decisions"].read_text(encoding="utf-8")
    assert "coordinator changed" in exported.lower()
    assert "Waiting for you" not in exported


def test_returning_to_previous_coordinator_requires_explicit_request_review(requests):
    requests.store.bind_agent("demo", "codex", "desk", "fiction-home")
    requests.open("demo", "request-1", ACTOR, request(), "op-1")
    initial = requests.store.get("demo")
    original_source = initial["sources"][0]
    requests.store.update_primary_source(
        "demo",
        initial["revision"],
        {"tool": "codex", "session_id": "other", "storage": "other.jsonl"},
    )
    changed = requests.store.get("demo")
    requests.store.update_primary_source("demo", changed["revision"], original_source)
    assert not requests.actionable("demo")
    requests.sync_bound_alerts("demo")
    assert [alert["state"] for alert in requests.alerts("demo")] == ["canceled"]
    with pytest.raises(ValueError, match="review"):
        requests.answer("demo", "request-1", 1, "approve", "op-2", expected_turn=0)
    revised = requests.revise("demo", "request-1", 1, ACTOR, request(), "op-3", expected_turn=0)
    assert revised["revision"] == 2
    assert requests.actionable("demo")[0]["revision"] == 2


def test_queued_answer_stays_canceled_if_coordinator_changes_and_returns(requests):
    requests.open("demo", "request-1", ACTOR, request(), "op-1")
    requests.answer("demo", "request-1", 1, "approve", "op-2", expected_turn=0)
    initial = requests.store.get("demo")
    original_source = initial["sources"][0]
    requests.store.update_primary_source(
        "demo",
        initial["revision"],
        {"tool": "codex", "session_id": "other", "storage": "other.jsonl"},
    )
    changed = requests.store.get("demo")
    requests.store.update_primary_source("demo", changed["revision"], original_source)
    assert requests.handoffs("demo")[0]["state"] == "canceled"
    requests.drain_handoffs("demo", lambda event: pytest.fail("sent stale answer"))


def test_unsent_inflight_answer_cannot_revive_after_coordinator_changes(requests):
    requests.open("demo", "request-1", ACTOR, request(), "op-1")
    requests.answer("demo", "request-1", 1, "approve", "op-2", expected_turn=0)

    def interrupted_send(event):
        initial = requests.store.get("demo")
        original_source = initial["sources"][0]
        requests.store.update_primary_source(
            "demo",
            initial["revision"],
            {"tool": "codex", "session_id": "other", "storage": "other.jsonl"},
        )
        changed = requests.store.get("demo")
        requests.store.update_primary_source("demo", changed["revision"], original_source)
        return "not_submitted"

    requests.drain_handoffs("demo", interrupted_send)
    assert requests.handoffs("demo")[0]["state"] == "canceled"
    requests.drain_handoffs("demo", lambda event: pytest.fail("sent stale answer"))


@pytest.mark.parametrize("send_result", ["uncertain", "submitted"])
def test_inflight_answer_keeps_actual_delivery_status_after_coordinator_changes(
    requests, send_result
):
    requests.open("demo", "request-1", ACTOR, request(), "op-1")
    requests.answer("demo", "request-1", 1, "approve", "op-2", expected_turn=0)

    def interrupted_send(event):
        snapshot = requests.store.get("demo")
        requests.store.update_primary_source(
            "demo",
            snapshot["revision"],
            {"tool": "codex", "session_id": "other", "storage": "other.jsonl"},
        )
        return send_result

    requests.drain_handoffs("demo", interrupted_send)
    handoff = requests.handoffs("demo")[0]
    assert handoff["state"] == send_result
    assert handoff["invalidated"]
    requests.drain_handoffs("demo", lambda event: pytest.fail("retried in-flight answer"))


@pytest.mark.parametrize("send_result", ["uncertain", "submitted"])
def test_delivery_history_marks_a_changed_coordinator_even_if_original_returns(
    requests, send_result
):
    from ai_sessions.desk.view import State, render

    requests.open("demo", "request-1", ACTOR, request(), "op-1")
    requests.clarify("demo", "request-1", 1, "Why?", "op-2", expected_turn=0)
    requests.drain_handoffs("demo", lambda event: send_result)
    initial = requests.store.get("demo")
    original = initial["sources"][0]
    requests.store.update_primary_source(
        "demo",
        initial["revision"],
        {"tool": "codex", "session_id": "other", "storage": "other.jsonl"},
    )
    changed = requests.store.get("demo")
    requests.store.update_primary_source("demo", changed["revision"], original)
    snapshot = requests.store.get("demo")
    assert snapshot["response_delivery"]["request-1"] == send_result + "_invalidated"
    frame = "\n".join(render(snapshot, State(tab=3, history=True), 100, 40).lines)
    assert "coordinator changed" in frame.lower()
    assert "verify" in frame.lower()


def test_new_coordinator_cannot_reply_to_clarification_before_review(requests):
    requests.open("demo", "request-1", ACTOR, request(), "op-1")
    requests.clarify("demo", "request-1", 1, "Why?", "op-2", expected_turn=0)
    snapshot = requests.store.get("demo")
    requests.store.update_primary_source(
        "demo",
        snapshot["revision"],
        {"tool": "codex", "session_id": "other", "storage": "other.jsonl"},
    )
    new_actor = {"tool": "codex", "session_id": "other"}
    with pytest.raises(ValueError, match="review"):
        requests.respond("demo", "request-1", 1, new_actor, "Because.", "op-3", expected_turn=1)
    revised = requests.revise("demo", "request-1", 1, new_actor, request(), "op-4", expected_turn=1)
    assert revised["revision"] == 2 and revised["actor"] == new_actor


def test_same_coordinator_metadata_update_does_not_invalidate_request(requests):
    requests.open("demo", "request-1", ACTOR, request(), "op-1")
    snapshot = requests.store.get("demo")
    requests.store.update_primary_source(
        "demo",
        snapshot["revision"],
        {"tool": "codex", "session_id": "supervisor", "storage": "new-location.jsonl"},
    )
    assert len(requests.actionable("demo")) == 1
    assert (
        requests.answer("demo", "request-1", 1, "approve", "op-2", expected_turn=0)["state"]
        == "answered"
    )


def test_answer_racing_coordinator_change_has_no_stale_winner(requests):
    import threading

    from ai_sessions.desk.store import ConflictError

    requests.open("demo", "request-1", ACTOR, request(), "op-1")
    revision = requests.store.get("demo")["revision"]
    start = threading.Barrier(2)

    def answer():
        start.wait()
        try:
            requests.answer("demo", "request-1", 1, "approve", "op-2", expected_turn=0)
            return "answered"
        except ValueError:
            return "stale"

    def change():
        start.wait()
        try:
            requests.store.update_primary_source(
                "demo",
                revision,
                {"tool": "codex", "session_id": "other", "storage": "other.jsonl"},
            )
            return "changed"
        except ConflictError:
            return "conflict"

    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as executor:
        answer_future = executor.submit(answer)
        change_future = executor.submit(change)
        outcomes = (answer_future.result(), change_future.result())
    assert outcomes in {("answered", "conflict"), ("stale", "changed")}


def test_alert_for_previous_coordinator_is_canceled(requests, monkeypatch):
    from ai_sessions.desk import notifications
    from ai_sessions.messaging import cli as messaging

    receiver = {"tool": "codex", "session_id": "desk", "home": "fiction-home", "generation": "g"}
    requests.store.bind_agent("demo", "codex", "desk", "fiction-home")
    requests.open("demo", "request-1", ACTOR, request(), "op-1")
    snapshot = requests.store.get("demo")
    requests.store.update_primary_source(
        "demo",
        snapshot["revision"],
        {"tool": "codex", "session_id": "other", "storage": "other.jsonl"},
    )
    monkeypatch.setattr(messaging, "reachable", lambda **kwargs: [receiver])
    monkeypatch.setattr(messaging, "deliver", lambda *args: pytest.fail("sent old request alert"))
    notifications.drain(requests.store, "demo")
    assert requests.alerts("demo")[0]["state"] == "canceled"


def test_offline_alert_for_previous_coordinator_is_canceled(requests, monkeypatch):
    from ai_sessions.desk import notifications
    from ai_sessions.messaging import cli as messaging

    requests.store.bind_agent("demo", "codex", "desk", "fiction-home")
    requests.open("demo", "request-1", ACTOR, request(), "op-1")
    snapshot = requests.store.get("demo")
    requests.store.update_primary_source(
        "demo",
        snapshot["revision"],
        {"tool": "codex", "session_id": "other", "storage": "other.jsonl"},
    )
    monkeypatch.setattr(messaging, "reachable", lambda **kwargs: [])
    notifications.drain(requests.store, "demo")
    assert requests.alerts("demo")[0]["state"] == "canceled"


def test_handoff_unavailable_stays_queued_and_obsolete_is_canceled(requests):
    requests.open("demo", "request-1", ACTOR, request(), "op-1")
    requests.clarify("demo", "request-1", 1, "Why?", "op-2", expected_turn=0)
    requests.drain_handoffs("demo", lambda event: "submitted", available=lambda event: False)
    assert requests.handoffs("demo")[0]["state"] == "queued"
    requests.respond("demo", "request-1", 1, ACTOR, "Because.", "op-3", expected_turn=1)
    requests.drain_handoffs("demo", lambda event: pytest.fail("obsolete handoff sent"))
    assert requests.handoffs("demo")[0]["state"] == "canceled"


def test_observer_delivers_response_to_matching_live_coordinator(requests, monkeypatch):
    from ai_sessions.desk import notifications
    from ai_sessions.messaging import cli as messaging
    from ai_sessions.references import native_key

    home = native_key("codex", "supervisor").home
    receiver = {**ACTOR, "home": home, "generation": "fixture-generation"}
    requests.open("demo", "request-1", ACTOR, request(), "op-1")
    requests.answer("demo", "request-1", 1, "approve", "op-2", expected_turn=0)
    monkeypatch.setattr(messaging, "reachable", lambda **kwargs: [receiver])
    delivered = []
    monkeypatch.setattr(
        messaging, "deliver", lambda *args: delivered.append(args) or {"status": "accepted"}
    )
    notifications.drain(requests.store, "demo")
    assert len(delivered) == 1
    assert delivered[0][0] == receiver
    assert "approve" in delivered[0][1]
    assert requests.handoffs("demo")[0]["state"] == "submitted"


def test_native_pipe_submission_is_not_reported_as_uncertain(requests, monkeypatch):
    from ai_sessions.desk import notifications
    from ai_sessions.messaging import cli as messaging
    from ai_sessions.references import native_key

    receiver = {**ACTOR, "home": native_key("codex", "supervisor").home, "generation": "g"}
    requests.open("demo", "request-1", ACTOR, request(), "op-1")
    requests.answer("demo", "request-1", 1, "approve", "op-2", expected_turn=0)
    monkeypatch.setattr(messaging, "reachable", lambda **kwargs: [receiver])
    monkeypatch.setattr(messaging, "deliver", lambda *args: {"status": "submitted"})
    notifications.drain(requests.store, "demo")
    assert requests.handoffs("demo")[0]["state"] == "submitted"


def test_stopping_before_submission_keeps_handoff_queued(requests, monkeypatch):
    import threading

    from ai_sessions.desk import notifications
    from ai_sessions.messaging import cli as messaging
    from ai_sessions.references import native_key

    receiver = {**ACTOR, "home": native_key("codex", "supervisor").home, "generation": "g"}
    requests.open("demo", "request-1", ACTOR, request(), "op-1")
    requests.clarify("demo", "request-1", 1, "Why?", "op-2", expected_turn=0)
    stop = threading.Event()
    monkeypatch.setattr(messaging, "reachable", lambda **kwargs: [receiver])

    def address(row):
        stop.set()
        return {"tool": row["tool"], "session_id": row["session_id"]}

    monkeypatch.setattr(messaging, "_address", address)
    monkeypatch.setattr(messaging, "deliver", lambda *args: pytest.fail("sent after stop"))
    notifications.drain(requests.store, "demo", stop=stop)
    assert requests.handoffs("demo")[0]["state"] == "queued"
    stop.clear()
    monkeypatch.setattr(messaging, "_address", lambda row: {"session_id": row["session_id"]})
    monkeypatch.setattr(messaging, "deliver", lambda *args: {"status": "submitted"})
    notifications.drain(requests.store, "demo", stop=stop)
    assert requests.handoffs("demo")[0]["state"] == "submitted"


@pytest.mark.parametrize(
    "transport_status, expected", [("unavailable", "queued"), ("uncertain", "uncertain")]
)
def test_handoff_retries_only_confirmed_unavailable_transport(
    requests, monkeypatch, transport_status, expected
):
    from ai_sessions.desk import notifications
    from ai_sessions.messaging import cli as messaging
    from ai_sessions.references import native_key

    receiver = {**ACTOR, "home": native_key("codex", "supervisor").home, "generation": "g"}
    requests.open("demo", "request-1", ACTOR, request(), "op-1")
    requests.clarify("demo", "request-1", 1, "Why?", "op-2", expected_turn=0)
    monkeypatch.setattr(messaging, "reachable", lambda **kwargs: [receiver])
    monkeypatch.setattr(messaging, "deliver", lambda *args: {"status": transport_status})
    notifications.drain(requests.store, "demo")
    assert requests.handoffs("demo")[0]["state"] == expected


def test_revised_request_during_handoff_preparation_is_not_sent(requests, monkeypatch):
    from ai_sessions.desk import notifications
    from ai_sessions.messaging import cli as messaging
    from ai_sessions.references import native_key

    receiver = {**ACTOR, "home": native_key("codex", "supervisor").home, "generation": "g"}
    requests.open("demo", "request-1", ACTOR, request(), "op-1")
    requests.clarify("demo", "request-1", 1, "Why?", "op-2", expected_turn=0)
    monkeypatch.setattr(messaging, "reachable", lambda **kwargs: [receiver])

    def address(row):
        requests.revise(
            "demo",
            "request-1",
            1,
            ACTOR,
            request(question="A materially changed question?"),
            "op-3",
            expected_turn=1,
        )
        return {"session_id": row["session_id"]}

    monkeypatch.setattr(messaging, "_address", address)
    monkeypatch.setattr(messaging, "deliver", lambda *args: pytest.fail("sent obsolete handoff"))
    notifications.drain(requests.store, "demo")
    assert requests.handoffs("demo")[0]["state"] == "canceled"


def test_open_request_notifies_bound_desk_once(requests, monkeypatch):
    from ai_sessions.desk import notifications
    from ai_sessions.messaging import cli as messaging

    receiver = {"tool": "codex", "session_id": "desk", "home": "fiction-home", "generation": "g"}
    requests.store.bind_agent("demo", "codex", "desk", "fiction-home")
    requests.open("demo", "request-1", ACTOR, request(), "op-1")
    monkeypatch.setattr(messaging, "reachable", lambda **kwargs: [receiver])
    delivered = []
    monkeypatch.setattr(
        messaging, "deliver", lambda *args: delivered.append(args) or {"status": "accepted"}
    )
    notifications.drain(requests.store, "demo")
    notifications.drain(requests.store, "demo")
    assert len(delivered) == 1
    assert delivered[0][0] == receiver
    assert "Approve the proposed run?" in delivered[0][1]
    assert requests.alerts("demo")[0]["state"] == "submitted"


@pytest.mark.parametrize(
    "transport_status, expected", [("unavailable", "queued"), ("uncertain", "uncertain")]
)
def test_alert_retries_only_confirmed_unavailable_transport(
    requests, monkeypatch, transport_status, expected
):
    from ai_sessions.desk import notifications
    from ai_sessions.messaging import cli as messaging

    receiver = {"tool": "codex", "session_id": "desk", "home": "fiction-home", "generation": "g"}
    requests.store.bind_agent("demo", "codex", "desk", "fiction-home")
    requests.open("demo", "request-1", ACTOR, request(), "op-1")
    monkeypatch.setattr(messaging, "reachable", lambda **kwargs: [receiver])
    monkeypatch.setattr(messaging, "deliver", lambda *args: {"status": transport_status})
    notifications.drain(requests.store, "demo")
    assert requests.alerts("demo")[0]["state"] == expected


def test_stopping_before_alert_submission_keeps_alert_queued(requests, monkeypatch):
    import threading

    from ai_sessions.desk import notifications
    from ai_sessions.messaging import cli as messaging

    receiver = {"tool": "codex", "session_id": "desk", "home": "fiction-home", "generation": "g"}
    requests.store.bind_agent("demo", "codex", "desk", "fiction-home")
    requests.open("demo", "request-1", ACTOR, request(), "op-1")
    stop = threading.Event()
    monkeypatch.setattr(messaging, "reachable", lambda **kwargs: [receiver])

    def address(row):
        stop.set()
        return {"session_id": row["session_id"]}

    monkeypatch.setattr(messaging, "_address", address)
    monkeypatch.setattr(messaging, "deliver", lambda *args: pytest.fail("sent after stop"))
    notifications.drain(requests.store, "demo", stop=stop)
    assert requests.alerts("demo")[0]["state"] == "queued"


def test_revised_request_during_alert_preparation_is_not_sent(requests, monkeypatch):
    from ai_sessions.desk import notifications
    from ai_sessions.messaging import cli as messaging

    receiver = {"tool": "codex", "session_id": "desk", "home": "fiction-home", "generation": "g"}
    requests.store.bind_agent("demo", "codex", "desk", "fiction-home")
    requests.open("demo", "request-1", ACTOR, request(), "op-1")
    monkeypatch.setattr(messaging, "reachable", lambda **kwargs: [receiver])

    def address(row):
        requests.revise(
            "demo",
            "request-1",
            1,
            ACTOR,
            request(question="A materially changed question?"),
            "op-2",
            expected_turn=0,
        )
        return {"session_id": row["session_id"]}

    monkeypatch.setattr(messaging, "_address", address)
    monkeypatch.setattr(messaging, "deliver", lambda *args: pytest.fail("sent obsolete alert"))
    notifications.drain(requests.store, "demo")
    states = {event["revision"]: event["state"] for event in requests.alerts("demo")}
    assert states == {1: "canceled", 2: "queued"}


def test_request_opened_before_desk_binding_is_not_lost(requests, monkeypatch):
    from ai_sessions.desk import notifications
    from ai_sessions.messaging import cli as messaging

    receiver = {"tool": "codex", "session_id": "desk", "home": "fiction-home", "generation": "g"}
    requests.open("demo", "request-1", ACTOR, request(), "op-1")
    requests.store.bind_agent("demo", "codex", "desk", "fiction-home")
    monkeypatch.setattr(messaging, "reachable", lambda **kwargs: [receiver])
    delivered = []
    monkeypatch.setattr(
        messaging, "deliver", lambda *args: delivered.append(args) or {"status": "accepted"}
    )
    notifications.drain(requests.store, "demo")
    notifications.drain(requests.store, "demo")
    assert len(delivered) == 1


def test_only_designated_coordinator_can_open_and_replay_is_idempotent(requests):
    with pytest.raises(ValueError, match="coordinator"):
        requests.open(
            "demo", "request-1", {"tool": "codex", "session_id": "other"}, request(), "op-1"
        )
    first = requests.open("demo", "request-1", ACTOR, request(), "op-1")
    assert first["revision"] == 1
    assert first["state"] == "open"
    assert requests.open("demo", "request-1", ACTOR, request(), "op-1") == first
    with pytest.raises(RequestConflict):
        requests.open("demo", "request-2", ACTOR, request(), "op-1")


def test_clarification_keeps_request_open_but_waiting_for_coordinator(requests):
    requests.open("demo", "request-1", ACTOR, request(), "op-1")
    asked = requests.clarify("demo", "request-1", 1, "What is the cost?", "op-2", expected_turn=0)
    assert asked["state"] == "waiting_coordinator"
    assert requests.actionable("demo") == []
    answered = requests.respond(
        "demo", "request-1", 1, ACTOR, "The limit is one hour.", "op-3", expected_turn=1
    )
    assert answered["state"] == "open"
    assert requests.actionable("demo")[0]["id"] == "request-1"
    with pytest.raises(RequestConflict):
        requests.answer("demo", "request-1", 2, "approve", "op-4", expected_turn=2)


def test_material_revision_rejects_old_answer(requests):
    requests.open("demo", "request-1", ACTOR, request(), "op-1")
    revised = requests.revise(
        "demo",
        "request-1",
        1,
        ACTOR,
        request(question="Approve two runs?"),
        "op-2",
        expected_turn=0,
    )
    assert revised["revision"] == 2
    with pytest.raises(RequestConflict):
        requests.answer("demo", "request-1", 1, "approve", "op-3", expected_turn=1)
    assert (
        requests.answer("demo", "request-1", 2, "decline", "op-4", expected_turn=1)["state"]
        == "answered"
    )


def test_answer_and_clarification_race_has_only_one_winner(requests):
    requests.open("demo", "request-1", ACTOR, request(), "op-1")

    def action(kind):
        try:
            if kind == "answer":
                return requests.answer(
                    "demo", "request-1", 1, "approve", "op-answer", expected_turn=0
                )["state"]
            return requests.clarify(
                "demo", "request-1", 1, "Why now?", "op-clarify", expected_turn=0
            )["state"]
        except RequestConflict:
            return "conflict"

    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as executor:
        results = list(executor.map(action, ("answer", "clarify")))
    assert results.count("conflict") == 1
    assert set(results) & {"answered", "waiting_coordinator"}


def test_concurrent_duplicate_open_has_one_record_and_one_alert(requests):
    requests.subscribe("demo", "fake-recipient")
    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as executor:
        rows = list(
            executor.map(
                lambda unused: requests.open("demo", "request-1", ACTOR, request(), "same-op"),
                range(2),
            )
        )
    assert rows[0] == rows[1]
    assert len(requests.actionable("demo")) == 1
    assert len(requests.alerts("demo")) == 1


def test_guidance_can_have_no_recommendation(requests):
    result = requests.open(
        "demo",
        "guidance",
        ACTOR,
        request(kind="guidance", question="What direction?", recommendation=None),
        "op-1",
    )
    assert result["request"]["recommendation"] is None


def test_choice_rejects_duplicate_option_labels(requests):
    options = [
        {"label": "Run", "consequence": "Spend one hour."},
        {"label": "Run", "consequence": "Spend two hours."},
    ]
    with pytest.raises(ValueError, match="unique"):
        requests.open("demo", "choice", ACTOR, request(kind="choice", options=options), "op-1")


def test_old_answer_cannot_apply_after_clarification_cycle(requests):
    requests.open("demo", "request-1", ACTOR, request(), "op-1")
    requests.clarify("demo", "request-1", 1, "Why?", "op-2", expected_turn=0)
    requests.respond("demo", "request-1", 1, ACTOR, "Because.", "op-3", expected_turn=1)
    with pytest.raises(RequestConflict):
        requests.answer("demo", "request-1", 1, "approve", "op-4", expected_turn=0)
    result = requests.answer("demo", "request-1", 1, "approve", "op-5", expected_turn=2)
    assert result["state"] == "answered"


def test_alerts_are_revision_bound_and_uncertain_sends_are_not_retried(requests):
    requests.subscribe("demo", "fake-recipient")
    requests.open("demo", "request-1", ACTOR, request(), "op-1")
    requests.revise(
        "demo",
        "request-1",
        1,
        ACTOR,
        request(question="Approve two runs?"),
        "op-2",
        expected_turn=0,
    )
    sent = []

    def uncertain(event):
        sent.append(event)
        raise TimeoutError("ambiguous outcome")

    requests.drain_alerts("demo", uncertain)
    assert len(sent) == 1
    assert sent[0]["revision"] == 2
    assert sent[0]["project"] == "demo"
    assert sent[0]["question"] == "Approve two runs?"
    assert requests.alerts("demo")[-1]["state"] == "uncertain"
    requests.drain_alerts("demo", uncertain)
    assert len(sent) == 1


def test_legacy_inferred_decisions_do_not_create_explicit_alerts(requests):
    requests.subscribe("demo", "fake-recipient")
    snapshot = requests.store.get("demo")
    inferred = [
        {
            "key": "guess",
            "question": "A guess?",
            "context": "",
            "recommendation": "",
            "status": "pending",
            "evidence": ["test"],
        }
    ]
    requests.store.publish("demo", snapshot["revision"], {}, "", inferred)
    assert requests.alerts("demo") == []


def test_approval_requires_scope_limit_and_valid_answer(requests):
    with pytest.raises(ValueError, match="scope"):
        requests.open("demo", "missing-scope", ACTOR, request(scope=""), "op-0")
    requests.open("demo", "request-1", ACTOR, request(), "op-1")
    with pytest.raises(ValueError, match="answer"):
        requests.answer("demo", "request-1", 1, "maybe", "op-2", expected_turn=0)
    result = requests.answer("demo", "request-1", 1, "defer", "op-3", expected_turn=0)
    assert result["state"] == "deferred"
    assert requests.actionable("demo") == []


def test_crash_after_claim_never_automatically_replays(requests):
    requests.subscribe("demo", "fake-recipient")
    requests.open("demo", "request-1", ACTOR, request(), "op-1")

    def crash(event):
        raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        requests.drain_alerts("demo", crash)
    restored = RequestStore(Store(requests.store.root))
    sent = []
    restored.drain_alerts("demo", lambda event: sent.append(event) or "delivered")
    assert sent == []
    assert restored.alerts("demo")[0]["state"] == "submitting"


def test_expired_submission_is_recorded_as_uncertain_not_retried(requests, monkeypatch):
    from ai_sessions.desk import requests as request_module

    clock = [1000.0]
    monkeypatch.setattr(request_module.time, "time", lambda: clock[0])
    requests.subscribe("demo", "fake-recipient")
    requests.open("demo", "request-1", ACTOR, request(), "op-1")

    def crash(event):
        raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        requests.drain_alerts("demo", crash)
    clock[0] += 181
    restored = RequestStore(Store(requests.store.root))
    assert restored.alerts("demo")[0]["state"] == "uncertain"
    sent = []
    restored.drain_alerts("demo", lambda event: sent.append(event) or "delivered")
    assert sent == []


def test_boolean_revision_and_turn_are_rejected(requests):
    requests.open("demo", "request-1", ACTOR, request(), "op-1")
    with pytest.raises(ValueError):
        requests.answer("demo", "request-1", True, "approve", "op-2", expected_turn=False)


def test_briefing_lists_explicit_requests_not_inferred_questions(requests):
    from ai_sessions.desk.view import State, render

    snapshot = requests.store.get("demo")
    inferred = [
        {
            "key": "guess",
            "question": "An inferred question?",
            "context": "",
            "recommendation": "",
            "status": "pending",
            "evidence": ["test"],
        }
    ]
    requests.store.publish("demo", snapshot["revision"], {}, "", inferred)
    requests.open("demo", "request-1", ACTOR, request(), "op-1")
    snapshot = requests.store.get("demo")
    frame = "\n".join(render(snapshot, State(tab=3), 100, 30).lines)
    assert "Approve the proposed run?" in frame
    assert "An inferred question?" not in frame


def test_observer_publication_does_not_page_desk_agent(requests):
    from ai_sessions.desk import notifications

    requests.store.bind_agent("demo", "codex", "desk-agent", "fixture-home")
    snapshot = requests.store.get("demo")
    inferred = [
        {
            "key": "guess",
            "question": "A guess?",
            "context": "",
            "recommendation": "",
            "status": "pending",
            "evidence": ["test"],
        }
    ]
    requests.store.publish("demo", snapshot["revision"], {}, "", inferred)
    assert notifications.pending(requests.store, "demo") == []


def test_decisions_export_contains_only_explicit_requests(requests):
    snapshot = requests.store.get("demo")
    inferred = [
        {
            "key": "guess",
            "question": "An inferred question?",
            "context": "",
            "recommendation": "",
            "status": "pending",
            "evidence": ["test"],
        }
    ]
    requests.store.publish("demo", snapshot["revision"], {}, "", inferred)
    requests.open("demo", "request-1", ACTOR, request(), "op-1")
    paths = requests.store.export("demo")
    content = paths["decisions"].read_text(encoding="utf-8")
    assert "Approve the proposed run?" in content
    assert "An inferred question?" not in content


@pytest.mark.parametrize("encoding", ["utf-8", "utf-8-sig"])
def test_coordinator_can_open_request_via_cli(requests, tmp_path, monkeypatch, capsys, encoding):
    import json

    from ai_sessions.desk import requests_cli

    document = tmp_path / "request.json"
    document.write_text(json.dumps(request()), encoding=encoding)
    monkeypatch.setattr(requests_cli, "current_actor", lambda: ACTOR)
    assert (
        requests_cli.main(
            ["open", "demo", "request-1", "--file", str(document), "--operation", "op-1"],
            store=requests.store,
        )
        == 0
    )
    assert json.loads(capsys.readouterr().out)["state"] == "open"


def test_coordinator_cli_rejects_another_session(requests, tmp_path, monkeypatch, capsys):
    import json

    from ai_sessions.desk import requests_cli

    document = tmp_path / "request.json"
    document.write_text(json.dumps(request()), encoding="utf-8")
    monkeypatch.setattr(
        requests_cli, "current_actor", lambda: {"tool": "codex", "session_id": "other"}
    )
    assert (
        requests_cli.main(
            ["open", "demo", "request-1", "--file", str(document)], store=requests.store
        )
        == 2
    )
    assert "coordinator" in capsys.readouterr().err


def test_briefing_can_save_clarification_without_answering(requests):
    from ai_sessions.desk.view import submit_request_response

    row = requests.open("demo", "request-1", ACTOR, request(), "op-1")
    result = submit_request_response(requests.store, "demo", row, "clarify", "How much?")
    assert result["state"] == "waiting_coordinator"
    assert "answer" not in result
    assert requests.actionable("demo") == []
    with pytest.raises(RequestConflict):
        submit_request_response(requests.store, "demo", row, "answer", "approve")


def test_briefing_exposes_answer_and_clarify_controls(requests):
    from ai_sessions.desk.view import State, render

    requests.open("demo", "request-1", ACTOR, request(), "op-1")
    frame = "\n".join(render(requests.store.get("demo"), State(tab=3), 100, 30).lines)
    assert "a Answer" in frame
    assert "c Clarify" in frame


@pytest.mark.parametrize("width", [25, 40])
def test_narrow_decision_footer_keeps_answer_and_clarify_discoverable(requests, width):
    from ai_sessions.desk.view import State, render

    requests.open("demo", "request-1", ACTOR, request(context="Details. " * 100), "op-1")
    footer = render(requests.store.get("demo"), State(tab=3), width, 12).lines[-1]
    assert ("a Answer" in footer and "c Ask" in footer) or "a/c" in footer


def test_waiting_clarification_is_visible_in_export_and_briefing(requests):
    from ai_sessions.desk.view import State, render

    requests.open("demo", "request-1", ACTOR, request(), "op-1")
    requests.clarify("demo", "request-1", 1, "What is the cost?", "op-2", expected_turn=0)
    text = requests.store.export("demo")["decisions"].read_text(encoding="utf-8")
    assert "What is the cost?" in text
    assert "Waiting for coordinator" in text
    frame = "\n".join(render(requests.store.get("demo"), State(tab=3), 100, 30).lines)
    assert "waiting for the coordinator" in frame.lower()


@pytest.mark.parametrize(
    ("delivery_state", "expected"),
    [
        ("queued", "Waiting to send"),
        ("submitted", "Submitted; coordinator acknowledgment not confirmed"),
        ("uncertain", "Delivery uncertain"),
        ("canceled", "Not sent; review the request"),
    ],
)
def test_briefing_shows_human_response_delivery_state(requests, delivery_state, expected):
    from ai_sessions.desk.view import State, render

    requests.open("demo", "request-1", ACTOR, request(), "op-1")
    requests.clarify("demo", "request-1", 1, "What is the cost?", "op-2", expected_turn=0)
    if delivery_state != "queued":
        requests.drain_handoffs("demo", lambda event: delivery_state)
    frame = "\n".join(render(requests.store.get("demo"), State(tab=3), 100, 40).lines)
    assert expected in frame


def test_delivery_status_refreshes_without_changing_desk_revision(requests):
    import json

    from ai_sessions.desk.view import State, render

    requests.open("demo", "request-1", ACTOR, request(), "op-1")
    requests.clarify("demo", "request-1", 1, "Why?", "op-2", expected_turn=0)
    before = requests.store.get("demo")
    assert before["response_delivery"] == {"request-1": "queued"}
    assert "Waiting to send" in "\n".join(render(before, State(tab=3), 100, 40).lines)
    requests.drain_handoffs("demo", lambda event: "submitted")
    after = requests.store.get("demo")
    assert after["revision"] == before["revision"]
    assert after["response_delivery"] == {"request-1": "submitted"}
    assert "Submitted; coordinator acknowledgment not confirmed" in "\n".join(
        render(after, State(tab=3), 100, 40).lines
    )
    with requests.store._connect() as db:
        raw = db.execute("SELECT data FROM desks WHERE name=?", ("demo",)).fetchone()[0]
    assert "response_delivery" not in json.loads(raw)
    requests.respond("demo", "request-1", 1, ACTOR, "Because.", "op-3", expected_turn=1)
    assert requests.store.get("demo")["response_delivery"] == {}


def test_choice_export_and_briefing_include_context_options_and_eastern_deadline(requests):
    from ai_sessions.desk.view import State, render

    payload = request(
        kind="choice",
        task="release",
        deadline="2026-12-03T15:00:00Z",
        deferral_consequence="The release waits until tomorrow.",
        options=[
            {"label": "Ship", "consequence": "Users get the update now."},
            {"label": "Wait", "consequence": "The team can verify the fix."},
        ],
    )
    requests.open("demo", "choice", ACTOR, payload, "choice-op")
    exported = requests.store.export("demo")["decisions"].read_text(encoding="utf-8")
    frame = "\n".join(render(requests.store.get("demo"), State(tab=3), 100, 50).lines)
    for text in (exported, frame):
        assert "Ship" in text and "Users get the update now." in text
        assert "Wait" in text and "The team can verify the fix." in text
        assert "The release waits until tomorrow." in text
        assert "2026-12-03 10:00 AM EST" in text
        assert "2026-12-03T15:00:00Z" not in text
    assert "Type: choice" in exported and "Task: release" in exported


def test_briefing_input_accepts_unicode_and_can_cancel(monkeypatch):
    import curses

    from ai_sessions.desk.view import _prompt_response

    class Screen:
        def __init__(self, keys):
            self.keys = iter(keys)

        def timeout(self, value):
            pass

        def getmaxyx(self):
            return (10, 60)

        def erase(self):
            pass

        def addstr(self, *args):
            pass

        def refresh(self):
            pass

        def get_wch(self):
            return next(self.keys)

    monkeypatch.setattr(curses, "curs_set", lambda value: None)
    assert _prompt_response(Screen(["é", "x", "\b", "?", "\n"]), "Question") == "é?"
    assert _prompt_response(Screen(["n", "\x1b"]), "Question") is None


def test_briefing_session_saves_a_clarification(requests, monkeypatch):
    import curses

    from ai_sessions.desk import view

    requests.open("demo", "request-1", ACTOR, request(), "op-1")

    class Screen:
        def __init__(self):
            self.keys = iter(["3", "c", "W", "h", "y", "?", "\n", "q"])

        def timeout(self, value):
            pass

        def getmaxyx(self):
            return (30, 100)

        def erase(self):
            pass

        def addstr(self, *args):
            pass

        def refresh(self):
            pass

        def get_wch(self):
            return next(self.keys)

    screen = Screen()
    monkeypatch.setattr(curses, "wrapper", lambda callback: callback(screen))
    monkeypatch.setattr(curses, "curs_set", lambda value: None)
    view.run(requests.store, "demo")
    saved = requests.store.get("demo")["explicit_requests"][0]
    assert saved["state"] == "waiting_coordinator"
    assert saved["discussion"][-1]["text"] == "Why?"


def test_known_offline_alert_can_retry_after_restart(requests):
    requests.subscribe("demo", "fake-recipient")
    requests.open("demo", "request-1", ACTOR, request(), "op-1")
    requests.drain_alerts("demo", lambda event: "unavailable")
    assert requests.alerts("demo")[0]["state"] == "queued"
    restored = RequestStore(Store(requests.store.root))
    sent = []
    restored.drain_alerts("demo", lambda event: sent.append(event) or "submitted")
    assert len(sent) == 1
    assert restored.alerts("demo")[0]["state"] == "submitted"


def test_revised_request_does_not_inherit_an_old_approval(requests):
    requests.open("demo", "request-1", ACTOR, request(), "op-1")
    requests.answer("demo", "request-1", 1, "approve", "op-2", expected_turn=0)
    revised = requests.revise(
        "demo", "request-1", 1, ACTOR, request(limit="Two hours"), "op-3", expected_turn=1
    )
    assert revised["revision"] == 2
    assert revised["state"] == "open"
    assert "answer" not in revised


def test_request_cli_resolves_a_session_handle(requests, monkeypatch, capsys):
    from ai_sessions.desk import cli, requests_cli

    monkeypatch.setattr(cli, "resolve_desk_name", lambda store, value: "demo")
    assert requests_cli.main(["list", "project-sup"], store=requests.store) == 0
    assert capsys.readouterr().out.strip() == "[]"


def test_discussion_keeps_its_original_request_revision(requests):
    requests.open("demo", "request-1", ACTOR, request(), "op-1")
    requests.clarify("demo", "request-1", 1, "What scope?", "op-2", expected_turn=0)
    revised = requests.revise(
        "demo", "request-1", 1, ACTOR, request(scope="A smaller run"), "op-3", expected_turn=1
    )
    assert revised["discussion"][0]["revision"] == 1
    assert revised["revision"] == 2


@pytest.mark.parametrize("state", ["superseded", "expired"])
def test_coordinator_can_close_obsolete_requests_without_a_human_answer(requests, state):
    requests.subscribe("demo", "fake-recipient")
    requests.open("demo", "request-1", ACTOR, request(), "op-1")
    closed = requests.close("demo", "request-1", 1, ACTOR, state, "op-2", expected_turn=0)
    assert closed["state"] == state
    assert "answer" not in closed
    assert requests.alerts("demo")[0]["state"] == "canceled"
    with pytest.raises(RequestConflict):
        requests.answer("demo", "request-1", 1, "approve", "op-3", expected_turn=0)


def test_old_queued_inferred_alert_is_canceled_before_delivery(requests, monkeypatch):
    import json

    from ai_sessions.desk import notifications
    from ai_sessions.messaging import cli as messaging

    recipient = {"tool": "codex", "session_id": "desk-agent", "home": "fixture"}
    with requests.store._connect() as db:
        db.execute(
            "INSERT INTO desk_notification_events VALUES (?,?,?,?,?,?,?)",
            ("demo", "old", json.dumps(recipient), "message", "guess", "queued", 1),
        )
    sent = []
    monkeypatch.setattr(messaging, "reachable", lambda: [recipient])
    monkeypatch.setattr(messaging, "deliver", lambda *args: sent.append(args))
    notifications.drain(requests.store, "demo")
    assert sent == []
    with requests.store._connect() as db:
        assert db.execute("SELECT status FROM desk_notification_events").fetchone()[0] == "canceled"


def test_alert_after_request_answer_does_not_submit(requests):
    requests.subscribe("demo", "fake-recipient")
    requests.open("demo", "request-1", ACTOR, request(), "op-1")
    requests.answer("demo", "request-1", 1, "decline", "op-2", expected_turn=0)
    sent = []
    requests.drain_alerts("demo", lambda event: sent.append(event) or "submitted")
    assert sent == []
    assert requests.alerts("demo")[0]["state"] == "canceled"


def test_briefing_can_review_answered_and_expired_requests(requests):
    from ai_sessions.desk.view import State, handle_key, render

    requests.open("demo", "request-1", ACTOR, request(), "op-1")
    requests.answer("demo", "request-1", 1, "decline", "op-2", expected_turn=0)
    snapshot = requests.store.get("demo")
    state = handle_key(State(tab=3), "v", snapshot, 100, 30)
    text = "\n".join(render(snapshot, state, 100, 30).lines)
    assert "Answered" in text
    assert "Approve the proposed run?" in text
    assert "decline" in text
