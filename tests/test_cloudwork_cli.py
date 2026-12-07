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
        self.start = patch.object(
            cli.claude_cloud,
            "start",
            lambda brief, cwd: ("session_01AAAAAAAAAAAAAAAAAAAAAA", "https://x"),
        )
        self.start.start()
        # Never reach the live routines API from tests (this worktree has a GitHub origin).
        self.rstart = patch.object(
            cli.routines,
            "start",
            lambda brief, remote, cwd: ("cse_01AAAAAAAAAAAAAAAAAAAAAA", "https://x"),
        )
        self.rstart.start()

    def tearDown(self):
        self.rstart.stop()
        self.start.stop()
        self.env.stop()
        self.tmp.cleanup()

    def test_start_adopts_routine_session_and_steers_brief(self):
        sent = []
        with patch.object(cli.claude_cloud, "steer", lambda sid, msg, cwd: sent.append((sid, msg))):
            code, _ = self.run_cli(
                "start",
                "--harness",
                "claude",
                "--name",
                "w9",
                "--cwd",
                self.tmp.name,
                "--session",
                "cse_01BBBBBBBBBBBBBBBBBBBBBB",
                "do the thing",
            )
        self.assertEqual(code, 0)
        self.assertEqual(store.load()["w9"].remote_id, "cse_01BBBBBBBBBBBBBBBBBBBBBB")
        self.assertIn("do the thing", sent[0][1])

    def run_cli(self, *argv):
        out = io.StringIO()
        with redirect_stdout(out):
            code = cli.main(list(argv))
        return code, out.getvalue()

    def test_start_then_list(self):
        self.run_cli(
            "start", "--harness", "claude", "--name", "w1", "--owner", "claude:sup", "do it"
        )
        w = store.load()["w1"]
        self.assertEqual(
            (w.remote_id, w.branch, w.owner),
            ("session_01AAAAAAAAAAAAAAAAAAAAAA", "cloudwork/w1", "claude:sup"),
        )
        self.assertIn("w1", self.run_cli("list")[1])

    def test_github_remote_normalised(self):
        from types import SimpleNamespace

        for raw in (
            "git@github.com:vandyand/brickgen.git",
            "https://github.com/vandyand/brickgen",
            "https://github.com/vandyand/brickgen.git",
        ):
            self.assertEqual(
                cli.github_remote("C:/r", run=lambda *a, **k: SimpleNamespace(stdout=raw)),
                "https://github.com/vandyand/brickgen.git",
            )
        self.assertEqual(
            cli.github_remote("C:/r", run=lambda *a, **k: SimpleNamespace(stdout="C:/local/x")), ""
        )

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

    def test_codex_best_of_n_starts_separate_workers_and_branches(self):
        briefs = []
        with patch.object(
            cli.codex_cloud,
            "start",
            lambda brief, env: briefs.append(brief) or f"thr_{len(briefs):08d}",
        ):
            self.run_cli(
                "start",
                "--harness",
                "codex",
                "--env",
                "asenvcfg_1",
                "--name",
                "m",
                "--attempts",
                "3",
                "x",
            )
        workers = store.load()
        self.assertEqual(sorted(workers), ["m-1", "m-2", "m-3"])
        self.assertEqual(workers["m-2"].branch, "cloudwork/m-2")
        self.assertIn("cloudwork/m-3", briefs[2])

    def test_watch_notifies_once_per_state(self):
        self.run_cli("start", "--harness", "claude", "--name", "w1", "--owner", "claude:sup", "x")
        sent = []

        def fake_refresh(worker):
            return store.update(worker.name, state="question", summary="red or blue?")

        args = cli.build_parser().parse_args(["watch", "--once"])
        cli.watch_once(
            args, refresh_fn=fake_refresh, notify_fn=lambda w, s: sent.append((w.name, w.state, s))
        )
        cli.watch_once(
            args, refresh_fn=fake_refresh, notify_fn=lambda w, s: sent.append((w.name, w.state, s))
        )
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
