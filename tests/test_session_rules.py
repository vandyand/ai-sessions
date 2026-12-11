import json
import subprocess
import tomllib
import unittest
from contextlib import ExitStack
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import Mock, patch

from ai_sessions import app
from ai_sessions.config import LaunchConfig, RuleFile
from ai_sessions.harnesses.rule_arguments import grok_arguments
from ai_sessions.model import NativeRef, Session
from ai_sessions.new_session import run
from ai_sessions.onboard import HINT
from ai_sessions.session_rules import apply_rules, redacted_command


class SessionRulesTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.config = LaunchConfig(path=self.root / "config.toml")
        self.rule = self.root / "Working rules.md"
        self.rule.write_text('Move "fast" — safely.\nSecond line.', encoding="utf-8")
        self.config.rules = [RuleFile(str(self.rule))]

    def test_default_rules_and_explicit_empty_list(self):
        self.assertEqual(LaunchConfig.load(self.config.path).rules, [])
        self.config.rules = []
        self.config.save()
        self.assertEqual(LaunchConfig.load(self.config.path).rules, [])

    def test_disabled_rule_round_trips_and_is_not_read(self):
        self.config.rules = [RuleFile(str(self.rule), enabled=False)]
        self.config.save()
        self.rule.unlink()
        loaded = LaunchConfig.load(self.config.path)
        self.assertEqual(loaded.rules, self.config.rules)
        self.assertEqual(
            apply_rules(loaded, "grok", ["grok", "--resume", "id"]), ["grok", "--resume", "id"]
        )

    def test_browser_resume_adds_codex_instructions_and_preserves_native_args(self):
        session = Session("codex", "a-session", "Example", "", 0, 0, "", False, "")
        with patch("ai_sessions.messaging.install.settings", return_value={}):
            command = app.command_for(session, self.config)
        self.assertEqual(command[-2:], ["resume", "a-session"])
        value = tomllib.loads(command[2])["developer_instructions"]
        self.assertIn('Move "fast" — safely.\nSecond line.', value)

    def test_grok_rules_extend_explicit_value_without_using_prompt_separator(self):
        command = apply_rules(
            self.config, "grok", ["grok", "--rules=Native rule", "--", "--rules=prompt"]
        )
        self.assertEqual(command[-2:], ["--", "--rules=prompt"])
        self.assertEqual(command.count("--rules"), 1)
        self.assertTrue(command[2].startswith("Native rule\n\n"))
        self.assertIn("Second line.", command[2])

    def test_claude_appends_file_and_rebuilds_on_resume(self):
        command = apply_rules(self.config, "claude", ["claude", "--resume", "id"])
        self.assertEqual(command[-2:], ["--resume", "id"])
        self.assertEqual(command[1:3], ["--system-prompt-snapshot", "off"])
        path = Path(command[command.index("--append-system-prompt-file") + 1])
        self.assertIn("Second line.", path.read_text(encoding="utf-8"))
        self.rule.write_text("New rule.", encoding="utf-8")
        command = apply_rules(self.config, "claude", ["claude", "--resume", "id"])
        path = Path(command[command.index("--append-system-prompt-file") + 1])
        self.assertIn("New rule.", path.read_text(encoding="utf-8"))

    def test_opencode_appends_paths_to_existing_inline_config(self):
        with patch.dict(
            "os.environ",
            {"OPENCODE_CONFIG_CONTENT": '{"instructions":["existing.md"],"model":"x/y"}'},
        ):
            result = self.config.rules_environment("opencode")
        overlay = json.loads(result["OPENCODE_CONFIG_CONTENT"])
        self.assertEqual(
            overlay, {"instructions": ["existing.md", self.rule.as_posix()], "model": "x/y"}
        )

    def test_browser_rules_editor_adds_toggles_and_removes(self):
        from test_display import ScriptedScreen

        another = self.root / "Extra rule.md"
        another.write_text("Extra instructions", encoding="utf-8")
        self.config.save()
        self.config.mode = "dangerous"  # A one-run CLI override.
        screen = ScriptedScreen("R", " ", "a", *str(another), "\n", "d", "\n", "q")
        browser = app.Browser(screen, [], app.UserState(self.root / "state.json"), self.config)
        with patch.object(app.curses, "curs_set"):
            self.assertIsNone(browser.run())
        saved = LaunchConfig.load(self.config.path)
        self.assertEqual(saved.rules, [RuleFile(str(self.rule), False)])
        self.assertEqual(saved.mode, "safe")
        self.assertEqual(browser.launch_config.mode, "dangerous")
        self.assertTrue(any("Session rules saved." in frame for frame in screen.frames))
        self.assertTrue(any("Session rules" in frame for frame in screen.frames))

    def test_rule_bodies_are_not_retained_in_launch_history(self):
        for provider in ("codex", "grok"):
            with self.subTest(provider=provider):
                argv = apply_rules(self.config, provider, [provider, "--", "User prompt"])
                recorded = redacted_command(argv)
                self.assertNotIn("Second line", str(recorded))
                self.assertEqual(recorded[-2:], ["--", "User prompt"])

    def test_codex_extends_effective_native_developer_override(self):
        argv = apply_rules(
            self.config,
            "codex",
            [
                "codex",
                "-c",
                'developer_instructions="Earlier"',
                "resume",
                "id",
                '--config=developer_instructions="Latest"',
            ],
        )
        self.assertEqual(argv[1:5], ["-c", 'developer_instructions="Earlier"', "resume", "id"])
        effective = tomllib.loads(argv[-1])["developer_instructions"]
        self.assertTrue(effective.startswith("Latest\n\n"))
        self.assertIn("Second line.", effective)

    def test_managed_restart_reloads_rules_without_reusing_injected_args(self):
        adapter = SimpleNamespace(
            contain_launch=False,
            current_session=lambda pid, started: NativeRef("saved", "fixture.jsonl"),
            label="Grok",
            name="grok",
            rule_arguments=grok_arguments,
            native_executable=lambda: "grok",
            rediscover=None,
            restart_discard_options=(),
            resume_args=lambda **kw: ["--resume", kw["session_id"]],
        )
        first = Mock(pid=500, returncode=0)
        first.wait.side_effect = [subprocess.TimeoutExpired("grok", 0.25), 0]
        second = Mock(pid=501, returncode=0)
        second.wait.return_value = 0
        commands = []

        def spawn(command, **kwargs):
            commands.append(command)
            if len(commands) == 1:
                self.rule.write_text("Changed since the previous launch.", encoding="utf-8")
                return first
            return second

        with (
            patch("ai_sessions.new_session.REGISTRY.get", return_value=adapter),
            patch("ai_sessions.new_session.LaunchConfig.load", return_value=self.config),
            patch("ai_sessions.new_session._specs", return_value={}),
            patch("ai_sessions.new_session.subprocess.Popen", side_effect=spawn),
            patch("ai_sessions.new_session._started", return_value=1),
            patch("ai_sessions.new_session._remember"),
            patch("ai_sessions.new_session._closed", side_effect=["", None]),
            patch("ai_sessions.new_session._workspace_context"),
            patch("ai_sessions.new_session._latest_registered", return_value=None),
        ):
            self.assertEqual(run("grok", ["Start here"]), 0)

        self.assertEqual(len(commands), 2)
        self.assertEqual(commands[0][-1], "Start here")
        self.assertIn("Second line.", commands[0][2])
        self.assertEqual(
            commands[1],
            [
                "grok",
                "--rules",
                "Changed since the previous launch.\n\n" + HINT,
                "--resume",
                "saved",
            ],
        )

    def test_codex_cold_daemon_attach_sends_rules_for_exact_resume_only(self):
        from ai_sessions.harnesses.codex import attach_rules

        target = "019f0000-0000-7000-8000-000000000001"
        session = Session("codex", target, "Example", "", 0, 0, "", False, "")
        command = apply_rules(
            self.config, "codex", ["codex", "--remote", "unix://", "resume", target]
        )
        with (
            ExitStack() as resources,
            patch(
                "ai_sessions.harnesses.messaging_codex.ensure_runtime",
                return_value={"status": "running"},
            ),
            patch("ai_sessions.harnesses.messaging_rpc.CodexRPC") as transport,
        ):
            self.assertTrue(attach_rules(command, session, resources))
            rpc = transport.return_value.__enter__.return_value
            method, params = rpc.call.call_args.args
            self.assertEqual(method, "thread/resume")
            self.assertEqual(params["threadId"], target)
            self.assertIn("Second line.", params["developerInstructions"])
            command[command.index("unix://")] = "ws://other-host"
            self.assertFalse(attach_rules(command, session, resources))
            self.assertEqual(rpc.call.call_count, 1)

    def test_codex_daemon_resume_applies_bypass_flag_to_a_thread_stored_with_defaults(self):
        from ai_sessions.harnesses.codex import attach_rules

        target = "019f0000-0000-7000-8000-000000000002"
        session = Session("codex", target, "Example", "", 0, 0, "", False, "")
        command = apply_rules(
            self.config,
            "codex",
            [
                "codex",
                "--remote",
                "unix://",
                "--dangerously-bypass-approvals-and-sandbox",
                "resume",
                target,
            ],
        )
        stored = {
            "sandbox": {"type": "workspaceWrite", "writableRoots": []},
            "approvalPolicy": "on-request",
            "thread": {"status": {"type": "idle"}},
        }
        with (
            ExitStack() as resources,
            patch(
                "ai_sessions.harnesses.messaging_codex.ensure_runtime",
                return_value={"status": "running"},
            ),
            patch("ai_sessions.harnesses.messaging_rpc.CodexRPC") as transport,
        ):
            rpc = transport.return_value.__enter__.return_value
            rpc.call.side_effect = [stored, {}]
            self.assertTrue(attach_rules(command, session, resources))
            method, params = rpc.call.call_args_list[1].args
            self.assertEqual(method, "thread/settings/update")
            self.assertEqual(
                params,
                {
                    "threadId": target,
                    "sandboxPolicy": {"type": "dangerFullAccess"},
                    "approvalPolicy": "never",
                },
            )
