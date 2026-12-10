"""Colab as a paid provider: preference over Modal, unit gate, launch, outputs, hard stop,
teardown, sweep and ledger, against a fake `colab` CLI (nothing here talks to Colab)."""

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
from ai_sessions.jobqueue import (
    colab_provider,
    dispatcher,
    identity,
    machines,
    modal_provider,
    store,
)
from ai_sessions.jobqueue.runner import _pid_alive
from ai_sessions.jobqueue.scheduler import Gate, Job, Machine, Res, plan

FAKE_COLAB = r"""
import base64, io, json, os, sys, tarfile, time
from pathlib import Path

state = Path(os.environ["FAKE_COLAB_DIR"])
args = sys.argv[1:]
with open(state / "calls.jsonl", "a", encoding="utf-8") as handle:
    handle.write(json.dumps({"args": args}) + "\n")

def load(name, default):
    try:
        return json.loads((state / name).read_text(encoding="utf-8"))
    except OSError:
        return default

def save(name, data):
    (state / name).write_text(json.dumps(data), encoding="utf-8")

if args[0] == "usage":
    if (state / "usage_fails").exists():
        print("Error: not signed in", file=sys.stderr)
        sys.exit(1)
    balance = load("balance.json", 595.2)
    print(f"Current balance: {balance:.2f} compute units")
    print("Usage rate: 0.00/hr")
    print(f"Active assignments: {len(load('sessions.json', []))}")
elif args[0] == "sessions":
    names = load("sessions.json", [])
    if not names:
        print("[colab] No active sessions found on server.")
    for name in names:
        print(f"[{name}] gpu-t4-s-abc | Hardware: T4 | Shape: STANDARD | Variant: GPU")
elif args[0] == "stop":
    name = args[args.index("-s") + 1]
    save("sessions.json", [n for n in load("sessions.json", []) if n != name])
elif args[0] == "run":
    name = args[args.index("-s") + 1]
    save("sessions.json", load("sessions.json", []) + [name])
    print(f"[colab] Session READY ({name}). Executing script...", file=sys.stderr, flush=True)
    print("[aisq] command started", flush=True)
    print("hello from fake colab", flush=True)
    time.sleep(float(os.environ.get("FAKE_RUN_SECONDS", "0")))
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as tar:
        data = b"ok"
        info = tarfile.TarInfo("./proof.txt")
        info.size = len(data)
        tar.addfile(info, io.BytesIO(data))
    packed = base64.b64encode(buffer.getvalue()).decode()
    print("[aisq-outputs-begin]")
    for i in range(0, len(packed), 76):
        print(packed[i : i + 76])
    print("[aisq-outputs-end]")
    code = int(os.environ.get("FAKE_EXIT", "0"))
    print(f"[aisq] command exited {code}", flush=True)
    save("balance.json", load("balance.json", 595.2) - 0.5)
    save("sessions.json", [n for n in load("sessions.json", []) if n != name])
    sys.exit(code)
else:
    print("unknown", args, file=sys.stderr)
    sys.exit(2)
"""


def all_hosts():
    return {
        "local": machines.Host(Machine("local", "windows", 32, 65536, 1, 11264, 0.5, 0.9)),
        "colab": machines.build("colab", dict(colab_provider.DEFAULT_ENTRY)),
        "modal": machines.build("modal", dict(modal_provider.DEFAULT_ENTRY)),
    }


IDLE = {"local": {"cpus": 32, "cpu_free": 30, "mem_total_mb": 65536, "mem_free_mb": 50000}}


class FakeSSH:
    def __call__(self, host, op, payload, timeout=120):
        assert not host.paid, "paid hosts must not go over SSH"
        if op == "probe":
            return IDLE[host.name]
        if op == "status":
            return {i: {"id": i, "state": "running"} for i in payload["ids"]}
        raise AssertionError(op)


class SelectionTests(unittest.TestCase):
    def test_colab_goes_before_modal_and_counts_in_units(self):
        colab = colab_provider.machine("colab", colab_provider.DEFAULT_ENTRY)
        modal = modal_provider.machine("modal", modal_provider.DEFAULT_ENTRY)
        self.assertEqual((colab.paid_rank, colab.currency), (0, "units"))
        self.assertEqual((modal.paid_rank, modal.currency), (1, "usd"))
        job = Job("a", Res(1, 1024, 1, 4096), 10, allow_paid=True, max_usd=0.01)
        local = Machine("local", "windows", 32, 65536, 1, 11264, 0.5, 0.9)
        busy = Job("busy", Res(1, 1024, 1, 4096), 10, machine="local", started=900.0)
        result = plan(
            [job],
            [busy],
            [local, modal, colab],
            {"local": Res(28, 50000), "modal": Res(64, 262144), "colab": Res(8, 51200)},
            1000.0,
            gates={"modal": Gate(20.0, "x"), "colab": Gate(500.0, "y", "units")},
            costs={"modal": {"a": 0.2}, "colab": {"a": 0.5}},
        )
        # --max-usd 0.01 rules out Modal ($0.20) but not Colab (units).
        self.assertEqual(result.starts, [("a", "colab")])

    def test_unit_gate_holds_with_the_reason(self):
        colab = colab_provider.machine("colab", colab_provider.DEFAULT_ENTRY)
        job = Job("a", Res(1, 1024, 1, 4096), 10, where="colab")
        result = plan(
            [job],
            [],
            [colab],
            {"colab": Res(8, 51200)},
            1000.0,
            gates={"colab": Gate(0.2, "balance 50.20 CU, floor 50 CU", "units")},
            costs={"colab": {"a": 0.5}},
        )
        self.assertEqual(result.starts, [])
        self.assertIn("colab spend gate: balance 50.20 CU", result.waiting["a"])
        self.assertIn("up to 0.50 CU", result.waiting["a"])

    def test_estimate_and_gpu_choice(self):
        entry = colab_provider.DEFAULT_ENTRY
        self.assertEqual(colab_provider.resolve_gpu(entry, 1, "", 30 * 1024), "A100")
        self.assertEqual(colab_provider.resolve_gpu(entry, 1, "", 4096), "T4")
        cost = colab_provider.estimate(entry, 1, 1024, "T4", 60)
        self.assertEqual(cost["expected"], 1.8)
        self.assertAlmostEqual(cost["worst"], 1.8 * (90 + 5) / 60, places=3)
        with self.assertRaises(ValueError):
            colab_provider.resolve_gpu(entry, 1, "A10G", 0)


class ColabCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.fake_dir = Path(self.tmp.name) / "fake"
        self.fake_dir.mkdir()
        script = Path(self.tmp.name) / "fake_colab.py"
        script.write_text(FAKE_COLAB, encoding="utf-8")
        self.cw = Path(self.tmp.name) / "cw"
        self.cw.mkdir()
        self.env = patch.dict(
            os.environ,
            {
                "AI_SESSIONS_CLOUDWORK_DIR": str(self.cw),
                "AI_SESSIONS_QUEUE_NO_DISPATCHER": "1",
                "AI_SESSIONS_QUEUE_NOTIFY": "0",
                "AI_SESSIONS_COLAB_CLI": json.dumps([sys.executable, str(script)]),
                "AI_SESSIONS_MODAL_CLI": json.dumps([sys.executable, "-c", "print('[]')"]),
                "FAKE_COLAB_DIR": str(self.fake_dir),
            },
        )
        self.env.start()
        self.session = patch.object(identity, "in_session", lambda: False)
        self.session.start()
        self.hosts = patch.object(machines, "load", all_hosts)
        self.hosts.start()
        colab_provider._SWEPT["at"] = 0.0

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
        return [json.loads(x)["args"] for x in path.read_text(encoding="utf-8").splitlines()]

    def tick(self):
        return dispatcher.tick(call=FakeSSH(), hosts=all_hosts(), log=lambda m: None)

    def submit(self, *extra):
        code, out = self.run_cli(
            "start", "--where", "colab", "--gpu-type", "T4", "--minutes", "2", "--mem", "1G",
            "--command", "nvidia-smi", *extra,
        )  # fmt: skip
        self.assertEqual(code, 0, out)
        return out

    def work(self, job_id):
        return self.cw / "jobs" / job_id

    def wait_exit(self, job_id, seconds=30):
        status = json.loads((self.work(job_id) / "status.json").read_text())
        deadline = time.time() + seconds
        while time.time() < deadline and _pid_alive(status["pid"]):
            time.sleep(0.1)
        self.assertFalse(_pid_alive(status["pid"]))


class LifecycleTests(ColabCase):
    def test_launch_run_outputs_teardown_and_ledger(self):
        out = self.submit("--name", "k1")
        self.assertIn("T4 1.8 CU/h", out)
        result = self.tick()
        self.assertEqual(result["started"], [("k1", "colab", "running")])
        self.wait_exit("k1")
        run = next(c for c in self.calls() if c[0] == "run")
        self.assertEqual(run[:7], ["run", "--gpu", "T4", "-s", "cw-k1", "--timeout", "180"])
        self.assertNotIn("--keep", run)
        script = (self.work("k1") / "aisq_colab.py").read_text(encoding="utf-8")
        self.assertIn('"command": "nvidia-smi"', script)
        self.tick()
        job = store.load()["k1"]
        self.assertEqual(job.state, "done", job.reason)
        self.assertEqual(job.app_id, "cw-k1")
        self.assertEqual((self.work("k1") / "results" / "proof.txt").read_text(), "ok")
        log = (self.work("k1") / "output.log").read_text(encoding="utf-8")
        self.assertIn("hello from fake colab", log)
        self.assertNotIn("[aisq-outputs-begin]", log)
        self.assertIn("1 output file(s) saved", log)
        self.assertIn(["stop", "-s", "cw-k1"], self.calls())
        row = colab_provider.ledger()["k1"]
        self.assertEqual((row["balance_before"], row["balance_after"]), (595.2, 594.7))
        self.assertEqual(row["actual"], 0.5)
        lines = [json.loads(x) for x in (self.cw / "history.jsonl").read_text().splitlines()]
        cost = next(x for x in lines if x.get("event") == "cost")
        self.assertEqual((cost["cost_units"], cost["app_id"]), (0.5, "cw-k1"))
        done = next(x for x in lines if x.get("state") == "done")
        self.assertIn("cost_estimate_units", done)
        self.assertEqual(done["cost_units"], 0.5)
        self.assertNotIn("cost_estimate_usd", done)
        self.assertEqual(colab_provider.rollup(), {job.project: 0.5})

    def test_exit_code_is_a_failure(self):
        with patch.dict(os.environ, {"FAKE_EXIT": "3"}):
            self.submit("--name", "k2")
            self.tick()
        self.wait_exit("k2")
        self.tick()
        job = store.load()["k2"]
        self.assertEqual((job.state, job.reason), ("failed", "exit code 3"))

    def test_hard_stop_kills_our_client_and_stops_the_session(self):
        with patch.dict(os.environ, {"FAKE_RUN_SECONDS": "60"}):
            self.submit("--name", "k3")
            self.tick()
        host = all_hosts()["colab"]
        status = json.loads((self.work("k3") / "status.json").read_text())
        deadline = time.time() + 20
        while time.time() < deadline and "cw-k3" not in self.calls_sessions():
            time.sleep(0.1)
        final = colab_provider.status_of(host, "k3", now=status["deadline"] + 1)
        self.assertEqual(final["state"], "failed")
        self.assertIn("hard timeout", final["reason"])
        self.assertFalse(_pid_alive(status["pid"]))
        self.assertIn(["stop", "-s", "cw-k3"], self.calls())

    def calls_sessions(self):
        try:
            return json.loads((self.fake_dir / "sessions.json").read_text())
        except (OSError, ValueError):
            return []

    def test_unit_gate_and_unreadable_balance_hold(self):
        (self.fake_dir / "balance.json").write_text("50.1")
        self.submit("--name", "g1")
        self.tick()
        job = store.load()["g1"]
        self.assertEqual(job.state, "queued")
        self.assertIn("colab spend gate: balance 50.10 CU", job.waiting)
        (self.cw / "colab_usage.json").unlink()
        (self.fake_dir / "usage_fails").write_text("x")
        self.tick()
        self.assertIn("Colab balance unreadable", store.load()["g1"].waiting)
        self.assertFalse(any(c[0] == "run" for c in self.calls()))


class SweepTests(ColabCase):
    def test_sweep_stops_only_our_sessions_that_should_be_dead(self):
        names = ["cw-done1", "cw-live1", "cw-foreign", "my-notebook"]
        (self.fake_dir / "sessions.json").write_text(json.dumps(names))
        now = time.time()
        book = {
            "cw-done1": {"job": "done1", "deadline": now + 600},
            "cw-live1": {"job": "live1", "deadline": now + 600},
        }
        (self.cw / "colab_sessions.json").write_text(json.dumps(book))
        jobs = {
            "done1": store.Job("done1", "command", now, state="done"),
            "live1": store.Job("live1", "command", now, state="running"),
        }
        entry = colab_provider.DEFAULT_ENTRY
        self.assertEqual(colab_provider.sweep(entry, jobs, now, lambda m: None), ["cw-done1"])
        stops = [c[2] for c in self.calls() if c[0] == "stop"]
        self.assertEqual(stops, ["cw-done1"])
        with self.assertRaises(colab_provider.ColabError):
            colab_provider.stop_session("cw-foreign")
        later = colab_provider.sweep(entry, jobs, now + 3600, lambda m: None, force=True)
        self.assertEqual(later, ["cw-live1"])
        self.assertEqual(colab_provider.sessions(), ["cw-foreign", "my-notebook"])


class DisplayTests(ColabCase):
    def test_machines_lists_colab_rates_and_balance(self):
        colab_provider.usage()  # caches the balance, as a probing `machines` would
        code, out = self.run_cli("machines", "--no-probe")
        self.assertEqual(code, 0, out)
        self.assertIn("colab (paid provider, colab)", out)
        self.assertIn("compute units per hour: T4 1.8", out)
        self.assertIn("colab: balance 595.20 CU", out)
        self.assertIn("floor 50 CU", out)


if __name__ == "__main__":
    unittest.main()
