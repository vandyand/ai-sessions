import json
import os
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from ai_sessions.cloudwork import claude_cloud, routines

CREATE_OUT = (
    'HTTP 200\n{"outcome":"CREATE_TRIGGER_OUTCOME_CREATED","trigger":{"id":"trig_01U5gVnUK6L7CPiCBxoWVe82",'
    '"name":"cloudwork: vandyand/meme-generator"}}\n'
)
RUN_OUT = (
    'HTTP 200\n{"conversation_id":"","session_id":"cse_01QUQt5bYdQaDu3EZsC3DbYs",'
    '"trigger":{"id":"trig_01U5gVnUK6L7CPiCBxoWVe82"}}\n'
)
STEER_OUT = (
    '{"ok":true,"session_id":"cse_01QUQt5bYdQaDu3EZsC3DbYs","url":"https://claude.ai/code/x"}\n'
)


class FakeRun:
    def __init__(self, outputs):
        self.outputs = list(outputs)
        self.calls = []

    def __call__(self, argv, **kwargs):
        self.calls.append(argv)
        return SimpleNamespace(returncode=0, stdout=self.outputs.pop(0), stderr="")


class RoutineTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.env = patch.dict(os.environ, {"AI_SESSIONS_CLOUDWORK_DIR": self.tmp.name})
        self.env.start()
        self.exe = patch.object(claude_cloud, "claude_exe", return_value="claude.exe")
        self.exe.start()

    def tearDown(self):
        self.exe.stop()
        self.env.stop()
        self.tmp.cleanup()

    def test_repo_url_normalizes_and_rejects(self):
        self.assertEqual(
            routines.repo_url("https://github.com/vandyand/brickgen.git"),
            "https://github.com/vandyand/brickgen",
        )
        with self.assertRaises(ValueError):
            routines.repo_url("")

    def test_create_body_has_ready_prompt_no_connectors_and_dormant_schedule(self):
        body = routines.create_body("https://github.com/vandyand/brickgen")
        self.assertTrue(body["clear_mcp_connections"])
        self.assertEqual(body["run_once_at"], routines.FAR_FUTURE)
        event = body["job_config"]["ccr"]["events"][0]["data"]
        self.assertEqual(event["message"], {"role": "user", "content": routines.READY_PROMPT})

    def test_first_start_creates_routine_runs_it_and_steers_the_brief(self):
        run = FakeRun([CREATE_OUT, RUN_OUT, STEER_OUT])
        sid, url = routines.start(
            "THE BRIEF", "https://github.com/vandyand/meme-generator.git", ".", run
        )
        self.assertEqual(sid, "cse_01QUQt5bYdQaDu3EZsC3DbYs")
        self.assertEqual(url, "https://claude.ai/code/cse_01QUQt5bYdQaDu3EZsC3DbYs")
        self.assertIn("action create", run.calls[0][2])
        self.assertIn("trig_01U5gVnUK6L7CPiCBxoWVe82", run.calls[1][2])
        self.assertNotIn(
            "THE BRIEF", run.calls[0][2] + run.calls[1][2]
        )  # the relay never carries the brief
        self.assertEqual(
            run.calls[2][1:5], ["-p", "THE BRIEF", "--cloud", "cse_01QUQt5bYdQaDu3EZsC3DbYs"]
        )

    def test_second_start_reuses_saved_routine(self):
        routines._save_id(
            "https://github.com/vandyand/meme-generator", "trig_01U5gVnUK6L7CPiCBxoWVe82"
        )
        run = FakeRun([RUN_OUT, STEER_OUT])
        routines.start("b", "https://github.com/vandyand/meme-generator", ".", run)
        self.assertEqual(len(run.calls), 2)
        saved = json.loads((routines._routines_file()).read_text(encoding="utf-8"))
        self.assertEqual(list(saved), ["https://github.com/vandyand/meme-generator"])

    def test_relay_failure_raises(self):
        run = FakeRun(["HTTP 404 not found\n"])
        with self.assertRaises(RuntimeError):
            routines.relay("x", ".", run)

    def test_cse_ids_are_valid_sessions(self):
        self.assertTrue(claude_cloud.SESSION.fullmatch("cse_01QUQt5bYdQaDu3EZsC3DbYs"))


if __name__ == "__main__":
    unittest.main()
