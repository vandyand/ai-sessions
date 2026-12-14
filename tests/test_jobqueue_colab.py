"""Colab as a paid provider: preference over Modal, unit gate, launch, outputs, hard stop,
teardown, sweep and ledger, against a fake `colab` CLI (nothing here talks to Colab)."""

import io
import json
import os
import sys
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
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
    providers,
    store,
)
from ai_sessions.jobqueue.modal_provider import _alive as _pid_alive  # reaps zombies on Linux
from ai_sessions.jobqueue.scheduler import Gate, Job, Machine, Res, plan

FAKE_COLAB = r"""
import base64, io, json, os, sys, tarfile, time
from pathlib import Path

state = Path(os.environ["FAKE_COLAB_DIR"])
args = sys.argv[1:]
with open(state / "calls.jsonl", "a", encoding="utf-8") as handle:
    handle.write(json.dumps({"args": args}) + "\n")
if args[:1] == ["--config"]:  # a non-default profile: its own account state
    state = state / Path(args[1]).stem
    state.mkdir(exist_ok=True)
    args = args[2:]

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
    for endpoint in load("orphans.json", []):
        print(f"[?] {endpoint} | Hardware: T4 | Shape: STANDARD | Variant: GPU")
elif args[0] == "stop":
    name = args[args.index("-s") + 1]
    if not (state / "stuck").exists():
        save("sessions.json", [n for n in load("sessions.json", []) if n != name])
elif args[0] == "run":
    name = args[args.index("-s") + 1]
    gpu = args[args.index("--gpu") + 1] if "--gpu" in args else "cpu"
    if (state / f"alloc_fails_{gpu}").exists():
        print(f"[colab] Creating session '{name}'...", flush=True)
        print(f"[colab] Backend returned HTTP 503 while allocating {gpu}. If this is a "
              "first-time Colab account, open it once.", flush=True)
        sys.exit(1)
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
    if not (state / "run_keeps").exists():  # `colab run` normally releases the VM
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
        "colab-b": machines.build("colab-b", dict(colab_provider.DEFAULT_ENTRY, profile="b")),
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
        colab_provider._SWEPT.clear()
        colab_provider._ORPHAN_ALERTED.clear()
        self.backoff = patch.object(colab_provider, "STOP_BACKOFF", (0.0, 0.0, 0.0))
        self.backoff.start()

    def tearDown(self):
        self.backoff.stop()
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


class LedgerTests(ColabCase):
    def test_ledger_update_retries_transient_file_sharing_error(self):
        colab_provider.ledger_update("first", pool="colab")
        replace = os.replace
        replaced = False

        def replace_once_blocked(source, target):
            nonlocal replaced
            if Path(target).name == "colab_ledger.json" and not replaced:
                replaced = True
                raise PermissionError(13, "Another process has the ledger open")
            return replace(source, target)

        with patch("os.replace", side_effect=replace_once_blocked):
            colab_provider.ledger_update("second", pool="colab-b")

        self.assertTrue(replaced)
        self.assertEqual(
            colab_provider.ledger(), {"first": {"pool": "colab"}, "second": {"pool": "colab-b"}}
        )

    def test_concurrent_ledger_updates_keep_every_row(self):
        job_ids = [f"job-{index}" for index in range(12)]
        with ThreadPoolExecutor(max_workers=4) as pool:
            list(
                pool.map(lambda job_id: colab_provider.ledger_update(job_id, pool="colab"), job_ids)
            )

        self.assertEqual(colab_provider.ledger(), {job_id: {"pool": "colab"} for job_id in job_ids})


class AllocationRetryTests(ColabCase):
    def fail(self, gpu, pool_dir=""):
        folder = self.fake_dir / pool_dir if pool_dir else self.fake_dir
        folder.mkdir(exist_ok=True)
        (folder / f"alloc_fails_{gpu}").write_text("", encoding="utf-8")

    def drive(self, job_id, passes=8):
        for _ in range(passes):
            self.tick()
            job = store.load()[job_id]
            if job.state in store.FINAL:
                return job
            if job.state == "running":
                self.wait_exit(job_id)
        return store.load()[job_id]

    def runs(self):
        return [c for c in self.calls() if "run" in c[:3]]

    def test_503_moves_the_job_to_the_other_pool(self):
        self.fail("T4")  # the default pool has no T4
        self.run_cli(
            "start", "--where", "colab", "--gpu-type", "T4", "--minutes", "2", "--mem", "1G",
            "--command", "nvidia-smi", "--name", "r1",
        )  # fmt: skip
        job = self.drive("r1")
        self.assertEqual((job.state, job.machine), ("done", "colab-b"), job.reason)
        self.assertEqual(job.avoid, ["colab"])
        self.assertEqual(job.alloc_retries, 1)
        log = (self.work("r1") / "output.log").read_text(encoding="utf-8")
        self.assertIn("HTTP 503", log)  # both attempts' output kept
        self.assertIn("hello from fake colab", log)

    def test_status_poll_preserves_fallback_from_profile_b(self):
        self.fail("L4", "sessions-b")
        (self.fake_dir / "sessions-b" / "balance.json").write_text("620", encoding="utf-8")
        code, out = self.run_cli(
            "start", "--where", "colab", "--gpu-type", "L4", "--minutes", "2",
            "--mem", "1G", "--command", "nvidia-smi", "--name", "status-retry",
        )  # fmt: skip
        self.assertEqual(code, 0, out)
        self.tick()
        self.assertEqual(store.load()["status-retry"].machine, "colab-b")
        self.wait_exit("status-retry")

        code, out = self.run_cli("status", "status-retry", "--json")
        self.assertEqual(code, 0, out)
        report = json.loads(out)[0]
        assert report["state"] == "running", report

        job = self.drive("status-retry")
        assert (job.state, job.machine, job.alloc_retries) == ("done", "colab", 1), job.reason
        self.assertEqual(job.avoid, ["colab-b"])

    def test_pinned_pool_stays_and_tries_next_gpu_type(self):
        self.fail("T4")
        self.fail("T4", "sessions-b")
        code, out = self.run_cli(
            "start", "--where", "colab-b", "--gpu-type", "T4,L4", "--minutes", "2",
            "--mem", "1G", "--command", "nvidia-smi", "--name", "r2",
        )  # fmt: skip
        self.assertEqual(code, 0, out)
        job = self.drive("r2")
        self.assertEqual((job.state, job.gpu_type), ("done", "L4"), job.reason)
        self.assertEqual((job.where, job.machine), ("colab-b", "colab-b"))
        gpus = [c[c.index("--gpu") + 1] for c in self.runs()]
        self.assertEqual(gpus, ["T4", "L4"])

    def test_out_of_options_fails_naming_the_pools(self):
        self.fail("T4")
        self.fail("T4", "sessions-b")
        self.submit("--name", "r3")
        # Every pool refusing waits and retries them all (no wait here) until the
        # retries run out.
        with patch.object(dispatcher, "ALLOC_BACKOFF", 0.0):
            job = self.drive("r3", passes=30)
        self.assertEqual(job.state, "failed")
        self.assertIn("HTTP 503 while allocating T4", job.reason)
        self.assertIn("tried colab", job.reason)

    def test_other_failures_are_not_retried(self):
        with patch.dict(os.environ, {"FAKE_EXIT": "3"}):
            self.submit("--name", "r4")
            job = self.drive("r4")
        self.assertEqual((job.state, job.alloc_retries), ("failed", 0))

    def test_unknown_type_in_the_list_is_refused(self):
        code, out = self.run_cli(
            "start", "--where", "colab", "--gpu-type", "T4,Z9", "--command", "x",
        )  # fmt: skip
        self.assertNotEqual(code, 0)
        self.assertIn("--gpu-type Z9", out)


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
        (self.fake_dir / "sessions-b").mkdir()
        (self.fake_dir / "sessions-b" / "balance.json").write_text("50.1")
        self.submit("--name", "g1")
        self.tick()
        job = store.load()["g1"]
        self.assertEqual(job.state, "queued")
        self.assertIn("colab spend gate: balance 50.10 CU", job.waiting)
        (self.cw / "colab_usage.json").unlink()
        (self.cw / "colab_usage_b.json").unlink()
        (self.fake_dir / "usage_fails").write_text("x")
        (self.fake_dir / "sessions-b" / "usage_fails").write_text("x")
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


class PoolTests(ColabCase):
    def test_profile_argv_uses_the_vendored_wrapper(self):
        with patch.dict(os.environ, {"AI_SESSIONS_COLAB_PYTHON": "C:/colab/python.exe"}):
            os.environ.pop("AI_SESSIONS_COLAB_CLI")
            argv = colab_provider.cli_argv("b")
        self.assertEqual(argv[0], "C:/colab/python.exe")
        self.assertTrue(argv[1].endswith("colab_profile.py"))
        self.assertTrue(Path(argv[1]).exists())
        self.assertEqual(argv[2], "b")

    def test_where_colab_spreads_to_the_pool_with_most_room_and_pins(self):
        a = colab_provider.machine("colab", colab_provider.DEFAULT_ENTRY)
        b = colab_provider.machine("colab-b", dict(colab_provider.DEFAULT_ENTRY, profile="b"))
        jobs = [
            Job("x", Res(1, 1024, 1, 4096), 10, where="colab"),
            Job("y", Res(1, 1024, 1, 4096), 10, where="colab"),
            Job("z", Res(1, 1024, 1, 4096), 10, where="colab-b", submitted=1.0),
        ]
        result = plan(
            jobs,
            [],
            [a, b],
            {"colab": Res(8, 51200), "colab-b": Res(8, 51200)},
            1000.0,
            gates={"colab": Gate(540.0, "a", "units"), "colab-b": Gate(560.0, "b", "units")},
            costs={"colab": {"x": 30, "y": 30, "z": 30}, "colab-b": {"x": 30, "y": 30, "z": 30}},
        )
        # x takes b (more room); then a has more room for y; z is pinned to b, which
        # runs max_concurrent 1 already.
        self.assertEqual(result.starts, [("x", "colab-b"), ("y", "colab")])
        self.assertIn("max_concurrent", result.waiting["z"])

    def test_pinned_pool_runs_on_its_profile_and_records_the_pool(self):
        self.submit("--name", "p1")  # --where colab: both at 595.2, name breaks the tie
        code, out = self.run_cli(
            "start", "--where", "colab-b", "--gpu-type", "T4", "--minutes", "2", "--mem", "1G",
            "--command", "nvidia-smi", "--name", "p2",
        )  # fmt: skip
        self.assertEqual(code, 0, out)
        self.tick()
        self.wait_exit("p2")
        self.tick()
        self.assertEqual(store.load()["p2"].machine, "colab-b")
        run = next(c for c in self.calls() if "run" in c and "cw-p2" in c)
        self.assertEqual(run[:3], ["--config", "sessions-b.json", "run"])
        self.assertEqual(colab_provider.ledger()["p2"]["pool"], "colab-b")
        known = json.loads((self.cw / "colab_sessions.json").read_text())
        self.assertEqual(known["cw-p2"]["profile"], "b")
        stops = [c for c in self.calls() if "stop" in c and "cw-p2" in c]
        self.assertTrue(stops and all(c[:2] == ["--config", "sessions-b.json"] for c in stops))
        self.assertTrue((self.cw / "colab_usage_b.json").exists())


class TeardownTests(ColabCase):
    def test_finish_retries_stop_verifies_and_alerts_the_owner(self):
        sent = Path(self.tmp.name) / "sent.jsonl"
        (self.fake_dir / "run_keeps").write_text("x")  # colab run does not release
        (self.fake_dir / "stuck").write_text("x")  # and stop does not either
        self.submit("--name", "s1")
        self.tick()
        self.wait_exit("s1")
        with patch.dict(os.environ, {"AI_SESSIONS_QUEUE_NOTIFY_FILE": str(sent)}):
            dispatcher.tick(
                call=FakeSSH(),
                hosts=all_hosts(),
                log=lambda m: None,
                alert=lambda job, text: dispatcher.send_owner("owner-x", text),
            )
        stops = [c for c in self.calls() if c[0] == "stop" and "cw-s1" in c]
        # 4 tries when the job ends, then the same pass's sweep tries once more.
        self.assertEqual(len(stops), 1 + len(colab_provider.STOP_BACKOFF) + 1)
        job = store.load()["s1"]
        self.assertEqual(job.state, "done")
        rows = [json.loads(x) for x in sent.read_text(encoding="utf-8").splitlines()]
        leak = [r for r in rows if "may still be running" in r["text"]]
        self.assertEqual(len(leak), 1, rows)
        self.assertIn("cw-s1", leak[0]["text"])
        self.assertIn("pool colab", leak[0]["text"])
        history = (self.cw / "history.jsonl").read_text(encoding="utf-8")
        self.assertIn('"kind": "paid"', history)

    def test_finish_verified_gone_raises_nothing(self):
        (self.fake_dir / "run_keeps").write_text("x")  # run leaves it; our stop releases it
        self.submit("--name", "s2")
        self.tick()
        self.wait_exit("s2")
        self.tick()
        stops = [c for c in self.calls() if c[0] == "stop" and "cw-s2" in c]
        self.assertEqual(len(stops), 1)
        self.assertEqual(self.calls_sessions(), [])
        known = json.loads((self.cw / "colab_sessions.json").read_text())
        self.assertTrue(known["cw-s2"]["confirmed"])
        self.assertNotIn('"kind": "paid"', (self.cw / "history.jsonl").read_text())

    def calls_sessions(self):
        return json.loads((self.fake_dir / "sessions.json").read_text())

    def test_sweep_alerts_after_repeated_stops_and_on_unnamed_assignments(self):
        (self.fake_dir / "stuck").write_text("x")
        (self.fake_dir / "sessions.json").write_text(json.dumps(["cw-old", "sc2-direct"]))
        (self.fake_dir / "orphans.json").write_text(json.dumps(["gpu-t4-s-orphan"]))
        now = time.time()
        book = {"cw-old": {"job": "old", "deadline": now - 3600, "profile": "default"}}
        (self.cw / "colab_sessions.json").write_text(json.dumps(book))
        jobs = {"old": store.Job("old", "command", now, state="done")}
        entry = colab_provider.DEFAULT_ENTRY
        raised = []
        for i in range(colab_provider.SWEEP_ALERT_TRIES + 1):
            colab_provider.sweep(entry, jobs, now + i, lambda m: None, True, raised, "colab")
        stops = [c[2] for c in self.calls() if c[0] == "stop"]
        self.assertEqual(set(stops), {"cw-old"})  # never sc2-direct, never the orphan
        orphan = [a for a in raised if "no session name" in a["text"]]
        self.assertEqual(len(orphan), 1)  # once an hour, not every sweep
        self.assertIn("gpu-t4-s-orphan", orphan[0]["text"])
        leak = [a for a in raised if a["job"] == "old"]
        self.assertEqual(len(leak), 1)
        self.assertIn("still listed after 3 stops", leak[0]["text"])

    def test_sweep_is_per_profile(self):
        (self.fake_dir / "sessions-b").mkdir()
        (self.fake_dir / "sessions-b" / "sessions.json").write_text(json.dumps(["cw-bjob"]))
        (self.fake_dir / "sessions.json").write_text(json.dumps(["cw-bjob"]))
        now = time.time()
        book = {"cw-bjob": {"job": "bjob", "deadline": now + 600, "profile": "b"}}
        (self.cw / "colab_sessions.json").write_text(json.dumps(book))
        jobs = {"bjob": store.Job("bjob", "command", now, state="done")}
        entry_a = colab_provider.DEFAULT_ENTRY
        entry_b = dict(colab_provider.DEFAULT_ENTRY, profile="b")
        self.assertEqual(colab_provider.sweep(entry_a, jobs, now, lambda m: None, True), [])
        self.assertEqual(
            colab_provider.sweep(entry_b, jobs, now, lambda m: None, True, pool="colab-b"),
            ["cw-bjob"],
        )
        self.assertEqual(json.loads((self.fake_dir / "sessions.json").read_text()), ["cw-bjob"])
        self.assertEqual(
            json.loads((self.fake_dir / "sessions-b" / "sessions.json").read_text()), []
        )


class ProjectCapTests(ColabCase):
    def test_cap_project_from_owner_handle(self):
        self.assertEqual(providers.cap_project("sc2-wrk-1", "output"), "sc2")
        self.assertEqual(providers.cap_project("", "Model-Grid"), "model-grid")

    def test_scheduler_holds_a_capped_project_with_the_reason(self):
        a = colab_provider.machine("colab", dict(colab_provider.DEFAULT_ENTRY, max_concurrent=3))
        jobs = [
            Job("x", Res(1, 1024, 1, 4096), 10, where="colab", project="sc2"),
            Job("y", Res(1, 1024, 1, 4096), 10, where="colab", project="sc2", submitted=1),
            Job("z", Res(1, 1024, 1, 4096), 10, where="colab", project="other", submitted=2),
        ]
        result = plan(
            jobs,
            [],
            [a],
            {"colab": Res(8, 51200)},
            1000.0,
            gates={"colab": Gate(500.0, "a", "units")},
            costs={"colab": {"x": 3.0, "y": 3.0, "z": 3.0}},
            caps={"colab:sc2": Gate(5.0, "sc2 colab cap 200.00 CU/month: used ...", "units")},
        )
        self.assertEqual(result.starts, [("x", "colab"), ("z", "colab")])
        self.assertIn("project cap: sc2 colab cap 200.00 CU/month", result.waiting["y"])

    def test_cap_gate_counts_ledger_and_running_and_holds_in_a_tick(self):
        month = modal_provider._month()
        colab_provider.ledger_update(
            "old", month=month, project="sc2", expected=50, ended=1.0, actual=190.0
        )
        colab_provider.ledger_update("est", month=month, project="sc2", expected=4.0, ended=1.0)
        colab_provider.ledger_update("other", month=month, project="lego", actual=99, ended=1)
        hosts = all_hosts()
        running = store.Job(
            "r1", "command", 1.0, state="running", machine="colab-b", owner_handle="sc2-wrk-2"
        )
        running.cost_estimate = 2.5
        caps = providers.cap_gates(hosts, [running], {"sc2": {"colab_units": 200}}, month)
        gate = caps["colab:sc2"]
        self.assertAlmostEqual(gate.room, 200 - 194 - 2.5)
        self.assertIn("used 194.00 CU this month + running up to 2.50 CU", gate.text)
        caps_file = {"sc2": {"colab_units": 200}}
        # 199.9 used: this job's worst case (0.24 CU) no longer fits under 200.
        colab_provider.ledger_update("more", month=month, project="sc2", actual=5.9, ended=1)
        self.submit("--name", "c1")
        store.update("c1", owner_handle="sc2-wrk-1")
        with patch.object(machines, "project_caps", lambda: caps_file):
            self.tick()
        job = store.load()["c1"]
        self.assertEqual(job.state, "queued")
        self.assertIn("project cap: sc2 colab cap 200.00 CU/month", job.waiting)


class MachinesFileTests(unittest.TestCase):
    def test_project_caps_is_not_a_machine(self):
        with tempfile.TemporaryDirectory() as tmp:
            with patch.dict(os.environ, {"AI_SESSIONS_CLOUDWORK_DIR": tmp}):
                machines.path().write_text(
                    json.dumps(
                        {
                            "colab-b": dict(colab_provider.DEFAULT_ENTRY, profile="b"),
                            "project_caps": {"sc2": {"colab_units": 200}},
                        }
                    ),
                    encoding="utf-8",
                )
                self.assertEqual(list(machines.load()), ["colab-b"])
                self.assertEqual(machines.project_caps(), {"sc2": {"colab_units": 200}})
                self.assertEqual(machines.load()["colab-b"].spec.group, "colab")


if __name__ == "__main__":
    unittest.main()


class PaidRunTests(ColabCase):
    """`cloudwork run` on a paid pool: it launches through the provider, not the SSH map,
    and any failure on the way marks the job failed (never left "starting")."""

    def run_paid(self, pick="colab-b", first_hosts=None, call=None):
        from ai_sessions.jobqueue import commands, remote

        loads = []

        def load():  # the first load (at submit) predates the pool the dispatcher picks
            loads.append(1)
            if len(loads) == 1 and first_hosts is not None:
                return first_hosts()
            return all_hosts()

        def sleep(seconds):  # the dispatcher's turn
            with store.transaction() as jobs:
                for job in jobs.values():
                    if job.state == "queued":
                        job.state, job.machine, job.started = "starting", pick, time.time()

        args = cli.build_parser().parse_args(
            ["run", "--where", "colab", "--gpu-type", "T4", "--minutes", "2", "--mem", "1G",
             "--name", "pr1", "--", "python", "-c", "print(1)"]
        )  # fmt: skip
        out, err = io.BytesIO(), io.StringIO()
        with patch.object(machines, "load", load), redirect_stderr(err):
            code = commands.cmd_run(
                args, call=call or remote.call, stream=remote.stream, sleep=sleep, out=out
            )
        return code, out.getvalue().decode("utf-8", "replace"), err.getvalue()

    def test_run_retries_an_allocation_failure_on_the_other_pool(self):
        from ai_sessions.jobqueue import commands, remote

        (self.fake_dir / "alloc_fails_T4").write_text("", encoding="utf-8")

        def sleep(seconds):  # the dispatcher's turn: the first pool not yet tried
            with store.transaction() as jobs:
                for job in jobs.values():
                    if job.state == "queued":
                        pick = "colab-b" if "colab" in job.avoid else "colab"
                        job.state, job.machine, job.started = "starting", pick, time.time()

        args = cli.build_parser().parse_args(
            ["run", "--where", "colab", "--gpu-type", "T4", "--minutes", "2", "--mem", "1G",
             "--name", "pr9", "--", "python", "-c", "print(1)"]
        )  # fmt: skip
        out, err = io.BytesIO(), io.StringIO()
        with redirect_stderr(err):
            code = commands.cmd_run(
                args, call=remote.call, stream=remote.stream, sleep=sleep, out=out
            )
        job = store.load()["pr9"]
        self.assertEqual((code, job.state, job.machine), (0, "done", "colab-b"), err.getvalue())
        self.assertIn("trying colab-b", err.getvalue())

    def test_run_on_a_pool_added_while_queued_reaches_done(self):
        def before_pool_b():
            hosts = all_hosts()
            hosts.pop("colab-b")
            return hosts

        code, out, err = self.run_paid(first_hosts=before_pool_b)
        job = store.load()["pr1"]
        self.assertEqual((code, job.state, job.machine), (0, "done", "colab-b"), err)
        self.assertIn("hello from fake colab", out)
        run = next(c for c in self.calls() if "run" in c and "cw-pr1" in c)
        self.assertEqual(run[:2], ["--config", "sessions-b.json"])

    def test_launch_errors_mark_the_job_failed_with_the_reason(self):
        code, _, err = self.run_paid(pick="colab-gone")
        job = store.load()["pr1"]
        self.assertEqual((code, job.state), (1, "failed"))
        self.assertIn("colab-gone", job.reason)

        def broken(host, op, payload, timeout=120):
            raise RuntimeError("provider exploded")

        store.update("pr1", state="cancelled")
        code, _, err = self.run_paid(call=broken)
        job = store.load()["pr1"]
        self.assertEqual((code, job.state), (1, "failed"))
        self.assertIn("provider exploded", job.reason)
        self.assertIn("provider exploded", err)


class ProviderEnvTests(unittest.TestCase):
    POLLUTED = {
        "PYTHONPATH": "C:/proj/src",
        "PYTHONHOME": "C:/py",
        "VIRTUAL_ENV": os.path.abspath("proj-venv"),
        "UV_PROJECT_ENVIRONMENT": "x",
        "CONDA_PREFIX": os.path.abspath("conda-env"),
        "AI_SESSIONS_KEEP_ME": "1",
    }

    def test_cli_env_drops_the_callers_python_environment(self):
        venv_bin = os.path.join(self.POLLUTED["VIRTUAL_ENV"], "Scripts")
        path = os.pathsep.join([venv_bin, "C:/Windows"])
        with patch.dict(os.environ, dict(self.POLLUTED, PATH=path)):
            envs = {
                "colab": colab_provider.cli_env(),
                "modal": modal_provider.cli_env({"secrets": ["MODAL_TOKEN_ID"]}),
            }
        for name, env in envs.items():
            for key in ("PYTHONPATH", "PYTHONHOME", "VIRTUAL_ENV", "UV_PROJECT_ENVIRONMENT"):
                self.assertNotIn(key, env, name)
            self.assertFalse([k for k in env if k.startswith("CONDA_")], name)
            self.assertEqual(env["AI_SESSIONS_KEEP_ME"], "1")
            self.assertEqual(env["PYTHONIOENCODING"], "utf-8")
            path_value = next(v for k, v in env.items() if k.upper() == "PATH")
            self.assertNotIn(venv_bin, path_value)
            self.assertIn("C:/Windows", path_value)
        self.assertEqual(envs["modal"]["AISQ_MODAL_SECRETS"], "MODAL_TOKEN_ID")

    def test_gate_reason_carries_the_cli_error_tail(self):
        result = type("R", (), {"stdout": "", "stderr": "Traceback\n  ...\nImportError: rpds"})
        self.assertEqual(colab_provider.output_tail(result), "Traceback ... ImportError: rpds")
        with patch.object(colab_provider, "usage", side_effect=ValueError("odd reply")):
            gate = colab_provider.gate(dict(colab_provider.DEFAULT_ENTRY), 0.0, log=lambda m: 0)
        self.assertEqual(gate.room, 0.0)
        self.assertIn("odd reply", gate.text)


def _colab_installed() -> bool:
    if os.environ.get("AI_SESSIONS_COLAB_CLI"):
        return False
    try:
        colab_provider.colab_python()
    except colab_provider.ColabError:
        return False
    import shutil

    return shutil.which("colab") is not None


@unittest.skipUnless(_colab_installed(), "the real colab tool is not installed (CI)")
class RealColabEnvTests(unittest.TestCase):
    """Runs the real `colab usage` (read-only, no session) for both pools with a PYTHONPATH
    that holds a broken `rpds`, as a caller's project venv would."""

    def test_colab_usage_survives_a_polluted_caller_environment(self):
        import subprocess

        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "rpds").mkdir()
            (Path(tmp) / "rpds" / "__init__.py").write_text(
                "raise ImportError('fake broken rpds (test pollution)')\n", encoding="utf-8"
            )
            with patch.dict(os.environ, {"PYTHONPATH": tmp, "VIRTUAL_ENV": tmp}):
                control = subprocess.run(
                    [*colab_provider.cli_argv("default"), "usage"],
                    capture_output=True, text=True, timeout=90, env=dict(os.environ),
                    stdin=subprocess.DEVNULL, creationflags=colab_provider.NO_WINDOW,
                )  # fmt: skip
                self.assertIn("fake broken rpds", control.stderr)  # the pollution is real
                for profile in ("default", "b"):
                    result = subprocess.run(
                        [*colab_provider.cli_argv(profile), "usage"],
                        capture_output=True, text=True, timeout=90,
                        env=colab_provider.cli_env(), stdin=subprocess.DEVNULL,
                        creationflags=colab_provider.NO_WINDOW,
                    )  # fmt: skip
                    print(f"\n[{profile}] exit {result.returncode}: {result.stdout.strip()}")
                    self.assertEqual(result.returncode, 0, result.stderr[-500:])
                    self.assertIn("Current balance", result.stdout)


class ConnectionLostTests(unittest.TestCase):
    def test_connection_lost_before_start_is_retryable(self):
        text = "[colab] Connected\nRuntimeError: Connection was lost.\n"
        self.assertIn("connection dropped", colab_provider.allocation_failure(text))
        started = "[aisq] command started\nRuntimeError: Connection was lost.\n"
        self.assertEqual(colab_provider.allocation_failure(started), "")
