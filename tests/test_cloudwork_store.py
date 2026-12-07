import os
import tempfile
import unittest
from unittest.mock import patch

from ai_sessions.cloudwork import store
from ai_sessions.cloudwork.brief import wrap_task


def make(name="w1", **kw):
    base = dict(
        name=name,
        harness="claude",
        remote_id="session_x",
        cwd="C:/r",
        branch="cloudwork/w1",
        task="t",
        owner=None,
        created=1.0,
    )
    base.update(kw)
    return store.Worker(**base)


class StoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.env = patch.dict(os.environ, {"AI_SESSIONS_CLOUDWORK_DIR": self.tmp.name})
        self.env.start()

    def tearDown(self):
        self.env.stop()
        self.tmp.cleanup()

    def test_round_trip(self):
        store.save(make())
        self.assertEqual(store.load()["w1"].remote_id, "session_x")

    def test_duplicate_refused(self):
        store.save(make())
        with self.assertRaises(ValueError):
            store.save(make())

    def test_replace_overwrites(self):
        store.save(make())
        store.save(make(remote_id="session_y"), replace=True)
        self.assertEqual(store.load()["w1"].remote_id, "session_y")

    def test_update_and_remove(self):
        store.save(make())
        store.update("w1", state="done", summary="ok")
        self.assertEqual(store.load()["w1"].state, "done")
        store.remove("w1")
        self.assertEqual(store.load(), {})

    def test_unknown_fields_ignored(self):
        store.save(make())
        path = store.store_dir() / "workers.json"
        path.write_text(path.read_text().replace('"state"', '"future_field": 1, "state"'))
        self.assertIn("w1", store.load())


class BriefTests(unittest.TestCase):
    def test_brief_has_protocol(self):
        text = wrap_task("add a button", "w1", "cloudwork/w1")
        for needle in (
            "cloudwork/w1",
            "CLOUDWORK: DONE",
            "CLOUDWORK: QUESTION",
            "CLOUDWORK: BLOCKED",
            "never push to main",
            "add a button",
            "git fetch origin",
            "git checkout -B cloudwork/w1 origin/HEAD",
        ):
            self.assertIn(needle, text)


if __name__ == "__main__":
    unittest.main()
