import unittest
from types import SimpleNamespace
from unittest.mock import patch

from ai_sessions.cloudwork import claude_cloud, codex_cloud

REAL = ("\x1b]0;claude\x07\x1b7Created cloud session: Cloudwork probe\r\n"
        "View: https://claude.ai/code/session_01QUQt5XmQVru37LZCxa1w7x?from=cli&m=0\r\n"
        "Resume with: claude --teleport session_01QUQt5XmQVru37LZCxa1w7x\r\n\x1b(B\x1b[>4m")


class FakeProc:
    def __init__(self, chunks):
        self.chunks = list(chunks)
        self.terminated = False

    def read(self, n):
        if not self.chunks:
            raise EOFError
        return self.chunks.pop(0)

    def isalive(self):
        return not self.terminated

    def terminate(self, force=False):
        self.terminated = True


def done(stdout="", code=0, stderr=""):
    return SimpleNamespace(stdout=stdout, stderr=stderr, returncode=code)


@patch.object(claude_cloud, "claude_exe", lambda: "claude")
class ClaudeTests(unittest.TestCase):
    def test_parse_real_output(self):
        sid, url = claude_cloud.parse_session(REAL)
        self.assertEqual(sid, "session_01QUQt5XmQVru37LZCxa1w7x")
        self.assertTrue(url.startswith("https://claude.ai/code/session_01QUQt5XmQVru37LZCxa1w7x"))

    def test_start_reads_id_and_stops_process(self):
        proc = FakeProc([REAL[:40], REAL[40:]])
        sid, _ = claude_cloud.start("brief", "C:/r", spawn=lambda argv, cwd: proc)
        self.assertEqual(sid, "session_01QUQt5XmQVru37LZCxa1w7x")
        self.assertTrue(proc.terminated)

    def test_start_without_id_raises_and_stops(self):
        proc = FakeProc(["Error: not signed in\r\n"])
        with self.assertRaises(RuntimeError):
            claude_cloud.start("brief", "C:/r", timeout=1, spawn=lambda argv, cwd: proc)
        self.assertTrue(proc.terminated)

    def test_start_times_out_when_read_blocks(self):
        import threading

        class Silent(FakeProc):
            def read(self, n):
                threading.Event().wait(30)
                return ""

        proc = Silent([])
        with self.assertRaises(RuntimeError):
            claude_cloud.start("brief", "C:/r", timeout=1, spawn=lambda argv, cwd: proc)
        self.assertTrue(proc.terminated)

    def test_start_survives_already_exited_process(self):
        class Exited(FakeProc):
            def terminate(self, force=False):
                raise PermissionError(5, "Access is denied")

        sid, _ = claude_cloud.start("b", "C:/r", spawn=lambda argv, cwd: Exited([REAL]))
        self.assertEqual(sid, "session_01QUQt5XmQVru37LZCxa1w7x")

    def test_steer_rejects_not_ok(self):
        with self.assertRaises(RuntimeError):
            claude_cloud.steer("session_01QUQt5XmQVru37LZCxa1w7x", "hi", "C:/r",
                               run=lambda *a, **k: done('{"ok":false}'))
        claude_cloud.steer("session_01QUQt5XmQVru37LZCxa1w7x", "hi", "C:/r",
                           run=lambda *a, **k: done('{"ok":true,"session_id":"x"}'))

    def test_fetch_log_validates_id(self):
        with self.assertRaises(ValueError):
            claude_cloud.fetch_log("session_x; rm -rf", "C:/r", run=lambda *a, **k: done("HTTP 200"))
        self.assertIn("HTTP 200", claude_cloud.fetch_log("session_01QUQt5XmQVru37LZCxa1w7x", "C:/r",
                                                         run=lambda *a, **k: done("HTTP 200\n...")))


@patch.object(codex_cloud, "codex_exe", lambda: "codex")
class CodexTests(unittest.TestCase):
    def test_start_builds_command(self):
        seen = {}

        def run(argv, **kw):
            seen["argv"] = argv
            return done("Submitted https://chatgpt.com/codex/tasks/task_e_0123abcd4567")

        task = codex_cloud.start("brief", "C:/r", "env1", attempts=3, branch="cloudwork/w", run=run)
        self.assertEqual(task, "task_e_0123abcd4567")
        self.assertEqual(seen["argv"][:9],
                         ["codex", "cloud", "exec", "--env", "env1", "--attempts", "3", "--branch", "cloudwork/w"])

    def test_failure_raises(self):
        with self.assertRaises(RuntimeError):
            codex_cloud.start("b", "C:/r", "e", run=lambda *a, **k: done("", 1, "no cloud environments"))


if __name__ == "__main__":
    unittest.main()
