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
