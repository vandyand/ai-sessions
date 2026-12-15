import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from ai_sessions.jobqueue import runner


class ReplaceFolderTests(unittest.TestCase):
    def setUp(self):
        self.base = Path(tempfile.mkdtemp())
        self.folder = self.base / "x"
        self.folder.mkdir()
        (self.folder / "spec.json").write_text(json.dumps({"id": "x", "created": 100.0}))
        (self.folder / "status.json").write_text(json.dumps({"id": "x", "state": "failed"}))
        self.started = []

        def fake(folder, spec, secret=""):
            self.started.append(spec)
            return {"state": "running"}

        patches = [
            mock.patch.object(runner, "_base", lambda payload: self.base),
            mock.patch.object(runner, "_launch_windows", fake),
            mock.patch.object(runner, "_launch_linux", lambda folder, spec: fake(folder, spec)),
            mock.patch.object(runner, "_hand_over_token", lambda *a: None),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

    def test_a_replacing_job_starts_fresh_and_keeps_the_old_folder(self):
        result = runner.launch({"id": "x", "created": 200.0, "command": "new"})
        self.assertEqual(result["state"], "running")
        self.assertEqual(self.started[0]["command"], "new")
        self.assertTrue((self.base / "x.replaced-100").is_dir())

    def test_the_same_job_launched_twice_reports_instead_of_restarting(self):
        result = runner.launch({"id": "x", "created": 100.0, "command": "new"})
        self.assertEqual(result["state"], "failed")
        self.assertEqual(self.started, [])


if __name__ == "__main__":
    unittest.main()
