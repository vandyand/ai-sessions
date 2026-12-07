import json
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from ai_sessions.cloudwork import claude_cloud, codex_cloud

REAL = (
    "\x1b]0;claude\x07\x1b7Created cloud session: Cloudwork probe\r\n"
    "View: https://claude.ai/code/session_01QUQt5XmQVru37LZCxa1w7x?from=cli&m=0\r\n"
    "Resume with: claude --teleport session_01QUQt5XmQVru37LZCxa1w7x\r\n\x1b(B\x1b[>4m"
)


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
            claude_cloud.steer(
                "session_01QUQt5XmQVru37LZCxa1w7x",
                "hi",
                "C:/r",
                run=lambda *a, **k: done('{"ok":false}'),
            )
        claude_cloud.steer(
            "session_01QUQt5XmQVru37LZCxa1w7x",
            "hi",
            "C:/r",
            run=lambda *a, **k: done('{"ok":true,"session_id":"x"}'),
        )

    def test_fetch_log_validates_id(self):
        with self.assertRaises(ValueError):
            claude_cloud.fetch_log(
                "session_x; rm -rf", "C:/r", run=lambda *a, **k: done("HTTP 200")
            )
        self.assertIn(
            "HTTP 200",
            claude_cloud.fetch_log(
                "session_01QUQt5XmQVru37LZCxa1w7x",
                "C:/r",
                run=lambda *a, **k: done("HTTP 200\n..."),
            ),
        )


def ok(result):
    return done(json.dumps({"ok": True, "result": result}))


@patch.object(codex_cloud, "tool_exe", lambda: "codex-cloud")
class CodexTests(unittest.TestCase):
    def test_start_sends_brief_through_a_temp_file(self):
        seen = {}

        def run(argv, **kw):
            seen["argv"] = argv
            seen["text"] = open(argv[argv.index("--text-file") + 1], encoding="utf-8").read()
            return ok({"thread_id": "thr_abc12345", "admission": {"outcome": "started"}})

        self.assertEqual(
            codex_cloud.start("THE BRIEF", "asenvcfg_1", "mid-1", run=run), "thr_abc12345"
        )
        self.assertEqual(
            seen["argv"][:6],
            ["codex-cloud", "start", "--env", "asenvcfg_1", "--message-id", "mid-1"],
        )
        self.assertEqual(seen["text"], "THE BRIEF")

    def test_tool_error_raises(self):
        bad = done(json.dumps({"ok": False, "error": "prewarm: unauthenticated"}), 1)
        with self.assertRaisesRegex(RuntimeError, "unauthenticated"):
            codex_cloud.start("b", "e", run=lambda *a, **k: bad)

    def test_classify(self):
        turn = {"id": "t1", "status": "Completed"}

        def agent(text, q=None):
            return {"turn_id": "t1", "item": {"kind": "agent", "text": text, "questions": q}}

        self.assertEqual(codex_cloud.classify([], [])[0], "starting")
        self.assertEqual(
            codex_cloud.classify([{"id": "t1", "status": "InProgress"}], [])[0], "running"
        )
        self.assertEqual(
            codex_cloud.classify([{"id": "t1", "status": "Failed", "error": "boom"}], []),
            ("error", "boom"),
        )
        self.assertEqual(
            codex_cloud.classify([turn], [agent("work\nCLOUDWORK: DONE tests 3/3")]),
            ("done", "tests 3/3"),
        )
        self.assertEqual(
            codex_cloud.classify([turn], [agent("CLOUDWORK: QUESTION which db?")])[0], "question"
        )
        self.assertEqual(
            codex_cloud.classify([turn], [agent("pick one", [{"title": "a"}])])[0], "question"
        )
        self.assertEqual(codex_cloud.classify([turn], [agent("just text")])[0], "idle")

    def test_create_environment_is_private_and_secret_free(self):
        seen = {}

        def run(argv, **kw):
            if argv[0] == "gh":
                return done("1265440789\n")
            path = argv[argv.index("--path") + 1]
            if argv[argv.index("--method") + 1] == "GET":
                return ok(
                    {
                        "status": "ok",
                        "body": {
                            "data": [
                                {
                                    "id": "e1",
                                    "repositories": [
                                        {"github_link_id": "link_x", "repository_id": "github-1"}
                                    ],
                                }
                            ]
                        },
                    }
                )
            seen["path"] = path
            seen["body"] = json.loads(
                open(argv[argv.index("--body-file") + 1], encoding="utf-8").read()
            )
            return ok(
                {
                    "status": "ok",
                    "body": {"id": "u~asenvcfg_new", "name": "repo", "status": "ready"},
                }
            )

        out = codex_cloud.create_environment("repo", "owner/repo", "main", "#!/bin/bash\n", run=run)
        self.assertEqual(out["id"], "u~asenvcfg_new")
        body = seen["body"]
        self.assertEqual(seen["path"], "/v1/environment-configs")
        self.assertEqual(body["secrets"], [])
        self.assertEqual(body["share_settings"], "private")
        self.assertEqual(body["network_policy"]["egress_rules"], [])
        self.assertEqual(
            body["repositories"][0],
            {
                "github_link_id": "link_x",
                "mount_path": "repo",
                "ref": "main",
                "repository_id": "github-1265440789",
            },
        )

    def test_create_environment_rejects_bad_repo(self):
        with self.assertRaises(ValueError):
            codex_cloud.create_environment("x", "not a repo", "main", "", run=lambda *a, **k: None)

    def test_api_error_status_raises(self):
        bad = ok(
            {"status": "HTTP status client error (400 Bad Request)", "body": {"detail": "nope"}}
        )
        with self.assertRaisesRegex(RuntimeError, "400"):
            codex_cloud.api("POST", "/v1/environment-configs", {"a": 1}, run=lambda *a, **k: bad)

    def test_send_rejects_bad_thread_id(self):
        with self.assertRaises(ValueError):
            codex_cloud.send("x; rm", "hi", run=lambda *a, **k: ok({}))


if __name__ == "__main__":
    unittest.main()
