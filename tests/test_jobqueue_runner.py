import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from ai_sessions.jobqueue import machines, remote, runner


class LinuxUnitTests(unittest.TestCase):
    def test_systemd_argv_sets_limits_and_log(self):
        folder = Path("/home/a/.local/share/ai-sessions-jobs/j-1")
        argv = runner.systemd_argv(
            folder, {"id": "j-1", "cpu": 1.5, "mem_mb": 512}, "/usr/bin/python3"
        )
        self.assertEqual(argv[:2], ["systemd-run", "--user"])
        joined = " ".join(argv)
        self.assertIn("--unit aisq-j-1", joined)
        self.assertIn("CPUQuota=150%", joined)
        self.assertIn("MemoryMax=768M", joined)  # 1.5x the estimate
        self.assertIn("MemorySwapMax=0", joined)
        self.assertIn("Nice=10", joined)
        self.assertIn(f"StandardOutput=append:{folder / 'output.log'}", joined)
        self.assertEqual(argv[-3:-1], ["/bin/bash", "-lc"])
        root = runner.systemd_argv(folder, {"id": "j-1", "cpu": 1, "mem_mb": 1}, "p", scope=[])
        self.assertNotIn("--user", root)

    def test_outcomes_from_systemctl_show(self):
        show = runner.parse_show("ActiveState=active\nSubState=running\nResult=success\n")
        self.assertIsNone(runner.linux_outcome(show))
        done = {
            "ActiveState": "active",
            "SubState": "exited",
            "Result": "success",
            "ExecMainStatus": "0",
        }
        self.assertEqual(runner.linux_outcome(done), ("done", 0, False))
        oom = {
            "ActiveState": "failed",
            "SubState": "failed",
            "Result": "oom-kill",
            "ExecMainStatus": "9",
        }
        self.assertEqual(runner.linux_outcome(oom), ("stopped", 9, True))
        bad = {
            "ActiveState": "failed",
            "SubState": "failed",
            "Result": "exit-code",
            "ExecMainStatus": "3",
        }
        self.assertEqual(runner.linux_outcome(bad), ("failed", 3, False))

    def test_unset_numbers(self):
        self.assertIsNone(runner._number("[not set]"))
        self.assertIsNone(runner._number(str(2**64 - 1)))
        self.assertEqual(runner._number(str(3 * 2**20), 2**20), 3)


class FolderTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_ids_are_checked(self):
        for bad in ("../x", "A", "", "a/b"):
            with self.assertRaises(ValueError):
                runner._check_id(bad)

    def test_finish_records_memory_stop_and_result_fields(self):
        folder = self.base / "j"
        folder.mkdir()
        runner._write_json(
            folder / "status.json",
            {"id": "j", "state": "running", "started": time.time() - 5, "mem_limit_mb": 384},
        )
        runner._write_json(
            folder / "result.json", {"summary": "ok", "branch": "job/j", "peak_mem_mb": 99}
        )
        status = runner._finish(
            folder, exit_code=137, exceeded=True, cancelled=False, peak_mem_mb=None, cpu_seconds=1.0
        )
        self.assertEqual((status["state"], status["reason"]), ("stopped", "exceeded memory"))
        self.assertEqual(status["peak_mem_mb"], 384)
        self.assertEqual(status["branch"], "job/j")
        self.assertGreaterEqual(status["elapsed"], 5)

    def test_run_job_runs_command_in_folder_and_logs(self):
        folder = self.base / "j2"
        folder.mkdir()
        runner._write_json(
            folder / "spec.json",
            {"id": "j2", "kind": "command", "command": f'"{sys.executable}" -c "print(41+1)"'},
        )
        out = folder / "out.txt"
        code = subprocess.run(
            [sys.executable, runner.__file__, "run", str(folder)],
            stdout=open(out, "wb"),
            stderr=subprocess.STDOUT,
            timeout=60,
        ).returncode
        self.assertEqual(code, 0)
        self.assertIn("42", out.read_text())

    def test_running_status_carries_log_size_and_tail(self):
        folder = self.base / "j3"
        folder.mkdir()
        runner._write_json(folder / "status.json", {"id": "j3", "state": "running", "pid": 1})
        lines = "".join(f"line {i}\n" for i in range(2000)) + "progress 10%\rprogress 20%\r\n"
        (folder / "output.log").write_text(lines, encoding="utf-8", newline="")
        with (
            patch.object(runner, "_pid_alive", lambda pid: True),
            patch.object(runner, "_linux_status", lambda folder, status: status),
        ):
            status = runner.status_of({"base": str(self.base)}, "j3")
        self.assertEqual(status["log_size"], (folder / "output.log").stat().st_size)
        self.assertEqual(
            status["log_tail"],
            ["line 1997", "line 1998", "line 1999", "progress 10%", "progress 20%"],
        )
        self.assertEqual(runner.log_activity(self.base / "none"), {"log_size": 0, "log_tail": []})

    def test_status_of_missing_job_is_lost(self):
        self.assertEqual(runner.status_of({"base": str(self.base)}, "nope")["state"], "lost")

    def test_call_prints_one_marked_json_line(self):
        script = remote.script("status", {"base": str(self.base), "ids": ["nope"]})
        result = subprocess.run(
            [sys.executable, "-"], input=script.encode(), capture_output=True, timeout=60
        )
        line = [x for x in result.stdout.decode().splitlines() if x.startswith(runner.MARK)][0]
        reply = json.loads(line[len(runner.MARK) :])
        self.assertTrue(reply["ok"])
        self.assertEqual(reply["result"]["nope"]["state"], "lost")

    def test_probe_reports_capacity(self):
        probe = runner.probe({})
        self.assertGreater(probe["cpus"], 0)
        self.assertGreater(probe["mem_total_mb"], 0)
        self.assertIn(probe["os"], ("windows", "linux"))


@unittest.skipUnless(os.name == "nt", "Windows Job Object runner")
class WindowsLocalJobTests(unittest.TestCase):
    """A real local job through the same path the dispatcher uses (no SSH)."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.env = patch.dict(os.environ, {"AI_SESSIONS_CLOUDWORK_DIR": self.tmp.name})
        self.env.start()
        self.host = machines.build("local", {"os": "windows", "hops": []})

    def tearDown(self):
        self.env.stop()
        time.sleep(0.5)
        self.tmp.cleanup()

    def wait(self, job_id):
        deadline = time.time() + 60
        while time.time() < deadline:
            status = remote.call(self.host, "status", {"ids": [job_id]})[job_id]
            if status["state"] in runner.FINAL:
                return status
            time.sleep(0.5)
        self.fail(f"{job_id} did not finish")

    def test_command_runs_capped_and_reports_done(self):
        payload = dict(
            id="t-ok",
            kind="command",
            command=f'"{sys.executable}" -c "print(123)"',
            cpu=1,
            mem_mb=256,
            minutes=1,
        )
        started = remote.call(self.host, "launch", payload)
        self.assertIn(started["state"], ("running", "done"))
        self.assertEqual(started["mem_limit_mb"], 384)
        status = self.wait("t-ok")
        self.assertEqual((status["state"], status["exit_code"]), ("done", 0))
        self.assertIsNotNone(status["peak_mem_mb"])
        self.assertIn("123", remote.call(self.host, "log", {"id": "t-ok"})["log"])

    def test_memory_ceiling_stops_the_job(self):
        payload = dict(
            id="t-mem",
            kind="command",
            command=f'"{sys.executable}" -c "b = bytearray(600 * 2**20)"',
            cpu=1,
            mem_mb=128,
            minutes=1,
        )
        remote.call(self.host, "launch", payload)
        status = self.wait("t-mem")
        self.assertEqual((status["state"], status["reason"]), ("stopped", "exceeded memory"))

    def test_run_argv_inherits_env_and_folder_and_streams(self):
        work = Path(self.tmp.name) / "proj"
        work.mkdir()
        script = "import os,sys;print('hi', os.getcwd(), os.environ['AISQ_TEST_VAR']);sys.exit(3)"
        payload = dict(id="t-run", kind="command", command="x", cwd=str(work), cpu=1,
                       mem_mb=256, minutes=1, argv=[sys.executable, "-c", script])  # fmt: skip
        with patch.dict(os.environ, {"AISQ_TEST_VAR": "inherited"}):
            remote.call(self.host, "launch", payload)
        chunks, final = [], {}
        for kind, data in remote.stream(self.host, "follow", {"id": "t-run"}):
            if kind == "out":
                chunks.append(data)
            else:
                final = data
        text = b"".join(chunks).decode()
        self.assertIn(f"hi {work} inherited", text)
        self.assertEqual((final["state"], final["exit_code"]), ("failed", 3))

    def test_resolve_argv(self):
        work = Path(self.tmp.name)
        (work / "tool.exe").write_bytes(b"")
        self.assertEqual(runner.resolve_argv(["./tool", "a"], str(work), "")[0],
                         os.path.join(str(work), "./tool.exe"))  # fmt: skip
        self.assertEqual(runner.resolve_argv(["tool", "a"], "", str(work))[0].lower(),
                         str(work / "tool.exe").lower())  # fmt: skip
        self.assertEqual(runner.resolve_argv(["nope-xyz"], "", str(work)), ["nope-xyz"])


if __name__ == "__main__":
    unittest.main()
