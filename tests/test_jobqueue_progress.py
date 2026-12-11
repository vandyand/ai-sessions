from ai_sessions.jobqueue import commands, progress, runner, store
from ai_sessions.jobqueue.dispatcher import apply_status


def _job(**kw):
    base = dict(id="j1", kind="command", created=900.0, state="running", machine="local")
    base["started"] = 1000.0
    base.update(kw)
    return store.Job(**base)


def test_runner_returns_newest_progress_line(tmp_path):
    lines = ["start", "PROGRESS 1/4 load", "noise", "PROGRESS: 3/4 fit fold 3", "more noise"]
    (tmp_path / "output.log").write_text("\n".join(lines * 1) + "\n", encoding="utf-8")
    got = runner.log_activity(tmp_path)
    assert got["progress"] == "3/4 fit fold 3"
    assert got["log_tail"][-1] == "more noise"


def test_runner_finds_progress_beyond_the_five_line_tail(tmp_path):
    text = "PROGRESS 2/10 step two\n" + "".join(f"row {i}\n" for i in range(200))
    (tmp_path / "output.log").write_text(text, encoding="utf-8")
    assert runner.log_activity(tmp_path)["progress"] == "2/10 step two"


def test_no_progress_key_without_progress_lines(tmp_path):
    (tmp_path / "output.log").write_text("PROGRESSIVE thing\nhello\n", encoding="utf-8")
    assert "progress" not in runner.log_activity(tmp_path)


def test_fraction_forms():
    assert progress.fraction("3/12 fit") == 0.25
    assert progress.fraction("3 of 4 folds") == 0.75
    assert progress.fraction("40% bars") == 0.4
    assert progress.fraction("loading data") is None
    assert progress.fraction("5/0 x") is None


def test_apply_status_records_progress_and_eta():
    job = _job()
    apply_status(job, {"state": "running", "progress": "10/40 fitting"}, now=1600.0)
    assert job.progress == "10/40 fitting" and job.progress_at == 1600.0
    assert job.progress_done == 0.25
    # 600 s for a quarter -> 2400 s total, 1800 s left at t=1600
    assert progress.eta(job, 1600.0) == 1800.0
    apply_status(job, {"state": "running", "progress": "10/40 fitting"}, now=1700.0)
    assert job.progress_at == 1600.0  # unchanged line keeps its first time


def test_apply_status_falls_back_to_log_tail_for_old_runners():
    job = _job()
    apply_status(job, {"state": "running", "log_tail": ["a", "PROGRESS 50% half", "b"]}, now=1100)
    assert job.progress == "50% half" and job.progress_done == 0.5


def test_queue_note_shows_progress_cpu_and_output_age():
    job = _job(progress="12/40 fold 12", progress_at=1500.0, progress_done=0.3, cpu_rate=1.9)
    job.log_changed = 1590.0
    note = commands.describe(job, 1600.0)["note"]
    assert note.startswith("12/40 fold 12 (2m ago, ~")
    assert "1.9 CPUs" in note and "output 10s ago" in note


def test_start_prints_tip_for_long_command_jobs():
    assert commands.PROGRESS_TIP_MIN == 10 and "PROGRESS 3/40" in commands.PROGRESS_TIP


def test_pinned_wait_alerts_once_after_ten_minutes():
    from ai_sessions.jobqueue import alerts

    job = _job(state="queued", where="local")
    hint = "pinned to local; elite could start it now (resubmit with --where auto)"
    assert alerts.pinned_wait(job, hint, 900 + 9 * 60, unit=60) == ""
    text = alerts.pinned_wait(job, hint, 900 + 11 * 60, unit=60)
    assert "elite could start it now" in text and "--where auto" in text
    assert alerts.pinned_wait(job, hint, 900 + 30 * 60, unit=60) == ""
