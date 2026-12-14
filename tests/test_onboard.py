"""ses onboard: help, generated command list, tailoring and missing references."""

import argparse
import io
import json
import re
from contextlib import redirect_stdout
from unittest.mock import patch

import pytest

from ai_sessions import onboard
from ai_sessions.onboard import commands


@pytest.fixture
def isolated(tmp_path, monkeypatch):
    """A home with two agent-docs, one skill and no project in the current folder."""
    docs = tmp_path / "agent-docs"
    docs.mkdir()
    (docs / "DEV_SECRETS.md").write_text("x", encoding="utf-8")
    (docs / "README.md").write_text("x", encoding="utf-8")
    skill = tmp_path / ".claude" / "skills" / "role-worker"
    skill.mkdir(parents=True)
    (skill / "SKILL.md").write_text("x", encoding="utf-8")
    (tmp_path / "AGENTS.md").write_text("x", encoding="utf-8")
    monkeypatch.setenv("AI_SESSIONS_ONBOARD_HOME", str(tmp_path))
    monkeypatch.delenv("AI_SESSIONS_AGENT_DOCS", raising=False)
    monkeypatch.setattr(onboard, "project_from_cwd", lambda cwd: None)
    return tmp_path


def run(argv):
    out = io.StringIO()
    with redirect_stdout(out):
        code = onboard.main(argv)
    return code, out.getvalue()


def test_help_standard():
    parser = onboard.build_parser()
    assert parser.description and len(parser.description) > 60
    assert "Examples:" in parser.epilog
    examples = [line for line in parser.epilog.splitlines() if line.strip().startswith("ses ")]
    assert len(examples) >= 4
    for action in parser._actions:
        if isinstance(action, argparse._HelpAction):
            continue
        assert action.help and len(action.help) > 10, action.dest


def test_every_ses_command_in_help_is_generated():
    from ai_sessions.app import build_parser

    text = " ".join(build_parser().description.split())
    listed = text.split("Commands (each has --help):", 1)[1].split("Separate tool", 1)[0]
    names = set()
    for item in listed.split(","):
        word = re.sub(r"\(.*?\)", "", item).strip().rstrip(".")
        names.update(part for part in word.split("/") if part)
    names.add("identify")
    assert names - {"reset"} == set(commands.SES_COMMANDS)


def test_generated_commands_have_summaries():
    rows = dict(commands.ses_rows())
    for name in commands.SES_COMMANDS:
        assert rows.get(f"ses {name}"), name
    assert all(summary for summary in rows.values()), [c for c, s in rows.items() if not s]
    assert "ses desk view" in rows and "ses project add" in rows and "ses thread post" in rows
    cloud = dict(commands.cloudwork_rows())
    from ai_sessions.cloudwork.cli import build_parser

    top = next(a for a in build_parser()._actions if isinstance(a, argparse._SubParsersAction))
    assert {c.split()[1] for c in cloud} == set(top.choices)
    assert cloud["cloudwork run"].startswith("run a command through the queue")


def test_generation_follows_the_live_parser(isolated):
    """A new subcommand shows up without touching onboard."""
    from ai_sessions.cloudwork import cli

    real = cli.build_parser

    def extended():
        parser = real()
        sub = next(a for a in parser._actions if isinstance(a, argparse._SubParsersAction))
        sub.add_parser("frobnicate", help="a brand new command")
        return parser

    with patch.object(cli, "build_parser", extended):
        code, out = run(["commands"])
    assert code == 0
    assert re.search(r"cloudwork frobnicate\s+a brand new command", out)


def test_interception_restores_argparse():
    commands.ses_parser("delete")
    parser = argparse.ArgumentParser()
    parser.add_argument("--x")
    assert parser.parse_args(["--x", "1"]).x == "1"


def test_primer_marks_missing_docs_and_skills(isolated):
    data = onboard.render()
    text = data["text"]
    assert "DEV_SECRETS.md (missing)" not in text
    assert "BULK_DATA_STORAGE.md (missing)" in text
    assert "{doc:" not in text and "{gen:" not in text and "unknown section" not in text
    assert "BULK_DATA_STORAGE.md" in data["missing"]
    assert "Next 3 commands" in text and "ses whoami" in text
    assert "local:" in text and "elite:" in text  # machines from the built-in defaults
    lines = text.count("\n")
    assert lines < 90, lines


def test_missing_agent_docs_folder_does_not_crash(isolated, monkeypatch):
    monkeypatch.setenv("AI_SESSIONS_AGENT_DOCS", str(isolated / "nowhere"))
    for topic in onboard.TOPICS:
        if topic == "commands":
            continue
        data = onboard.render(topic)
        assert data["text"].strip(), topic
        assert "{" not in data["text"].replace("{x}", ""), topic
    assert "(missing)" in onboard.render("rules")["text"]
    assert "(not installed)" in onboard.render("roles")["text"]


def test_role_and_type_tailor_the_primer(isolated):
    text = onboard.render(role="worker", kind="research")["text"]
    assert "# Your role" in text and "wrk: worker" in text and "The loop:" in text
    assert "role-worker" in text and "role-worker (not installed)" not in text
    assert "# Your project type" in text and "Pre-register" in text
    assert "mgr: manager" not in text
    assert "ses onboard commands" in text  # both given: the next step is the command list
    roles = onboard.render("roles", role="sup")["text"]
    assert "sup: supervisor" in roles and "wrk: worker" not in roles
    types = onboard.render("types")["text"]
    assert all(f"## {kind}:" in types for kind in onboard.TYPES)


def test_researcher_role_is_named_and_rendered(isolated):
    text = onboard.render("roles", role="researcher")["text"]
    assert "rch: researcher" in text
    assert "You gather evidence" in text
    assert "wrk: worker" not in text


def test_project_section(isolated, monkeypatch):
    repo = isolated / "lego"
    (repo / "docs").mkdir(parents=True)
    (repo / "docs" / "NORTH_STAR.md").write_text("x", encoding="utf-8")
    (repo / "README.md").write_text("x", encoding="utf-8")
    (repo / "MISSION-HISTORY-2026-10-22.md").write_text("x", encoding="utf-8")
    project = {"handle": "lego", "folders": [str(repo)], "unfiled": False}
    monkeypatch.setattr(onboard, "find_project", lambda handle: project)
    monkeypatch.setattr(onboard, "team_handles", lambda *a: ["lego-sup-1", "lego-wrk-2"])
    monkeypatch.setattr(onboard, "project_desks", lambda *a: ["lego-sup-1"])
    text = onboard.render(project="lego", role="wrk")["text"]
    assert "## Your project: lego" in text
    assert "lego-sup-1, lego-wrk-2" in text
    assert "ses desk view lego-sup-1" in text
    finish = text.split("Finish line:")[1].splitlines()[0]
    assert "NORTH_STAR.md" in finish and "README" not in finish and "HISTORY" not in finish
    assert "ses list lego" in text


def test_project_without_finish_line(isolated, monkeypatch):
    project = {"handle": "mine", "folders": [str(isolated)], "unfiled": False}
    monkeypatch.setattr(onboard, "find_project", lambda handle: project)
    monkeypatch.setattr(onboard, "team_handles", lambda *a: [])
    monkeypatch.setattr(onboard, "project_desks", lambda *a: [])
    text = onboard.render(project="mine")["text"]
    assert "no north star, spec or mission doc found" in text
    assert "Desk: none" in text


def test_errors_and_json(isolated, monkeypatch):
    monkeypatch.setattr(onboard, "find_project", lambda handle: None)
    assert run(["--project", "nope"])[0] == 2
    assert run(["--role", "boss"])[0] == 2
    code, out = run(["rules", "--json"])
    data = json.loads(out)
    assert code == 0 and data["topic"] == "rules"
    assert any(ref["name"] == "DEV_SECRETS.md" and ref["exists"] for ref in data["references"])


def test_team_handles_and_desks_from_labels(monkeypatch):
    labels = {
        "codex:a": "lego-wrk-10",
        "codex:b": "lego-wrk-2",
        "claude:c": "lego-sup-1",
        "claude:d": "lego-ses-4",
        "claude:e": "legacy-wrk-1",
    }
    assert onboard.team_handles("lego", labels) == ["lego-sup-1", "lego-wrk-2", "lego-wrk-10"]

    class Store:
        def __init__(self, readonly):
            pass

        def list(self):
            return [
                {"name": "bricks", "sources": [{"tool": "claude", "session_id": "c"}]},
                {"name": "lego-sup-1", "sources": []},
                {"name": "other", "sources": [{"tool": "claude", "session_id": "e"}]},
            ]

    monkeypatch.setattr("ai_sessions.desk.store.Store", Store)
    assert onboard.project_desks("lego", labels) == ["bricks", "lego-sup-1"]


def test_machines_text_kinds():
    text = onboard.machines_text(
        {
            "local": {"os": "windows", "cpus": 32, "mem": "64G", "gpus": 1, "vram": "11G"},
            "modal": {"kind": "modal", "note": "Modal; opt-in only"},
            "old": {"mode": "manual"},
        }
    )
    assert "- local: windows, 32 CPUs, 64G, GPU 11G" in text
    assert "- modal: paid modal, opt-in. Modal" in text
    assert "- old: manual, not scheduled" in text


def test_ses_dispatches_onboard(isolated):
    from ai_sessions.app import _main

    out = io.StringIO()
    with redirect_stdout(out):
        assert _main(["onboard", "ledger"]) == 0
    assert "Cuebook" in out.getvalue()


def test_injected_rules_carry_one_hint_line(tmp_path):
    from ai_sessions import team_policy
    from ai_sessions.session_rules import apply_rules

    class Config:
        path = tmp_path / "launch.json"

        @staticmethod
        def enabled_rule_paths():
            return []

    command = apply_rules(
        Config(), "grok", ["grok"], cwd=str(tmp_path), extra=team_policy.team_rule()
    )
    rules = command[command.index("--rules") + 1]
    assert rules.count(onboard.HINT) == 1
    assert rules.endswith(onboard.HINT)
    assert apply_rules(Config(), "grok", ["grok"], cwd=str(tmp_path)) == ["grok"]
