"""ses layout builds an exact pane tree by targeting panes by number."""

from ai_sessions import layout


def fake_team(project, workers=3, now=None):
    return {
        "a": {"desk": "a-desk-1", "sup": "a-sup-1", "wrk": ["a-wrk-1", "a-wrk-2"]},
        "b": {"desk": None, "sup": "b-sup-1", "wrk": []},
    }[project]


def test_plan_columns_rows_and_targets(monkeypatch):
    monkeypatch.setattr(layout, "team", fake_team)
    steps = layout.plan(["a", "b"])
    panes = [step for step in steps if step[0] in ("new-tab", "split-pane")]
    assert len(panes) == 5 + 4 + 1  # plus the spare shell filling columns 3 and 4
    assert steps[0][0] == "new-tab" and "ses open a-desk-1" in steps[0]
    assert steps[1] == ["focus-pane", "--target", "0"]
    assert steps[2][:4] == ["split-pane", "-V", "-s", "0.7500"]
    assert steps[4][:4] == ["split-pane", "-V", "-s", "0.6667"] and "spare" in steps[4]
    text = [" ".join(step) for step in steps]
    assert any("ses desk view a-sup-1" in line for line in text)
    assert any("ses open a-wrk-2" in line for line in text)
    assert any("b desk (none in this project)" in line for line in text)
    monkeypatch.setattr(layout, "_window_size", lambda: ["--size", "300,70", "--pos", "0,0"])
    argv = layout.command(steps, window="new")
    assert argv[1:7] == ["-w", "new", "--size", "300,70", "--pos", "0,0"] and ";" in argv


def test_preview_opens_nothing(monkeypatch):
    monkeypatch.setattr(layout, "team", fake_team)
    assert not any("ses open" in " ".join(step) for step in layout.plan(["a"], preview=True))
