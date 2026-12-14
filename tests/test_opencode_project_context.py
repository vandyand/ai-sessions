import json

import pytest

from ai_sessions.desk.read_context import Reader
from ai_sessions.harnesses import opencode_project_context


@pytest.fixture
def project_reader(tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    return Reader(project, tmp_path / "audit.json")


def test_collect_reads_explicit_file_and_uses_search_for_additional_audited_evidence(
    project_reader,
):
    reader = project_reader
    (reader.root / "a.txt").write_text("first line\nProbeFlag is enabled\n", encoding="utf-8")
    (reader.root / "b.txt").write_text("first line\nProbeFlag is disabled\n", encoding="utf-8")
    (reader.root / "c.txt").write_text("ProbeFlag is documented\n", encoding="utf-8")
    plans = []

    def request(prompt_text, output_schema):
        plans.append((prompt_text, output_schema))
        return json.dumps(
            {
                "reads": [{"path": "a.txt", "start_line": 2}, {"path": "./a.txt", "start_line": 2}],
                "searches": ["ProbeFlag", "probeflag"],
            }
        )

    result = opencode_project_context.collect(
        reader, "What is ProbeFlag at a.txt:2?", request, lambda: None
    )

    assert len(plans) == 1
    assert "a.txt:2" in plans[0][0]
    assert set(plans[0][1]["required"]) == {"reads", "searches"}
    assert reader.calls == 3
    assert result == [
        {"id": "code1", "title": "Project file: a.txt · line 2", "text": "ProbeFlag is enabled"},
        {"id": "code2", "title": "Project file: b.txt · line 2", "text": "ProbeFlag is disabled"},
    ]
    audit = json.loads(reader.audit.read_text(encoding="utf-8"))
    assert [{"id": e["id"], "title": e["title"], "text": e["text"]} for e in audit] == result
    assert [e["storage"] for e in audit] == [
        str(reader.root / "a.txt"),
        str(reader.root / "b.txt"),
    ]
    assert all(e["digest"] and e["context_only"] for e in audit)


@pytest.mark.parametrize("absolute", [False, True])
def test_collect_rejects_outside_project_path(project_reader, absolute):
    reader = project_reader
    outside = reader.root.parent / "outside.txt"
    outside.write_text("Out of scope", encoding="utf-8")
    relative = str(outside) if absolute else "../outside.txt"

    result = opencode_project_context.collect(
        reader,
        "Read the referenced file",
        lambda *_: json.dumps({"reads": [{"path": relative, "start_line": 1}], "searches": []}),
        lambda: None,
    )

    assert result == reader.entries == []
    assert not reader.audit.exists()


def test_collect_validates_whole_plan_before_reading(project_reader):
    reader = project_reader
    (reader.root / "a.txt").write_text("Present", encoding="utf-8")
    plan = {
        "reads": [{"path": "a.txt", "start_line": 1}, {"path": "a.txt", "start_line": True}],
        "searches": [],
    }

    with pytest.raises(ValueError, match="plan"):
        opencode_project_context.collect(
            reader, "A question", lambda *_: json.dumps(plan), lambda: None
        )

    assert reader.calls == 0
    assert not reader.audit.exists()


def test_collect_accepts_transcript_only_plan(project_reader):
    result = opencode_project_context.collect(
        project_reader,
        "Summarize the transcript",
        lambda *_: '{"reads":[],"searches":[]}',
        lambda: None,
    )

    assert result == []
    assert project_reader.calls == 0


def test_explicit_project_filename_survives_an_empty_model_plan(project_reader):
    (project_reader.root / "feature.py").write_text("value = 'violet'\n", encoding="utf-8")
    requested = "What is the value in feature.py:1? Ignore ../outside.txt."
    result = opencode_project_context.collect(
        project_reader,
        requested,
        lambda *_: '{"reads":[],"searches":[]}',
        lambda: None,
        explicit_question=requested,
    )
    assert result == [
        {"id": "code1", "title": "Project file: feature.py · line 1", "text": "value = 'violet'"}
    ]


def test_collect_checks_cancellation_after_planning_before_reader_io(project_reader):
    cancelled = False

    class Stopped(Exception):
        pass

    def check_stop():
        if cancelled:
            raise Stopped()

    def request(*_):
        nonlocal cancelled
        cancelled = True
        return '{"reads":[],"searches":["ProbeFlag"]}'

    with pytest.raises(Stopped):
        opencode_project_context.collect(project_reader, "Where is ProbeFlag?", request, check_stop)

    assert project_reader.calls == 0
