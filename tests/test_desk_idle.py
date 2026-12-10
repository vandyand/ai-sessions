"""Idle-worker nudges, worker-time measurement and dormant desks."""

import json
import os
import re
import threading
import time
from datetime import datetime, timezone

import pytest

from ai_sessions.desk import activity, cli, idle
from ai_sessions.desk.dormancy import Dormancy
from ai_sessions.desk.store import Store


def iso(stamp):
    return datetime.fromtimestamp(stamp, timezone.utc).isoformat()


def write(path, rows, *, age=0):
    path.write_text("\n".join(json.dumps(row) for row in rows) + "\n", encoding="utf-8")
    stamp = time.time() - age
    os.utime(path, (stamp, stamp))


def said(text, at):
    return {
        "type": "assistant",
        "timestamp": iso(at),
        "message": {"role": "assistant", "content": [{"type": "text", "text": text}]},
    }


def prompt(text, at):
    return {"type": "user", "timestamp": iso(at), "message": {"role": "user", "content": text}}


@pytest.fixture
def desk(tmp_path, monkeypatch):
    from ai_sessions.cloudwork import store as cloud_store

    monkeypatch.setattr(cloud_store, "store_dir", lambda: tmp_path / "cloudwork")
    monkeypatch.setattr("ai_sessions.desk.store._source_labels", lambda snapshot: {})
    monkeypatch.setattr(
        activity,
        "_labels",
        lambda: {"claude:sup": "lego-sup-1", "claude:w1": "lego-wrk-1", "claude:m1": "lego-mgr-1"},
    )
    sup, worker, manager = (tmp_path / f"{n}.jsonl" for n in ("sup", "w1", "m1"))
    now = time.time()
    write(sup, [said("Supervising.", now - 60)], age=60)
    write(worker, [said("Started the release gate in the background.", now - 900)], age=900)
    write(manager, [said("Waiting.", now - 900)], age=900)
    store = Store(tmp_path / "desks")
    store.create(
        "lego",
        [
            dict(tool="claude", session_id="sup", storage=str(sup), role="supervisor"),
            dict(tool="claude", session_id="w1", storage=str(worker), role="team"),
            dict(tool="claude", session_id="m1", storage=str(manager), role="team"),
        ],
        str(tmp_path),
    )
    lane = tmp_path / "APP.md"
    lane.write_text(
        "# App lane\n\n"
        "- A1 done thing. status: done: shipped\n"
        "  Deliverable: x\n"
        "- A2 blocked thing. status: blocked: Andrew approval\n"
        "- A3 build the next candidate. status: queued\n"
        "## Proposed\n- P1 not approved\n",
        encoding="utf-8",
    )
    return dict(store=store, worker=worker, lane=lane, now=now, tmp=tmp_path)


def test_lane_next_item_skips_closed_and_proposed(tmp_path):
    lane = tmp_path / "L.md"
    lane.write_text(
        "- X1 a. status: done\n- X2 b. status: parked\n## Proposed\n- X3 c\n", encoding="utf-8"
    )
    assert idle.next_item(lane) is None
    lane.write_text("- X1 a. status: done\n## Standing\n- XS take the next row\n", encoding="utf-8")
    os.utime(lane, (time.time() + 5, time.time() + 5))
    assert idle.next_item(lane) == "XS take the next row"


def test_scan_reports_mid_turn_only_while_the_model_holds_the_turn(tmp_path):
    path = tmp_path / "s.jsonl"
    now = time.time()
    write(path, [said("Done.", now - 900), prompt("next task", now - 600)], age=600)
    assert activity.scan(path, now=now)["mid_turn"] is True
    write(path, [prompt("next task", now - 900), said("Done.", now - 600)], age=600)
    found = activity.scan(path, now=now)
    assert found["mid_turn"] is False and found["agent_at"] == pytest.approx(now - 600, abs=1)
    write(path, [said("Done.", now - 7200), prompt("stale", now - 7200)], age=7200)
    assert activity.scan(path, now=now)["mid_turn"] is False


def test_nudges_are_off_by_default(desk):
    sent = []
    activity.refresh(desk["store"], "lego", now=desk["now"], send=lambda *a: sent.append(a))
    activity.refresh(desk["store"], "lego", now=desk["now"] + 60, send=lambda *a: sent.append(a))
    assert sent == []


def test_idle_worker_is_nudged_once_then_supervisor_told_once(desk):
    store, now = desk["store"], desk["now"]
    idle.save_config(store, "lego", nudge=True, lanes={"lego-wrk-1": str(desk["lane"])})
    sent = []

    def send(address, text, key):
        sent.append((address, text))
        return True

    activity.refresh(store, "lego", now=now, send=send)
    assert [a for a, _ in sent] == ["claude:w1"]  # the manager is not a worker
    text = sent[0][1]
    assert re.search(r"idle 1[45] min with no queue job running", text)
    assert "Next item in your lane: A3 build the next candidate. status: queued" in text
    assert "`cloudwork start`/`cloudwork run`" in text
    activity.refresh(store, "lego", now=now + 300, send=send)
    assert len(sent) == 1
    activity.refresh(store, "lego", now=now + 660, send=send)
    assert [a for a, _ in sent] == ["claude:w1", "claude:sup"]
    assert "did not reply to a nudge" in sent[1][1] and "A3 build" in sent[1][1]
    activity.refresh(store, "lego", now=now + 1800, send=send)
    assert len(sent) == 2
    review = store.export("lego")["review"].read_text(encoding="utf-8")
    assert "nudged" in review and "supervisor told" in review

    # It replies, works, then goes idle again: a fresh stretch earns a fresh nudge.
    later = now + 2000
    write(desk["worker"], [said("On it.", later)], age=0)
    os.utime(desk["worker"], (later, later))
    activity.refresh(store, "lego", now=later + 30, send=send)
    assert len(sent) == 2 and activity.load(store, "lego")["nudges"] == {}
    activity.refresh(store, "lego", now=later + 700, send=send)
    assert [a for a, _ in sent][-1] == "claude:w1" and len(sent) == 3


def test_live_queue_job_or_pause_holds_the_nudge(desk):
    from ai_sessions.jobqueue import store as queue

    store, now = desk["store"], desk["now"]
    idle.save_config(store, "lego", nudge=True)
    queue.add(queue.Job(id="j-1", kind="command", created=now - 900, owner="claude:w1"))
    queue.update("j-1", state="running")
    sent = []
    activity.refresh(store, "lego", now=now, send=lambda *a: sent.append(a) or True)
    activity.refresh(store, "lego", now=now + 60, send=lambda *a: sent.append(a) or True)
    assert sent == []
    today = activity.load(store, "lego")["idle_time"]
    entry = next(iter(today.values()))["claude:w1"]
    assert entry["waiting"] == 60 and entry["idle"] == 0
    queue.update("j-1", state="done")
    idle.save_config(store, "lego", paused=True)
    activity.refresh(store, "lego", now=now + 120, send=lambda *a: sent.append(a) or True)
    assert sent == []
    idle.save_config(store, "lego", paused=False)
    activity.refresh(store, "lego", now=now + 180, send=lambda *a: sent.append(a) or True)
    assert len(sent) == 1 and "check your queue" in sent[0][1]


def test_worker_time_split_into_active_waiting_and_idle(desk):
    store, now = desk["store"], desk["now"]
    activity.refresh(store, "lego", now=now)
    activity.refresh(store, "lego", now=now + 60)  # idle, no job
    write(desk["worker"], [said("Working.", now + 100)])
    os.utime(desk["worker"], (now + 100, now + 100))
    activity.refresh(store, "lego", now=now + 120)  # wrote since the last pass
    activity.refresh(store, "lego", now=now + 120 + 3600)  # observer gap: not counted
    totals = activity.load(store, "lego")["idle_time"]
    entry = next(iter(totals.values()))["claude:w1"]
    assert entry["idle"] == 60 and entry["active"] == 60 and entry["waiting"] == 0
    text = idle.markdown(activity.load(store, "lego"))
    assert "## Worker time (ET days)" in text
    assert "lego-wrk-1: active 1m, waiting 0m, idle without a job 1m" in text
    review = store.export("lego")["review"].read_text(encoding="utf-8")
    assert "## Worker time" in review


def test_desk_sleeps_after_quiet_hours_and_wakes_on_change(tmp_path):
    path = tmp_path / "t.jsonl"
    write(path, [said("old", time.time() - 3 * 86400)], age=3 * 86400)
    store = Store(tmp_path / "desks")
    store.create(
        "elevate",
        [dict(tool="claude", session_id="s", storage=str(path), role="supervisor")],
        str(tmp_path),
    )
    published = []
    dormancy = Dormancy(store, "elevate", publish=published.append)
    snapshot = store.get("elevate")
    assert dormancy.after_pass(snapshot) and dormancy.dormant and published[-1]
    assert not dormancy.check_wake()
    # A request or answer bumps the desk revision.
    store.fail("elevate", "fixture")
    assert dormancy.check_wake() and not dormancy.dormant and published[-1] is None
    # Woken by an event, it lingers before sleeping again.
    assert not dormancy.after_pass(store.get("elevate") | {"error": None})
    dormancy.woke_at = 0
    assert dormancy.after_pass(store.get("elevate") | {"error": None})
    os.utime(path, None)  # the transcript changed
    assert dormancy.check_wake() and not dormancy.dormant
    idle.save_config(store, "elevate", dormant_hours=0)
    dormancy.woke_at = 0
    assert not dormancy.after_pass(store.get("elevate") | {"error": None})


def test_watch_skips_full_passes_while_dormant(monkeypatch):
    passes, waits = [], []

    class Fake:
        dormant = False

        def after_pass(self, result):
            self.dormant = len(passes) == 1

        def check_wake(self):
            if len(waits) >= 3:
                self.dormant = False
            return not self.dormant

        def wake(self):
            self.dormant = False

    class Stop:
        def is_set(self):
            return len(waits) >= 5

        def wait(self, seconds):
            waits.append(seconds)

    monkeypatch.setattr(
        "ai_sessions.desk.observer.refresh",
        lambda *a, **k: passes.append(1) or {"error": None},
    )
    cli._watch(None, "elevate", 60, Stop(), None, Fake())
    # One pass, two stat-only checks while asleep, then full passes again.
    assert len(passes) == 3 and len(waits) == 5


def test_dormant_threads_wait_and_resume(tmp_path):
    dormancy = Dormancy(None, "x")
    dormancy._set(time.time())
    stop = threading.Event()
    done = threading.Event()

    def park():
        dormancy.wait_awake(stop, 30)
        done.set()

    threading.Thread(target=park, daemon=True).start()
    assert not done.wait(0.2)
    dormancy.wake()
    assert done.wait(5)


def test_idle_cli_sets_and_shows_settings(desk, monkeypatch, capsys):
    monkeypatch.setattr(cli, "Store", lambda *a, **k: desk["store"])
    monkeypatch.setattr(cli, "resolve_desk_name", lambda store, name, **k: name)
    lane = desk["lane"]
    assert (
        cli.main(
            [
                "idle",
                "lego",
                "--nudge",
                "on",
                "--minutes",
                "15",
                "--lane",
                f"lego-wrk-1={lane}",
                "--dormant-hours",
                "24",
            ]
        )
        == 0
    )
    out = capsys.readouterr().out
    assert "nudges on, after 15 min" in out and "next: A3 build the next candidate" in out
    assert "Dormant after 24 h" in out
    config = idle.load_config(desk["store"], "lego")
    assert config["nudge"] and config["minutes"] == 15 and config["dormant_hours"] == 24
    assert cli.main(["idle", "lego", "--pause"]) == 0
    assert "nudges paused" in capsys.readouterr().out
    assert cli.main(["idle", "lego", "--lane", "lego-wrk-1=", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["lanes"] == {}
