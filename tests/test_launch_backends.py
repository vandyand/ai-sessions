import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from ai_sessions import launch_backends as lb
from ai_sessions.harnesses import claude


class LaunchBackendTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        vault = self.tmp / "vault.json"
        vault.write_text(json.dumps({"OPENROUTER_API_KEY": "sk-test", "ZAI_GLM_API_KEY": "z-test"}))
        patches = [
            mock.patch.object(lb, "RECORDS", self.tmp / "backends.json"),
            mock.patch.object(lb, "MODELS_CACHE", self.tmp / "models.json"),
            mock.patch.dict(os.environ, {"AI_SESSIONS_CUEBOOK_FAKE_VAULT": str(vault)}),
            mock.patch.object(lb, "_balance", return_value=20.0),
        ]
        for patch in patches:
            patch.start()
            self.addCleanup(patch.stop)

    def listed(self, *ids):
        return mock.patch.object(lb, "_get_json", return_value={"data": [{"id": i} for i in ids]})

    def test_cheap_backend_maps_every_tier_and_empties_the_api_key(self):
        record = lb.prepare("claude", "deepseek", cwd=self.tmp)
        self.assertEqual(record["model"], claude.DEEPSEEK_MODEL)
        with self.listed(claude.DEEPSEEK_MODEL):
            env = lb.environment("claude", record)
        self.assertEqual(env["ANTHROPIC_AUTH_TOKEN"], "sk-test")
        self.assertEqual(env["ANTHROPIC_API_KEY"], "")
        for name in (
            "ANTHROPIC_MODEL",
            "ANTHROPIC_DEFAULT_HAIKU_MODEL",
            "ANTHROPIC_DEFAULT_SONNET_MODEL",
            "ANTHROPIC_DEFAULT_OPUS_MODEL",
            "CLAUDE_CODE_SUBAGENT_MODEL",
        ):
            self.assertEqual(env[name], claude.DEEPSEEK_MODEL)
        self.assertNotIn("ANTHROPIC_AUTH_TOKEN", os.environ)

    def test_a_retired_pinned_model_refuses_instead_of_falling_back(self):
        record = lb.prepare("claude", "deepseek", cwd=self.tmp)
        with self.listed("deepseek/deepseek-v4.1-flash-1214"):
            with self.assertRaisesRegex(lb.BackendError, "no longer lists"):
                lb.environment("claude", record)

    def test_client_repositories_need_explicit_approval(self):
        client = self.tmp / "contracting" / "acme"
        client.mkdir(parents=True)
        with self.assertRaisesRegex(lb.BackendError, "client repository"):
            lb.prepare("claude", "deepseek", cwd=client)
        self.assertEqual(
            lb.prepare("claude", "deepseek", cwd=client, allow_client=True)["backend"], "deepseek"
        )

    def test_resume_reapplies_the_remembered_backend_and_leaves_others_alone(self):
        lb.remember("claude", "s1", {"backend": "glm", "model": "glm-5.3-flash"})
        self.assertNotIn("sk-test", (self.tmp / "backends.json").read_text())
        env = lb.resume_environment("claude", "s1", {"PATH": "x"})
        self.assertEqual(env["ANTHROPIC_BASE_URL"], "https://api.z.ai/api/anthropic")
        self.assertEqual(env["ANTHROPIC_AUTH_TOKEN"], "z-test")
        self.assertEqual(env["PATH"], "x")
        self.assertIsNone(lb.resume_environment("claude", "other", None))

    def test_tags_show_the_pinned_build(self):
        self.assertEqual(
            lb.tag({"backend": "deepseek", "model": claude.DEEPSEEK_MODEL}), "deepseek-1017"
        )
        self.assertEqual(lb.tag({"backend": "glm", "model": "glm-5.3-flash"}), "glm-5.3-flash")

    def test_unknown_backend_and_harness_without_backends_are_refused(self):
        with self.assertRaisesRegex(lb.BackendError, "available: deepseek, glm"):
            lb.prepare("claude", "nope", cwd=self.tmp)
        with self.assertRaisesRegex(lb.BackendError, "no backend"):
            lb.prepare("codex", "deepseek", cwd=self.tmp)


if __name__ == "__main__":
    unittest.main()


class VariantNameTests(unittest.TestCase):
    def test_restart_parser_accepts_backend_variants(self):
        from ai_sessions import app

        for name in ("claude-deepseek", "claude-glm"):
            args = app.build_parser().parse_args(["--restart", "--" + name])
            self.assertEqual(args.launch_tool, name)

    def test_restart_preflights_backend_before_stopping(self):
        from ai_sessions import app, detached

        entry = {"tool": "claude", "pid": 41, "started": 5.0, "title": "work", "cwd": "C:/work"}
        with (
            mock.patch.object(detached, "running_here", return_value=("tab", entry)),
            mock.patch.object(detached, "request_restart") as request,
            mock.patch.object(detached, "stop_for_restart") as stop,
            mock.patch.object(lb, "prepare", side_effect=lb.BackendError("unavailable")),
        ):
            self.assertEqual(app.restart_here("claude-deepseek"), 2)
        request.assert_not_called()
        stop.assert_not_called()

    def test_restart_passes_variant_to_launcher(self):
        from ai_sessions import app, detached

        entry = {"tool": "claude", "pid": 41, "started": 5.0, "title": "work", "cwd": "C:/work"}
        with (
            mock.patch.object(detached, "running_here", return_value=("tab", entry)),
            mock.patch.object(detached, "request_restart") as request,
            mock.patch.object(detached, "stop_for_restart", return_value="") as stop,
            mock.patch.object(lb, "prepare", return_value={"backend": "deepseek", "model": "m"}),
            mock.patch.object(lb, "environment", return_value={}),
        ):
            self.assertEqual(app.restart_here("claude-deepseek"), 0)
        request.assert_called_once_with("tab", "claude-deepseek")
        stop.assert_called_once()

    def test_explicit_backend_reopens_same_session_with_backend_environment(self):
        from ai_sessions import app
        from ai_sessions.config import LaunchConfig
        from ai_sessions.model import Session

        session = Session(
            "claude", "original", "work", str(Path(tempfile.gettempdir())), 0, 0, "", True, "x"
        )
        record = {"backend": "deepseek", "model": "model"}
        with (
            mock.patch.object(app, "_requested_backend", "deepseek"),
            mock.patch.object(app, "prepare_launch", return_value=(session, "")),
            mock.patch.object(app, "_resume_preflight") as guard,
            mock.patch.object(lb, "recorded", return_value=None),
            mock.patch.object(lb, "prepare", return_value=record),
            mock.patch.object(lb, "environment", return_value={"BACKEND_MARKER": "deepseek"}),
            mock.patch.object(lb, "remember") as remember,
            mock.patch.object(app, "IS_WINDOWS", True),
            mock.patch.object(app, "make_room", return_value=True),
            mock.patch.object(app, "note_opened"),
            mock.patch.object(app, "upgrade_native_storage", return_value=[]),
            mock.patch.object(app, "tidy_launched_title"),
            mock.patch.object(app, "command_for", return_value=["claude"]),
            mock.patch.object(app, "which_with_retry", return_value="claude"),
            mock.patch.object(app, "trust_launch"),
            mock.patch.object(app, "record_launch"),
            mock.patch("ai_sessions.harnesses.native_clients.for_tool", return_value=None),
            mock.patch("ai_sessions.session_rules.attach_rules"),
            mock.patch.object(app, "run_harness", return_value=0) as run,
            mock.patch.object(app.os, "chdir"),
        ):
            self.assertEqual(app.launch(session, LaunchConfig()), 0)
        guard.assert_not_called()
        remember.assert_called_once_with("claude", "original", record)
        self.assertEqual(run.call_args.kwargs["env"]["BACKEND_MARKER"], "deepseek")

    def test_variant_names_split_into_harness_and_backend(self):
        self.assertEqual(lb.split("claude-deepseek"), ("claude", "deepseek"))
        self.assertEqual(lb.split("claude-glm"), ("claude", "glm"))
        self.assertEqual(lb.split("codex"), ("codex", None))

    def test_layouts_offer_the_variants(self):
        from ai_sessions.layout import harnesses

        self.assertIn("claude-deepseek", harnesses())
        self.assertIn("claude", harnesses())
