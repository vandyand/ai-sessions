import unittest

from ai_sessions.cloudwork.logstate import classify, parse_log

HEAD = """HTTP 200
{"session_id":"session_01QUQt5XmQVru37LZCxa1w7x","events_fetched":18,"events_shown":13,"next_cursor":null}

(5 non-transcript event(s) on this page skipped)
[2026-11-29T03:25:29.385890Z] user: cloudwork probe: reply with the single word OK.
[2026-11-29T03:25:29.431750Z] env[info]: Allocating sandbox
[2026-11-29T03:25:31.464775Z] init: model=claude-sonnet-5-5 cwd=/home/user/repo
"""


def state(body):
    return classify(parse_log(HEAD + body))


class ClassifyTests(unittest.TestCase):
    def test_real_probe_log_is_idle(self):
        body = (
            "[2026-11-29T03:25:32.392077Z] assistant: OK\n"
            "[2026-11-29T03:25:33.536074Z] result: success is_error=false turns=1 duration=2s — OK\n"
        )
        self.assertEqual(state(body), ("idle", "OK"))

    def test_mid_turn_is_running_even_with_old_marker(self):
        body = (
            "[2026-11-29T03:25:32Z] assistant: CLOUDWORK: DONE first\n"
            "[2026-11-29T03:25:33Z] result: success is_error=false turns=1\n"
            "[2026-11-29T03:26:00Z] user: now do more\n"
            "[2026-11-29T03:26:01Z] assistant: working on it\n"
        )
        self.assertEqual(state(body)[0], "running")

    def test_error_wins_over_marker(self):
        body = (
            "[2026-11-29T03:25:32Z] assistant: CLOUDWORK: DONE x\n"
            "[2026-11-29T03:25:33Z] result: error is_error=true turns=3\n"
        )
        self.assertEqual(state(body)[0], "error")

    def test_plain_question_is_idle_with_text(self):
        body = (
            "[2026-11-29T03:25:32Z] assistant: Should I use red or blue?\n"
            "[2026-11-29T03:25:33Z] result: success is_error=false\n"
        )
        self.assertEqual(state(body), ("idle", "Should I use red or blue?"))

    def test_markers(self):
        for word, expected in (("DONE", "done"), ("QUESTION", "question"), ("BLOCKED", "blocked")):
            body = (
                f"[2026-11-29T03:25:32Z] assistant: Summary first.\nCLOUDWORK: {word} the detail\n"
                "[2026-11-29T03:25:33Z] result: success is_error=false\n"
            )
            self.assertEqual(state(body), (expected, "the detail"))

    def test_marker_mid_line_in_flattened_log(self):
        body = (
            "[2026-11-29T03:35:07Z] assistant: Tests pass. **Bug fixed:** x. CLOUDWORK: BLOCKED push failed "
            "because this checkout has no origin remote. The local branch has the commit.\n"
            "[2026-11-29T03:35:10Z] result: success is_error=false turns=9 — Tests pass … [+715 chars]\n"
        )
        state_, detail = state(body)
        self.assertEqual(state_, "blocked")
        self.assertTrue(detail.startswith("push failed because this checkout has no origin remote"))

    def test_marker_in_result_when_assistant_truncated(self):
        body = (
            "[2026-11-29T03:35:07Z] assistant: long text … [+900 chars]\n"
            "[2026-11-29T03:35:10Z] result: success is_error=false — CLOUDWORK: DONE all green\n"
        )
        self.assertEqual(state(body), ("done", "all green"))

    def test_pending_permission_prompt(self):
        body = (
            "[2026-11-29T03:39:45Z] user: Supervisor here. Add the remote and push.\n"
            '[2026-11-29T03:39:47Z] tool_use Bash: {"command":"git push"}\n'
            "[2026-11-29T03:39:47Z] tool_result: remote: access denied by the git proxy\n"
            "[2026-11-29T03:39:49Z] assistant: I'll try attaching the repo.\n"
            '[2026-11-29T03:39:49Z] tool_use mcp__claude-code-remote__add_repo: {"access":"push"}\n'
            "[2026-11-29T03:39:49Z] permission prompt mcp__claude-code-remote__add_repo: "
            '{"access":"push","owner":"vandyand","repo":"meme-generator"}\n'
        )
        state_, detail = state(body)
        self.assertEqual(state_, "permission")
        self.assertIn("meme-generator", detail)

    def test_answered_permission_prompt_is_running(self):
        body = (
            "[2026-11-29T03:39:45Z] user: go\n"
            "[2026-11-29T03:39:49Z] permission prompt mcp__x__add_repo: {}\n"
            "[2026-11-29T03:40:10Z] tool_result: ok\n"
        )
        self.assertEqual(state(body)[0], "running")

    def test_tool_result_error_lines_parse(self):
        events = parse_log("[2026-11-29T03:34:26Z] tool_result ERROR: Exit code 2 ## master\n")
        self.assertEqual(events[0].kind, "tool_result")

    def test_no_user_is_starting(self):
        self.assertEqual(
            classify(parse_log("HTTP 200\n[2026-11-29T03:25:29Z] env[info]: Allocating\n"))[0],
            "starting",
        )


if __name__ == "__main__":
    unittest.main()
