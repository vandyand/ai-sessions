import io
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from ai_sessions.cloudwork import cli
from ai_sessions.jobqueue import (
    capabilities,
    capprobe,
    commands,
    dispatcher,
    identity,
    machines,
    runner,
    scheduler,
    store,
)
from ai_sessions.jobqueue.scheduler import Machine

LATEST = {"at": time.time(), "claude": "2.1.341", "codex": "0.175.0", "ai-sessions": "3.41.0"}


def entry(**changes):
    """A check reply like a ready Linux machine's."""
    base = {
        "at": time.time(),
        "ok": True,
        "os": "linux",
        "os_name": "Ubuntu 24.04",
        "cpus": 6,
        "mem_total_mb": 15360,
        "disk": {"path": "/jobs", "free_gb": 50.0, "total_gb": 200.0},
        "gpus": [],
        "harnesses": {
            "claude": {
                "installed": True,
                "path": "/home/u/.local/bin/claude",
                "version": "2.1.341",
                "method": "native",
                "signed_in": True,
            },
            "codex": {
                "installed": True,
                "path": "/home/u/.npm-global/bin/codex",
                "version": "0.172.0",
                "method": "npm",
                "signed_in": True,
            },
            "grok": {"installed": False},
            "ai-sessions": {
                "installed": True,
                "path": "/home/u/.local/bin/sessions",
                "version": "3.22.3",
                "method": "venv",
                "venv": "/home/u/.local/share/ai-sessions",
            },
        },
        "git": {
            "installed": True,
            "version": "2.43.0",
            "read": True,
            "push": "yes",
            "gh": True,
            "gh_signed_in": True,
        },
        "versions": {"python": "3.12.3", "uv": "0.12.0", "npm": "10.0.0", "node": "22.0.0"},
        "runner_python": "3.12.3",
    }
    for key, value in changes.items():
        base[key] = value
    return base


def pro_entry():
    harnesses = {
        "claude": {
            "installed": True,
            "path": "C:\\Users\\u\\.local\\bin\\claude.exe",
            "version": "2.1.333",
            "method": "native",
            "signed_in": None,
        },
        "codex": {"installed": False},
        "grok": {"installed": False},
        "ai-sessions": {"installed": False},
    }
    return entry(
        os="windows",
        harnesses=harnesses,
        git={"installed": True, "read": True, "push": "no", "gh": False, "push_reason": "x"},
        versions={"python": "3.15.2"},
    )


class ProbeHelperTests(unittest.TestCase):
    def test_helper_kinds_never_keep_arguments(self):
        self.assertEqual(capprobe._helper_kind("manager"), "manager")
        self.assertEqual(
            capprobe._helper_kind("!'C:\\Program Files\\GitHub CLI\\gh.exe' auth git-credential"),
            "gh",
        )
        self.assertEqual(capprobe._helper_kind("store --file /home/u/.git-credentials"), "store")

    def test_version_and_install_method(self):
        self.assertEqual(capprobe.version_of("2.1.341 (Claude Code)"), "2.1.341")
        self.assertEqual(capprobe.version_of("codex-cli 0.172.0"), "0.172.0")
        self.assertEqual(
            capprobe.install_method("claude", "/home/u/.local/share/claude/versions/2.1.333"),
            "native",
        )
        self.assertEqual(
            capprobe.install_method("codex", "C:\\Users\\u\\AppData\\Roaming\\npm\\codex.cmd"),
            "npm",
        )
        self.assertEqual(
            capprobe.install_method(
                "codex", "/home/u/.codex/packages/standalone/releases/0.172.0/bin/codex"
            ),
            "standalone",
        )

    def test_push_failures_are_classified(self):
        self.assertIn("no push access", capprobe._push_failure("remote: Permission to x denied"))
        self.assertIn("credential", capprobe._push_failure("fatal: could not read Username"))
        self.assertIn("SSH key", capprobe._push_failure("Permission denied (publickey)."))
        self.assertEqual(
            capprobe.ssh_url("https://github.com/vandyand/ai-sessions.git"),
            "git@github.com:vandyand/ai-sessions.git",
        )

    def test_push_test_falls_back_to_ssh_and_never_prompts(self):
        seen = []

        def fake_run(argv, timeout=20, env=None, cwd=None):
            seen.append((argv, env))
            if argv[1] == "init":
                return 0, "", ""
            if argv[4].startswith("https://"):
                return 128, "", "remote: Permission to o/r.git denied to someone. 403"
            return 0, "", ""

        env = capprobe.quiet_env()
        self.assertEqual(env["GIT_TERMINAL_PROMPT"], "0")
        self.assertEqual(env["GCM_INTERACTIVE"], "never")
        with patch.object(capprobe, "run", fake_run):
            result = capprobe.push_test("git", env, "https://github.com/o/r.git")
        self.assertEqual(result, {"push": "yes", "push_via": "ssh"})
        pushes = [argv for argv, _ in seen if "push" in argv]
        self.assertTrue(all("--dry-run" in argv for argv in pushes))
        self.assertTrue(all(argv[-1].startswith(":refs/heads/") for argv in pushes))

    def test_exec_runs_steps_and_keeps_going(self):
        ok = [sys.executable, "-c", "print('hi')"]
        bad = [sys.executable, "-c", "raise SystemExit(3)"]
        reply = capprobe.execute(
            {"steps": [{"label": "a", "argv": bad}, {"label": "b", "argv": ok}], "keep_going": True}
        )
        self.assertEqual([s["ok"] for s in reply["steps"]], [False, True])
        self.assertEqual(reply["steps"][0]["exit_code"], 3)
        self.assertIn("hi", reply["steps"][1]["tail"])


class CapabilityTests(unittest.TestCase):
    def test_opencode_task_requires_v2_when_the_host_version_is_known(self):
        legacy = entry(harnesses={"opencode": {"installed": True, "version": "1.18.21"}})
        current = entry(harnesses={"opencode": {"installed": True, "version": "2.4.1"}})
        self.assertNotIn("opencode", capabilities.satisfied(legacy))
        self.assertIn("opencode", capabilities.satisfied(current))
        self.assertIn("OpenCode 2", capabilities.why_missing("legacy", "opencode", legacy))

    def test_satisfied_and_missing(self):
        have = capabilities.satisfied(entry())
        self.assertTrue({"claude", "codex", "ai-sessions", "git", "git-push", "uv"} <= have)
        self.assertNotIn("grok", have)
        self.assertIsNone(capabilities.satisfied(None))
        self.assertIsNone(capabilities.satisfied({"ok": False, "error": "x"}))
        self.assertEqual(
            capabilities.missing_needs(["claude", "git-push"], pro_entry()), ["git-push"]
        )
        self.assertEqual(capabilities.missing_needs(["git-push"], None), [])

    def test_needs_parsing_and_implied(self):
        self.assertEqual(
            capabilities.parse_needs("claude, git-push,sessions"),
            ["claude", "git-push", "ai-sessions"],
        )
        with self.assertRaises(ValueError):
            capabilities.parse_needs("teleporter")
        self.assertEqual(capabilities.job_needs([], "task"), ["claude", "git", "git-push"])
        self.assertEqual(capabilities.job_needs(["gpu"], "command", clone=True), ["gpu", "git"])
        self.assertEqual(capabilities.job_needs([], "command"), [])

    def test_problems_name_the_fix(self):
        lines = capabilities.problems("pro", pro_entry(), LATEST)
        text = "\n".join(lines)
        self.assertIn("pro: claude 2.1.333 is behind 2.1.341", text)
        self.assertIn("pro: git push not configured", text)
        self.assertIn("gh auth login", text)
        self.assertIn("not installed: codex, grok, ai-sessions", text)
        self.assertEqual(
            capabilities.problems("x", {"ok": False, "error": "timeout"}, {})[0],
            "x: unreachable: timeout",
        )

    def test_table_shows_versions_and_flags(self):
        out = capabilities.table({"elite": entry(), "pro": pro_entry(), "gone": None}, LATEST)
        self.assertIn("MACHINE", out)
        self.assertIn("0.172.0 old", out)
        self.assertIn("2.1.333 old login?", out)
        self.assertIn("read/NO-PUSH", out)
        self.assertIn("never checked", out)

    def test_setup_plan_is_idempotent_and_never_signs_in(self):
        steps = {
            s["harness"]: s
            for s in capabilities.plan_setup("elite", entry(), LATEST, list(capabilities.HARNESSES))
        }
        self.assertEqual(steps["claude"]["action"], "skip")
        self.assertEqual(steps["codex"]["argv"], ["npm", "install", "-g", "@openai/codex@latest"])
        self.assertEqual(steps["grok"]["argv"], capabilities.GROK_INSTALL_LINUX)
        self.assertEqual(
            steps["ai-sessions"]["argv"][:4],
            ["/home/u/.local/share/ai-sessions/bin/python", "-m", "pip", "install"],
        )
        pro = {
            s["harness"]: s
            for s in capabilities.plan_setup(
                "pro", pro_entry(), LATEST, list(capabilities.HARNESSES)
            )
        }
        self.assertEqual(pro["claude"]["argv"], ["C:\\Users\\u\\.local\\bin\\claude.exe", "update"])
        self.assertEqual(pro["codex"]["action"], "manual")  # no npm there
        self.assertEqual(pro["grok"]["action"], "manual")
        self.assertEqual(pro["ai-sessions"]["argv"][0], "cmd")
        every = " ".join(" ".join(s.get("argv") or []) for s in pro.values())
        self.assertNotIn("login", every)
        manual = capabilities.manual_steps("pro", pro_entry(), list(capabilities.HARNESSES))
        self.assertTrue(any("claude" in line and "sign in" in line for line in manual))
        self.assertTrue(any("gh auth login" in line for line in manual))

    def test_latest_versions_cached_daily(self):
        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.dict(os.environ, {"AI_SESSIONS_CLOUDWORK_DIR": tmp}),
        ):
            calls = []
            fetchers = {"claude": lambda: calls.append(1) or "9.9.9"}
            self.assertEqual(capabilities.latest_versions(fetchers=fetchers)["claude"], "9.9.9")
            capabilities.latest_versions(fetchers=fetchers)
            self.assertEqual(len(calls), 1)
            capabilities.latest_versions(force=True, fetchers=fetchers)
            self.assertEqual(len(calls), 2)


class SchedulerNeedsTests(unittest.TestCase):
    def test_pre_upgrade_opencode_cache_does_not_block_pinned_or_auto_jobs(self):
        args = SimpleNamespace(harness="opencode")
        needs = ("opencode", "git", "git-push")
        legacy = entry()
        missing = entry(harnesses={**legacy["harnesses"], "opencode": {"installed": False}})
        unreachable = {"ok": False, "at": legacy["at"], "error": "timeout"}
        machine = Machine("elite", "linux", 6, 15360, budget=0.75)
        job = scheduler.Job("t", scheduler.Res(1, 512), 10, needs=needs)
        for cached, allowed in ((legacy, True), (missing, False), (unreachable, True)):
            with self.subTest(cached=cached):
                cache = {"elite": cached}
                with patch.object(capabilities, "load_cache", return_value=cache):
                    if allowed:
                        self.assertEqual(commands._needs(args, "task", "elite", {}), list(needs))
                    else:
                        with self.assertRaisesRegex(SystemExit, "opencode not installed"):
                            commands._needs(args, "task", "elite", {})
                plan = scheduler.plan(
                    [job],
                    [],
                    [machine],
                    {"elite": machine.usable},
                    0,
                    capabilities=capabilities.capability_map(["elite"], cache),
                )
                self.assertEqual(plan.starts, [("t", "elite")] if allowed else [])

        legacy["git"]["push"] = "no"
        self.assertEqual(capabilities.missing_needs(needs, legacy), ["git-push"])

    def test_fresh_pre_upgrade_probe_is_due_for_refresh(self):
        legacy = entry()
        missing = entry(at=legacy["at"], harnesses={"opencode": {"installed": False}})
        cache = {"elite": legacy, "pro": missing}
        self.assertEqual(capabilities.stale(hosts(), cache, now=legacy["at"]), ["elite"])

    def test_auto_skips_machines_missing_a_need(self):
        machines_ = [
            Machine("elite", "linux", 6, 15360, budget=0.75),
            Machine("pro", "windows", 6, 32768, budget=0.75),
        ]
        job = scheduler.Job("t", scheduler.Res(1, 512), 10, needs=("claude", "git-push"))
        room = {m.name: m.usable for m in machines_}
        caps = {"elite": frozenset({"claude"}), "pro": frozenset({"claude", "git-push"})}
        plan = scheduler.plan([job], [], machines_, room, 0, capabilities=caps)
        self.assertEqual(plan.starts, [("t", "pro")])
        self.assertIn("elite lacks git-push", plan.skipped["t"])
        nothing = scheduler.plan(
            [job], [], machines_, room, 0, capabilities={"elite": frozenset(), "pro": frozenset()}
        )
        self.assertIn("missing claude, git-push", nothing.waiting["t"])
        unknown = scheduler.plan(
            [job], [], machines_, room, 0, capabilities={"elite": None, "pro": None}
        )
        self.assertEqual(len(unknown.starts), 1)


class FakeCheck:
    def __init__(self, entries):
        self.entries = entries
        self.calls = []

    def __call__(self, host, op, payload, timeout=120, source=None, **kwargs):
        self.calls.append((host.name, op, payload))
        if op == "check":
            value = self.entries[host.name]
            if value is None:
                raise RuntimeError("ssh: connect timed out")
            return {k: v for k, v in value.items() if k not in ("at", "ok")}
        if op == "exec":
            return {
                "steps": [
                    {"label": s["label"], "ok": True, "exit_code": 0, "tail": ""}
                    for s in payload["steps"]
                ]
            }
        if op == "probe":
            return {"cpus": 6, "cpu_free": 5, "mem_total_mb": 15360, "mem_free_mb": 12000}
        if op == "launch":
            return {"id": payload["id"], "state": "running"}
        raise AssertionError(op)


def hosts():
    return {
        "elite": machines.Host(
            Machine("elite", "linux", 6, 15360, 0, 0, 0.75, 0.75), hops=["elite"]
        ),
        "pro": machines.Host(Machine("pro", "windows", 6, 32768, 0, 0, 0.75, 0.75), hops=["pro"]),
    }


class CommandTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.patches = [
            patch.dict(
                os.environ,
                {
                    "AI_SESSIONS_CLOUDWORK_DIR": self.tmp.name,
                    "AI_SESSIONS_QUEUE_NO_DISPATCHER": "1",
                    "AI_SESSIONS_QUEUE_NOTIFY": "0",
                },
            ),
            patch.object(identity, "in_session", lambda: False),
            patch.object(machines, "load", hosts),
            patch.object(
                capabilities, "latest_versions", lambda force=False, fetchers=None: LATEST
            ),
        ]
        for item in self.patches:
            item.start()
        self.fake = FakeCheck({"elite": entry(), "pro": pro_entry()})

    def tearDown(self):
        for item in reversed(self.patches):
            item.stop()
        self.tmp.cleanup()

    def run_cli(self, *argv):
        from ai_sessions.jobqueue import commands

        out = io.StringIO()
        with redirect_stdout(out), redirect_stderr(out):
            try:
                args = cli.build_parser().parse_args(list(argv))
                if args.command == "machines":
                    code = commands.cmd_machines(args, call=self.fake)
                else:
                    code = args.func(args)
            except SystemExit as exc:
                code = exc.code
        message = code if isinstance(code, str) else ""
        return code, out.getvalue() + message

    def test_check_prints_table_problems_and_caches(self):
        code, out = self.run_cli("machines", "--check")
        self.assertEqual(code, 0, out)
        self.assertIn("MACHINE", out)
        self.assertIn("pro: git push not configured", out)
        cache = json.loads((Path(self.tmp.name) / "capabilities.json").read_text(encoding="utf-8"))
        self.assertTrue(cache["elite"]["ok"] and cache["elite"]["at"] > 0)
        self.assertEqual(
            {name for name, op, _ in self.fake.calls if op == "check"}, {"elite", "pro"}
        )

    def test_check_json_one_machine_and_unreachable(self):
        self.fake.entries["pro"] = None
        code, out = self.run_cli("machines", "--check", "pro", "--json")
        self.assertEqual(code, 0, out)
        data = json.loads(out)
        self.assertEqual(list(data["machines"]), ["pro"])
        self.assertFalse(data["machines"]["pro"]["ok"])
        self.assertIn("unreachable", data["problems"]["pro"][0])

    def test_setup_dry_run_changes_nothing(self):
        code, out = self.run_cli("machines", "setup", "pro", "--dry-run")
        self.assertEqual(code, 0, out)
        self.assertIn("dry run", out)
        self.assertIn("claude.exe update", out)
        self.assertIn("By hand", out)
        self.assertIn("gh auth login", out)
        self.assertFalse(any(op == "exec" for _, op, _ in self.fake.calls))

    def test_setup_runs_only_needed_steps(self):
        code, out = self.run_cli("machines", "setup", "elite", "--harness", "claude,codex")
        self.assertEqual(code, 0, out)
        execs = [payload for _, op, payload in self.fake.calls if op == "exec"]
        self.assertEqual([s["label"] for s in execs[0]["steps"]], ["codex"])  # claude is current

    def test_setup_flags_only_with_setup(self):
        code, out = self.run_cli("machines", "--dry-run")
        self.assertIn("belong to", str(code) + out)
        code, out = self.run_cli("machines", "setup")
        self.assertIn("give one machine", str(code) + out)

    def test_pinned_job_on_unfit_machine_fails_fast(self):
        self.run_cli("machines", "--check")
        code, out = self.run_cli(
            "start",
            "--where",
            "pro",
            "--needs",
            "git-push",
            "--command",
            "git push",
            "--name",
            "p1",
        )
        self.assertIn("pro cannot run this job", str(code))
        self.assertIn("gh auth login", str(code))
        self.assertNotIn("p1", store.load())
        code, out = self.run_cli(
            "start",
            "--where",
            "elite",
            "--needs",
            "git-push,claude",
            "--command",
            "x",
            "--name",
            "e1",
        )
        self.assertEqual(code, 0, out)
        self.assertEqual(store.load()["e1"].needs, ["git-push", "claude"])
        code, out = self.run_cli("start", "--where", "auto", "--needs", "warp", "--command", "x")
        self.assertIn("unknown need", str(code))

    def test_task_jobs_need_claude_and_push_and_auto_skips(self):
        self.run_cli("machines", "--check")
        with patch.object(cli, "github_remote", lambda cwd: "https://github.com/o/r.git"):
            code, out = self.run_cli("start", "--where", "auto", "--task", "do it", "--name", "t1")
        self.assertEqual(code, 0, out)
        self.assertEqual(store.load()["t1"].needs, ["claude", "git", "git-push"])
        dispatcher.tick(call=self.fake, hosts=hosts(), log=lambda m: None)
        job = store.load()["t1"]
        self.assertEqual(job.machine, "elite")

    def test_queue_explains_skipped_machines(self):
        self.run_cli("machines", "--check")
        code, out = self.run_cli(
            "start",
            "--where",
            "auto",
            "--needs",
            "git-push",
            "--command",
            "x",
            "--name",
            "big",
            "--cpu",
            "4",
        )
        self.assertEqual(code, 0, out)
        dispatcher.tick(call=self.fake, hosts=hosts(), log=lambda m: None)
        job = store.load()["big"]
        self.assertEqual(job.state, "queued")
        self.assertIn("(skipped: pro lacks git-push)", job.waiting)

    def test_dispatcher_refreshes_stale_entries_off_the_hot_path(self):
        seen = []
        store.add(
            store.Job(id="n1", kind="command", created=time.time(), command="x", needs=["git"])
        )
        dispatcher.tick(
            call=self.fake,
            hosts=hosts(),
            log=lambda m: None,
            refresh=lambda h, log: seen.append(sorted(h)),
        )
        self.assertEqual(seen, [["elite", "pro"]])
        self.assertEqual(capabilities.stale(hosts(), cache={}), ["elite", "pro"])
        fresh = {"elite": {"at": time.time()}, "pro": {"at": time.time() - 2 * 86400}}
        self.assertEqual(capabilities.stale(hosts(), cache=fresh), ["pro"])


class PreflightTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.folder = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_opencode_task_uses_native_stdin_and_preserves_mcp_config(self):
        self.env = {
            runner.CUEBOOK_ENV: "fixture-token",
            "OPENCODE_CONFIG_CONTENT": json.dumps(
                {
                    "mcp": {
                        "timeout": 4000,
                        "servers": {
                            "existing": {"type": "local", "command": ["existing"]},
                        },
                    }
                }
            ),
        }
        spec = {"task_harness": "opencode", "task_model": "openrouter/qwen/qwen4-35b-a3b"}
        with (
            patch.dict(os.environ, self.env),
            patch.object(runner.shutil, "which", side_effect=lambda name: name),
            patch.object(runner.subprocess, "run") as run,
        ):
            runner._invoke_task(spec, self.folder, "multiline\nprompt")
        self.assertEqual(
            run.call_args.args[0],
            ["opencode", "run", "--standalone", "--model", spec["task_model"]],
        )
        kwargs = run.call_args.kwargs
        self.assertEqual(kwargs["input"], "multiline\nprompt")
        self.assertEqual(kwargs["env"]["CUEBOOK_TOKEN"], "fixture-token")
        overlay = json.loads(kwargs["env"]["OPENCODE_CONFIG_CONTENT"])
        self.assertEqual(overlay["mcp"]["timeout"], 4000)
        self.assertIn("existing", overlay["mcp"]["servers"])
        self.assertEqual(overlay["mcp"]["servers"]["cuebook"]["command"], ["ses", "cuebook", "mcp"])
        self.assertNotIn("fixture-token", kwargs["env"]["OPENCODE_CONFIG_CONTENT"])

    def test_open_code_task_checks_managed_run_support_before_git(self):
        spec = {"id": "queue-proof", "task_harness": "opencode", "repo": "unused"}
        with (
            patch.object(runner, "_task_executable", return_value="opencode"),
            patch.object(runner.subprocess, "run") as process,
            patch.object(runner, "_git") as git,
        ):
            process.return_value.returncode = 0
            process.return_value.stdout = "opencode run [message]\n  --model MODEL"
            self.assertEqual(runner.preflight_read(spec, self.folder), runner.PREFLIGHT_FAILED)
            self.assertFalse(git.called)
            result = json.loads((self.folder / "result.json").read_text(encoding="utf-8"))
            self.assertIn("OpenCode 2", result["reason"])
            process.return_value.stdout = "opencode run [message]\n  --standalone   private"
            git.return_value.returncode = 0
            self.assertEqual(runner.preflight_read(spec, self.folder), 0)
            self.assertEqual(process.call_args.args[0], ["opencode", "run", "--help"])

    def test_unreadable_repo_fails_in_seconds_with_reason(self):
        spec = {"id": "t1", "kind": "task", "repo": str(self.folder / "missing.git"), "task": "x"}
        started = time.time()
        code = runner.preflight_read(spec, self.folder)
        self.assertEqual(code, runner.PREFLIGHT_FAILED)
        self.assertLess(time.time() - started, 30)
        result = json.loads((self.folder / "result.json").read_text(encoding="utf-8"))
        self.assertIn("repo preflight: cannot read", result["reason"])
        (self.folder / "status.json").write_text(
            json.dumps({"id": "t1", "state": "running"}), encoding="utf-8"
        )
        status = runner._finish(
            self.folder,
            exit_code=code,
            exceeded=False,
            cancelled=False,
            peak_mem_mb=None,
            cpu_seconds=None,
        )
        self.assertEqual(status["state"], "failed")
        self.assertIn("repo preflight", status["reason"])

    def test_push_preflight_passes_on_a_writable_repo_and_fails_otherwise(self):
        bare = self.folder / "origin.git"
        subprocess.run(["git", "init", "-q", "--bare", str(bare)], check=True)
        work = self.folder / "work"
        subprocess.run(["git", "init", "-q", str(work)], check=True)
        subprocess.run(
            [
                "git",
                "-C",
                str(work),
                "-c",
                "user.name=t",
                "-c",
                "user.email=t@t",
                "commit",
                "-q",
                "--allow-empty",
                "-m",
                "x",
            ],
            check=True,
        )
        subprocess.run(["git", "-C", str(work), "remote", "add", "origin", str(bare)], check=True)
        spec = {"id": "t1", "repo": str(bare)}
        self.assertEqual(runner.preflight_push(spec, self.folder, work, "job/t1"), 0)
        denied = subprocess.CompletedProcess([], 128, "", "fatal: could not read Username")
        with patch.object(runner, "_git", lambda *a, **k: denied):
            code = runner.preflight_push(
                {"id": "t1", "repo": "https://github.com/o/r.git"}, self.folder, work, "job/t1"
            )
        self.assertEqual(code, runner.PREFLIGHT_FAILED)
        result = json.loads((self.folder / "result.json").read_text(encoding="utf-8"))
        self.assertIn("cannot push job/t1", result["reason"])
        self.assertIn("gh auth login", result["reason"])

    def test_git_never_prompts(self):
        env = runner.git_env()
        self.assertEqual(env["GIT_TERMINAL_PROMPT"], "0")
        self.assertEqual(env["GCM_INTERACTIVE"], "never")
        count = int(env["GIT_CONFIG_COUNT"])
        self.assertEqual(env[f"GIT_CONFIG_KEY_{count - 1}"], "credential.interactive")


if __name__ == "__main__":
    unittest.main()


class HelpCoverageTests(unittest.TestCase):
    def test_new_flags_documented_with_defaults_and_examples(self):
        import argparse

        parser = cli.build_parser()
        subparsers = next(a for a in parser._actions if isinstance(a, argparse._SubParsersAction))
        machines_ = subparsers.choices["machines"]
        flags = {opt: a for a in machines_._actions for opt in a.option_strings}
        self.assertIn("120 s", flags["--check"].help)
        self.assertIn("default: all four", flags["--harness"].help)
        self.assertIn("without changing anything", flags["--dry-run"].help)
        for example in ("machines --check", "machines setup pro --dry-run", "--harness"):
            self.assertIn(example, machines_.epilog)
        for name in ("start", "run"):
            needs = {o: a for a in subparsers.choices[name]._actions for o in a.option_strings}
            self.assertIn("default: none", needs["--needs"].help)
        self.assertIn("--needs", subparsers.choices["start"].epilog)
