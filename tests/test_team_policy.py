"""Team sessions launch with the standing approval and no question dialog."""

from ai_sessions import team_policy
from ai_sessions.registry import REGISTRY


def test_team_roles_only(monkeypatch):
    monkeypatch.delenv("AI_SESSIONS_TEAM_RULE", raising=False)
    assert all(team_policy.team_session(role) for role in ("wrk", "mgr", "sup", "desk", "rch"))
    assert not team_policy.team_session("session")
    assert not team_policy.team_session("")
    monkeypatch.setenv("AI_SESSIONS_TEAM_RULE", "0")
    assert not team_policy.team_session("wrk")


def test_rule_text_and_claude_switch():
    rule = team_policy.team_rule()
    assert "approved in advance" in rule and "spending money" in rule
    assert "question dialog" in rule
    assert REGISTRY.get("claude").no_question_args == ("--disallowedTools", "AskUserQuestion")
    assert REGISTRY.get("codex").no_question_args == ()


def test_apply_rules_adds_built_in_text(tmp_path):
    from ai_sessions.session_rules import apply_rules

    class Config:
        path = tmp_path / "launch.json"

        @staticmethod
        def enabled_rule_paths():
            return []

    command = apply_rules(
        Config(),
        "claude",
        ["claude", "--resume", "x"],
        cwd=str(tmp_path),
        extra=team_policy.team_rule(),
    )
    assert "--append-system-prompt-file" in command
    rule_file = command[command.index("--append-system-prompt-file") + 1]
    from ai_sessions.onboard import HINT

    text = open(rule_file, encoding="utf-8").read()
    assert text.endswith(team_policy.NO_DIALOG + "\n\n" + HINT)
    assert rule_file.endswith("session-rules-team.md")
