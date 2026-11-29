import io
import os
import tempfile
import unittest
from contextlib import redirect_stdout
from unittest.mock import patch

from ai_sessions.cloudwork import cli, store


class CliTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.env = patch.dict(os.environ, {"AI_SESSIONS_CLOUDWORK_DIR": self.tmp.name})
        self.env.start()
        self.start = patch.object(cli.claude_cloud, "start",
                                  lambda brief, cwd: ("session_01AAAAAAAAAAAAAAAAAAAAAA", "https://x"))
        self.start.start()

    def tearDown(self):
        self.start.stop()
        self.env.stop()
        self.tmp.cleanup()

    def run_cli(self, *argv):
        out = io.StringIO()
        with redirect_stdout(out):
            code = cli.main(list(argv))
        return code, out.getvalue()

    def test_start_then_list(self):
        self.run_cli("start", "--harness", "claude", "--name", "w1", "--owner", "claude:sup", "do it")
        w = store.load()["w1"]
        self.assertEqual((w.remote_id, w.branch, w.owner), ("session_01AAAAAAAAAAAAAAAAAAAAAA",
                                                            "cloudwork/w1", "claude:sup"))
        self.assertIn("w1", self.run_cli("list")[1])

    def test_github_remote_normalised(self):
        from types import SimpleNamespace
        for raw in ("git@github.com:vandyand/brickgen.git", "https://github.com/vandyand/brickgen",
                    "https://github.com/vandyand/brickgen.git"):
            self.assertEqual(cli.github_remote("C:/r", run=lambda *a, **k: SimpleNamespace(stdout=raw)),
                             "https://github.com/vandyand/brickgen.git")
        self.assertEqual(cli.github_remote("C:/r", run=lambda *a, **k: SimpleNamespace(stdout="C:/local/x")), "")

    def test_duplicate_refused(self):
        self.run_cli("start", "--harness", "claude", "--name", "w1", "x")
        with self.assertRaises(SystemExit):
            self.run_cli("start", "--harness", "claude", "--name", "w1", "x")

    def test_bad_name_refused(self):
        with self.assertRaises(SystemExit):
            self.run_cli("start", "--harness", "claude", "--name", "W 1", "x")

    def test_codex_needs_env(self):
        with self.assertRaises(SystemExit):
            self.run_cli("start", "--harness", "codex", "--name", "c1", "x")

    def test_watch_notifies_once_per_state(self):
        self.run_cli("start", "--harness", "claude", "--name", "w1", "--owner", "claude:sup", "x")
        sent = []

        def fake_refresh(worker):
            return store.update(worker.name, state="question", summary="red or blue?")

        args = cli.build_parser().parse_args(["watch", "--once"])
        cli.watch_once(args, refresh_fn=fake_refresh, notify_fn=lambda w, s: sent.append((w.name, w.state, s)))
        cli.watch_once(args, refresh_fn=fake_refresh, notify_fn=lambda w, s: sent.append((w.name, w.state, s)))
        self.assertEqual(sent, [("w1", "question", "claude:sup")])

    def test_steer_resets_notification(self):
        self.run_cli("start", "--harness", "claude", "--name", "w1", "--owner", "claude:sup", "x")
        store.update("w1", state="question", notified_state="question")
        with patch.object(cli.claude_cloud, "steer", lambda *a: None):
            self.run_cli("steer", "w1", "blue")
        w = store.load()["w1"]
        self.assertEqual((w.state, w.notified_state), ("running", ""))


if __name__ == "__main__":
    unittest.main()
