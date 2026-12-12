import json
import time
from concurrent.futures import ThreadPoolExecutor

from ai_sessions import layout


def test_spare_gets_its_pane_id_and_the_tabs_next_id():
    steps = [
        ["new-tab", "--title", "a", "pwsh", "-NoExit", "-Command", "ses open a"],
        ["split-pane", "-V", "--title", "spare", "pwsh", "-NoExit", "-Command", "ses layout spare"],
        ["move-focus", "first"],
        ["split-pane", "-H", "--title", "b", "pwsh", "-NoExit", "-Command", "ses open b"],
    ]
    out = layout.number_spare(steps, 0)
    assert out[1][-1] == "ses layout spare --pane 1 --next 3"
    more = layout.number_spare(
        steps, 5, ["lego:pair"], harness="opencode", model="openrouter/qwen/qwen4-35b-a3b"
    )
    assert more[1][-1] == (
        "ses layout spare --pane 6 --next 8 --then 'lego:pair'"
        " --harness 'opencode' --model 'openrouter/qwen/qwen4-35b-a3b'"
    )


def test_send_to_spare_hands_specs_to_a_live_spare(tmp_path, monkeypatch):
    monkeypatch.setenv("AI_SESSIONS_LAYOUT_SPARES", str(tmp_path))
    spare = layout.SpareSlot(pane=1, next=4, columns=2, workers=3)
    spare.register()
    assert layout.send_to_spare(["a", "b", "c"], wait=0.1) is None  # no room for three
    assert not list(layout._spares_dir().glob("*.request"))
    assert layout.send_to_spare(["a"], wait=0.3) is None
    assert not list(layout._spares_dir().glob("*.request"))


def test_spare_slot_takes_a_request(tmp_path, monkeypatch):
    monkeypatch.setenv("AI_SESSIONS_LAYOUT_SPARES", str(tmp_path))
    slot = layout.SpareSlot(pane=1, next=4, columns=3, workers=3)
    slot.register()
    model = "openrouter/qwen/qwen4-35b-a3b#low"
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(
            layout.send_to_spare,
            ["lego", "sc2:pair"],
            wait=2,
            workers=2,
            harness="opencode",
            model=model,
        )
        request = None
        until = time.monotonic() + 1.5
        while request is None and time.monotonic() < until:
            request = slot.take_request()
            time.sleep(0.03)
        assert request == layout.SpareRequest(["lego", "sc2:pair"], 2, "opencode", model)
        assert future.result()["pid"] == layout.os.getpid()
    assert not list(layout._spares_dir().glob("*.request"))
    assert not list(layout._spares_dir().glob("*.accepted"))


def test_stale_spares_are_dropped(tmp_path, monkeypatch):
    monkeypatch.setenv("AI_SESSIONS_LAYOUT_SPARES", str(tmp_path))
    directory = layout._spares_dir()
    directory.mkdir(parents=True, exist_ok=True)
    reg = directory / "9.json"
    reg.write_text(json.dumps({"pid": 9, "pane": 1, "columns": 3, "at": 1}))
    old = time.time() - 60
    import os

    os.utime(reg, (old, old))
    assert layout.live_spares() == []
    assert not reg.exists()


def test_spare_does_not_report_accepting_another_launchers_request(tmp_path, monkeypatch):
    monkeypatch.setenv("AI_SESSIONS_LAYOUT_SPARES", str(tmp_path))
    slot = layout.SpareSlot(pane=1, next=4, columns=1, workers=3)
    slot.register()
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(layout.send_to_spare, ["a"], wait=2)
        second = pool.submit(layout.send_to_spare, ["b"], wait=2)
        until = time.monotonic() + 1.0
        while len(list(layout._spares_dir().glob("*.request"))) != 2:
            assert time.monotonic() < until
            time.sleep(0.02)
        accepted = slot.take_request()
        slot.unregister()
        assert accepted is not None
        winner, other = (first, second) if accepted.specs == ["a"] else (second, first)
        assert winner.result()["pid"] == layout.os.getpid()
        assert other.result() is None


def test_candidate_never_sends_a_request_to_another_installation(tmp_path, monkeypatch):
    monkeypatch.setenv("AI_SESSIONS_LAYOUT_SPARES", str(tmp_path))
    directory = layout._spares_dir()
    layout.SpareSlot(pane=1, next=4, columns=1, workers=3).register()
    monkeypatch.setattr(layout, "__version__", "0.0.0")
    assert layout._spares_dir() != directory
    assert layout.send_to_spare(["a"], wait=0.01) is None
    assert not list(directory.glob("*.request"))


def test_pane_room_reads_width_in_columns_and_full_height():
    assert layout.pane_room((120, 50), (240, 52)) == (2, True)
    assert layout.pane_room((240, 52), (240, 52)) == (4, True)
    assert layout.pane_room((60, 12), (240, 52)) == (1, False)  # a small cell
