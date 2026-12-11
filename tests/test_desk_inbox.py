import json
import threading
from http.server import ThreadingHTTPServer
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

import pytest

from ai_sessions.desk import inbox
from ai_sessions.desk.requests import DELEGATE, RequestStore
from ai_sessions.desk.store import Store

ACTOR = {"tool": "codex", "session_id": "supervisor"}


def ask(**changes):
    return {
        "kind": "choice",
        "task": "capstone",
        "question": "Which run <first>?",
        "context": "The previous run timed out.",
        "rationale": "Budget.",
        "recommendation": "Replay: cheaper",
        "recommendation_reason": "It settles the question first.",
        "continues": "Offline work continues.",
        "options": [
            {"label": "Replay", "consequence": "Two hours."},
            {"label": "Full run", "consequence": "Eight hours."},
        ],
        "evidence": ["https://example.com/report", "C:/runs/report.md"],
        **changes,
    }


@pytest.fixture
def store(tmp_path):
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
    return store


def opened(store, request_id="r1", **changes):
    return RequestStore(store).open("demo", request_id, ACTOR, ask(**changes), f"op-{request_id}")


def test_resolve_maps_buttons_to_valid_answers(store):
    item = opened(store)
    assert inbox.resolve(item, "recommendation") == ("answer", "Replay")
    assert inbox.resolve(item, "option", "full run") == ("answer", "Full run")
    assert inbox.resolve(item, "judgment") == ("answer", DELEGATE)
    assert inbox.resolve(item, "text", text="replay") == ("answer", "Replay")
    assert inbox.resolve(item, "text", text="Do neither yet") == ("clarify", "Do neither yet")
    with pytest.raises(ValueError):
        inbox.resolve(item, "option", "Something else")
    guidance = opened(store, "r2", kind="guidance", options=[], recommendation="Ship it")
    assert inbox.resolve(guidance, "recommendation") == (
        "answer",
        "Go with your recommendation: Ship it",
    )
    approval = opened(
        store,
        "r3",
        kind="approval",
        options=[],
        scope="one run",
        limit="1 hour",
        recommendation="Approve, the budget is small",
    )
    assert inbox.resolve(approval, "recommendation") == ("answer", "approve")


def test_delegate_answer_is_accepted_for_every_kind_and_queues_handoff(store):
    opened(store, "r1")
    opened(store, "r2", kind="approval", options=[], scope="one run", limit="1 hour")
    for request_id in ("r1", "r2"):
        result = inbox.submit(
            store,
            {"desk": "demo", "id": request_id, "revision": "1", "turn": "0", "mode": "judgment"},
        )
        assert DELEGATE in result
    rows = {r["id"]: r for r in store.get("demo")["explicit_requests"]}
    assert rows["r1"]["state"] == rows["r2"]["state"] == "answered"
    handoffs = RequestStore(store).handoffs("demo")
    assert [h["text"] for h in handoffs] == [DELEGATE, DELEGATE]


def test_stale_revision_is_refused(store):
    opened(store)
    with pytest.raises(Exception, match="changed"):
        inbox.submit(
            store, {"desk": "demo", "id": "r1", "revision": "1", "turn": "5", "mode": "judgment"}
        )


def test_collect_and_page(store):
    opened(store, "r1")
    opened(store, "r2")
    inbox.submit(
        store,
        {
            "desk": "demo",
            "id": "r2",
            "revision": "1",
            "turn": "0",
            "mode": "option",
            "value": "Replay",
        },
    )
    data = inbox.collect(store)
    assert [e["id"] for e in data["open"]] == ["r1"]
    assert [e["id"] for e in data["closed"]] == ["r2"]
    html = inbox.page(data, "tok")
    assert "Which run &lt;first&gt;?" in html and "<first>" not in html
    assert '<a href="https://example.com/report"' in html
    assert "Go with your recommendation" in html and "(1) Decisions" in html


def _serve(store):
    stop = threading.Event()
    server = ThreadingHTTPServer(("127.0.0.1", 0), None)
    port = server.server_address[1]
    server.RequestHandlerClass = inbox.make_handler(store, "tok", port, stop)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, port


def test_server_checks_host_and_token(store):
    opened(store)
    server, port = _serve(store)
    try:
        base = f"http://127.0.0.1:{port}"
        assert json.loads(urlopen(base + "/count").read()) == {"open": 1}
        with pytest.raises(HTTPError) as caught:
            urlopen(Request(base + "/count", headers={"Host": "evil.example"}))
        assert caught.value.code == 403
        form = {"desk": "demo", "id": "r1", "revision": "1", "turn": "0", "mode": "judgment"}
        urlopen(base + "/answer", data=urlencode({**form, "token": "wrong"}).encode()).read()
        assert store.get("demo")["explicit_requests"][0]["state"] == "open"
        body = urlopen(base + "/answer", data=urlencode({**form, "token": "tok"}).encode()).read()
        assert b"Sent to demo" in body
        assert store.get("demo")["explicit_requests"][0]["state"] == "answered"
    finally:
        server.shutdown()


def _wait_idle(ask_module, desk, request_id):
    import time

    for _ in range(200):
        if not ask_module.busy(desk, request_id):
            return
        time.sleep(0.01)
    raise AssertionError("ask never finished")


def test_ask_records_conversation_and_answer_carries_it(store):
    from ai_sessions.desk import ask

    opened(store)
    seen = {}

    def fake(text, cwd):
        seen["prompt"] = text
        return "Replay costs **two hours**; see https://example.com/x."

    ask.ask(store, "demo", "r1", "How long is the replay?", runner=fake)
    _wait_idle(ask, "demo", "r1")
    turns = ask.conversation(store, "demo", "r1")
    assert [t["role"] for t in turns] == ["human", "assistant"]
    assert "How long is the replay?" in seen["prompt"] and "read-only" in seen["prompt"]
    html = inbox.thread(turns, None)
    assert "<b>two hours</b>" in html and 'href="https://example.com/x"' in html
    result = inbox.submit(
        store,
        {
            "desk": "demo",
            "id": "r1",
            "revision": "1",
            "turn": "0",
            "mode": "option",
            "value": "Replay",
            "text": "Start after 6 PM",
        },
    )
    assert "with your conversation" in result
    handoff = RequestStore(store).handoffs("demo")[0]
    assert handoff["text"] == "Replay"
    assert "How long is the replay?" in handoff["conversation"]
    assert "note sent with the answer): Start after 6 PM" in handoff["conversation"]
    row = store.get("demo")["explicit_requests"][0]
    assert row["conversations"][0]["text"] == handoff["conversation"]


def test_ask_failure_is_shown_and_one_question_at_a_time(store):
    import threading

    from ai_sessions.desk import ask

    opened(store)
    gate = threading.Event()

    def slow(text, cwd):
        gate.wait(5)
        raise RuntimeError("no answer within 10 minutes")

    ask.ask(store, "demo", "r1", "first", runner=slow)
    with pytest.raises(ValueError, match="still answering"):
        ask.ask(store, "demo", "r1", "second", runner=slow)
    gate.set()
    _wait_idle(ask, "demo", "r1")
    last = ask.conversation(store, "demo", "r1")[-1]
    assert last["error"] and "10 minutes" in last["text"]
    assert ask.transcript_text(ask.conversation(store, "demo", "r1")) == "Andrew: first"


def test_server_ask_endpoint(store):
    from ai_sessions.desk import ask

    opened(store)
    stop = threading.Event()
    server = ThreadingHTTPServer(("127.0.0.1", 0), None)
    port = server.server_address[1]
    server.RequestHandlerClass = inbox.make_handler(
        store, "tok", port, stop, runner=lambda text, cwd: "Two hours."
    )
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        base = f"http://127.0.0.1:{port}"
        form = {"desk": "demo", "id": "r1", "text": "How long?"}
        with pytest.raises(HTTPError):
            urlopen(base + "/ask", data=urlencode({**form, "token": "bad"}).encode())
        urlopen(base + "/ask", data=urlencode({**form, "token": "tok"}).encode()).read()
        _wait_idle(ask, "demo", "r1")
        chat = json.loads(urlopen(base + "/chat?desk=demo&id=r1").read())
        assert not chat["busy"] and "Two hours." in chat["html"]
        assert "Two hours." in urlopen(base + "/").read().decode()
    finally:
        server.shutdown()
