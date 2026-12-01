import gc
import io
import json
import os
import sqlite3
import unittest
from contextlib import contextmanager, redirect_stderr
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from ai_sessions import app, diagnostics, fastjson
from ai_sessions.capabilities import Unsupported
from ai_sessions.registry import REGISTRY


class TimingTraceTests(unittest.TestCase):
    def test_disabled_trace_is_silent(self) -> None:
        output = io.StringIO()
        with patch.dict(os.environ, {"AI_SESSIONS_TRACE": ""}), redirect_stderr(output):
            with diagnostics.trace_stage("test.stage"):
                pass
        self.assertEqual(output.getvalue(), "")

    def test_start_line_flushes_before_the_stage_finishes(self) -> None:
        class FlushedOutput(io.StringIO):
            flush_count = 0

            def flush(self) -> None:
                self.flush_count += 1
                super().flush()

        output = FlushedOutput()
        with patch.dict(os.environ, {"AI_SESSIONS_TRACE": "1"}), redirect_stderr(output):
            with diagnostics.trace_stage("waiting"):
                self.assertIn("start waiting", output.getvalue())
                self.assertGreater(output.flush_count, 0)

    def test_trace_reports_start_end_and_safe_error_details(self) -> None:
        output = io.StringIO()
        with patch.dict(os.environ, {"AI_SESSIONS_TRACE": "1"}), redirect_stderr(output):
            with self.assertRaises(PermissionError):
                with diagnostics.trace_stage("test.stage"):
                    raise PermissionError(13, "sensitive details")
        lines = output.getvalue().splitlines()
        self.assertEqual(len(lines), 2)
        self.assertIn("start test.stage", lines[0])
        self.assertIn("end test.stage", lines[1])
        self.assertIn("PermissionError", lines[1])
        self.assertIn("errno=13", lines[1])
        self.assertNotIn("sensitive details", output.getvalue())

    def test_trace_context_fingerprints_overrides_without_printing_values(self) -> None:
        output = io.StringIO()
        with (
            patch.dict(os.environ, {"AI_SESSIONS_TRACE": "1", "CODEX_HOME": "private-path"}),
            redirect_stderr(output),
        ):
            diagnostics.trace_context("package.py")
        self.assertIn("CODEX_HOME:", output.getvalue())
        self.assertNotIn("private-path", output.getvalue())

    def test_trace_context_includes_token_flags(self) -> None:
        output = io.StringIO()
        with (
            patch.dict(os.environ, {"AI_SESSIONS_TRACE": "1"}),
            patch.object(
                diagnostics, "_windows_token_flags", return_value="restricted=1 appcontainer=0"
            ),
            redirect_stderr(output),
        ):
            diagnostics.trace_context("package.py")
        self.assertIn("restricted=1 appcontainer=0", output.getvalue())

    def test_codex_discovery_traces_database_lookup_errors(self) -> None:
        from ai_sessions.discovery import HarnessContext
        from ai_sessions.harnesses import codex

        output = io.StringIO()
        context = HarnessContext(use_cache=True, patterns=(), pattern_signature="")
        with (
            patch.dict(os.environ, {"AI_SESSIONS_TRACE": "1"}),
            patch.object(codex, "_codex_database", side_effect=PermissionError(13, "private")),
            redirect_stderr(output),
            self.assertRaises(PermissionError),
        ):
            codex.discover(context)
        self.assertIn("start codex.database_lookup", output.getvalue())
        self.assertIn("error=PermissionError errno=13", output.getvalue())
        self.assertNotIn("private", output.getvalue())

    def test_codex_trace_counts_missing_file_without_recording_path(self) -> None:
        from ai_sessions.discovery import HarnessContext
        from ai_sessions.harnesses import codex
        from ai_sessions.model import SourceKind

        context = HarnessContext(use_cache=False, patterns=(), pattern_signature="")
        with patch.dict(os.environ, {"AI_SESSIONS_TRACE": "1"}):
            cache = codex.DiscoveryCache(context)
            cache.scan(Path("private-missing-file"), SourceKind.INTERACTIVE)
        self.assertEqual(cache.trace_counts["stat_failed"], 1)
        self.assertNotIn("private-missing-file", str(cache.trace_counts))

    def test_codex_trace_explains_cache_miss(self) -> None:
        from ai_sessions.discovery import HarnessContext
        from ai_sessions.harnesses import codex
        from ai_sessions.model import SourceKind

        context = HarnessContext(use_cache=False, patterns=(), pattern_signature="")
        with TemporaryDirectory() as directory, patch.dict(os.environ, {"AI_SESSIONS_TRACE": "1"}):
            path = Path(directory) / "rollout.jsonl"
            path.write_bytes(b"{}\n")
            cache = codex.DiscoveryCache(context)
            cache.scan(path, SourceKind.INTERACTIVE)
        self.assertEqual(cache.trace_counts["read"], 1)
        self.assertEqual(cache.trace_counts["no_entry"], 1)


class SandboxedDiscoveryCacheTests(unittest.TestCase):
    def test_bookmark_and_tail_caches_load_from_user_cache_in_appcontainer(self) -> None:
        from ai_sessions import conversion, jsonl_tracking

        with TemporaryDirectory() as directory:
            home = Path(directory)
            sandbox = home / "sandbox" / "ai-sessions"
            shared = home / "AppData" / "Local" / "ai-sessions"
            shared.mkdir(parents=True)
            with (
                patch("ai_sessions.paths.IS_WINDOWS", True),
                patch("ai_sessions.paths.HOME", home),
                patch("ai_sessions.paths.APP_CACHE_DIR", sandbox),
                patch.object(diagnostics, "_windows_token_flags", return_value="appcontainer=1"),
                patch.dict(os.environ, {"AI_SESSIONS_CACHE_DIR": ""}),
            ):
                for module, file_attr, cache_attr, loader in (
                    (conversion, "TAIL_PROGRESS_FILE", "_tail_progress", "_load_tail_progress"),
                    (jsonl_tracking, "LOCATIONS_FILE", "_locations", "_load_locations"),
                ):
                    with self.subTest(cache=file_attr):
                        filename = getattr(module, file_attr).name
                        (shared / filename).write_text(
                            '{"entry": {"offset": 42}}', encoding="utf-8"
                        )
                        with (
                            patch.object(module, file_attr, sandbox / filename),
                            patch.object(module, cache_attr, None),
                        ):
                            self.assertEqual(getattr(module, loader)(), {"entry": {"offset": 42}})
            self.assertFalse(sandbox.exists())

    def test_codex_and_claude_use_shared_cache_only_for_reading(self) -> None:
        from ai_sessions.discovery import HarnessContext
        from ai_sessions.harnesses import claude, codex

        with TemporaryDirectory() as directory:
            home = Path(directory)
            sandbox = home / "sandbox" / "ai-sessions"
            shared = home / "AppData" / "Local" / "ai-sessions"
            shared.mkdir(parents=True)
            with (
                patch("ai_sessions.paths.IS_WINDOWS", True),
                patch("ai_sessions.paths.HOME", home),
                patch("ai_sessions.paths.APP_CACHE_DIR", sandbox),
                patch.object(diagnostics, "_windows_token_flags", return_value="appcontainer=1"),
                patch.dict(os.environ, {"AI_SESSIONS_CACHE_DIR": ""}),
            ):
                for adapter in (codex, claude):
                    with self.subTest(adapter=adapter.__name__):
                        cache_file = sandbox / adapter.DISCOVERY_CACHE_FILE.name
                        payload = {
                            "version": adapter.DISCOVERY_CACHE_VERSION,
                            "entries": {"key": {}},
                        }
                        (shared / cache_file.name).write_text(json.dumps(payload), encoding="utf-8")
                        with patch.object(adapter, "DISCOVERY_CACHE_FILE", cache_file):
                            context = HarnessContext(
                                use_cache=True, patterns=(), pattern_signature=""
                            )
                            self.assertEqual(adapter.DiscoveryCache(context).entries, {"key": {}})
            self.assertFalse(sandbox.exists())

    def test_missing_sandbox_cache_reads_existing_user_cache(self) -> None:
        with TemporaryDirectory() as directory:
            home = Path(directory)
            sandbox = home / "sandbox" / "ai-sessions"
            shared = home / "AppData" / "Local" / "ai-sessions"
            shared.mkdir(parents=True)
            (shared / "cache.json").write_text('{"value": 1}', encoding="utf-8")
            with (
                patch("ai_sessions.paths.IS_WINDOWS", True),
                patch("ai_sessions.paths.HOME", home),
                patch("ai_sessions.paths.APP_CACHE_DIR", sandbox),
                patch.object(diagnostics, "_windows_token_flags", return_value="appcontainer=1"),
                patch.dict(os.environ, {"AI_SESSIONS_CACHE_DIR": ""}),
            ):
                self.assertEqual(
                    fastjson.read_discovery_cache(sandbox / "cache.json"), {"value": 1}
                )
            self.assertFalse(sandbox.exists())

    def test_explicit_cache_override_never_reads_user_cache(self) -> None:
        with TemporaryDirectory() as directory:
            home = Path(directory)
            sandbox = home / "sandbox" / "ai-sessions"
            shared = home / "AppData" / "Local" / "ai-sessions"
            shared.mkdir(parents=True)
            (shared / "cache.json").write_text('{"value": 1}', encoding="utf-8")
            with (
                patch("ai_sessions.paths.IS_WINDOWS", True),
                patch("ai_sessions.paths.HOME", home),
                patch("ai_sessions.paths.APP_CACHE_DIR", sandbox),
                patch.object(diagnostics, "_windows_token_flags", return_value="appcontainer=1"),
                patch.dict(os.environ, {"AI_SESSIONS_CACHE_DIR": str(sandbox)}),
                self.assertRaises(FileNotFoundError),
            ):
                fastjson.read_discovery_cache(sandbox / "cache.json")

    def test_existing_sandbox_cache_takes_precedence(self) -> None:
        with TemporaryDirectory() as directory:
            home = Path(directory)
            sandbox = home / "sandbox" / "ai-sessions"
            shared = home / "AppData" / "Local" / "ai-sessions"
            sandbox.mkdir(parents=True)
            shared.mkdir(parents=True)
            (sandbox / "cache.json").write_text('{"value": 2}', encoding="utf-8")
            (shared / "cache.json").write_text('{"value": 1}', encoding="utf-8")
            with (
                patch("ai_sessions.paths.IS_WINDOWS", True),
                patch("ai_sessions.paths.HOME", home),
                patch("ai_sessions.paths.APP_CACHE_DIR", sandbox),
                patch.object(diagnostics, "_windows_token_flags", return_value="appcontainer=1"),
                patch.dict(os.environ, {"AI_SESSIONS_CACHE_DIR": ""}),
            ):
                self.assertEqual(
                    fastjson.read_discovery_cache(sandbox / "cache.json"), {"value": 2}
                )

    def test_non_sandboxed_process_does_not_read_fallback(self) -> None:
        with TemporaryDirectory() as directory:
            home = Path(directory)
            sandbox = home / "sandbox" / "ai-sessions"
            shared = home / "AppData" / "Local" / "ai-sessions"
            shared.mkdir(parents=True)
            (shared / "cache.json").write_text('{"value": 1}', encoding="utf-8")
            with (
                patch("ai_sessions.paths.IS_WINDOWS", True),
                patch("ai_sessions.paths.HOME", home),
                patch("ai_sessions.paths.APP_CACHE_DIR", sandbox),
                patch.object(diagnostics, "_windows_token_flags", return_value="appcontainer=0"),
                patch.dict(os.environ, {"AI_SESSIONS_CACHE_DIR": ""}),
                self.assertRaises(FileNotFoundError),
            ):
                fastjson.read_discovery_cache(sandbox / "cache.json")


@contextmanager
def harness_home(name: str, home: Path):
    with REGISTRY.temporary(replace(REGISTRY.get(name), home=home)):
        yield


def make_state_database(directory: Path) -> Path:
    """A minimal stand-in for Codex's own state database."""
    path = directory / "state_5.sqlite"
    connection = sqlite3.connect(path)
    connection.execute(
        "CREATE TABLE threads (id TEXT, rollout_path TEXT, source TEXT, cwd TEXT, "
        "title TEXT, created_at INTEGER, updated_at INTEGER)"
    )
    connection.execute("INSERT INTO threads VALUES ('019f-a', '', 'cli', '/tmp/p', 'One', 1, 2)")
    connection.commit()
    connection.close()
    return path


class WarningRegistryTests(unittest.TestCase):
    def setUp(self) -> None:
        diagnostics.clear_warnings()

    def test_distinct_messages_are_kept_once(self) -> None:
        diagnostics.record_warning("a")
        diagnostics.record_warning("a")
        diagnostics.record_warning("b")
        self.assertEqual(diagnostics.warnings(), ["a", "b"])

    def test_clearing_starts_a_fresh_load(self) -> None:
        diagnostics.record_warning("a")
        diagnostics.clear_warnings()
        self.assertEqual(diagnostics.warnings(), [])


class UnreadableCodexStateTests(unittest.TestCase):
    """An unreadable store must not be reported as an empty one."""

    def setUp(self) -> None:
        diagnostics.clear_warnings()

    def test_readable_database_reports_nothing(self) -> None:
        with TemporaryDirectory() as directory:
            root = Path(directory)
            make_state_database(root)
            with harness_home("codex", root):
                app.load_codex_sessions()
            self.assertEqual(diagnostics.warnings(), [])

    def test_locked_database_is_reported_not_silently_empty(self) -> None:
        with TemporaryDirectory() as directory:
            root = Path(directory)
            path = make_state_database(root)
            holder = sqlite3.connect(path, timeout=30, isolation_level=None)
            holder.execute("PRAGMA journal_mode=DELETE")
            holder.execute("BEGIN EXCLUSIVE")
            try:
                with harness_home("codex", root):
                    result = app.load_codex_sessions()
            finally:
                holder.execute("ROLLBACK")
                holder.close()
                # The failed load's traceback keeps its connection alive, and
                # Windows will not delete a file that still has a handle.
                gc.collect()
            self.assertEqual(result, [])
            notes = diagnostics.warnings()
            self.assertEqual(len(notes), 1)
            self.assertIn("could not read Codex sessions", notes[0])
            self.assertIn("state_5.sqlite", notes[0])

    def test_missing_state_database_is_reported_when_codex_home_exists(self) -> None:
        with TemporaryDirectory() as directory:
            root = Path(directory)
            with harness_home("codex", root):
                self.assertEqual(app.load_codex_sessions(), [])
            self.assertEqual(len(diagnostics.warnings()), 1)
            self.assertIn("no Codex state database", diagnostics.warnings()[0])

    def test_absent_codex_home_is_silent(self) -> None:
        """Codex simply not being installed is not a fault to report."""
        with TemporaryDirectory() as directory:
            missing = Path(directory) / "no-codex-here"
            with harness_home("codex", missing):
                self.assertEqual(app.load_codex_sessions(), [])
            self.assertEqual(diagnostics.warnings(), [])

    def test_a_load_clears_warnings_from_the_previous_one(self) -> None:
        diagnostics.record_warning("stale note from an earlier load")
        with TemporaryDirectory() as directory:
            with (
                REGISTRY.temporary(
                    replace(REGISTRY.get("claude"), home=Path(directory) / "claude")
                ),
                REGISTRY.temporary(replace(REGISTRY.get("codex"), home=Path(directory) / "absent")),
                REGISTRY.temporary(
                    replace(
                        REGISTRY.get("opencode"),
                        discover=Unsupported("isolated diagnostics test"),
                    )
                ),
            ):
                app.load_sessions(use_cache=False)
        self.assertNotIn("stale note from an earlier load", diagnostics.warnings())


if __name__ == "__main__":
    unittest.main()
