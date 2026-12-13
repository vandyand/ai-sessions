import contextlib
import io
import unittest
from unittest.mock import patch

from ai_sessions import handles_cli
from ai_sessions.model import Session


class HandleCliTests(unittest.TestCase):
    def test_recent_shows_matching_launches_newest_first_without_catalog_clutter(self):
        rows = [
            {
                "title": "top-lego worker 2",
                "cwd": ".",
                "tool": "codex",
                "resume_target": "id2",
                "at": "2026-12-03T01:00:00Z",
            },
            {
                "title": "unrelated",
                "cwd": ".",
                "tool": "codex",
                "resume_target": "other",
                "at": "2026-12-03T02:00:00Z",
            },
            {
                "title": "top-lego worker 3",
                "cwd": ".",
                "tool": "claude",
                "resume_target": "id3",
                "at": "2026-12-03T03:00:00Z",
            },
            {
                "title": "top-lego worker 2",
                "cwd": ".",
                "tool": "codex",
                "resume_target": "id2",
                "at": "2026-12-03T04:00:00Z",
            },
        ]
        with (
            patch("ai_sessions.app.read_launch_log", return_value=rows),
            patch("ai_sessions.handles_cli.catalog", return_value=([], object())),
            contextlib.redirect_stdout(io.StringIO()) as output,
        ):
            self.assertEqual(handles_cli.main(["recent", "top-lego"]), 0)
        text = output.getvalue()
        self.assertLess(text.index("codex:id2"), text.index("claude:id3"))
        self.assertEqual(text.count("codex:id2"), 1)
        self.assertNotIn("unrelated", text)
        self.assertIn("ses -o", text)

    def test_recent_reports_when_history_does_not_match(self):
        with (
            patch("ai_sessions.app.read_launch_log", return_value=[]),
            contextlib.redirect_stdout(io.StringIO()) as output,
        ):
            self.assertEqual(handles_cli.main(["recent", "top-lego"]), 0)
        self.assertIn("No matching", output.getvalue())

    def test_recent_uses_current_harness_qualified_slug_when_indexed(self):
        row = Session("codex", "id2", "top-lego worker 2", ".", 0, 0, "", True, "fixture.jsonl")
        row.slug = "top-lego-worker-2"
        history = [
            {
                "title": row.title,
                "cwd": ".",
                "tool": "codex",
                "resume_target": "id2",
                "at": "2026-12-03T01:00:00Z",
            }
        ]
        with (
            patch("ai_sessions.app.read_launch_log", return_value=history),
            patch("ai_sessions.handles_cli.catalog", return_value=([row], object())),
            contextlib.redirect_stdout(io.StringIO()) as output,
        ):
            self.assertEqual(handles_cli.main(["recent", "top-lego"]), 0)
        self.assertIn("ses -o codex:top-lego-worker-2", output.getvalue())

    def test_recent_can_filter_harness(self):
        history = [
            {"title": "top-lego worker", "tool": "codex", "resume_target": "id1"},
            {"title": "top-lego worker", "tool": "grok", "resume_target": "id2"},
        ]
        with (
            patch("ai_sessions.app.read_launch_log", return_value=history),
            patch("ai_sessions.handles_cli.catalog", return_value=([], object())),
            contextlib.redirect_stdout(io.StringIO()) as output,
        ):
            self.assertEqual(handles_cli.main(["recent", "top-lego", "--tool", "codex"]), 0)
        self.assertIn("codex:id1", output.getvalue())
        self.assertNotIn("grok:id2", output.getvalue())

    def test_short_open_option_is_alias_for_resume(self):
        from ai_sessions.app import build_parser

        self.assertEqual(build_parser().parse_args(["-o", "codex:id2"]).resume, "codex:id2")

    def test_open_can_select_a_different_harness(self):
        with patch("ai_sessions.app.main", return_value=0) as launch:
            self.assertEqual(handles_cli.main(["open", "ninj-wrk-1", "--codex"]), 0)
        launch.assert_called_once_with(["--resume", "ninj-wrk-1", "--launch-tool", "codex"])

    def test_short_open_forwards_exact_resolver_reference(self):
        with patch("ai_sessions.app.main", return_value=0) as run:
            self.assertEqual(handles_cli.main(["open", "elev-wrk-11"]), 0)
        run.assert_called_once_with(["--resume", "elev-wrk-11"])

    def test_ses_uses_same_entry_point(self):
        import tomllib
        from pathlib import Path

        project = tomllib.loads(
            (Path(__file__).parents[1] / "pyproject.toml").read_text(encoding="utf-8")
        )
        self.assertEqual(
            project["project"]["scripts"]["ses"], project["project"]["scripts"]["sessions"]
        )

    def test_list_has_real_stats_and_does_not_launch(self):
        row = Session("codex", "fiction", "Worker eleven", ".", 0, 0, "", True, "fiction.jsonl")
        row.handle = "elev-wrk-11"
        row.project_handle = "elev"
        row.session_role = "wrk"
        with (
            patch("ai_sessions.handles_cli.catalog", return_value=([row], object())),
            patch("ai_sessions.handles.HandleStore.current_keys", return_value={}),
            contextlib.redirect_stdout(io.StringIO()) as output,
        ):
            self.assertEqual(handles_cli.main(["list", "elev"]), 0)
        self.assertIn("elev-wrk-11", output.getvalue())
        self.assertIn("Worker eleven", output.getvalue())
        self.assertNotIn("%", output.getvalue())
