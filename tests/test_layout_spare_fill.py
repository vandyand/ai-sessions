import json
import time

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
    more = layout.number_spare(steps, 5, ["lego:pair"])
    assert more[1][-1] == "ses layout spare --pane 6 --next 8 --then 'lego:pair'"


def test_send_to_spare_hands_specs_to_a_live_spare(tmp_path, monkeypatch):
    monkeypatch.setenv("AI_SESSIONS_LAYOUT_SPARES", str(tmp_path))
    reg = tmp_path / "123.json"
    reg.write_text(json.dumps({"pid": 123, "pane": 1, "columns": 2, "at": time.time()}))
    assert layout.send_to_spare(["a", "b", "c"], wait=0.1) is None  # no room for three
    assert not (tmp_path / "123.request").exists()
    # a spare that never answers: the request is withdrawn
    assert layout.send_to_spare(["a"], wait=0.3) is None
    assert not (tmp_path / "123.request").exists()


def test_spare_slot_takes_a_request(tmp_path, monkeypatch):
    monkeypatch.setenv("AI_SESSIONS_LAYOUT_SPARES", str(tmp_path))
    slot = layout.SpareSlot(pane=1, next=4, columns=3, workers=3)
    tmp_path.mkdir(exist_ok=True)
    slot.request_path.write_text(json.dumps({"specs": ["lego", "sc2:pair"]}))
    assert slot.take_request() == ["lego", "sc2:pair"]
    assert not slot.request_path.exists()


def test_stale_spares_are_dropped(tmp_path, monkeypatch):
    monkeypatch.setenv("AI_SESSIONS_LAYOUT_SPARES", str(tmp_path))
    reg = tmp_path / "9.json"
    reg.write_text(json.dumps({"pid": 9, "pane": 1, "columns": 3, "at": 1}))
    old = time.time() - 60
    import os

    os.utime(reg, (old, old))
    assert layout.live_spares() == []
    assert not reg.exists()


def test_pane_room_reads_width_in_columns_and_full_height():
    assert layout.pane_room((120, 50), (240, 52)) == (2, True)
    assert layout.pane_room((240, 52), (240, 52)) == (4, True)
    assert layout.pane_room((60, 12), (240, 52)) == (1, False)  # a small cell
