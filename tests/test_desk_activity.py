"""Team activity read from transcripts, and questions waiting in a session's own window."""

import json
import os
import time
from datetime import datetime, timezone

from ai_sessions.desk import activity
from ai_sessions.desk.store import Store


def iso(stamp):
    return datetime.fromtimestamp(stamp, timezone.utc).isoformat()


def write(path, rows, *, age=0):
    path.write_text("\n".join(json.dumps(row) for row in rows) + "\n", encoding="utf-8")
    stamp = time.time() - age
    os.utime(path, (stamp, stamp))


def ask_rows(at):
    return [
        {
            "type": "assistant",
            "timestamp": iso(at),
            "message": {
                "role": "assistant",
                "content": [
                    {"type": "text", "text": "One question before I continue."},
                    {
                        "type": "tool_use",
                        "id": "q1",
                        "name": "AskUserQuestion",
                        "input": {
                            "questions": [
                                {
                                    "question": "Deploy the jev backup tonight?",
                                    "options": [{"label": "Yes"}, {"label": "Wait"}],
                                }
                            ]
                        },
                    },
                ],
            },
        }
    ]


def test_scan_finds_an_unanswered_question_and_its_options(tmp_path):
    path = tmp_path / "s.jsonl"
    now = time.time()
    write(path, ask_rows(now - 600))
    found = activity.scan(path, now=now)
    assert found["last_line"] == "One question before I continue."
    assert found["asking"]["questions"] == [
        {"question": "Deploy the jev backup tonight?", "options": ["Yes", "Wait"]}
    ]
    answered = ask_rows(now - 600) + [
        {
            "type": "user",
            "timestamp": iso(now - 60),
            "message": {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "q1"}]},
        }
    ]
    write(path, answered)
    assert "asking" not in activity.scan(path, now=now)


def test_scan_reports_a_stalled_call_only_after_ten_quiet_minutes(tmp_path):
    path = tmp_path / "s.jsonl"
    now = time.time()
    rows = [
        {
            "timestamp": iso(now - 1200),
            "type": "response_item",
            "payload": {
                "type": "function_call",
                "call_id": "c1",
                "name": "shell",
                "arguments": "{}",
            },
        }
    ]
    write(path, rows, age=60)
    assert "stalled" not in activity.scan(path, now=now)
    write(path, rows, age=1200)
    assert activity.scan(path, now=now)["stalled"]["tool"] == "shell"


def test_refresh_notifies_once_and_review_leads_with_the_question(tmp_path, monkeypatch):
    monkeypatch.setattr(activity, "_labels", lambda: {})
    monkeypatch.setattr("ai_sessions.desk.store._source_labels", lambda snapshot: {})
    path = tmp_path / "sup.jsonl"
    now = time.time()
    write(path, ask_rows(now - 300))
    store = Store(tmp_path / "desks")
    store.create(
        "demo",
        [
            {
                "tool": "claude",
                "session_id": "sup",
                "storage": str(path),
                "role": "supervisor",
                "title": "mine-sup-1",
            }
        ],
        "fiction",
    )
    sent = []
    notify = lambda store, name, text, key: sent.append(text)  # noqa: E731
    activity.refresh(store, "demo", notify=notify, now=now)
    activity.refresh(store, "demo", notify=notify, now=now + 60)
    assert len(sent) == 1 and "Deploy the jev backup tonight?" in sent[0]
    assert "Options: Yes; Wait" in sent[0]
    review = store.export("demo")["review"].read_text(encoding="utf-8")
    assert "## Waiting on you\n- mine-sup-1 is waiting for an answer" in review
    assert "blocked on your answer" in review


def test_background_agents_count_as_activity(tmp_path):
    path = tmp_path / "s.jsonl"
    now = time.time()

    def launch(tid):
        return [
            {
                "type": "assistant",
                "timestamp": iso(now - 1500),
                "message": {
                    "role": "assistant",
                    "content": [{"type": "tool_use", "id": tid, "name": "Agent", "input": {}}],
                },
            },
            {
                "type": "user",
                "timestamp": iso(now - 1500),
                "message": {
                    "role": "user",
                    "content": [
                        {
                            "type": "tool_result",
                            "tool_use_id": tid,
                            "content": [
                                {"type": "text", "text": "Async agent launched successfully."}
                            ],
                        }
                    ],
                },
            },
        ]

    done = {
        "type": "user",
        "timestamp": iso(now - 1400),
        "message": {
            "role": "user",
            "content": "<task-notification>\n<task-id>b</task-id>\n<tool-use-id>t1</tool-use-id>\n</task-notification>",
        },
    }
    send = {
        "type": "assistant",
        "timestamp": iso(now - 1300),
        "message": {
            "role": "assistant",
            "content": [{"type": "tool_use", "id": "s1", "name": "SendMessage", "input": {}}],
        },
    }
    write(path, launch("t1") + launch("t2") + launch("t3") + [done, send], age=1200)
    found = activity.scan(path, now=now)
    assert found["background"] == 2 and "stalled" not in found
    text = activity.markdown(
        {"team": [dict(found, handle="w", role="team", idle_minutes=20, address="a")]}, now=now
    )
    assert "waiting on 2 background tasks" in text


def test_cloud_workers_listed_and_owner_told_once(tmp_path, monkeypatch):
    from ai_sessions.cloudwork import store as cloud_store

    monkeypatch.setattr(cloud_store, "store_dir", lambda: tmp_path)
    now = time.time()
    for name, owner, created in (
        ("mine-fix", "claude:sup", now - 600),
        ("other", "claude:elsewhere", now - 600),
        ("old", "claude:sup", now - 10 * 86400),
    ):
        cloud_store.save(
            cloud_store.Worker(
                name, "codex", "r", "C:/x", "b", "t", owner, created, state="running"
            )
        )
    snapshot = {"sources": [{"tool": "claude", "session_id": "sup", "role": "supervisor"}]}

    def ask(worker):
        return cloud_store.update(worker.name, state="question", summary="Which branch?")

    told = []
    rows, checked = activity.cloud(snapshot, now=now, refresh_fn=ask, notify=told.append)
    assert [row["name"] for row in rows] == ["mine-fix"] and rows[0]["state"] == "question"
    assert len(told) == 1 and checked == now
    rows, _ = activity.cloud(
        snapshot, previous={"cloud_checked": 0}, now=now + 400, refresh_fn=ask, notify=told.append
    )
    assert len(told) == 1
    text = activity.markdown({"team": [], "cloud": rows}, now=now)
    assert (
        "mine-fix (codex cloud worker): question (needs an answer: cloudwork steer mine-fix)"
        in text
    )
