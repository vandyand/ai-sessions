"""Queue agent tasks reach their project's Cuebook space without the key touching disk."""

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from ai_sessions.cuebook import binding
from ai_sessions.jobqueue import dispatcher, runner, store


class RunnerTokenTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)

    def tearDown(self):
        os.environ.pop(runner.CUEBOOK_ENV, None)
        self.tmp.cleanup()

    def test_spec_json_never_holds_the_token(self):
        payload = {"id": "t1", "kind": "task", "base": str(self.base), "cuebook_token": "k.s"}
        seen = {}

        def fake_windows(folder, spec, secret=""):
            seen["secret"] = secret
            return {"state": "running"}

        with (
            patch.object(runner, "_launch_windows", fake_windows),
            patch.object(runner, "_launch_linux", lambda folder, spec: {"state": "running"}),
            patch.object(
                runner, "_hand_over_token", lambda job, secret: seen.update(secret=secret)
            ),
        ):
            runner.launch(payload)
        text = (self.base / "t1" / "spec.json").read_text(encoding="utf-8")
        self.assertNotIn("k.s", text)
        self.assertNotIn("cuebook_token", json.loads(text))
        self.assertEqual(seen["secret"], "k.s")

    @unittest.skipIf(runner.IS_WINDOWS, "Linux handover file")
    def test_linux_handover_file_is_private_and_deleted_on_read(self):
        with patch.dict(os.environ, {"XDG_RUNTIME_DIR": str(self.base)}):
            runner._hand_over_token("t2", "k.s")
            path = self.base / "aisq-cuebook-t2"
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            runner._take_token("t2")
            self.assertFalse(path.exists())
            self.assertEqual(os.environ[runner.CUEBOOK_ENV], "k.s")

    def test_task_gets_mcp_config_and_token_env_commands_do_not(self):
        with patch.dict(os.environ, {runner.CUEBOOK_ENV: "k.s"}):
            with patch.object(runner.shutil, "which", lambda name: "/bin/ses"):
                args = runner.cuebook_mcp_args()
            self.assertEqual(args[0], "--mcp-config")
            self.assertNotIn("k.s", args[1])
            self.assertEqual(
                json.loads(args[1])["mcpServers"]["cuebook"]["args"], ["cuebook", "mcp"]
            )
            self.assertEqual(runner._task_env()["CUEBOOK_TOKEN"], "k.s")
            self.assertNotIn(runner.CUEBOOK_ENV, runner._task_env())
            self.assertNotIn(runner.CUEBOOK_ENV, runner._command_env())
            self.assertNotIn("CUEBOOK_TOKEN", runner._command_env())
        self.assertEqual(runner.cuebook_mcp_args(), [])


class DispatcherTokenTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        vault_file = root / "vault.json"
        vault_file.write_text(json.dumps({"W": "cue_kw_x", "S": "a" * 64}))
        self.env = patch.dict(
            os.environ,
            {
                "AI_SESSIONS_CUEBOOK_FAKE_VAULT": str(vault_file),
                "AI_SESSIONS_CUEBOOK_DIR": str(root / "cue"),
            },
        )
        self.env.start()
        self.folder = root / "proj"
        self.folder.mkdir()
        proj = {"id": "p1", "handle": "proj", "folders": [str(self.folder)], "unfiled": False}
        self.projects = patch.object(binding, "projects", lambda: [proj])
        self.projects.start()
        binding.bind(proj, writer="W", space_id="S", ses="X", admin="Y")

    def tearDown(self):
        self.projects.stop()
        self.env.stop()
        self.tmp.cleanup()

    def test_token_from_the_job_folder_or_owner(self):
        job = store.Job(id="j", kind="task", created=0, cwd=str(self.folder / "sub"))
        self.assertEqual(dispatcher.cuebook_token(job), "cue_kw_x." + "a" * 64)
        job = store.Job(id="j", kind="task", created=0, owner_handle="proj-wrk-2")
        self.assertTrue(dispatcher.cuebook_token(job).startswith("cue_kw_x."))
        job = store.Job(id="j", kind="task", created=0, cwd=self.tmp.name)
        self.assertEqual(dispatcher.cuebook_token(job), "")


if __name__ == "__main__":
    unittest.main()
