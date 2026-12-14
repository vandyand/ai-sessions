from types import SimpleNamespace

from ai_sessions import team_up
from ai_sessions.layout import Cell, Column


def test_team_spec():
    assert team_up.team_spec(2, True) == "desk view / w1 w2"
    assert team_up.team_spec(3, False) == "w1 w2 w3"
    assert team_up.team_spec(0, True) == "desk view"


def test_in_place_splits_the_focused_pane_first():
    col = Column(project="p", name="p", profile="", spec="desk view / w1 w2",
                 rows=[[Cell("desk", ["a"]), Cell("view", ["b"])],
                       [Cell("w1", ["c"]), Cell("w2", ["d"])]])  # fmt: skip
    steps = team_up.in_place_steps(col)
    assert steps[0][:4] == ["split-pane", "-V", "-s", "0.5"]
    assert sum(step[0] == "split-pane" for step in steps) == 4  # desk, w1, view, w2


def test_unknown_subcommand_and_no_session(monkeypatch, capsys):
    assert team_up.dispatch(["down"]) == 2
    monkeypatch.setattr(team_up, "_here", lambda: None)
    monkeypatch.setattr(
        "ai_sessions.handles_cli.catalog", lambda: ([], SimpleNamespace(slugs=None))
    )
    assert team_up.main([]) == 2
    assert "run `! ses team up` inside one" in capsys.readouterr().err
