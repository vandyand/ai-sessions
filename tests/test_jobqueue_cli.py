import argparse
import io
import json
import os
import tempfile
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest.mock import patch

from ai_sessions.cloudwork import cli
from ai_sessions.jobqueue import commands, dispatcher, identity, machines, store
from ai_sessions.jobqueue.scheduler import Machine


class FakeMachines:
    """Answers runner calls the way real machines would, without SSH."""

    def __init__(self, probes=None):
        self.calls = []
        self.probes = probes or {}
        self.status = {}

    def __call__(self, host, op, payload, timeout=120):
        self.calls.append((host.name, op, payload))
        if op == "probe":
            probe = self.probes.get(host.name)
            if probe is None:
                raise RuntimeError("unreachable")
            return probe
        if op == "launch":
            return {"id": payload["id"], "state": "running", "folder": f"/jobs/{payload['id']}"}
        if op == "status":
            return {i: self.status.get(i, {"id": i, "state": "running"}) for i in payload["ids"]}
        if op == "cancel":
            return {"id": payload["id"], "state": "cancelled", "reason": "cancelled"}
        if op == "log":
            return {"id": payload["id"], "log": "hello\n", "folder": "/jobs/x"}
        raise AssertionError(op)


def hosts():
    return {
        "local": machines.Host(Machine("local", "windows", 32, 65536, 1, 11264, 0.5, 0.9)),
        "elite": machines.Host(
            Machine("elite", "linux", 6, 15360, 0, 0, 0.75, 0.75), hops=["elite"]
        ),
        "pro": machines.Host(Machine("pro", "windows", 6, 32768, 0, 0, 0.75, 0.75), hops=["pro"]),
    }


IDLE = {
    "local": {"cpus": 32, "cpu_free": 30, "mem_total_mb": 65536, "mem_free_mb": 50000},
    "elite": {"cpus": 6, "cpu_free": 5, "mem_total_mb": 15360, "mem_free_mb": 12000},
    "pro": {"cpus": 6, "cpu_free": 5.5, "mem_total_mb": 32768, "mem_free_mb": 30000},
}


class QueueTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.env = patch.dict(
            os.environ,
            {
                "AI_SESSIONS_CLOUDWORK_DIR": self.tmp.name,
                "AI_SESSIONS_QUEUE_NO_DISPATCHER": "1",
                "AI_SESSIONS_QUEUE_NOTIFY": "0",
            },
        )
        self.env.start()
        self.session = patch.object(identity, "in_session", lambda: False)
        self.session.start()
        self.hosts = patch.object(machines, "load", hosts)
        self.hosts.start()

    def tearDown(self):
        self.hosts.stop()
        self.session.stop()
        self.env.stop()
        self.tmp.cleanup()

    def run_cli(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            try:
                code = cli.main(list(argv))
            except SystemExit as exc:
                code = exc.code
        message = code if isinstance(code, str) else ""
        return code, out.getvalue() + err.getvalue() + message

    def submit(self, *extra):
        return self.run_cli(
            "start", "--where", "auto", "--cpu", "1", "--mem", "256M", "--minutes", "1", *extra
        )


class SubmitTests(QueueTestCase):
    def test_command_job_is_queued_with_its_estimate(self):
        code, out = self.submit("--name", "tiny", "--command", 'python -c "print(1)"')
        self.assertEqual(code, 0, out)
        job = store.load()["tiny"]
        self.assertEqual((job.kind, job.cpu, job.mem_mb, job.minutes), ("command", 1.0, 256.0, 1.0))
        self.assertEqual((job.state, job.priority, job.where), ("queued", 5, "auto"))

    def test_generated_id_and_size_parsing(self):
        code, out = self.run_cli(
            "start", "--where", "elite", "--mem", "1.5G", "--command", "true", "--json"
        )
        self.assertEqual(code, 0, out)
        record = json.loads(out)
        self.assertRegex(record["id"], r"^j-[0-9a-f]{6}$")
        self.assertEqual(record["mem_mb"], 1536.0)

    def test_unknown_machine_and_missing_work_are_errors(self):
        code, out = self.run_cli("start", "--where", "mars", "--command", "true")
        self.assertIn("unknown machine 'mars'", out)
        code, out = self.submit()
        self.assertIn("exactly one of --command", out)

    def test_gpu_jobs_only_local(self):
        code, out = self.run_cli("start", "--where", "elite", "--gpu", "1", "--command", "x")
        self.assertIn("GPU jobs run only on local", out)

    def test_cloud_flow_still_needs_harness(self):
        code, out = self.run_cli("start", "--name", "w1", "do it")
        self.assertIn("--harness", out)
        code, out = self.run_cli("start", "--harness", "claude", "--name", "w1", "--command", "x")
        self.assertIn("--command runs only in the job queue", out)

    def test_task_needs_a_github_origin(self):
        with patch.object(cli, "github_remote", lambda cwd: ""):
            code, out = self.submit("--task", "fix it")
        self.assertIn("GitHub origin", out)
        with patch.object(cli, "github_remote", lambda cwd: "https://github.com/a/b.git"):
            code, out = self.submit("--name", "t1", "--task", "fix it")
        self.assertEqual(code, 0, out)
        job = store.load()["t1"]
        self.assertEqual(
            (job.kind, job.repo, job.task), ("task", "https://github.com/a/b.git", "fix it")
        )

    def test_opencode_task_persists_harness_model_and_needs(self):
        model = "openrouter/qwen/qwen4-35b-a3b"
        with patch.object(cli, "github_remote", lambda cwd: "https://github.com/a/b.git"):
            code, out = self.submit(
                "--name", "qwen", "--harness", "opencode", "--model", model, "--task", "fix it"
            )
        self.assertEqual(code, 0, out)
        job = store.load()["qwen"]
        self.assertEqual((job.task_harness, job.task_model), ("opencode", model))
        self.assertEqual(job.needs, ["opencode", "git", "git-push"])
        host = machines.Host(Machine("local", "windows", 2, 512))
        payload = dispatcher.launch_payload(job, host)
        self.assertEqual((payload["task_harness"], payload["task_model"]), ("opencode", model))

    def test_opencode_cloud_worker_requires_a_queue_host(self):
        code, out = self.run_cli("start", "--harness", "opencode", "--name", "qwen", "fix it")
        self.assertIn("--where", out)
        self.assertNotEqual(code, 0)

    def test_duplicate_names_refused(self):
        self.submit("--name", "dup", "--command", "x")
        code, out = self.submit("--name", "dup", "--command", "x")
        self.assertIn("already exists", out)


class PriorityGateTests(QueueTestCase):
    def gate(self, session, role, priority):
        with (
            patch.object(identity, "in_session", lambda: session),
            patch.object(identity, "current_address", lambda: "claude:abc" if session else ""),
            patch.object(
                identity, "handle_and_role", lambda a: ("proj-x-1", role) if a else ("", "")
            ),
        ):
            return self.submit("--priority", str(priority), "--command", "x")

    def test_user_may_use_ten(self):
        self.assertEqual(self.gate(False, "", 10)[0], 0)

    def test_supervisor_manager_desk_may_use_ten(self):
        for role in ("sup", "mgr", "desk"):
            self.assertEqual(self.gate(True, role, 10)[0], 0, role)

    def test_other_sessions_capped_at_seven_with_clear_message(self):
        code, out = self.gate(True, "wrk", 8)
        self.assertNotEqual(code, 0)
        self.assertIn("at most 7", out)
        self.assertEqual(self.gate(True, "wrk", 7)[0], 0)
        code, out = self.gate(True, "", 9)  # unknown session role
        self.assertIn("at most 7", out)

    def test_out_of_range(self):
        self.assertIn("1-10", self.gate(False, "", 11)[1])
        self.assertIn("1-10", self.gate(False, "", 0)[1])

    def test_owner_and_handle_recorded(self):
        self.gate(True, "sup", 9)
        job = next(iter(store.load().values()))
        self.assertEqual((job.owner, job.owner_handle), ("claude:abc", "proj-x-1"))

    def test_max_priority_rule(self):
        self.assertEqual(identity.max_priority(False, ""), 10)
        self.assertEqual(identity.max_priority(True, "mgr"), 10)
        self.assertEqual(identity.max_priority(True, "wrk"), 7)


class DispatcherTests(QueueTestCase):
    def test_tick_starts_jobs_and_records_finish(self):
        fake = FakeMachines(IDLE)
        self.submit("--name", "a", "--where", "elite", "--command", "x")
        result = dispatcher.tick(call=fake, hosts=hosts(), log=lambda m: None)
        self.assertEqual(result["started"], [("a", "elite", "running")])
        launch = [c for c in fake.calls if c[1] == "launch"][0]
        self.assertEqual(launch[2]["cpu"], 1.0)
        self.assertEqual(store.load()["a"].state, "running")
        fake.status["a"] = {
            "id": "a",
            "state": "done",
            "exit_code": 0,
            "peak_mem_mb": 20.5,
            "cpu_seconds": 0.1,
            "elapsed": 3.0,
        }
        told = []
        dispatcher.tick(call=fake, hosts=hosts(), notify=told.append, log=lambda m: None)
        job = store.load()["a"]
        self.assertEqual((job.state, job.peak_mem_mb, job.notified_state), ("done", 20.5, "done"))
        self.assertEqual([j.id for j in told], ["a"])
        history = (
            open(os.path.join(self.tmp.name, "history.jsonl"), encoding="utf-8").read().splitlines()
        )
        self.assertEqual(json.loads(history[0])["peak_mem_mb"], 20.5)

    def test_waiting_job_gets_reason_and_eta(self):
        fake = FakeMachines({**IDLE, "elite": {**IDLE["elite"], "cpu_free": 0.5}})
        self.submit("--name", "busy", "--where", "elite", "--cpu", "2", "--command", "x")
        dispatcher.tick(call=fake, hosts=hosts(), log=lambda m: None)
        job = store.load()["busy"]
        self.assertEqual(job.state, "queued")
        self.assertEqual(job.eta_machine, "elite")
        self.assertIn("elite busy: 5.5/6 CPUs in use (ceiling 4.5, job needs 2)", job.waiting)
        self.assertIn("queue jobs 0", job.waiting)

    def test_busy_reason_names_the_load(self):
        consumers = [
            {"label": "WSL", "kind": "wsl", "cpu": 3.5, "n": 1, "pids": [9]},
            {"label": "System", "kind": "system", "cpu": 3.3, "n": 1, "pids": [4]},
            {"label": "python sc2 collector", "kind": "process", "cpu": 2.6, "n": 1},
            {"label": "codex", "kind": "harness", "cpu": 2.0, "n": 2, "pids": [7, 8]},
            {"label": "background (not visible)", "kind": "background", "cpu": 9.0, "n": 0},
        ]
        busy = {
            "local": {
                "cpus": 32,
                "cpu_free": 6.4,
                "mem_total_mb": 65536,
                "mem_free_mb": 30000,
                "consumers": consumers,
            }
        }
        all_hosts = hosts()
        spec = all_hosts["local"].spec
        all_hosts["local"].spec = Machine(
            "local", "windows", 32, 65536, 1, 11264, spec.budget, 0.85
        )
        fake = FakeMachines(busy)
        self.submit("--name", "b", "--where", "local", "--cpu", "2", "--command", "x")
        dispatcher.tick(call=fake, hosts=all_hosts, log=lambda m: None)
        job = store.load()["b"]
        self.assertEqual(job.state, "queued")
        self.assertEqual(
            job.waiting,
            "local busy: 25.6/32 CPUs in use (ceiling 27.2, job needs 2); top: "
            "background (not visible) 9.0, WSL 3.5, System 3.3, python sc2 collector 2.6, "
            "codex x2 2.0; queue jobs 0",
        )
        # With today's default ceiling (0.9 = 28.8 CPUs) the same load admits it.
        fake = FakeMachines(busy)
        dispatcher.tick(call=fake, hosts=hosts(), log=lambda m: None)
        self.assertEqual(store.load()["b"].state, "running")

    def test_pinned_job_suggests_a_free_machine(self):
        fake = FakeMachines({**IDLE, "elite": {**IDLE["elite"], "cpu_free": 0.5}})
        self.submit("--name", "p", "--where", "elite", "--cpu", "2", "--command", "x")
        dispatcher.tick(call=fake, hosts=hosts(), log=lambda m: None)
        job = store.load()["p"]
        self.assertEqual(job.state, "queued")
        self.assertIn("elite busy:", job.waiting)
        self.assertIn(
            "pinned to elite; local, pro could start it now (resubmit with --where auto)",
            job.waiting,
        )

    def test_local_command_runs_in_cwd_remote_in_job_folder(self):
        fake = FakeMachines(IDLE)
        self.submit("--name", "l", "--where", "local", "--cwd", self.tmp.name, "--command", "x")
        self.submit("--name", "r", "--where", "pro", "--cwd", self.tmp.name, "--command", "x")
        dispatcher.tick(call=fake, hosts=hosts(), log=lambda m: None)
        launches = {c[2]["id"]: c[2] for c in fake.calls if c[1] == "launch"}
        self.assertEqual(launches["l"]["cwd"], os.path.abspath(self.tmp.name))
        self.assertEqual(launches["r"]["cwd"], "")

    def test_headroom_is_ceiling_minus_load_outside_the_queue(self):
        spec = Machine("h1", "linux", 2, 3814, budget=0.75, ceiling=0.85)
        probe = {"cpus": 2, "cpu_free": 0.7, "mem_total_mb": 3814, "mem_free_mb": 1975}
        room = dispatcher.headroom(spec, probe)
        self.assertAlmostEqual(room.cpu, 0.4)  # 1.7 ceiling - 1.3 in use
        self.assertAlmostEqual(room.mem, 3814 * 0.85 - (3814 - 1975), places=0)
        text = dispatcher.busy_text(spec, probe)
        self.assertIn("1.3/2 CPUs in use", text)
        self.assertIn("ceiling 0.85 = 1.7 CPUs", text)
        self.assertIn("0.4 CPU free for queue jobs now", text)

    def test_running_queue_jobs_count_once_at_their_reservation(self):
        spec = Machine("local", "windows", 32, 65536, budget=0.5, ceiling=0.9)
        probe = {"cpus": 32, "cpu_free": 10, "mem_total_mb": 65536, "mem_free_mb": 40000}
        job = store.Job(id="r", kind="command", created=0, cpu=4, mem_mb=4096)
        job.cpu_rate, job.peak_mem_mb = 3.0, 2048.0  # measured: 3 of its 4 CPUs
        used = dispatcher.queue_use([job])
        self.assertEqual((used.cpu, used.mem), (3.0, 2048.0))
        room = dispatcher.headroom(spec, probe, used)
        self.assertAlmostEqual(room.cpu, 28.8 - (22 - 3))  # its reservation comes off later
        # Unknown use counts as outside load (careful), and use above the reservation is capped.
        job.cpu_rate, job.peak_mem_mb = None, None
        self.assertEqual(dispatcher.queue_use([job]).cpu, 0.0)
        job.cpu_rate = 9.0
        self.assertEqual(dispatcher.queue_use([job]).cpu, 4.0)

    def test_cpu_rate_comes_from_consecutive_status_reads(self):
        job = store.Job(id="r", kind="command", created=0, state="running")
        dispatcher.apply_status(job, {"state": "running", "cpu_seconds": 10.0}, now=100.0)
        self.assertIsNone(job.cpu_rate)
        dispatcher.apply_status(job, {"state": "running", "cpu_seconds": 70.0}, now=130.0)
        self.assertEqual(job.cpu_rate, 2.0)


class CommandTests(QueueTestCase):
    def test_queue_table_and_json(self):
        self.submit("--name", "q1", "--command", "x")
        code, out = self.run_cli("queue")
        self.assertEqual(code, 0)
        self.assertIn("q1", out)
        self.assertIn("queued", out)
        code, out = self.run_cli("queue", "--json")
        self.assertEqual(json.loads(out)[0]["id"], "q1")

    def test_cancel_queued_and_running(self):
        self.submit("--name", "c1", "--command", "x")
        self.run_cli("cancel", "c1")
        self.assertEqual(store.load()["c1"].state, "cancelled")
        self.submit("--name", "c2", "--command", "x")
        store.update("c2", state="running", machine="elite", started=time.time())
        fake = FakeMachines(IDLE)
        args = argparse.Namespace(id="c2")
        with redirect_stdout(io.StringIO()):
            commands.cmd_cancel(args, call=fake)
        self.assertEqual(store.load()["c2"].state, "cancelled")
        self.assertEqual(fake.calls[-1][1], "cancel")

    def test_machines_reports_busy_and_unreachable(self):
        fake = FakeMachines({"local": IDLE["local"], "elite": IDLE["elite"]})
        out = io.StringIO()
        with redirect_stdout(out):
            commands.cmd_machines(argparse.Namespace(no_probe=False, json=False), call=fake)
        text = out.getvalue()
        self.assertIn("local (windows, via this PC)", text)
        self.assertIn("CPUs in use", text)
        self.assertIn("ceiling 0.9", text)
        self.assertIn("unreachable", text)

    def test_status_log_pull_route_to_queue_jobs(self):
        self.submit("--name", "s1", "--command", "x")
        code, out = self.run_cli("status", "s1")
        self.assertEqual(code, 0)
        self.assertIn("s1", out)
        code, out = self.run_cli("log", "s1")
        self.assertIn("has not started", out)
        code, out = self.run_cli("pull", "s1")
        self.assertIn("no branch", out)

    def test_desk_rows_show_owned_jobs(self):
        self.submit("--name", "d1", "--owner", "claude:abc", "--command", "x")
        rows = commands.desk_rows({"claude:abc"}, time.time(), 3)
        self.assertEqual(rows[0]["name"], "d1")
        self.assertIn("queue job on auto", rows[0]["label"])
        self.assertEqual(commands.desk_rows({"claude:other"}, time.time(), 3), [])

    def test_desk_activity_lists_queue_jobs(self):
        from ai_sessions.desk import activity

        self.submit("--name", "d2", "--owner", "claude:abc", "--command", "x")
        snapshot = {"sources": [{"tool": "claude", "session_id": "abc"}]}
        rows, _ = activity.cloud(snapshot, now=time.time())
        self.assertEqual([r["name"] for r in rows], ["d2"])
        text = activity.markdown({"cloud": rows, "team": []})
        self.assertIn("d2 (queue job on auto): queued", text)


class MachinesFileTests(unittest.TestCase):
    def test_defaults_written_once_then_file_is_the_source(self):
        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.dict(os.environ, {"AI_SESSIONS_CLOUDWORK_DIR": tmp}),
        ):
            loaded = machines.load()
            self.assertEqual(set(loaded), {"local", "elite", "pro", "hetzner-1", "hetzner-2"})
            self.assertEqual(loaded["hetzner-1"].hops, ["elite", "hetzner-1"])
            self.assertEqual(loaded["local"].spec.budget, 0.5)
            self.assertEqual(loaded["local"].spec.vram, 11 * 1024)
            path = machines.path()
            data = json.loads(path.read_text(encoding="utf-8"))
            data["new"] = {"os": "linux", "cpus": 4, "mem": "8G", "hops": ["new"]}
            del data["pro"]
            path.write_text(json.dumps(data), encoding="utf-8")
            loaded = machines.load()
            self.assertIn("new", loaded)
            self.assertNotIn("pro", loaded)
            self.assertEqual(loaded["new"].spec.mem, 8192)

    def test_sizes(self):
        self.assertEqual(machines.parse_size("512M"), 512)
        self.assertEqual(machines.parse_size("4G"), 4096)
        self.assertEqual(machines.parse_size("1.5GB"), 1536)
        self.assertEqual(machines.parse_size(300), 300)
        with self.assertRaises(ValueError):
            machines.parse_size("lots")

    def test_remote_argv_chains_hops(self):
        from ai_sessions.jobqueue import remote

        host = machines.build("h1", {"hops": ["elite", "hetzner-1"], "python": "python3"})
        argv = remote.argv_for(host)
        self.assertEqual(argv[0], os.environ.get("AI_SESSIONS_SSH_EXECUTABLE", "ssh"))
        self.assertEqual([a for a in argv if a in ("elite", "hetzner-1")], ["elite", "hetzner-1"])
        self.assertEqual(argv[-2:], ["python3", "-"])
        self.assertIn("BatchMode=yes", argv)


class RunTests(QueueTestCase):
    """cloudwork run: queue, wait, launch it ourselves, stream, exit with the code."""

    def run_job(self, *argv, end=None, interrupt=False, where="local"):
        machines_ = FakeMachines(IDLE)
        end = end or {"state": "failed", "exit_code": 3, "reason": "exit code 3"}
        launched = []

        def call(host, op, payload, timeout=120):
            if op == "launch":
                launched.append((host.name, payload))
            return machines_(host, op, payload, timeout)

        def sleep(seconds):  # the dispatcher's turn: give the job its machine
            with store.transaction() as jobs:
                for job in jobs.values():
                    if job.state == "queued":
                        if not job.waiting:  # first poll: still waiting
                            job.waiting = "machine busy"
                        elif not interrupt:
                            job.state, job.machine, job.started = "starting", where, time.time()
            if interrupt:
                raise KeyboardInterrupt

        def stream(host, op, payload):
            self.assertEqual(op, "follow")
            yield "out", b"hello\n"
            yield "end", end

        out = io.BytesIO()
        args = cli.build_parser().parse_args(["run", "--where", where, *argv])
        err = io.StringIO()
        with redirect_stderr(err), redirect_stdout(io.StringIO()):
            code = commands.cmd_run(args, call=call, stream=stream, sleep=sleep, out=out)
        return code, out.getvalue(), err.getvalue(), launched, machines_

    def test_runs_in_callers_folder_streams_and_returns_the_exit_code(self):
        code, out, err, launched, _ = self.run_job("--", "python", "train.py", "--epochs", "2")
        self.assertEqual(code, 3)
        self.assertEqual(out, b"hello\n")
        self.assertIn("waits in the queue: machine busy", err)
        ((host, payload),) = launched
        self.assertEqual(host, "local")
        self.assertEqual(payload["argv"], ["python", "train.py", "--epochs", "2"])
        self.assertEqual(payload["cwd"], os.getcwd())
        (job,) = store.load().values()
        self.assertEqual(
            (job.state, job.exit_code, job.cpu, job.mem_mb), ("failed", 3, 2.0, 4096.0)
        )
        self.assertTrue(job.client_launch)
        self.assertEqual(job.notified_state, "failed")

    def test_success_and_remote_uses_the_remote_shell(self):
        done = {"state": "done", "exit_code": 0}
        code, _, _, launched, _ = self.run_job("--", "python", "a b.py", end=done, where="elite")
        self.assertEqual(code, 0)
        payload = launched[0][1]
        self.assertEqual(payload["argv"], [])
        self.assertEqual(payload["command"], "python 'a b.py'")
        self.assertEqual(payload["cwd"], "")

    def test_ctrl_c_before_start_cancels_only_the_queue_entry(self):
        code, _, err, launched, machines_ = self.run_job("--", "python", "x.py", interrupt=True)
        self.assertEqual(code, 130)
        self.assertEqual(launched, [])
        self.assertFalse([c for c in machines_.calls if c[1] == "cancel"])
        (job,) = store.load().values()
        self.assertEqual(job.state, "cancelled")

    def test_one_quoted_argument_is_a_shell_command(self):
        self.assertEqual(
            commands.run_spec(["--", "python a.py | tee o"]), ([], "python a.py | tee o")
        )
        argv, display = commands.run_spec(["python", "-c", "print(1)"])
        self.assertEqual(argv, ["python", "-c", "print(1)"])
        with self.assertRaises(SystemExit):
            commands.run_spec(["--"])

    def test_dispatcher_leaves_client_jobs_to_their_caller_and_times_them_out(self):
        store.add(store.Job(id="r-1", kind="command", created=time.time(), command="x",
                            argv=["x"], cpu=1, mem_mb=256, minutes=1, where="local",
                            client_launch=True))  # fmt: skip
        fake = FakeMachines(IDLE)
        dispatcher.tick(call=fake, hosts=hosts(), log=lambda m: None)
        self.assertEqual(store.load()["r-1"].state, "starting")
        self.assertFalse([c for c in fake.calls if c[1] == "launch"])
        with store.transaction() as jobs:
            jobs["r-1"].started = time.time() - dispatcher.CLIENT_LAUNCH_TIMEOUT - 5
        dispatcher.tick(call=fake, hosts=hosts(), log=lambda m: None)
        self.assertEqual(store.load()["r-1"].state, "lost")


class AlertTests(QueueTestCase):
    """Stall, heartbeat and overdue messages, driven by a fake clock and fake log sizes."""

    def start_job(self, *flags, minutes="100"):
        fake = FakeMachines(IDLE)
        code, out = self.run_cli(
            "start",
            "--where",
            "elite",
            "--cpu",
            "1",
            "--mem",
            "256M",
            "--minutes",
            minutes,
            "--name",
            "a",
            "--command",
            "x",
            *flags,
        )
        self.assertEqual(code, 0, out)
        dispatcher.tick(call=fake, hosts=hosts(), log=lambda m: None)
        store.update("a", started=1000.0)
        self.sent = []
        return fake

    def at(self, fake, now, size, cpu=None, tail=("step 1 loss 2.31",)):
        fake.status["a"] = {
            "id": "a",
            "state": "running",
            "log_size": size,
            "log_tail": list(tail),
            "cpu_seconds": cpu,
        }
        result = dispatcher.tick(
            now=now,
            call=fake,
            hosts=hosts(),
            log=lambda m: None,
            alert=lambda job, text: self.sent.append(text),
        )
        return result["alerts"]

    def test_stall_alerts_once_reports_busy_cpu_and_rearms(self):
        fake = self.start_job("--stall-min", "15")
        self.assertEqual(self.at(fake, 1000, 10, cpu=0.0), [])
        self.assertEqual(self.at(fake, 1000 + 14 * 60, 10, cpu=100.0), [])
        self.assertEqual(self.at(fake, 1000 + 16 * 60, 10, cpu=1920.0), [("a", "stall")])
        text = self.sent[0]
        for part in (
            "queue job a on elite",
            "NOTHING for 16m",
            "ran 16m of a 100m estimate",
            "silent but BUSY: 2.0 CPUs",
            "step 1 loss 2.31",
            "cloudwork log a",
            "cloudwork cancel a",
        ):
            self.assertIn(part, text)
        self.assertEqual(self.at(fake, 1000 + 20 * 60, 10, cpu=1920.0), [])  # once only
        job = store.load()["a"]
        row = commands.describe(job, 1000 + 20 * 60)
        self.assertEqual(row["note"], "silent 20m")
        self.at(fake, 1000 + 21 * 60, 50, cpu=1920.0)  # output resumes: re-armed
        job = store.load()["a"]
        self.assertFalse(job.stall_alerted)
        self.assertEqual([a["kind"] for a in job.alerts], ["stall", "resumed"])
        self.assertEqual(commands.describe(job, 1000 + 22 * 60)["note"], "output 60s ago")
        self.assertEqual(self.at(fake, 1000 + 37 * 60, 50, cpu=1920.0), [("a", "stall")])
        self.assertIn("silent and IDLE: 0.00 CPUs", self.sent[-1])
        history = [
            json.loads(line)
            for line in open(os.path.join(self.tmp.name, "history.jsonl"), encoding="utf-8")
        ]
        self.assertEqual(
            [h["kind"] for h in history if h.get("event") == "alert"], ["stall", "resumed", "stall"]
        )

    def test_stall_off_and_unknown_cpu(self):
        fake = self.start_job("--stall-min", "0")
        self.at(fake, 1000, 10)
        self.assertEqual(self.at(fake, 1000 + 60 * 60, 10), [])
        store.update("a", stall_min=5.0)
        self.assertEqual(self.at(fake, 1000 + 61 * 60, 10), [("a", "stall")])
        self.assertIn("CPU use over the silence unknown", self.sent[0])

    def test_heartbeat_every_interval_with_last_line(self):
        fake = self.start_job("--heartbeat-min", "10", "--stall-min", "0", minutes="60")
        self.assertEqual(self.at(fake, 1000 + 5 * 60, 10, cpu=300.0), [])
        self.assertEqual(
            self.at(fake, 1000 + 10 * 60, 20, cpu=600.0, tail=("a", "loss 0.9")),
            [("a", "heartbeat")],
        )
        self.assertIn("ran 10m of a 60m estimate; 1.0 CPUs avg", self.sent[0])
        self.assertIn("last line: loss 0.9", self.sent[0])
        self.assertEqual(self.at(fake, 1000 + 15 * 60, 30, cpu=900.0), [])
        self.assertEqual(self.at(fake, 1000 + 20 * 60, 40, cpu=1800.0), [("a", "heartbeat")])
        self.assertIn("2.0 CPUs avg since the last beat", self.sent[1])

    def test_overdue_once_at_one_and_a_half_times_the_estimate(self):
        fake = self.start_job("--stall-min", "0", minutes="10")
        self.assertEqual(self.at(fake, 1000 + 14 * 60, 10), [])
        self.assertEqual(self.at(fake, 1000 + 16 * 60, 20), [("a", "overdue")])
        self.assertIn("OVERDUE: ran 16m of a 10m estimate", self.sent[0])
        self.assertEqual(self.at(fake, 1000 + 30 * 60, 30), [])

    def test_alert_minute_env_override_and_flag_validation(self):
        with patch.dict(os.environ, {"AI_SESSIONS_QUEUE_ALERT_MINUTE_SECONDS": "1"}):
            fake = self.start_job("--stall-min", "3")
            self.at(fake, 1000, 10)
            self.assertEqual(self.at(fake, 1004, 10), [("a", "stall")])
        code, out = self.submit("--name", "b", "--command", "x", "--stall-min", "-1")
        self.assertIn("--stall-min and --heartbeat-min", out)

    def test_run_records_the_flags(self):
        code, out = self.run_cli(
            "start", "--where", "auto", "--name", "c", "--command", "x", "--heartbeat-min", "7"
        )
        job = store.load()["c"]
        self.assertEqual((job.stall_min, job.heartbeat_min), (15.0, 7.0))

    def test_dry_run_file_receives_messages(self):
        path = os.path.join(self.tmp.name, "sent.jsonl")
        with patch.dict(os.environ, {"AI_SESSIONS_QUEUE_NOTIFY_FILE": path}):
            dispatcher.send_owner("claude:abc", "hello")
            dispatcher.send_owner(None, "nobody")
        rows = [json.loads(line) for line in open(path, encoding="utf-8")]
        self.assertEqual([(r["to"], r["text"]) for r in rows], [("claude:abc", "hello")])


class HelpTests(unittest.TestCase):
    """Every command explains itself: description, examples, and help on every argument."""

    def test_every_command_and_argument_has_help(self):
        parser = cli.build_parser()
        subparsers = next(a for a in parser._actions if isinstance(a, argparse._SubParsersAction))
        self.assertTrue(parser.description and "Examples:" in parser.epilog)
        help_by_name = {a.dest: a.help for a in subparsers._choices_actions}
        for name, sub in subparsers.choices.items():
            with self.subTest(command=name):
                self.assertTrue(help_by_name.get(name), f"{name} has no summary")
                self.assertTrue(sub.description and len(sub.description) > 60, name)
                self.assertIn("Examples:", sub.epilog or "", name)
                examples = [
                    line
                    for line in sub.epilog.splitlines()
                    if line.strip().startswith("cloudwork ")
                ]
                self.assertGreaterEqual(len(examples), 1 if name == "envs" else 2, name)
                for action in sub._actions:
                    if isinstance(action, argparse._HelpAction):
                        continue
                    self.assertTrue(
                        action.help and len(action.help) > 10, f"{name} {action.dest} has no help"
                    )

    def test_alert_flags_documented_on_start_and_run(self):
        parser = cli.build_parser()
        subparsers = next(a for a in parser._actions if isinstance(a, argparse._SubParsersAction))
        for name in ("start", "run"):
            sub = subparsers.choices[name]
            flags = {opt: a for a in sub._actions for opt in a.option_strings}
            for flag in ("--stall-min", "--heartbeat-min"):
                with self.subTest(command=name, flag=flag):
                    self.assertIn("minutes", flags[flag].help)
                    self.assertIn("default", flags[flag].help)
                    self.assertIn("0 = off", flags[flag].help)
            self.assertIn("--heartbeat-min", sub.epilog)
            self.assertIn("--stall-min", sub.epilog)

    def test_help_renders(self):
        parser = cli.build_parser()
        for name in (
            "start",
            "run",
            "queue",
            "cancel",
            "machines",
            "status",
            "log",
            "pull",
            "watchdog",
        ):
            out = io.StringIO()
            with redirect_stdout(out), self.assertRaises(SystemExit):
                parser.parse_args([name, "--help"])
            self.assertIn("Examples:", out.getvalue())


if __name__ == "__main__":
    unittest.main()
