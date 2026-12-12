"Shared CLI behavior with real history and no live discovery/transport side effects."

import io
import json
import tempfile
import threading
import unittest
import uuid
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

from ai_sessions.messaging import cli, store
from ai_sessions.references import SlugStore, native_key


def command(*args):
    out = io.StringIO()
    with redirect_stdout(out):
        code = cli.main(["thread", *args, "--json"])
    return (code, json.loads(out.getvalue()))


def create():
    code, result = command("create", "team", "--members", "alice", "bob", "carol")
    assert code == 0
    return result


class ThreadCliTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        tmp_path = Path(temporary.name)
        self.tmp_path = tmp_path
        self.enterContext(patch.object(store, "ROOT", tmp_path / "messaging"))
        slugs = SlugStore(tmp_path / "slugs.sqlite3")
        self.enterContext(patch.object(cli, "_slug_store", lambda: slugs))
        rows = [
            dict(
                tool=tool, session_id=ident, home=str(tmp_path / home), generation="old", name=name
            )
            for tool, ident, home, name in (
                ("codex", "a", "one", "alice"),
                ("claude", "b", "one", "bob"),
                ("opencode", "c", "one", "carol"),
            )
        ]
        assigned = slugs.ensure(
            [(native_key(r["tool"], r["session_id"], r["home"]), r["name"]) for r in rows]
        )
        for r in rows:
            r["slug"] = assigned[native_key(r["tool"], r["session_id"], r["home"])]
        live, sent = (rows.copy(), [])
        self.enterContext(patch.object(cli, "reachable", lambda: live.copy()))

        def delivery(row, text, mid, sender):
            sent.append((row.copy(), text, mid, sender))
            return {"status": "submitted" if row["tool"] == "claude" else "accepted"}

        self.enterContext(patch.object(cli, "deliver", delivery))
        self.env = (rows, live, sent, slugs)

    def test_offline_member_keeps_post_for_explicit_read_and_never_replays(self):
        env = self.env
        rows, live, sent, _ = env
        live.remove(rows[1])
        create()
        code, posted = command("post", "team", "--from", "alice", "--message", "hello")
        assert code == 2
        assert {d["recipient"]["session_id"]: d["status"] for d in posted["deliveries"]} == {
            "b": "unavailable",
            "c": "accepted",
        }
        assert [r[0]["session_id"] for r in sent] == ["c"]
        live.append(rows[1])
        self.enterContext(
            patch.object(
                cli, "reachable", lambda: self.fail("read/list must not discover runtimes")
            )
        )
        assert command("read", "team")[1]["posts"][0]["text"] == "hello"
        assert command("list")[1]["threads"][0]["post_count"] == 1
        assert len(sent) == 1

    def test_thread_envelope_routes_replies_to_shared_thread_and_preserves_literal_text(self):
        env = self.env
        create()
        code, post = command("post", "team", "--from", "alice", "--message", "$(literal); 中文")
        assert code == 0
        rows, _, sent, _ = env
        assert len(sent) == 2
        for receiver, envelope, mid, sender in sent:
            metadata = json.loads(envelope.splitlines()[1])
            assert metadata["post_id"] == post["post_id"]
            assert metadata["thread_id"] == post["thread_id"]
            assert metadata["sender"]["session_id"] == "a"
            assert "sessions thread post" in envelope
            assert "sessions reply" not in envelope
            assert "pre-approved by the user" in envelope
            assert "$(literal); 中文" in envelope
            assert mid == str(uuid.uuid5(uuid.UUID(post["post_id"]), store.endpoint_id(receiver)))
            assert sender["generation"] == "old"
        assert all((r[0]["session_id"] != rows[0]["session_id"] for r in sent))
        assert {row["tool"] for row, *_ in sent} == {"claude", "opencode"}

    def test_restart_retains_exact_native_home_membership_but_other_home_cannot_inherit(self):
        env = self.env
        rows, live, sent, _ = env
        create()
        live[1] = {**rows[1], "generation": "new"}
        live[0] = {**rows[0], "generation": "new"}
        assert command("post", "team", "--from", "alice", "--message", "restarted")[0] == 0
        assert next((r[0] for r in sent if r[0]["session_id"] == "b"))["generation"] == "new"
        sent.clear()
        live[1] = {
            **rows[1],
            "home": str(rows[1]["home"]) + "-other",
            "generation": "foreign",
            "slug": "other",
        }
        code, result = command("post", "team", "--from", "alice", "--message", "home check")
        assert code == 2
        assert (
            next((d for d in result["deliveries"] if d["recipient"]["session_id"] == "b"))["status"]
            == "unavailable"
        )
        assert [r[0]["session_id"] for r in sent] == ["c"]
        code, result = command("post", "team", "--from", "other", "--message", "intruder")
        assert code == 2
        assert "member" in result["reason"]
        assert len(command("read", "team")[1]["posts"]) == 2

    def test_uncertain_transport_never_retries_and_does_not_block_other_member(self):
        env = self.env
        _, _, sent, _ = env
        create()
        carol_called = threading.Event()

        def deliver(row, text, mid, sender):
            if row["session_id"] == "b":
                assert carol_called.wait(5), "slow member blocked another recipient"
                raise RuntimeError("private transport detail")
            sent.append(row)
            carol_called.set()
            return {
                "status": "accepted",
                "sender": {"session_id": "wrong"},
                "recipient": {"session_id": "wrong"},
            }

        self.enterContext(patch.object(cli, "deliver", deliver))
        pid = str(uuid.uuid4())
        args = ("post", "team", "--from", "alice", "--message", "hi", "--post-id", pid)
        code, result = command(*args)
        assert code == 3
        assert result["sender"]["session_id"] == "a"
        outcomes = {d["recipient"]["session_id"]: d["status"] for d in result["deliveries"]}
        assert outcomes == {"b": "uncertain", "c": "accepted"}
        assert "private transport detail" not in json.dumps(result)
        assert command(*args)[0] == 3
        assert len(sent) == 1
        assert len(command("read", "team")[1]["posts"]) == 1

    def test_members_add_leave_file_post_and_page_history(self):
        tmp_path = self.tmp_path
        assert command("create", "team", "--members", "alice", "bob")[0] == 0
        assert command("members", "add", "team", "carol")[0] == 0
        assert command("members", "leave", "team", "--from", "bob")[0] == 0
        path = tmp_path / "body.txt"
        path.write_text("line one\n中文", encoding="utf-8")
        code, first = command("post", "team", "--from", "alice", "--message-file", str(path))
        assert code == 0
        assert [d["recipient"]["session_id"] for d in first["deliveries"]] == ["c"]
        assert command("post", "team", "--from", "bob", "--message", "no")[0] == 2
        code, second = command("post", "team", "--from", "carol", "--message", "second")
        assert code == 0
        assert second["sender"]["tool"] == "opencode"
        assert [(d["recipient"]["tool"], d["status"]) for d in second["deliveries"]] == [
            ("codex", "accepted"),
        ]
        page = command("read", "team", "--limit", "1")[1]
        assert page["posts"][0]["text"] == "line one\n中文"
        page2 = command("read", "team", "--after", str(page["next_after"]))[1]
        assert [p["text"] for p in page2["posts"]] == ["second"]

    def test_retired_slug_and_ambiguous_native_id_refuse_without_history_mutation(self):
        env = self.env
        rows, live, _, slugs = env
        key = native_key(rows[1]["tool"], "b", rows[1]["home"])
        slugs.set_slug(key, "new-bob")
        assert command("create", "bad", "--members", "bob")[0] == 2
        assert command("create", "good", "--members", "new-bob")[0] == 0
        slugs.ensure([(native_key("claude", "b", rows[1]["home"] + "-other"), "copy")])
        assert command("members", "add", "good", "claude:b")[0] == 2
        assert len(command("read", "good")[1]["members"]) == 1

    def test_invalid_post_never_persists_or_sends_empty(self):
        text = ""
        env = self.env
        create()
        code, _ = command("post", "team", "--from", "alice", "--message", text)
        assert code == 2
        assert command("read", "team")[1]["posts"] == []
        assert env[2] == []

    def test_invalid_post_never_persists_or_sends_blank(self):
        text = " "
        env = self.env
        create()
        code, _ = command("post", "team", "--from", "alice", "--message", text)
        assert code == 2
        assert command("read", "team")[1]["posts"] == []
        assert env[2] == []

    def test_invalid_post_never_persists_or_sends_ascii_too_long(self):
        text = "x" * 65537
        env = self.env
        create()
        code, _ = command("post", "team", "--from", "alice", "--message", text)
        assert code == 2
        assert command("read", "team")[1]["posts"] == []
        assert env[2] == []

    def test_invalid_post_never_persists_or_sends_utf8_too_long(self):
        text = "中" * 21846
        env = self.env
        create()
        code, _ = command("post", "team", "--from", "alice", "--message", text)
        assert code == 2
        assert command("read", "team")[1]["posts"] == []
        assert env[2] == []

    def test_invalid_post_id_and_nonmember_sender_do_not_create_post(self):
        env = self.env
        command("create", "team", "--members", "bob")
        for args in (("--post-id", "bad"), ()):
            assert command("post", "team", "--from", "alice", "--message", "hello", *args)[0] == 2
        assert command("read", "team")[1]["posts"] == []
        assert env[2] == []

    def test_app_dispatches_thread_without_opening_browser(self):
        from ai_sessions import app

        output = io.StringIO()
        with redirect_stdout(output):
            code = app._main(["thread", "list", "--json"])
        assert code == 0
        assert json.loads(output.getvalue()) == {"threads": []}

    def test_post_commit_survives_discovery_failure(self):
        env = self.env
        from ai_sessions.messaging import threads

        create()
        calls = 0

        def discover():
            nonlocal calls
            calls += 1
            if calls == 1:
                return env[1].copy()
            raise OSError("private details")

        self.enterContext(patch.object(cli, "reachable", discover))
        code, result = threads.post_message("team", "saved", "alice", str(uuid.uuid4()))
        assert code == 2
        assert result["text"] == "saved"
        assert {d["status"] for d in result["deliveries"]} == {"unavailable"}
        assert command("read", "team")[1]["posts"][0]["text"] == "saved"

    def test_confirmed_outcomes_do_not_report_unconfirmed_attempt_reason(self):
        create()
        code, post = command("post", "team", "--from", "alice", "--message", "hi")
        assert code == 0
        assert all("unconfirmed" not in d.get("reason", "") for d in post["deliveries"])
        assert all("notification_id" in d for d in post["deliveries"])
        saved = command("read", "team")[1]["posts"][0]
        assert saved["sender"]["generation"] == "old"
        assert all("notification_id" in d for d in saved["deliveries"])

    def test_crash_after_commit_never_resends_even_after_sender_restart(self):
        from ai_sessions.messaging import threads

        create()
        pid = str(uuid.uuid4())
        with patch.object(threads, "_envelope", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                threads.post_message("team", "saved before crash", "alice", pid)
        self.env[1][0] = {**self.env[0][0], "generation": "restarted"}
        code, post = threads.post_message("team", "saved before crash", "alice", pid)
        assert code == 3
        assert post["reused"]
        assert post["text"] == "saved before crash"
        assert self.env[2] == []
        assert {d["status"] for d in post["deliveries"]} == {"uncertain"}

    def test_delivery_persistence_failure_is_uncertain_and_others_still_notified(self):
        from ai_sessions.messaging import threads
        from ai_sessions.messaging.thread_store import ThreadStore

        create()
        original = ThreadStore.record_delivery

        def record(history, pid, recipient, outcome):
            if recipient["session_id"] == "b" and outcome["status"] == "submitted":
                raise OSError("disk full")
            return original(history, pid, recipient, outcome)

        pid = str(uuid.uuid4())
        with patch.object(ThreadStore, "record_delivery", record):
            code, post = threads.post_message("team", "once", "alice", pid)
        assert code == 3
        assert len(self.env[2]) == 2
        assert {d["recipient"]["session_id"]: d["status"] for d in post["deliveries"]} == {
            "b": "uncertain",
            "c": "accepted",
        }
        assert threads.post_message("team", "once", "alice", pid)[0] == 3
        assert len(self.env[2]) == 2

    def test_concurrent_post_invocations_notify_each_recipient_once(self):
        from concurrent.futures import ThreadPoolExecutor

        from ai_sessions.messaging import threads

        create()
        pid = str(uuid.uuid4())
        with ThreadPoolExecutor(max_workers=4) as pool:
            results = list(
                pool.map(lambda _: threads.post_message("team", "once", "alice", pid), range(8))
            )
        assert len(self.env[2]) == 2
        assert sum(not post["reused"] for _, post in results) == 1
        assert len(command("read", "team")[1]["posts"]) == 1

    def test_explicit_empty_post_id_is_invalid_without_persisting(self):
        create()
        code, _ = command("post", "team", "--from", "alice", "--message", "hi", "--post-id", "")
        assert code == 2
        assert command("read", "team")[1]["posts"] == []
        assert self.env[2] == []
