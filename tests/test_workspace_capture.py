import subprocess
import unittest
from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import Mock, patch

from ai_sessions.workspaces.capture import _marked, layout_from_panes


class CaptureGeometryTests(unittest.TestCase):
    def test_managed_launches_with_shared_terminal_id_keep_distinct_pane_identities(self):
        from ai_sessions.workspaces import capture

        terminal = "11111111-1111-4111-8111-111111111111"
        left = "launch-22222222222242228222222222222222"
        right = "launch-33333333333343338333333333333333"
        entries = {
            left: dict(pid=120, started=10, new_launcher=True, wt_session=terminal),
            right: dict(pid=121, started=11, new_launcher=True, wt_session=terminal),
        }
        fake_os = SimpleNamespace(name="nt", environ={"WT_SESSION": terminal}, getpid=lambda: 999)
        with (
            patch.object(capture, "os", fake_os),
            patch("ai_sessions.detached._read", return_value=entries),
            patch("ai_sessions.detached.running_here", return_value=(right, entries[right])),
            patch("ai_sessions.detached._live_remembered", return_value=True),
            patch.object(capture, "_marked", return_value=nullcontext()) as marked,
            patch.object(capture, "_read_controls") as read,
        ):
            read.side_effect = lambda prefix, caller: [
                dict(marker=f"{prefix}-0", x=0, y=0, width=100, height=100),
                dict(marker=caller, x=100, y=0, width=100, height=100),
            ]
            snapshot = capture.current_tab()
        self.assertEqual([target["pid"] for target in marked.call_args.args[0]], [120, 121])
        self.assertEqual([pane["terminal"] for pane in snapshot["panes"].values()], [left, right])
        self.assertEqual(snapshot["layout"][-1], {"action": "focusPane", "id": 1})

    def test_redirected_agent_tool_uses_registered_client_console_not_tool_process(self):
        from ai_sessions.workspaces import capture

        key = "11111111-1111-4111-8111-111111111111"
        entry = dict(pid=123, started=10)
        fake_os = SimpleNamespace(name="nt", environ={"WT_SESSION": key}, getpid=lambda: 999)
        with (
            patch.object(capture, "os", fake_os),
            patch("ai_sessions.detached._read", return_value={key: entry}),
            patch("ai_sessions.detached.running_here", return_value=None),
            patch("ai_sessions.detached._live_remembered", return_value=True),
            patch.object(capture, "_marked", return_value=nullcontext()) as marked,
            patch.object(
                capture,
                "_read_controls",
                side_effect=lambda prefix, caller: [
                    dict(marker=caller, x=0, y=0, width=100, height=100)
                ],
            ),
        ):
            capture.current_tab()
        self.assertEqual(marked.call_args.args[0][0]["pid"], 123)

    def test_verified_native_context_overrides_shared_daemon_terminal_environment(self):
        from ai_sessions.workspaces import capture

        key = "11111111-1111-4111-8111-111111111111"
        stale = "22222222-2222-4222-8222-222222222222"
        entry = dict(pid=123, started=10)
        fake_os = SimpleNamespace(name="nt", environ={"WT_SESSION": stale}, getpid=lambda: 999)
        with (
            patch.object(capture, "os", fake_os),
            patch("ai_sessions.detached._read", return_value={key: entry}),
            patch("ai_sessions.detached.running_here", return_value=(key, entry)),
            patch("ai_sessions.detached._live_remembered", return_value=True),
            patch.object(capture, "_marked", return_value=nullcontext()),
            patch.object(
                capture,
                "_read_controls",
                side_effect=lambda prefix, caller: [
                    dict(marker=caller, x=0, y=0, width=100, height=100)
                ],
            ),
        ):
            result = capture.current_tab()
        self.assertEqual(result["panes"]["pane-0"]["terminal"], key)

    def test_marker_pulse_recovers_from_application_title_updates(self):
        from ai_sessions.workspaces.capture import _pulse

        class Kernel:
            title = "application changed title"

            def FreeConsole(self):
                pass

            def AttachConsole(self, pid):
                return True

            def GetConsoleTitleW(self, buffer, size):
                buffer.value = self.title

            def SetConsoleTitleW(self, title):
                self.title = title

        kernel = Kernel()
        changes = [(dict(pid=123, started=10, marker="capture-unique"), "original")]
        with patch("psutil.Process") as process:
            process.return_value.create_time.return_value = 10
            _pulse(kernel, changes, True)
            self.assertEqual(kernel.title, "capture-unique~")
            self.assertEqual(changes[0][1], "application changed title")
            _pulse(kernel, changes, False)
            self.assertEqual(kernel.title, "capture-unique")
            self.assertEqual(changes[0][1], "application changed title")

    def test_slow_cleanup_never_terminates_title_restoration(self):
        process = Mock()
        process.stdout.readline.return_value = "[]\n"
        process.wait.side_effect = subprocess.TimeoutExpired("marker", 10)
        with (
            patch("ai_sessions.workspaces.capture.subprocess.Popen", return_value=process),
            patch("ai_sessions.workspaces.capture.os.read", return_value=b"[]\n"),
        ):
            with self.assertRaisesRegex(ValueError, "restor"):
                with _marked([]):
                    pass
        process.stdin.close.assert_called_once()
        process.terminate.assert_not_called()
        process.kill.assert_not_called()

    def test_nested_live_rectangles_become_split_actions_with_exact_identity(self):
        panes = [
            dict(terminal="left-top", x=0, y=0, width=300, height=200),
            dict(terminal="left-bottom", x=0, y=204, width=300, height=200),
            dict(terminal="right", x=304, y=0, width=600, height=404),
        ]
        result = layout_from_panes(panes, current="right")
        creates = [a for a in result["layout"] if "slot" in a]
        self.assertEqual([a["slot"] for a in creates], ["pane-0", "pane-1", "pane-2"])
        self.assertEqual(result["panes"]["pane-1"]["terminal"], "right")
        self.assertEqual(creates[1]["split"], "right")
        self.assertAlmostEqual(creates[1]["size"], 2 / 3, places=2)
        self.assertEqual(creates[2]["split"], "down")
        self.assertEqual(result["layout"][-1], {"action": "focusPane", "id": 1})

    def test_unknown_pane_retains_position_for_guided_setup(self):
        result = layout_from_panes([dict(terminal="", x=10, y=20, width=100, height=80)])
        self.assertEqual(result["panes"]["pane-0"]["terminal"], "")

    def test_rejects_overlapping_and_empty_panes(self):
        for panes in (
            [],
            [dict(x=0, y=0, width=0, height=20)],
            [dict(x=0, y=0, width=100, height=100), dict(x=50, y=50, width=100, height=100)],
        ):
            with self.subTest(panes=panes), self.assertRaises(ValueError):
                layout_from_panes(panes)
