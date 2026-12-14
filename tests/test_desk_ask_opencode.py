import json
import sqlite3
import threading

from ai_sessions.desk import ask
from ai_sessions.desk.requests import RequestStore
from ai_sessions.desk.store import Store
from ai_sessions.harnesses import opencode_inference


def test_opencode_ask_saves_exact_project_and_public_web_citations(tmp_path, monkeypatch):
    from ai_sessions.desk import ask_web

    project = tmp_path / "project"
    project.mkdir()
    (project / "feature.py").write_text('MARKER = "fixture-sapphire"\n', encoding="utf-8")
    (project / ".env").write_text("FIXTURE=never-sent\n", encoding="utf-8")
    store = Store(tmp_path / "desk")
    actor = {"tool": "opencode", "session_id": "ses_target"}
    database = tmp_path / "native.db"
    with sqlite3.connect(database) as db:
        db.executescript("""
            CREATE TABLE session_v2 (id TEXT, revert TEXT);
            INSERT INTO session_v2 VALUES ('ses_target', '{"messageID":"msg_undone"}');
            INSERT INTO session_v2 VALUES ('ses_other', NULL);
            CREATE TABLE session_message (session_id TEXT, id TEXT, seq INTEGER, type TEXT, data TEXT);
            CREATE TABLE session_part (session_id TEXT, message_id TEXT, type TEXT, data TEXT, ordinal INTEGER);
            INSERT INTO session_message VALUES
                ('ses_target','msg_original',5,'user','{"text":"The native fixture supports replay."}'),
                ('ses_target','msg_undone',7,'user','{"text":"The discarded fixture marker is excluded."}'),
                ('ses_other','msg_other',5,'user','{"text":"The neighboring native thread is excluded."}');
        """)
    store.create("demo", [{**actor, "storage": str(database)}], str(project))
    requests = RequestStore(store)
    requests.open(
        "demo",
        "ask-1",
        actor,
        {
            "kind": "guidance",
            "task": "synthetic operation",
            "question": "What option should we enable?",
            "context": "Private decision fixture context.",
            "rationale": "Compare the settings.",
            "continues": "The synthetic fixture stays open.",
            "evidence": ["Synthetic fixture"],
        },
        "fixture-open",
    )
    monkeypatch.setenv("AI_SESSIONS_DESK_BACKEND", "opencode")
    monkeypatch.delenv("AI_SESSIONS_ASK_BACKEND", raising=False)
    monkeypatch.setenv("OPENROUTER_API_KEY", "fixture-only")
    monkeypatch.setattr(opencode_inference, "native_executable", lambda: "fixture-cli")
    web_queries = []

    def search(query):
        web_queries.append(query)
        return [
            {
                "id": "web1",
                "title": "Python documentation",
                "url": "https://docs.python.org/3/library/pathlib.html",
                "text": "Path.resolve makes a path absolute.",
            }
        ]

    monkeypatch.setattr(ask_web, "search", search)
    calls = []

    def generate(executable, prompt, stop, *, model_id, schema, deadline, max_output_bytes):
        calls.append((executable, model_id, schema))
        if "reads" in schema["properties"]:
            return json.dumps(
                {
                    "reads": [
                        {"path": ".env", "start_line": 1},
                        {"path": "feature.py", "start_line": 1},
                    ],
                    "searches": [],
                }
            )
        assert "fixture-sapphire" in prompt and "Path.resolve makes a path absolute" in prompt
        assert "The native fixture supports replay" in prompt
        assert (
            "discarded fixture marker" not in prompt and "neighboring native thread" not in prompt
        )
        assert "never-sent" not in prompt
        evidence = json.loads(prompt[prompt.index("\n{") + 1 :])["evidence"]
        native = next(
            row["id"] for row in evidence if "The native fixture supports replay" in row["text"]
        )
        return json.dumps(
            {
                "reply": "The fixture sets the marker to fixture-sapphire.",
                "citations": ["code1", "web1", native],
            }
        )

    monkeypatch.setattr(opencode_inference, "_generate", generate)
    finished = threading.Event()
    append = ask._append

    def capture(store, desk, request_id, turn):
        result = append(store, desk, request_id, turn)
        if turn["role"] == "assistant":
            finished.set()
        return result

    monkeypatch.setattr(ask, "_append", capture)
    ask.ask(store, "demo", "ask-1", "Compare feature.py.\nWeb: Python pathlib Path.resolve")
    assert finished.wait(8)
    assert web_queries == ["Python pathlib Path.resolve"]
    assert [entry[1] for entry in calls] == ["qwen/qwen4-35b-a3b"] * 2
    answer = ask.conversation(store, "demo", "ask-1")[-1]
    assert not answer.get("error"), answer
    assert "Project file: feature.py · line 1" in answer["text"]
    assert "https://docs.python.org/3/library/pathlib.html" in answer["text"]
    assert "opencode:ses_target messages 5–6" in answer["text"]
    assert store.get("demo")["explicit_requests"][0]["state"] == "open"
    assert requests.handoffs("demo") == []


def test_web_query_is_taken_only_from_the_humans_public_request():
    from ai_sessions.desk.ask_web import public_query

    assert public_query("Compare the private evidence.\nWeb: Python pathlib docs") == (
        "Python pathlib docs"
    )
    assert public_query("Please search the public web for Python pathlib docs.") == (
        "Python pathlib docs."
    )
    assert (
        public_query("The transcript talks about web search. Does this task need approval?") is None
    )
    assert public_query("Web: " + "x" * 500) is None


def test_exa_stream_decodes_bounded_fixed_source_links():
    from ai_sessions.desk.ask_web import _results

    response = {
        "jsonrpc": "2.0",
        "id": 1,
        "result": {
            "content": [
                {
                    "type": "text",
                    "text": (
                        "Title: Python\nURL: https://docs.python.org/3/\nHighlights:\nFirst excerpt."
                        "\n\n---\n\nURL: javascript:bad\nText:\nIgnore this link."
                        "\n\n---\n\nURL: https://docs.python.org/3/\nText:\nDuplicate."
                    ),
                }
            ]
        },
    }
    stream = ("event: message\ndata: " + json.dumps(response) + "\n\n").encode()
    assert _results(stream) == [
        {
            "id": "web1",
            "title": "Python",
            "url": "https://docs.python.org/3/",
            "text": "First excerpt.",
        }
    ]
