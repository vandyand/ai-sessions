import json

import pytest

from ai_sessions.desk import notifications
from ai_sessions.desk.store import Store
from ai_sessions.messaging import cli as messaging

SOURCE = {"tool": "codex", "session_id": "supervisor", "storage": "fiction.jsonl"}
RECIPIENT = {"tool": "codex", "session_id": "desk", "home": "fiction-home"}


def inferred(key="question", status="pending"):
    return {
        "key": key,
        "question": "Should we proceed?",
        "context": "Observer inference",
        "recommendation": "",
        "status": status,
        "evidence": ["fixture"],
    }


@pytest.fixture
def desk(tmp_path):
    store = Store(tmp_path)
    store.create("demo", [SOURCE], "fiction")
    store.bind_agent("demo", "codex", "desk", "fiction-home")
    return store


def publish(store, decisions):
    current = store.get("demo")
    return store.publish("demo", current["revision"], {}, "Review", decisions)


def insert_legacy(store, status="queued"):
    with store._connect() as db:
        db.execute(
            "INSERT INTO desk_notification_events VALUES (?,?,?,?,?,?,?)",
            ("demo", "old-key", json.dumps(RECIPIENT), "message-id", "question", "submitting", 1),
        )
        db.execute("UPDATE desk_notification_events SET status=?", (status,))


def test_old_observer_cannot_queue_new_inferred_alert_after_upgrade(desk):
    with desk._connect() as db:
        db.execute(
            "INSERT OR IGNORE INTO desk_notification_events VALUES (?,?,?,?,?,?,?)",
            ("demo", "old-key", json.dumps(RECIPIENT), "message-id", "question", "queued", 1),
        )
    assert legacy_state(desk) == "canceled"


def test_old_observer_cannot_claim_previously_queued_alert(desk):
    insert_legacy(desk)
    with desk._connect() as db:
        claimed = db.execute(
            "UPDATE desk_notification_events SET status='submitting' WHERE status='queued'"
        ).rowcount
    assert claimed == 0
    assert legacy_state(desk) == "queued"


def legacy_state(store):
    with store._connect() as db:
        return db.execute("SELECT status FROM desk_notification_events").fetchone()[0]


def test_inferred_questions_never_create_notifications(desk):
    for status in ("pending", "resolved", "pending"):
        publish(desk, [inferred(status=status)])
        assert notifications.pending(desk, "demo") == []
    assert desk.get("demo")["decisions"][0]["status"] == "pending"


def test_normal_refresh_does_not_enrich_hidden_inferred_questions(desk, monkeypatch):
    from ai_sessions.desk import decisions, observer

    publish(desk, [inferred()])
    monkeypatch.setattr(observer, "_refresh", lambda *args, **kwargs: desk.get("demo"))
    monkeypatch.setattr(
        decisions, "enrich_pending", lambda *args, **kwargs: pytest.fail("unneeded model call")
    )
    observer.refresh(desk, "demo")


def test_legacy_queued_alert_is_canceled_without_accessing_transport(desk, monkeypatch):
    insert_legacy(desk)
    monkeypatch.setattr(
        messaging,
        "reachable",
        lambda: pytest.fail("retired inferred alerts must not contact transport"),
    )
    notifications.drain(Store(desk.root), "demo")
    assert legacy_state(desk) == "canceled"
    assert notifications.pending(desk, "demo") == []


def test_publication_cancels_legacy_pending_but_not_ambiguous_submission(desk):
    insert_legacy(desk)
    publish(desk, [inferred()])
    assert legacy_state(desk) == "canceled"
    with desk._connect() as db:
        db.execute("UPDATE desk_notification_events SET status='submitting'")
    publish(desk, [inferred()])
    notifications.drain(desk, "demo")
    assert legacy_state(desk) == "submitting"


def test_cancellation_and_snapshot_publish_are_atomic(desk, monkeypatch):
    insert_legacy(desk)
    before = desk.get("demo")
    original = notifications.record_publication

    def fail_after_cancellation(db, snapshot, decisions, all_keys):
        original(db, snapshot, decisions, all_keys)
        raise RuntimeError("injected failure")

    monkeypatch.setattr(notifications, "record_publication", fail_after_cancellation)
    with pytest.raises(RuntimeError, match="injected"):
        publish(desk, [inferred()])
    assert legacy_state(desk) == "queued"
    assert desk.get("demo") == before
