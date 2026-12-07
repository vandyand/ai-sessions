"Real SQLite thread history, identity and concurrency contracts."

import sqlite3
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from ai_sessions.messaging import store


def member(ident):
    return {"tool": "codex", "session_id": ident, "home": str(Path("test-home").resolve())}


class ThreadStoreTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        tmp_path = Path(temporary.name)
        self.tmp_path = tmp_path
        from ai_sessions.messaging.thread_store import ThreadStore

        self.enterContext(patch.object(store, "ROOT", tmp_path / "messaging"))
        self.threads = ThreadStore()

    def test_case_insensitive_names_ids_and_no_shadowing(self):
        threads = self.threads
        created = threads.create("Review", [member("a")])
        assert threads.read("review")["thread_id"] == created["thread_id"]
        assert threads.read(created["thread_id"])["name"] == "Review"
        with self.assertRaisesRegex(ValueError, "already exists"):
            threads.create("REVIEW", [member("b")])
        for invalid in ("", "has space", "-bad", created["thread_id"]):
            with self.assertRaises(ValueError):
                threads.create(invalid, [member("a")])
        with self.assertRaisesRegex(ValueError, "member"):
            threads.create("empty", [])

    def test_append_history_membership_snapshot_and_pagination(self):
        threads = self.threads
        threads.create("team", [member("a"), member("b"), member("b")])
        first, fresh = threads.append("team", member("a"), "one", "first")
        assert fresh
        assert [d["recipient"]["session_id"] for d in first["deliveries"]] == ["b"]
        assert first["deliveries"][0]["status"] == "uncertain"
        threads.leave("team", member("b"))
        threads.add("team", [member("c")])
        second, _ = threads.append("team", member("a"), "two", "second")
        assert [d["recipient"]["session_id"] for d in second["deliveries"]] == ["c"]
        assert [p["text"] for p in threads.read("team")["posts"]] == ["one", "two"]
        assert [
            p["text"] for p in threads.read("team", after=first["sequence"], limit=1)["posts"]
        ] == ["two"]
        assert [
            d["recipient"]["session_id"] for d in threads.read("team")["posts"][0]["deliveries"]
        ] == ["b"]
        with self.assertRaisesRegex(ValueError, "member"):
            threads.append("team", member("b"), "no", "third")
        with self.assertRaisesRegex(ValueError, "member"):
            threads.leave("team", member("b"))
        threads.add("team", [member("b")])
        assert len(threads.read("team")["members"]) == 3
        assert len(threads.list()) == 1

    def test_post_ids_deduplicate_without_overwriting_and_reject_conflicts(self):
        threads = self.threads
        threads.create("team", [member("a"), member("b")])
        first, fresh = threads.append("team", member("a"), "one", "same")
        threads.record_delivery("same", member("b"), {"status": "accepted"})
        repeated, fresh = threads.append("team", member("a"), "one", "same")
        assert not fresh
        assert first["post_id"] == repeated["post_id"]
        assert repeated["deliveries"][0]["status"] == "accepted"
        for sender, text in ((member("a"), "other"), (member("b"), "one")):
            with self.assertRaisesRegex(ValueError, "post ID"):
                threads.append("team", sender, text, "same")
        assert len(threads.read("team")["posts"]) == 1

    def test_concurrent_duplicate_and_distinct_posts_are_serialized(self):
        threads = self.threads
        threads.create("team", [member("a"), member("b")])
        with ThreadPoolExecutor(max_workers=8) as pool:
            results = list(
                pool.map(lambda _: threads.append("team", member("a"), "one", "same"), range(16))
            )
            list(
                pool.map(
                    lambda i: threads.append("team", member("a"), str(i), f"post-{i}"), range(16)
                )
            )
        assert sum((fresh for _, fresh in results)) == 1
        posts = threads.read("team")["posts"]
        assert len(posts) == 17
        assert len({p["sequence"] for p in posts}) == 17
        assert [p["sequence"] for p in posts] == sorted((p["sequence"] for p in posts))

    def test_posts_and_membership_events_cannot_be_edited_or_deleted(self):
        threads = self.threads
        threads.create("team", [member("a")])
        threads.append("team", member("a"), "kept", "p")
        with closing(sqlite3.connect(threads.path)) as db:
            for sql in (
                "UPDATE posts SET text='changed'",
                "DELETE FROM posts",
                "DELETE FROM member_events",
            ):
                with self.assertRaisesRegex(sqlite3.IntegrityError, "append-only"):
                    db.execute(sql)
        assert threads.read("team")["posts"][0]["text"] == "kept"

    def test_invalid_history_windows_and_unknown_threads(self):
        threads = self.threads
        for after, limit in ((-1, 5), (0, 0), (0, 1001)):
            with self.assertRaises(ValueError):
                threads.read("missing", after=after, limit=limit)
        with self.assertRaisesRegex(ValueError, "unknown thread"):
            threads.read("missing")

    def test_membership_failure_rolls_back_entire_change(self):
        threads = self.threads
        invalid = {**member("a"), "session_id": ""}
        with self.assertRaises(ValueError):
            threads.create("team", [member("a"), invalid])
        assert threads.list() == []
        threads.create("team", [member("a")])
        with self.assertRaises(ValueError):
            threads.add("team", [member("b"), invalid])
        assert [m["session_id"] for m in threads.read("team")["members"]] == ["a"]

    def test_concurrent_name_claims_have_one_winner(self):
        def claim(_):
            try:
                return self.threads.create("team", [member("a")])
            except ValueError:
                return None

        with ThreadPoolExecutor(max_workers=4) as pool:
            assert sum(r is not None for r in pool.map(claim, range(8))) == 1
        assert len(self.threads.list()) == 1
