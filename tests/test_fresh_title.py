from types import SimpleNamespace

import ai_sessions.handle_lookup as lookup
from ai_sessions.model import NativeSession


def test_fresh_title_rereads_native_title(monkeypatch):
    calls = []

    def rediscover(context, refs):
        calls.extend(refs)
        return [
            NativeSession(
                tool="grok",
                session_id="abc",
                title="Generated later",
                cwd="C:/work",
                updated=1,
                created=1,
                preview="Generated later",
                named=False,
                storage="C:/work/updates.jsonl",
            )
        ]

    adapter = SimpleNamespace(rediscover=rediscover)
    monkeypatch.setattr(lookup.REGISTRY, "get", lambda tool: adapter)
    item = SimpleNamespace(tool="grok", session_id="abc", storage="C:/work/updates.jsonl", title="")
    assert lookup.fresh_title(item) == "Generated later"
    assert calls[0].session_id == "abc"


def test_fresh_title_is_empty_when_rereading_fails(monkeypatch):
    def rediscover(context, refs):
        raise OSError("gone")

    monkeypatch.setattr(lookup.REGISTRY, "get", lambda tool: SimpleNamespace(rediscover=rediscover))
    item = SimpleNamespace(tool="grok", session_id="abc", storage="x", title="")
    assert lookup.fresh_title(item) == ""
