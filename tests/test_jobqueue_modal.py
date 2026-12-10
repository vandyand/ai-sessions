"""Modal as a paid provider: selection, spend gate, launch, timeout, teardown, sweep and
ledger, against a fake `modal` CLI (nothing here talks to Modal or spends anything)."""

import io
import json
import os
import sys
import tempfile
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from ai_sessions.cloudwork import cli
from ai_sessions.jobqueue import dispatcher, identity, machines, modal_provider, store
from ai_sessions.jobqueue.scheduler import Gate, Job, Machine, Res, plan

FAKE_MODAL = r"""
import ast, json, os, re, sys, time
from pathlib import Path

state = Path(os.environ["FAKE_MODAL_DIR"])
args = sys.argv[1:]
with open(state / "calls.jsonl", "a", encoding="utf-8") as handle:
    handle.write(json.dumps({"args": args, "secrets": os.environ.get("AISQ_MODAL_SECRETS")}) + "\n")

def load(name, default):
    try:
        return json.loads((state / name).read_text(encoding="utf-8"))
    except OSError:
        return default

if args[:2] == ["billing", "report"]:
    if (state / "billing_fails").exists():
        print("Error: unauthorized", file=sys.stderr)
        sys.exit(1)
    print(json.dumps(load("billing.json", [])))
elif args[:2] == ["app", "list"]:
    print(json.dumps(load("apps.json", [])))
elif args[:2] == ["app", "stop"]:
    apps = load("apps.json", [])
    for row in apps:
        if row["app_id"] == args[2]:
            row["state"] = "stopped"
    (state / "apps.json").write_text(json.dumps(apps), encoding="utf-8")
elif args[:2] == ["volume", "delete"]:
    pass
elif args[:2] == ["app", "logs"]:
    print((state / "logs.txt").read_text(encoding="utf-8") if (state / "logs.txt").exists() else "")
elif args[0] == "run":
    source = Path(args[-1]).read_text(encoding="utf-8")
    literal = re.search(r"^SPEC = json.loads\((.*)\)$", source, re.M).group(1)
    spec = json.loads(ast.literal_eval(literal))
    folder = Path(spec["folder"])
    app_id = "ap-fake" + spec["id"].replace("-", "") + "0000000000"
    (folder / "app.json").write_text(json.dumps({"app_id": app_id}), encoding="utf-8")
    apps = load("apps.json", [])
    apps.append({"app_id": app_id, "description": spec["app_name"], "state": "ephemeral"})
    (state / "apps.json").write_text(json.dumps(apps), encoding="utf-8")
    print("hello from the fake container", flush=True)
    time.sleep(float(os.environ.get("FAKE_RUN_SECONDS", "0")))
    result = json.loads(os.environ.get("FAKE_RESULT", '{"exit_code": 0}'))
    (folder / "result.json").write_text(json.dumps(result), encoding="utf-8")
else:
    print("unknown", args, file=sys.stderr)
    sys.exit(2)
"""


def modal_host(**overrides):
    entry = dict(modal_provider.DEFAULT_ENTRY, **overrides)
    return machines.build("modal", entry)


def all_hosts():
    return {
        "local": machines.Host(Machine("local", "windows", 32, 65536, 1, 11264, 0.5, 0.9)),
        "elite": machines.Host(
            Machine("elite", "linux", 6, 15360, 0, 0, 0.75, 0.75), hops=["elite"]
        ),
        "modal": modal_host(),
    }


IDLE = {
    "local": {"cpus": 32, "cpu_free": 30, "mem_total_mb": 65536, "mem_free_mb": 50000},
    "elite": {"cpus": 6, "cpu_free": 5, "mem_total_mb": 15360, "mem_free_mb": 12000},
}


class FakeSSH:
    def __init__(self, probes):
        self.probes = probes
        self.calls = []

    def __call__(self, host, op, payload, timeout=120):
        assert not host.paid, "paid hosts must not go over SSH"
        self.calls.append((host.name, op))
        if op == "probe":
            return self.probes[host.name]
        if op == "launch":
            return {"id": payload["id"], "state": "running"}
        if op == "status":
            return {i: {"id": i, "state": "running"} for i in payload["ids"]}
        raise AssertionError(op)


class ModalCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.fake_dir = Path(self.tmp.name) / "fake"
        self.fake_dir.mkdir()
        script = Path(self.tmp.name) / "fake_modal.py"
        script.write_text(FAKE_MODAL, encoding="utf-8")
        self.env = patch.dict(
            os.environ,
            {
                "AI_SESSIONS_CLOUDWORK_DIR": str(Path(self.tmp.name) / "cw"),
                "AI_SESSIONS_QUEUE_NO_DISPATCHER": "1",
                "AI_SESSIONS_QUEUE_NOTIFY": "0",
                "AI_SESSIONS_MODAL_CLI": json.dumps([sys.executable, str(script)]),
                "FAKE_MODAL_DIR": str(self.fake_dir),
            },
        )
        self.env.start()
        (Path(self.tmp.name) / "cw").mkdir()
        self.session = patch.object(identity, "in_session", lambda: False)
        self.session.start()
        self.hosts = patch.object(machines, "load", all_hosts)
        self.hosts.start()
        modal_provider._SWEPT["at"] = 0.0

    def tearDown(self):
        self.hosts.stop()
        self.session.stop()
        self.env.stop()
        self.tmp.cleanup()

    def run_cli(self, *argv):
        out = io.StringIO()
        with redirect_stdout(out), redirect_stderr(out):
            try:
                code = cli.main(list(argv))
            except SystemExit as exc:
                code = exc.code if isinstance(exc.code, int) else 1
                out.write(str(exc.code))
        return code, out.getvalue()

    def calls(self):
        path = self.fake_dir / "calls.jsonl"
        if not path.exists():
            return []
        return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]

    def set_billing(self, rows):
        (self.fake_dir / "billing.json").write_text(json.dumps(rows), encoding="utf-8")

    def wait_for(self, path, seconds=20):
        deadline = time.time() + seconds
        while time.time() < deadline and not path.exists():
            time.sleep(0.1)
        self.assertTrue(path.exists(), f"{path} never appeared")

    def tick(self, probes=IDLE):
        return dispatcher.tick(call=FakeSSH(probes), hosts=all_hosts(), log=lambda m: None)


def gpu_job(job_id, **kw):
    need = Res(kw.pop("cpu", 1), kw.pop("mem", 1024), kw.pop("gpu", 1), kw.pop("vram", 4096))
    return Job(job_id, need, kw.pop("minutes", 10), **kw)


class SelectionTests(unittest.TestCase):
    """Paid machines only when asked for or when no free machine has the GPU."""

    def setUp(self):
        self.machines = [
            Machine("local", "windows", 32, 65536, 1, 11264, 0.5, 0.9),
            modal_provider.machine("modal", modal_provider.DEFAULT_ENTRY),
        ]
        self.room = {"local": Res(28, 50000), "modal": Res(64, 262144)}
        self.gates = {"modal": Gate(20.0, "month-to-date $5.00")}

    def run_plan(self, jobs, measured=None, running=(), gates=None, costs=None):
        costs = costs or {"modal": {j.id: 0.1 for j in jobs}}
        return plan(
            jobs,
            list(running),
            self.machines,
            measured or self.room,
            1000.0,
            gates=self.gates if gates is None else gates,
            costs=costs,
        )

    def test_busy_local_gpu_never_spills_to_paid_unasked(self):
        busy = gpu_job("busy-gpu", machine="local", started=900.0)
        result = self.run_plan([gpu_job("a")], running=[busy])
        self.assertEqual(result.starts, [])
        self.assertIn("a", result.reservations)
        self.assertEqual(result.reservations["a"][0], "local")

    def test_allow_paid_spills_when_local_is_busy(self):
        busy = gpu_job("busy-gpu", machine="local", started=900.0)
        result = self.run_plan([gpu_job("a", allow_paid=True)], running=[busy])
        self.assertEqual(result.starts, [("a", "modal")])

    def test_free_machine_preferred_even_when_paid_allowed(self):
        result = self.run_plan([gpu_job("a", allow_paid=True)])
        self.assertEqual(result.starts, [("a", "local")])

    def test_needs_beyond_every_free_machine_go_paid(self):
        big = gpu_job("big", vram=20 * 1024)
        typed = gpu_job("typed", gpu_type="T4")
        cpu = Job("cpu", Res(1, 1024), 10)
        result = self.run_plan([big, typed, cpu])
        self.assertIn(("big", "modal"), result.starts)
        self.assertIn(("typed", "modal"), result.starts)
        self.assertIn(("cpu", "local"), result.starts)

    def test_pinned_and_concurrency(self):
        jobs = [gpu_job(f"p{i}", where="modal") for i in range(3)]
        result = self.run_plan(jobs)
        self.assertEqual([s[0] for s in result.starts], ["p0", "p1"])
        self.assertIn("max_concurrent 2", result.waiting["p2"])

    def test_spend_gate_holds_with_the_reason_and_counts_this_pass(self):
        jobs = [gpu_job("x", where="modal"), gpu_job("y", where="modal")]
        result = self.run_plan(
            jobs,
            gates={"modal": Gate(1.0, "month-to-date $24.00 ..., stop at $25")},
            costs={"modal": {"x": 0.8, "y": 0.8}},
        )
        self.assertEqual(result.starts, [("x", "modal")])
        self.assertIn("spend gate: month-to-date $24.00", result.waiting["y"])
        self.assertIn("this job up to $0.80", result.waiting["y"])

    def test_no_gate_means_no_paid_start(self):
        result = self.run_plan([gpu_job("x", where="modal")], gates={})
        self.assertEqual(result.starts, [])
        self.assertIn("spend gate", result.waiting["x"])

    def test_max_usd_makes_paid_ineligible(self):
        job = gpu_job("x", where="modal", max_usd=0.05)
        result = self.run_plan([job], costs={"modal": {"x": 0.5}})
        self.assertIn("over --max-usd", result.waiting["x"])

    def test_tasks_need_a_harness_paid_cannot_give(self):
        job = Job("t", Res(1, 1024), 10, where="modal", needs=("claude", "git"))
        self.assertIn("missing claude", self.run_plan([job]).waiting["t"])


class PricingTests(unittest.TestCase):
    def test_estimate_and_gpu_choice(self):
        entry = modal_provider.DEFAULT_ENTRY
        self.assertEqual(modal_provider.resolve_gpu(entry, 1, "", 20 * 1024), "L4")
        self.assertEqual(modal_provider.resolve_gpu(entry, 1, "", 0), "T4")
        self.assertEqual(modal_provider.resolve_gpu(entry, 0, "", 0), "")
        with self.assertRaises(ValueError):
            modal_provider.resolve_gpu(entry, 1, "Z9", 0)
        cost = modal_provider.estimate(entry, 1, 1024, "T4", 2)
        per_hour = 0.54 + 0.04716 + 0.007992
        self.assertAlmostEqual(cost["hourly"], round(per_hour, 4))
        self.assertAlmostEqual(cost["expected"], round(per_hour * 2 / 60 + 0.02, 4))
        self.assertAlmostEqual(cost["worst"], round(per_hour * 3 / 60 + 0.02, 4))
        self.assertEqual(modal_provider.timeout_minutes(entry, 200), 240)

    def test_machine_entry(self):
        spec = modal_provider.machine("modal", modal_provider.DEFAULT_ENTRY)
        self.assertTrue(spec.paid)
        self.assertEqual(spec.max_jobs, 2)
        self.assertEqual(spec.vram, 80 * 1024)
        self.assertIn("A100-40GB", spec.gpu_types)


class SubmitTests(ModalCase):
    def test_pinned_job_is_priced_and_capped(self):
        code, out = self.run_cli(
            "start", "--where", "modal", "--gpu-type", "T4", "--minutes", "2", "--name", "m1",
            "--mem", "1G", "--max-usd", "0.10", "--command", "nvidia-smi",
        )  # fmt: skip
        self.assertEqual(code, 0, out)
        self.assertIn("T4", out)
        self.assertIn("at most $0.05", out)
        job = store.load()["m1"]
        self.assertEqual((job.gpu, job.gpu_type, job.max_usd), (1, "T4", 0.1))
        self.assertAlmostEqual(job.cost_estimate, 0.0496, places=3)
        code, out = self.run_cli(
            "start", "--where", "modal", "--gpu-type", "H100", "--minutes", "60",
            "--max-usd", "1", "--command", "x",
        )  # fmt: skip
        self.assertIn("over --max-usd 1", out)
        code, out = self.run_cli(
            "start", "--where", "modal", "--gpu-type", "H100", "--minutes", "240", "--cpu",
            "32", "--mem", "128G", "--command", "x",
        )  # fmt: skip
        self.assertIn("over its stop_at_usd 25", out)

    def test_refusals(self):
        code, out = self.run_cli("start", "--where", "modal", "--minutes", "300", "--command", "x")
        self.assertIn("max_minutes 240", out)
        code, out = self.run_cli("start", "--where", "modal", "do the thing")
        self.assertIn("agent tasks (--task) do not run on paid providers", out)
        code, out = self.run_cli("start", "--where", "auto", "--gpu-type", "Z9", "--command", "x")
        self.assertIn("no machine offers it", out)
        code, out = self.run_cli("start", "--where", "local", "--input", ".", "--command", "x")
        self.assertIn("--input is for paid providers", out)
        code, out = self.run_cli("start", "--where", "elite", "--gpu", "1", "--command", "x")
        self.assertIn("GPU jobs run only on local or a paid provider", out)


class LifecycleTests(ModalCase):
    def submit(self, *extra):
        code, out = self.run_cli(
            "start", "--where", "modal", "--gpu-type", "T4", "--minutes", "2", "--mem", "1G",
            "--command", "nvidia-smi", *extra,
        )  # fmt: skip
        self.assertEqual(code, 0, out)

    def test_launch_run_teardown_and_ledger(self):
        self.set_billing([{"object_id": "ap-other1234567", "cost": "1.25"}])
        self.submit("--name", "m1")
        result = self.tick()
        self.assertEqual(result["started"], [("m1", "modal", "running")])
        work = Path(os.environ["AI_SESSIONS_CLOUDWORK_DIR"]) / "jobs" / "m1"
        source = (work / "aisq_app.py").read_text(encoding="utf-8")
        self.assertIn('"timeout": 180', source)  # 1.5 x 2 minutes
        self.assertIn('"gpu": "T4"', source)
        self.assertIn("scaledown_window=2", source)
        self.assertNotIn("keep_warm", source)
        self.wait_for(work / "result.json")
        self.tick()
        job = store.load()["m1"]
        self.assertEqual(job.state, "done", job.reason)
        self.assertTrue(job.app_id.startswith("ap-fake"))
        self.assertIn("hello from the fake container", (work / "output.log").read_text())
        calls = [c["args"] for c in self.calls()]
        self.assertIn(["app", "stop", job.app_id, "-y"], calls)
        self.assertIn(["volume", "delete", "aisq-m1", "-y"], calls)
        run = next(c for c in self.calls() if c["args"][0] == "run")
        self.assertEqual(run["args"][:3], ["run", "--detach", "--quiet"])
        self.assertEqual(run["secrets"], "MODAL_TOKEN_ID,MODAL_TOKEN_SECRET")  # names only
        history = (work.parent.parent / "history.jsonl").read_text().splitlines()
        line = json.loads(history[-1])
        self.assertEqual((line["app_id"], line["project"]), (job.app_id, job.project))
        self.assertAlmostEqual(line["cost_estimate_usd"], job.cost_estimate)
        # Billing catches up: the actual cost lands in the ledger and history.
        self.set_billing(
            [{"object_id": job.app_id, "cost": "0.0123"}, {"object_id": "ap-x", "cost": "1"}]
        )
        (work.parent.parent / "modal_billing.json").unlink()
        self.tick()
        row = modal_provider.ledger()["m1"]
        self.assertEqual(row["actual"], 0.0123)
        cost_lines = [
            json.loads(x)
            for x in (work.parent.parent / "history.jsonl").read_text().splitlines()
            if '"event": "cost"' in x
        ]
        self.assertEqual(cost_lines[-1]["cost_usd"], 0.0123)
        self.assertEqual(modal_provider.rollup(), {job.project: 0.0123})

    def test_hard_timeout_is_a_failure_with_the_reason(self):
        with patch.dict(
            os.environ,
            {"FAKE_RESULT": json.dumps({"exit_code": None, "reason": "hit the hard timeout"})},
        ):
            self.submit("--name", "slow")
            self.tick()
        work = Path(os.environ["AI_SESSIONS_CLOUDWORK_DIR"]) / "jobs" / "slow"
        self.wait_for(work / "result.json")
        self.tick()
        job = store.load()["slow"]
        self.assertEqual((job.state, job.reason), ("failed", "hit the hard timeout"))
        self.assertIn(["app", "stop", job.app_id, "-y"], [c["args"] for c in self.calls()])

    def test_cancel_stops_the_client_and_the_app(self):
        with patch.dict(os.environ, {"FAKE_RUN_SECONDS": "60"}):
            self.submit("--name", "c1")
            self.tick()
        work = Path(os.environ["AI_SESSIONS_CLOUDWORK_DIR"]) / "jobs" / "c1"
        self.wait_for(work / "app.json")
        code, out = self.run_cli("cancel", "c1")
        self.assertIn("c1: cancelled", out)
        status = json.loads((work / "status.json").read_text())
        from ai_sessions.jobqueue.runner import _pid_alive

        deadline = time.time() + 10
        while time.time() < deadline and _pid_alive(status["pid"]):
            time.sleep(0.1)
        self.assertFalse(_pid_alive(status["pid"]))
        self.assertIn(["app", "stop", status["app_id"], "-y"], [c["args"] for c in self.calls()])

    def test_spend_gate_holds_and_unreadable_billing_holds_everything(self):
        self.set_billing([{"object_id": "ap-other", "cost": "24.99"}])
        self.submit("--name", "g1")
        self.tick()
        job = store.load()["g1"]
        self.assertEqual(job.state, "queued")
        self.assertIn("spend gate: month-to-date $24.99", job.waiting)
        self.assertIn("stop at $25", job.waiting)
        (Path(os.environ["AI_SESSIONS_CLOUDWORK_DIR"]) / "modal_billing.json").unlink()
        (self.fake_dir / "billing_fails").write_text("x")
        self.tick()
        self.assertIn("billing unreadable", store.load()["g1"].waiting)
        self.assertFalse(any(c["args"][0] == "run" for c in self.calls()))


class LogRepairTests(ModalCase):
    def test_lines_the_detached_client_missed_come_from_app_logs(self):
        work = Path(self.tmp.name) / "job"
        work.mkdir()
        (work / "output.log").write_text("Building image\n", encoding="utf-8")
        remote = (
            "Building image\n[aisq] command started\nTesla T4\nhello\n[aisq] command exited 0\n"
        )
        (self.fake_dir / "logs.txt").write_text(remote, encoding="utf-8")
        entry = modal_provider.DEFAULT_ENTRY
        self.assertEqual(modal_provider.repair_log(entry, work, "ap-x"), 4)
        text = (work / "output.log").read_text(encoding="utf-8")
        self.assertIn("Tesla T4\nhello\n[aisq] command exited 0", text)
        self.assertEqual(modal_provider.repair_log(entry, work, "ap-x"), 0)  # complete now


class SweepTests(ModalCase):
    def test_sweep_stops_only_our_apps_that_should_be_dead(self):
        apps = [
            {"app_id": "ap-ours00000000", "description": "aisq-done1", "state": "ephemeral"},
            {"app_id": "ap-live00000000", "description": "aisq-live1", "state": "ephemeral"},
            {"app_id": "ap-other0000000", "description": "sclord-runner", "state": "ephemeral"},
            {"app_id": "ap-orphan000000", "description": "aisq-lost1", "state": "ephemeral"},
        ]
        (self.fake_dir / "apps.json").write_text(json.dumps(apps), encoding="utf-8")
        now = time.time()
        modal_provider.register_app("ap-ours00000000", "done1", now + 600)
        modal_provider.register_app("ap-live00000000", "live1", now + 600)
        modal_provider.ledger_update("lost1", started=now - 60, deadline=now - 3600)
        jobs = {
            "done1": store.Job("done1", "command", now, state="done"),
            "live1": store.Job("live1", "command", now, state="running"),
            "lost1": store.Job("lost1", "command", now, state="failed"),
        }
        stopped = modal_provider.sweep(modal_provider.DEFAULT_ENTRY, jobs, now, lambda m: None)
        self.assertEqual(sorted(stopped), ["ap-orphan000000", "ap-ours00000000"])
        stops = [c["args"][2] for c in self.calls() if c["args"][:2] == ["app", "stop"]]
        self.assertNotIn("ap-other0000000", stops)
        self.assertNotIn("ap-live00000000", stops)
        with self.assertRaises(modal_provider.ModalError):
            modal_provider.stop_app(modal_provider.DEFAULT_ENTRY, "ap-other0000000")
        # Past its deadline a running job's app is stopped too.
        stopped = modal_provider.sweep(
            modal_provider.DEFAULT_ENTRY, jobs, now + 3600, lambda m: None, force=True
        )
        self.assertEqual(stopped, ["ap-live00000000"])


class DisplayTests(ModalCase):
    def test_machines_lists_modal_rates_spend_and_manual_entries(self):
        raw = {
            "kaggle": {"kind": "kaggle", "mode": "manual", "plan": "free", "units": 30},
        }
        with patch.object(machines, "manual_entries", lambda: raw):
            code, out = self.run_cli("machines", "--no-probe")
        self.assertEqual(code, 0, out)
        self.assertIn("modal (paid provider, modal)", out)
        self.assertIn("T4 $0.54", out)
        self.assertIn("stop at $25", out)
        self.assertIn("kaggle (kaggle, manual: free, 30 compute units)", out)
        self.assertNotIn("kaggle", machines.load())

    def test_manual_entry_is_never_scheduled(self):
        self.hosts.stop()
        try:
            path = machines.path()
            path.write_text(
                json.dumps(
                    {
                        "modal": modal_provider.DEFAULT_ENTRY,
                        "kaggle": {"kind": "kaggle", "mode": "manual", "units": 30},
                    }
                ),
                encoding="utf-8",
            )
            loaded = machines.load()
            self.assertEqual(list(loaded), ["modal"])
            self.assertTrue(loaded["modal"].paid and not loaded["modal"].local)
            self.assertEqual(list(machines.manual_entries()), ["kaggle"])
        finally:
            self.hosts.start()


if __name__ == "__main__":
    unittest.main()
