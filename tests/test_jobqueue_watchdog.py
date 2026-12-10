import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from ai_sessions.jobqueue import dispatcher, runner, store, watchcmd
from ai_sessions.jobqueue import watchdog as wd
from ai_sessions.jobqueue.scheduler import Machine

T0 = 1_000_000.0
CFG_BASE = dict(wd.settings({"enabled": True}), only_pids=[])


def cfg(**changes):
    out = dict(CFG_BASE)
    out.update(changes)
    out["mem_mb"] = wd.parse_size(out["mem"])
    return out


def P(pid, ppid, name, cpu=0.0, rss=10.0, started=None, mine=True, session=1):
    return wd.Proc(pid, ppid, name, T0 - 1000 + pid if started is None else started, cpu, rss,
                   mine, session)  # fmt: skip


def table(*procs):
    return {p.pid: p for p in procs}


def desktop():
    """explorer -> terminal -> pwsh -> claude -> bash -> python (+2 workers);
    pwsh -> user's own python; a Codex session with a light shell."""
    return [
        P(10, 4, "explorer.exe"),
        P(20, 10, "WindowsTerminal.exe"),
        P(30, 20, "pwsh.exe"),
        P(40, 30, "claude.exe"),
        P(50, 40, "bash.exe"),
        P(60, 50, "python.exe"),
        P(61, 60, "python.exe"),
        P(62, 60, "python.exe"),
        P(70, 30, "python.exe"),
        P(80, 20, "codex.exe"),
        P(90, 80, "pwsh.exe"),
    ]


class FakeReader:
    def __init__(self, commands=None, envs=None, cwds=None, cgroups=None, others=()):
        self.commands = commands or {}
        self.envs = envs or {}
        self.cwds = cwds or {}
        self.cgroups = cgroups or {}
        self.others = set(others)

    def owner_is_me(self, pid):
        return pid not in self.others

    def cmdline(self, pid):
        return list(self.commands.get(pid, []))

    def session_env(self, pid):
        return dict(self.envs.get(pid, {}))

    def cwd(self, pid):
        return self.cwds.get(pid, "")

    def cgroup(self, pid):
        return self.cgroups.get(pid, "")


class SettingsTests(unittest.TestCase):
    def test_defaults_are_message_only(self):
        with patch.dict(os.environ, {}, clear=False):
            for key in [k for k in os.environ if k.startswith("AI_SESSIONS_WATCHDOG_")]:
                os.environ.pop(key)
            on = wd.settings(True)
            self.assertTrue(on["enabled"])
            self.assertFalse(on["cap"])
            self.assertEqual((on["cpu"], on["minutes"], on["mem_mb"]), (4.0, 5.0, 8192.0))
            self.assertFalse(wd.settings(False)["enabled"])
            self.assertFalse(wd.settings(None)["enabled"])
            custom = wd.settings({"cpu": 6, "cap": True, "exempt": ["render"]})
            self.assertTrue(custom["enabled"] and custom["cap"])
            self.assertEqual((custom["cpu"], custom["exempt"]), (6, ["render"]))
            self.assertFalse(wd.settings({"enabled": False})["enabled"])

    def test_environment_overrides_for_testing(self):
        env = {
            "AI_SESSIONS_WATCHDOG_CPU": "2",
            "AI_SESSIONS_WATCHDOG_MINUTES": "0.5",
            "AI_SESSIONS_WATCHDOG_NO_SEND": "1",
            "AI_SESSIONS_WATCHDOG_ONLY_PIDS": "12, 34",
        }
        with patch.dict(os.environ, env):
            out = wd.settings(True)
        self.assertEqual((out["cpu"], out["minutes"], out["notify"]), (2.0, 0.5, False))
        self.assertEqual(out["only_pids"], [12, 34])


class TreeTests(unittest.TestCase):
    def test_session_tree_is_the_harness_child_with_everything_below(self):
        procs = table(*desktop())
        self.assertEqual(wd.place(procs, 62), (50, "session", 40))
        self.assertEqual(wd.place(procs, 50), (50, "session", 40))
        self.assertEqual(wd.place(procs, 40), (40, "harness", 0))
        self.assertEqual(wd.place(procs, 70), (30, "user", 0))  # stops below the terminal
        self.assertEqual(wd.place(procs, 90), (90, "session", 80))
        trees = wd.build_trees(procs)
        session = next(t for t in trees.values() if t.root == 50)
        self.assertEqual(sorted(session.pids), [50, 60, 61, 62])

    def test_orphans_reused_pids_and_other_sessions_start_their_own_tree(self):
        procs = table(
            P(30, 20, "pwsh.exe"),
            P(60, 999, "python.exe"),  # parent gone
            P(70, 30, "python.exe", started=T0 - 2000),  # parent "30" is younger: pid reused
            P(80, 30, "python.exe", session=0),  # different logon session
        )
        self.assertEqual(wd.place(procs, 60)[0], 60)
        self.assertEqual(wd.place(procs, 70)[0], 70)
        self.assertEqual(wd.place(procs, 80)[0], 80)

    def test_tree_keeps_its_key_when_its_root_exits(self):
        procs = table(*desktop())
        tracker = wd.Tracker()
        trees = wd.build_trees(procs)
        tracker.update(procs, trees, T0, 600)
        key = next(k for k, t in trees.items() if t.root == 50)
        del procs[50]  # the bash wrapper exits; python is orphaned
        trees = wd.build_trees(procs, tracker.member_of)
        self.assertIn(key, trees)
        self.assertEqual(trees[key].root, 60)


class ThresholdTests(unittest.TestCase):
    def run_passes(self, cpus_per_pass, interval=30.0, rss=10.0, passes=12):
        procs = table(*desktop())
        tracker = wd.Tracker()
        now = T0
        for i in range(passes):
            procs[60].cpu += cpus_per_pass * interval
            procs[60].rss_mb = rss
            trees = wd.build_trees(procs, tracker.member_of)
            tracker.update(procs, trees, now, 600)
            now += interval
        key = next(k for k, t in trees.items() if t.root == 50)
        return tracker, key, now - interval

    def test_cpu_must_be_sustained_over_the_whole_window(self):
        tracker, key, now = self.run_passes(6.0, passes=6)  # 2.5 minutes of evidence
        avg, span = tracker.cpu(key, now, 300)
        self.assertAlmostEqual(avg, 6.0, places=3)
        self.assertEqual(wd.heavy_reason(avg, span, False, 0, cfg()), "")
        tracker, key, now = self.run_passes(6.0, passes=12)
        avg, span = tracker.cpu(key, now, 300)
        self.assertGreaterEqual(span, 270)
        self.assertIn("cpu 6.0 > 4", wd.heavy_reason(avg, span, False, 0, cfg()))
        tracker, key, now = self.run_passes(3.0, passes=12)
        avg, span = tracker.cpu(key, now, 300)
        self.assertEqual(wd.heavy_reason(avg, span, False, 0, cfg()), "")

    def test_preexisting_cpu_time_is_a_baseline(self):
        procs = table(*desktop())
        procs[60].cpu = 1e6  # ran for ages before the watchdog started
        tracker = wd.Tracker()
        trees = wd.build_trees(procs)
        tracker.update(procs, trees, T0, 600)
        tracker.update(procs, wd.build_trees(procs, tracker.member_of), T0 + 30, 600)
        key = next(k for k, t in trees.items() if t.root == 50)
        self.assertEqual(tracker.cpu(key, T0 + 30, 300)[0], 0.0)

    def test_memory_must_be_held(self):
        tracker, key, now = self.run_passes(0.0, rss=9000, passes=3)
        self.assertTrue(tracker.mem_held(key, now, 60, 8192))
        self.assertIn("memory", wd.heavy_reason(0, 0, True, 9000, cfg()))
        tracker, key, now = self.run_passes(0.0, rss=9000, passes=2)
        self.assertFalse(tracker.mem_held(key, now - 10, 60, 8192))
        tracker, key, now = self.run_passes(0.0, rss=100, passes=4)
        self.assertFalse(tracker.mem_held(key, now, 60, 8192))


class ClassifyTests(unittest.TestCase):
    def setUp(self):
        self.procs = table(*desktop())
        self.trees = wd.build_trees(self.procs)
        self.tracker = wd.Tracker()
        self.tracker.update(self.procs, self.trees, T0, 600)
        self.tracker.delta[wd.ident(self.procs[60])] = 5.0  # the busy one
        self.session = next(t for t in self.trees.values() if t.root == 50)
        self.user = next(t for t in self.trees.values() if t.root == 30)
        self.hooks = patch.object(wd, "_hooks", lambda: None)
        self.hooks.start()

    def tearDown(self):
        self.hooks.stop()

    def classify(self, tree, reader=None, **changes):
        reader = reader or FakeReader(
            commands={60: ["C:\\py\\python.exe", "C:\\work\\liq100_resume.py", "--all"]}
        )
        return wd.classify(tree, self.procs, reader, cfg(**changes), [], 1, self.tracker)

    def test_session_tree_attributed_from_environment(self):
        reader = FakeReader(
            commands={60: ["python.exe", "liq100_resume.py"]},
            envs={60: {"CLAUDE_CODE_SESSION_ID": "abc-123", "CLAUDECODE": "1"}},
            cwds={60: "C:\\Users\\vandy\\workpad"},
        )
        out = self.classify(self.session, reader)
        self.assertEqual(out["exempt"], "")
        self.assertEqual(out["address"], "claude:abc-123")
        self.assertEqual(out["project"], "workpad")
        self.assertEqual(out["display"], "python liq100_resume.py")
        self.assertEqual(wd.address_from_env({"AI_SESSIONS_MESSAGE_FROM": "codex:x"}), "codex:x")
        self.assertEqual(wd.address_from_env({"CODEX_THREAD_ID": "t1"}), "codex:t1")

    def test_session_tree_attributed_through_the_harness_when_env_is_silent(self):
        class Hooks:
            @staticmethod
            def address_for_harness(pid, started):
                return "claude:from-harness" if pid == 40 else ""

            @staticmethod
            def handle_for(address):
                return "proj-wkr-1"

        with patch.object(wd, "_hooks", lambda: Hooks):
            out = self.classify(self.session)
        self.assertEqual((out["address"], out["handle"]), ("claude:from-harness", "proj-wkr-1"))
        self.assertEqual(out["exempt"], "")

    def test_user_work_exempt_unless_configured(self):
        self.assertEqual(self.classify(self.user)["exempt"], wd.USER_EXEMPT)
        out = self.classify(self.user, exempt_user=False)
        self.assertEqual(out["exempt"], "")
        self.assertEqual(out["address"], "")  # unattributed
        reader = FakeReader(envs={30: {"CODEX_THREAD_ID": "t9"}})  # a detached session child
        out = self.classify(self.user, reader)
        self.assertEqual((out["exempt"], out["address"]), ("", "codex:t9"))

    def test_exemptions(self):
        harness = next(t for t in self.trees.values() if t.root == 40)
        self.assertEqual(self.classify(harness)["exempt"], "an agent harness")
        queue = FakeReader(commands={60: ["python", "-u", "C:\\jobs\\r-1\\runner.py", "run", "x"]})
        self.assertIn("queue job", self.classify(self.session, queue)["exempt"])
        loop = FakeReader(commands={50: ["python", "-m", "ai_sessions.desk.runtime"]})
        self.assertIn("background loop", self.classify(self.session, loop)["exempt"])
        unit = FakeReader(cgroups={60: "0::/user.slice/aisq-j-1.service"})
        self.assertEqual(self.classify(self.session, unit)["exempt"], "a queue job")
        system = FakeReader(cgroups={60: "0::/system.slice/postgres.service"})
        self.assertEqual(self.classify(self.session, system)["exempt"], "a system service")
        other = FakeReader(others={61})
        self.assertEqual(self.classify(self.session, other)["exempt"], "another user's process")
        out = self.classify(self.session, exempt=["liq100_*"])
        self.assertEqual(out["exempt"], "")  # glob must match the whole command line
        out = self.classify(self.session, exempt=["*liq100_*"])
        self.assertIn("exempt pattern", out["exempt"])
        self.assertIn("exempt pattern", self.classify(self.session, exempt=["liq100"])["exempt"])
        self.assertIn("exempt pattern", self.classify(self.session, exempt=["61"])["exempt"])
        out = self.classify(self.session, only_pids=[70])
        self.assertIn("ONLY_PIDS", out["exempt"])
        out = wd.classify(self.session, self.procs, FakeReader(), cfg(), [], 61, self.tracker)
        self.assertEqual(out["exempt"], "the watchdog itself")


class MessageTests(unittest.TestCase):
    record = dict(display="python liq100_resume.py", pid=38572, avg_cpu=8.2, minutes=10.0,
                  cap_cpu=2.0, reason="cpu 8.2 > 4 over 5 min", rss_mb=0)  # fmt: skip

    def test_message_only_text(self):
        self.assertEqual(
            wd.message(self.record, capped=False),
            "Your process `python liq100_resume.py` (PID 38572) has used 8 CPUs for 10 min "
            "outside the job queue. Heavy work should go through the queue: `cloudwork run "
            "--cpu N --mem SIZE -- <command>` (see `cloudwork run --help`).",
        )

    def test_capped_text(self):
        self.assertEqual(
            wd.message(self.record, capped=True),
            "Your process `python liq100_resume.py` (PID 38572) used 8 CPUs for 10 min outside "
            "the job queue and has been capped at 2 CPUs. Run heavy work with `cloudwork run "
            "--cpu N --mem SIZE -- <command>` (see `cloudwork run --help`).",
        )

    def test_short_window_in_seconds(self):
        self.assertIn(
            "used 8 CPUs for 30 s outside", wd.message(dict(self.record, minutes=0.5), False)
        )

    def test_memory_text(self):
        record = dict(self.record, reason="memory 9.0G > 8.0G", rss_mb=9216)
        self.assertIn("has held 9.0G of memory outside the job queue", wd.message(record, False))

    def test_short_command(self):
        self.assertEqual(
            wd.short_command(["C:\\Py\\python.exe", "D:\\x\\run.py", "-n", "4"], "python.exe"),
            "python run.py -n 4",
        )
        self.assertEqual(wd.short_command([], "worker.exe"), "worker")


class PassTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.where = Path(self.tmp.name)
        self.sent, self.capped = [], []
        self.reader = FakeReader(
            commands={60: ["python", "liq100_resume.py"]},
            envs={60: {"CLAUDE_CODE_SESSION_ID": "abc"}},
            cwds={60: "C:\\work\\research"},
        )
        self.hooks = patch.object(wd, "_hooks", lambda: None)
        self.hooks.start()

    def tearDown(self):
        self.hooks.stop()
        self.tmp.cleanup()

    def dog(self, **changes):
        return wd.Watchdog(
            self.where,
            cfg(minutes=1.0, interval=10.0, **changes),
            reader=self.reader,
            sender=lambda record, text: self.sent.append((record["address"], text)) or "sent",
            capper=lambda key, pids, c: (
                self.capped.append((key, list(pids)))
                or {"method": "job", "assigned": list(pids), "failed": []}
            ),
        )

    def drive(self, dog, passes, procs=None, cpus=6.0):
        procs = procs or table(*desktop())
        now = T0
        for _ in range(passes):
            for pid in (60, 61, 62):
                if pid in procs:
                    procs[pid].cpu += cpus / 3 * 10
            dog.pass_(procs, now)
            now += 10
        return procs, now

    def test_message_once_record_and_ledger_without_capping(self):
        dog = self.dog()
        procs, now = self.drive(dog, 10)
        self.drive(dog, 5, procs)
        self.assertEqual(len(self.sent), 1)
        address, text = self.sent[0]
        self.assertEqual(address, "claude:abc")
        self.assertIn("has used 6 CPUs", text)
        self.assertEqual(self.capped, [])
        state = json.loads((self.where / "state.json").read_text())
        (record,) = state["trees"].values()
        self.assertEqual(
            (record["state"], record["capped"], record["notified"]), ("flagged", False, "sent")
        )
        self.assertEqual(record["project"], "research")
        self.assertGreater(state["loop"]["processes"], 0)
        rows = [json.loads(x) for x in (self.where / "heavy.jsonl").read_text().splitlines()]
        self.assertTrue(rows and all(r["address"] == "claude:abc" for r in rows))
        summary = wd.compliance(self.where, 0)
        self.assertEqual(summary[0]["who"], "claude:abc")
        self.assertGreater(summary[0]["cpu_minutes"], 0)
        status = wd.op_status({"base": str(self.where.parent), "hours": 1e9})
        self.assertIn("trees", status)

    def test_dry_run_and_unattributed(self):
        dog = self.dog(notify=False)
        self.drive(dog, 10)
        state = json.loads((self.where / "state.json").read_text())
        self.assertEqual(next(iter(state["trees"].values()))["notified"], "dry run: not sent")
        self.assertEqual(self.sent, [])
        self.reader.envs = {}
        self.where = Path(self.tmp.name) / "b"
        self.where.mkdir()
        dog = self.dog(exempt_user=False)
        procs = table(*desktop())
        procs[50].ppid = 999  # not under a harness any more
        self.drive(dog, 10, procs)
        state = json.loads((self.where / "state.json").read_text())
        record = next(r for r in state["trees"].values() if r["state"] == "flagged")
        self.assertEqual(record["notified"], "unattributed: no session found")

    def test_cap_only_when_enabled_and_new_children_rejoin(self):
        dog = self.dog(cap=True)
        procs, now = self.drive(dog, 10)
        self.assertEqual(len(self.capped), 1)
        self.assertEqual(sorted(self.capped[0][1]), [50, 60, 61, 62])
        procs[63] = P(63, 60, "python.exe", started=now)
        self.drive(dog, 2, procs)
        self.assertEqual(self.capped[-1][1], [63])
        state = json.loads((self.where / "state.json").read_text())
        record = next(iter(state["trees"].values()))
        self.assertTrue(record["capped"])
        self.assertIn("has been capped at 2 CPUs", self.sent[0][1])

    def test_exempt_release_and_ended(self):
        dog = self.dog(cap=True)
        with patch.object(wd, "release", lambda record, pids: {"lifted": True, "restored": pids}):
            procs, now = self.drive(dog, 10)
            base = {"base": str(self.where.parent)}
            with patch.object(wd, "folder", lambda payload: self.where):
                result = wd.op_release(dict(base, pid=61))
                self.assertTrue(result["lifted"])
                state = json.loads((self.where / "state.json").read_text())
                self.assertEqual(next(iter(state["trees"].values()))["state"], "released")
                with self.assertRaises(ValueError):
                    wd.op_release(dict(base, pid=4242))
                self.drive(dog, 3, procs)  # released trees are not capped again
                self.assertEqual(len(self.capped), 1)
                out = wd.op_exempt(dict(base, pattern="render.py"))
                self.assertEqual(out["exempt"], ["render.py"])
                self.assertEqual(wd.op_unexempt(dict(base, pattern="render.py"))["exempt"], [])
        for pid in (50, 60, 61, 62):
            del procs[pid]
        dog.pass_(procs, now + 100)
        state = json.loads((self.where / "state.json").read_text())
        self.assertTrue(next(iter(state["trees"].values()))["ended"])

    def test_pattern_exempt_applies_to_a_flagged_tree(self):
        dog = self.dog()
        self.drive(dog, 10)
        with patch.object(wd, "folder", lambda payload: self.where):
            out = wd.op_exempt({"pattern": "liq100"})
        self.assertEqual(len(out["changed"]), 1)
        state = json.loads((self.where / "state.json").read_text())
        self.assertEqual(next(iter(state["trees"].values()))["state"], "exempt")

    def test_scope_argv(self):
        argv = wd.scope_argv("60-123", [60, 61], 2.0, ["--user"])
        self.assertEqual(argv[:3], ["busctl", "--user", "call"])
        self.assertIn("aisq-watchdog-60-123.scope", argv)
        self.assertEqual(
            argv[argv.index("PIDs") + 1 : argv.index("PIDs") + 5], ["au", "2", "60", "61"]
        )
        self.assertEqual(argv[argv.index("CPUQuotaPerSecUSec") + 2], "2000000")


class SnapshotTests(unittest.TestCase):
    def test_real_snapshot_is_cheap_and_finds_this_process(self):
        before = os.times()
        procs = wd.snapshot()
        spent = (os.times().user + os.times().system) - (before.user + before.system)
        me = procs[os.getpid()]
        self.assertGreater(len(procs), 5)
        self.assertEqual(me.ppid, os.getppid())
        self.assertGreater(me.rss_mb, 1)
        self.assertLess(spent, 2.0)
        self.assertTrue(wd.Reader().owner_is_me(os.getpid()))


class ComplianceAndLoadTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.env = patch.dict(os.environ, {"AI_SESSIONS_CLOUDWORK_DIR": self.tmp.name})
        self.env.start()

    def tearDown(self):
        self.env.stop()
        self.tmp.cleanup()

    def test_queue_versus_outside_per_session_and_project(self):
        now = time.time()
        store.add(store.Job(id="a", kind="command", created=now - 900, cwd="C:\\w\\research",
                            owner="claude:abc", owner_handle="res-wkr", started=now - 800,
                            ended=now - 200, state="done", cpu_seconds=1200.0))  # fmt: skip
        store.add(store.Job(id="b", kind="command", created=now - 100, cwd="C:\\w\\web",
                            owner="claude:z", started=now - 60, state="running", cpu=2.0))  # fmt: skip
        store.add(store.Job(id="c", kind="command", created=now - 9e5, started=now - 9e5,
                            ended=now - 8e5, state="done", cpu_seconds=999.0))  # fmt: skip
        queued = watchcmd.queue_usage(now - 86400, now)
        rows = watchcmd.compliance_rows(
            [{"who": "res-wkr", "project": "research", "cpu_minutes": 60.0}], queued
        )
        research = next(r for r in rows if r["project"] == "research")
        self.assertEqual((research["queue_minutes"], research["outside_minutes"]), (20.0, 60.0))
        self.assertEqual(research["in_queue_percent"], 25)
        web = next(r for r in rows if r["project"] == "web")
        self.assertAlmostEqual(web["queue_minutes"], 2.0, delta=0.2)
        self.assertEqual(rows[0]["who"], "res-wkr")  # most outside work first

    def test_queue_share_never_passes_100_percent(self):
        # Rounding the minutes before the share once showed 1.17 min as 1.2 -> 102%.
        rows = watchcmd.compliance_rows(
            [{"who": "w", "project": "p", "cpu_minutes": -0.01}],
            [
                {"who": "w", "project": "p", "cpu_minutes": 1.17},
                {"who": "v", "project": "q", "cpu_minutes": 0.56},
                {"who": "u", "project": "r", "cpu_minutes": 0.56},
            ],
        )
        self.assertTrue(all(0 <= r["in_queue_percent"] <= 100 for r in rows), rows)
        self.assertEqual(next(r for r in rows if r["who"] == "w")["in_queue_percent"], 100)
        mixed = watchcmd.compliance_rows(
            [{"who": "w", "project": "p", "cpu_minutes": 0.04}],
            [{"who": "w", "project": "p", "cpu_minutes": 1.16}],
        )
        self.assertEqual(mixed[0]["in_queue_percent"], 97)

    def test_tracked_trees_count_in_the_machine_load(self):
        spec = Machine("local", "windows", 32, 65536, 0, 0, 0.5)
        probe = {"cpus": 32, "cpu_free": 26, "mem_total_mb": 65536, "mem_free_mb": 50000}
        base = dispatcher.headroom(spec, probe).cpu
        probe["watchdog"] = {
            "trees": [
                {"state": "flagged", "avg_cpu": 6.0, "cpu_now": 1.0},
                {"state": "flagged", "capped": True, "cap_cpu": 2.0, "cpu_now": 2.0},
                {"state": "released", "avg_cpu": 9.0, "cpu_now": 0.0},
            ]
        }
        self.assertEqual(dispatcher.watchdog_hold(probe), 5.0)
        self.assertEqual(dispatcher.headroom(spec, probe).cpu, base - 5.0)

    def test_runner_probe_reads_the_watchdog_state(self):
        where = Path(self.tmp.name) / "jobs" / wd.DIRNAME
        where.mkdir(parents=True)
        state = {
            "loop": {"at": time.time(), "interval": 30, "cap": False},
            "trees": {
                "k": {"key": "k", "state": "flagged", "pid": 5, "display": "x"},
                "e": {"key": "e", "state": "flagged", "ended": 1},
            },
        }
        (where / "state.json").write_text(json.dumps(state))
        summary = runner.watchdog_summary({"base": str(where.parent)})
        self.assertTrue(summary["running"])
        self.assertEqual([t["key"] for t in summary["trees"]], ["k"])

    def test_enabled_defaults_to_this_pc_only(self):
        from ai_sessions.jobqueue import machines

        local = machines.build("local", {"hops": []})
        remote = machines.build("pro", {"hops": ["pro"]})
        self.assertTrue(watchcmd.enabled(local))
        self.assertFalse(watchcmd.enabled(remote))
        self.assertTrue(
            watchcmd.enabled(machines.build("pro", {"hops": ["pro"], "watchdog": True}))
        )
        self.assertFalse(watchcmd.enabled(machines.build("l", {"watchdog": {"enabled": False}})))
        self.assertEqual(machines.DEFAULTS["local"]["watchdog"], {"enabled": True, "cap": False})


class ConsumerTests(unittest.TestCase):
    """Who is using the CPU, for busy reasons and `cloudwork watchdog status`."""

    def snapshots(self):
        before = table(
            P(4, 0, "System", cpu=0),
            P(9, 4, "vmmemWSL", cpu=0),
            P(40, 30, "codex.exe", cpu=0),
            P(41, 30, "codex.exe", cpu=0),
            P(60, 50, "python.exe", cpu=0),
            P(70, 50, "svchost.exe", cpu=0, session=0),
            P(80, 50, "tiny.exe", cpu=0),
            P(90, 50, "gone.exe", cpu=0),
        )
        after = table(
            P(4, 0, "System", cpu=3.3),
            P(9, 4, "vmmemWSL", cpu=3.5),
            P(40, 30, "codex.exe", cpu=1.2),
            P(41, 30, "codex.exe", cpu=0.8),
            P(60, 50, "python.exe", cpu=2.6),
            P(70, 50, "svchost.exe", cpu=4.0, session=0),
            P(80, 50, "tiny.exe", cpu=0.01),
            P(95, 50, "new.exe", cpu=50.0),  # born between the snapshots: no baseline
        )
        return before, after

    def cmdline(self, pid):
        return {
            60: [r"C:\Python312\python.exe", "-u", r"C:\work\sc2\collector.py", "--fast"],
            70: None,  # another user's / session-0 service: details not visible
        }.get(pid, [])

    def test_groups_and_background_remainder(self):
        before, after = self.snapshots()
        top = wd.top_consumers(
            before, after, 1.0, 25.6, cmdline=self.cmdline, own_pid=1, cgroup=lambda pid: ""
        )
        rows = {r["label"]: r for r in top["consumers"]}
        self.assertEqual(rows["WSL"]["cpu"], 3.5)
        self.assertEqual(rows["System"]["cpu"], 3.3)
        self.assertEqual((rows["codex"]["cpu"], rows["codex"]["n"]), (2.0, 2))
        self.assertEqual(rows["python sc2 collector"]["cpu"], 2.6)
        self.assertNotIn("svchost.exe", rows)  # not visible: part of the background
        # 25.6 in use - 11.4 named - 0.01 other = 14.2 nobody this user can see carries.
        self.assertEqual(rows["background (not visible)"]["cpu"], 14.2)
        self.assertEqual(
            wd.describe_consumers(top["consumers"]),
            "background (not visible) 14.2, WSL 3.5, System 3.3, python sc2 collector 2.6, "
            "codex x2 2.0",
        )

    def test_queue_job_processes_are_labelled_as_the_queue(self):
        before = table(P(30, 20, "python.exe"), P(31, 30, "cmd.exe"), P(32, 31, "python.exe"))
        after = table(
            P(30, 20, "python.exe"), P(31, 30, "cmd.exe"), P(32, 31, "python.exe", cpu=3.0)
        )
        argv = {30: ["python", "-u", "runner.py", "supervise", "jobs/a"], 32: ["python", "w.py"]}
        with patch.object(wd, "IS_WINDOWS", True):  # below the runner's supervisor
            top = wd.top_consumers(before, after, 1.0, 3.0, cmdline=argv.get, own_pid=1)
        self.assertEqual(top["consumers"][0]["label"], "ai-sessions queue")
        with patch.object(wd, "IS_WINDOWS", False):  # in an aisq-* systemd unit
            top = wd.top_consumers(
                before,
                after,
                1.0,
                3.0,
                cmdline=argv.get,
                own_pid=1,
                cgroup=lambda pid: "0::/user.slice/aisq-a.service" if pid == 32 else "",
            )
        self.assertEqual(top["consumers"][0]["label"], "ai-sessions queue")

    def test_labels(self):
        def label(name, argv, pid=100):
            return wd.consumer_label(P(pid, 50, name), argv)

        self.assertEqual(label("vmmem", []), ("wsl", "WSL"))
        self.assertEqual(label("Memory Compression", []), ("system", "System"))
        self.assertEqual(label("claude.exe", []), ("harness", "claude"))
        self.assertEqual(label("x.exe", None), ("hidden", "x.exe"))
        self.assertEqual(label("node.exe", ["node", "server.js"]), ("process", "node server"))
        self.assertEqual(
            label("pwsh.exe", ["pwsh", "-Command", r"C:\x\bin\hook.bat --fmt"]),
            ("process", "pwsh bin hook"),
        )
        self.assertEqual(
            label("python3", ["/usr/bin/python3.12", "-m", "http.server"]),
            ("process", "python http.server"),
        )
        self.assertEqual(
            label("NinjaTrader.exe", [r"C:\Program Files\NT 8\bin\NinjaTrader.exe"]),
            ("process", "ninjatrader"),
        )
        self.assertEqual(
            label("python.exe", ["python", "runner.py", "supervise", r"C:\jobs\a"]),
            ("queue", "ai-sessions queue"),
        )

    def test_runner_probe_names_the_consumers_with_the_sampler(self):
        probe = runner.probe({"sampler": Path(wd.__file__).read_text(encoding="utf-8")})
        self.assertIn("cpu_free", probe)
        self.assertNotIn("consumers_error", probe)
        self.assertIsInstance(probe.get("consumers"), list)
        self.assertNotIn("consumers", runner.probe({}))  # without it: the old, cheaper probe

    def test_remote_probe_sends_the_sampler_in_the_same_call(self):
        from ai_sessions.jobqueue import machines, remote

        seen = []

        def run(argv, input, **kwargs):
            seen.append(input.decode("utf-8"))
            reply = runner.MARK + json.dumps({"ok": True, "result": {"cpu_free": 1}})
            return subprocess.CompletedProcess(argv, 0, reply.encode(), b"")

        host = machines.build("elite", {"hops": ["elite"]})
        remote.call(host, "probe", {}, run=run)
        remote.call(host, "status", {"ids": []}, run=run)
        self.assertIn("top_consumers", seen[0].split("raise SystemExit(call(")[-1])
        self.assertNotIn("top_consumers", seen[1].split("raise SystemExit(call(")[-1])

    def test_watchdog_status_lists_exempt_load(self):
        probe = {
            "cpus": 32,
            "cpu_free": 6.4,
            "consumers": [
                {"label": "WSL", "kind": "wsl", "cpu": 3.5, "n": 1, "pids": [9]},
                {"label": "python x", "kind": "process", "cpu": 6.0, "n": 1, "pids": [60]},
                {"label": "ai-sessions queue", "kind": "queue", "cpu": 2.0, "n": 1},
                {"label": "other", "kind": "other", "cpu": 1.0, "n": 30},
                {"label": "tiny", "kind": "process", "cpu": 0.2, "n": 1, "pids": [5]},
                {"label": "background (not visible)", "kind": "background", "cpu": 8.0},
            ],
        }
        flagged = [{"state": "flagged", "pids": [60, 61]}]
        self.assertEqual(
            watchcmd.exempt_load(probe, flagged),
            "25.6/32 CPUs in use; background (not visible) 8.0, WSL 3.5",
        )
        self.assertEqual(watchcmd.exempt_load({}, []), "")


@unittest.skipUnless(os.name == "nt", "Windows Job Objects")
class WindowsCapTests(unittest.TestCase):
    """The experimental cap on a sleeper this test starts itself (and ends by its handle)."""

    def test_cap_joins_a_job_and_release_lifts_it(self):
        sleeper = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(60)"], creationflags=0x08000000
        )
        key = f"test-{os.getpid()}-{sleeper.pid}"
        try:
            out = wd.cap_windows(key, [sleeper.pid], 1.0, wd.PRIORITY["below_normal"])
            self.assertEqual((out["method"], out["assigned"]), ("job", [sleeper.pid]), out)
            held = wd._JOBS.pop(key)  # release runs in another process: reopen by name
            lifted = wd.release_windows(key, [sleeper.pid])
            wd._win()[1].CloseHandle(held)
            self.assertEqual((lifted["lifted"], lifted["restored"]), (True, [sleeper.pid]))
            self.assertIsNone(sleeper.poll())  # capping and release never end a process
        finally:
            sleeper.terminate()
            sleeper.wait(10)


class LoopProcessTests(unittest.TestCase):
    """Starts the real loop on this machine with a filter that matches nothing, so it
    looks at no one's processes; checks single instance, status and a clean stop."""

    def test_start_status_stop(self):
        with tempfile.TemporaryDirectory() as tmp:
            env = {
                "AI_SESSIONS_WATCHDOG_ONLY_PIDS": "1",
                "AI_SESSIONS_WATCHDOG_NO_SEND": "1",
                "AI_SESSIONS_WATCHDOG_INTERVAL": "2",
            }
            payload = {"base": tmp, "watchdog": True}
            with patch.dict(os.environ, env):
                first = wd.op_start(payload)
                try:
                    self.assertTrue(first["running"], first)
                    again = wd.op_start(payload)
                    self.assertFalse(again["started"])
                    self.assertEqual(again["pid"], first["pid"])
                    deadline = time.time() + 20
                    while time.time() < deadline:
                        state = wd.read_json(Path(tmp) / wd.DIRNAME / "state.json", {})
                        if state.get("loop"):
                            break
                        time.sleep(0.2)
                    self.assertEqual(state["trees"], {})
                finally:
                    stopped = wd.op_stop(payload)
            self.assertFalse(stopped["running"])


if __name__ == "__main__":
    unittest.main()
