"""sessions send enters through the stock-binary console door."""

from __future__ import annotations

import os
from pathlib import Path

import ai_sessions.harnesses.grok as grok
from ai_sessions.grok_sidecar.hook import enqueue_via_prompt_queue
from ai_sessions.grok_sidecar.interface import deliver_peer
from ai_sessions.grok_sidecar.pin import PIN_SHA256, is_pinned_file


def test_pin_rejects_the_pipe_build(tmp_path):
    other = tmp_path / "grok.exe"
    other.write_bytes(b"not-the-stock-binary")
    assert not is_pinned_file(other)
    assert len(PIN_SHA256) == 64


def test_pin_matches_stock_files_and_rejects_a_different_grok_exe(tmp_path):
    root = Path.home() / ".grok" / "bin"
    assert is_pinned_file(root / "grok-1.0.92.exe")
    assert is_pinned_file(root / "grok-stable-1.0.92.exe")
    assert is_pinned_file(root / "grok.exe")
    fake = tmp_path / "grok.exe"
    fake.write_bytes(b"retired-pipe-build")
    assert not is_pinned_file(fake)


def test_real_enqueue_refuses_an_unpinned_process():
    assert enqueue_via_prompt_queue(os.getpid(), "token-alpha") == "unavailable"
    result = deliver_peer("8554a9c4-bccc-4b26-9a38-8db40663a800", "token-alpha", pid=os.getpid())
    assert result["status"] == "unavailable"


def test_message_send_unavailable_without_pinned_process(monkeypatch):
    monkeypatch.setattr("ai_sessions.grok_sidecar.interface.session_pid", lambda session_id: None)
    result = grok.message_send(
        {"session_id": "8554a9c4-bccc-4b26-9a38-8db40663a800"},
        "token-alpha",
        "mid-1",
        {"tool": "grok", "handle": "leg-sup-1"},
    )
    assert result["status"] == "unavailable"
    assert result["message_id"] == "mid-1"


def test_message_send_submits_once_and_does_not_touch_updates(monkeypatch, tmp_path):
    calls = []

    def enqueue(pid, text):
        calls.append((pid, text))
        return "accepted"

    monkeypatch.setattr("ai_sessions.grok_sidecar.interface.session_pid", lambda session_id: 4242)
    monkeypatch.setattr(
        "ai_sessions.grok_sidecar.interface.pinned_process", lambda pid: pid == 4242
    )
    monkeypatch.setattr("ai_sessions.grok_sidecar.interface.enqueue_via_prompt_queue", enqueue)
    target = tmp_path / "updates.jsonl"
    result = grok.message_send(
        {"session_id": "8554a9c4-bccc-4b26-9a38-8db40663a800", "storage": str(target)},
        "token-alpha",
        "mid-1",
        {"tool": "grok", "handle": "leg-sup-1"},
    )
    again = deliver_peer("8554a9c4-bccc-4b26-9a38-8db40663a800", "token-alpha")
    assert result["status"] == "submitted"
    assert result["transport"] == "grok-prompt-queue"
    assert again["status"] == "accepted"
    assert calls == [
        (4242, "from leg-sup-1: token-alpha"),
        (4242, "token-alpha"),
    ]
    assert not target.exists()


def test_timeout_is_uncertain_and_is_not_retried(monkeypatch):
    calls = []

    def enqueue(pid, text):
        calls.append(text)
        raise TimeoutError

    monkeypatch.setattr("ai_sessions.grok_sidecar.interface.session_pid", lambda session_id: 7)
    monkeypatch.setattr("ai_sessions.grok_sidecar.interface.pinned_process", lambda pid: True)
    monkeypatch.setattr("ai_sessions.grok_sidecar.interface.enqueue_via_prompt_queue", enqueue)
    result = grok.message_send({"session_id": "s"}, "token", "mid", {"tool": "grok"})
    assert result["status"] == "uncertain"
    assert calls == ["token"]


def test_sessions_send_refuses_unpinned_grok_without_a_catalog_scan(monkeypatch):
    from ai_sessions.messaging import cli as messaging_cli
    from ai_sessions.messaging.store import ReceiverNotFound

    monkeypatch.setattr(messaging_cli, "reachable", lambda enrich=False: [])

    def missing(*args, **kwargs):
        raise ReceiverNotFound("no")

    def scan(*args, **kwargs):
        raise AssertionError("catalog scan")

    monkeypatch.setattr(messaging_cli.store, "resolve", missing)
    monkeypatch.setattr(messaging_cli, "_fresh_receiver", scan)
    monkeypatch.setattr("ai_sessions.grok_sidecar.interface.session_pid", lambda session_id: None)
    try:
        messaging_cli.send_message("grok:00000000-0000-4000-8000-000000000099", "token-alpha", None)
    except ValueError as error:
        assert "pinned" in str(error)
    else:
        raise AssertionError("expected unavailable")


def test_console_records_carry_characters_outside_the_bmp():
    from ai_sessions.grok_sidecar import hook

    records = hook._records("a\U0001f600")
    units = [r.Event.KeyEvent.uChar.UnicodeChar for r in records if r.Event.KeyEvent.bKeyDown]
    assert units == ["a", "\ud83d", "\ude00", "\r"]
