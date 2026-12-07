import json
import os
import queue
import subprocess
import threading

import pytest

from ai_sessions.harnesses import codex
from ai_sessions.harnesses.messaging_rpc import native_executable


@pytest.mark.skipif(
    os.environ.get("AI_SESSIONS_REAL_CODEX_REWIND_TEST") != "1",
    reason="requires an installed native Codex CLI",
)
def test_shared_server_releases_then_migrates_and_rewinds(tmp_path, monkeypatch):
    session_id = "019f6162-c0c1-7520-b4d4-0c7a0b46d359"
    path = (
        tmp_path
        / "sessions"
        / "2026"
        / "07"
        / "14"
        / (f"rollout-2026-07-14T16-08-54-{session_id}.jsonl")
    )
    path.parent.mkdir(parents=True)
    records = [
        {
            "timestamp": "2026-07-14T16:08:54.358Z",
            "type": "session_meta",
            "payload": {
                "id": session_id,
                "timestamp": "2026-07-14T16:08:54.358Z",
                "cwd": str(tmp_path),
                "originator": "codex_cli_rs",
                "cli_version": "0.147.0",
                "source": "cli",
                "model_provider": "openai",
            },
        },
        {
            "timestamp": "2026-07-14T16:09:00.000Z",
            "type": "event_msg",
            "payload": {
                "type": "user_message",
                "message": "Synthetic question",
                "images": [],
                "local_images": [],
                "text_elements": [],
            },
        },
        {
            "timestamp": "2026-07-14T16:09:00.001Z",
            "type": "response_item",
            "payload": {
                "type": "message",
                "role": "user",
                "content": [{"type": "input_text", "text": "Synthetic question"}],
            },
        },
    ]
    path.write_text("".join(json.dumps(record) + "\n" for record in records), encoding="utf-8")
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    monkeypatch.setattr(codex, "MIGRATE_BUSY_WAIT_SECONDS", 15)
    monkeypatch.setattr(codex, "MIGRATE_BUSY_RETRY_SECONDS", 0.5)
    executable = native_executable()
    process = subprocess.Popen(
        [executable, "-c", "thread_unload_delay_secs=2", "app-server"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
        encoding="utf-8",
    )
    responses = queue.Queue()

    def reader():
        for line in process.stdout:
            try:
                responses.put(json.loads(line))
            except ValueError:
                continue

    threading.Thread(target=reader, daemon=True).start()

    def call(request_id, method, params):
        process.stdin.write(
            json.dumps({"id": request_id, "method": method, "params": params}) + "\n"
        )
        process.stdin.flush()
        while True:
            result = responses.get(timeout=20)
            if result.get("id") == request_id:
                assert "error" not in result, result.get("error")
                return result["result"]

    try:
        call(1, "initialize", {"clientInfo": {"name": "rewind-fixture", "version": "1"}})
        process.stdin.write('{"method":"initialized"}\n')
        process.stdin.flush()
        call(2, "thread/resume", {"threadId": session_id, "excludeTurns": True})
        call(3, "thread/unsubscribe", {"threadId": session_id})
        progress = []
        result = codex.upgrade_storage(
            session_id=session_id,
            storage=str(path),
            command=(executable,),
            report=progress.append,
            checkpoints={},
        )
        assert any("waiting" in message for message in progress)
        assert any("can be rewound" in message for message in result.notices)
        call(4, "thread/resume", {"threadId": session_id, "excludeTurns": True})
        turns = call(5, "thread/turns/list", {"threadId": session_id})["data"]
        assert len(turns) == 1
        call(6, "thread/revert", {"threadId": session_id, "beforeTurnId": turns[0]["id"]})
        assert call(7, "thread/turns/list", {"threadId": session_id})["data"] == []
    finally:
        process.terminate()
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=5)
