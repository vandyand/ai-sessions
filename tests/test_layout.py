"""ses layout builds project columns from profiles, using direction moves only."""

import pytest

from ai_sessions import layout

TEAMS = {
    "a": {
        "desk": "a-desk-1",
        "sup": "a-sup-1",
        "wrk": ["a-wrk-1", "a-wrk-2", "a-wrk-3"],
        "all_wrk": ["a-wrk-1", "a-wrk-2", "a-wrk-3", "a-wrk-9"],
        "newest": "a-wrk-2",
    },
    "b": {
        "desk": "b-desk-1",
        "sup": "b-sup-1",
        "wrk": ["b-wrk-1"],
        "all_wrk": ["b-wrk-1"],
        "newest": "b-sup-1",
    },
    "c": {"desk": None, "sup": "c-sup-1", "wrk": [], "all_wrk": [], "newest": "c-sup-1"},
    "solo": {"desk": None, "sup": None, "wrk": [], "all_wrk": [], "newest": "solo-ses-4"},
}


def fake_team(project, workers=3, now=None):
    if project not in TEAMS:
        raise ValueError(f"no project named {project}")
    members = dict(TEAMS[project])
    members["wrk"] = members["wrk"][:workers]
    return members


@pytest.fixture(autouse=True)
def isolated(monkeypatch, tmp_path):
    monkeypatch.setattr(layout, "team", fake_team)
    monkeypatch.setattr(layout.shutil, "which", lambda name: None)
    monkeypatch.setattr(layout, "project_folder", lambda project: f"C:\\p\\{project}")
    monkeypatch.setattr(layout, "project_for_folder", lambda folder: "")
    monkeypatch.setenv("AI_SESSIONS_LAYOUT_PROFILES", str(tmp_path / "profiles.json"))


def pane(title, command):
    return ["--title", title, "powershell", "-NoExit", "-Command", command]


# The plan `ses layout a b` produced before profiles existed (3.42.0), with the
# spare pane's old static hint; the team profile must reproduce it exactly.
OLD_SPARE = "Write-Host 'Spare space. Add a project column here: ses layout add PROJECT'"
OLD_PLAN = [
    ["new-tab", *pane("a-desk-1", "ses open a-desk-1")],
    ["split-pane", "-V", "-s", "0.7500", *pane("b-desk-1", "ses open b-desk-1")],
    ["split-pane", "-V", "-s", "0.6667", *pane("spare", OLD_SPARE)],
    ["move-focus", "first"],
    ["split-pane", "-H", "-s", "0.6667", *pane("a-sup-1", "ses open a-sup-1")],
    ["split-pane", "-H", "-s", "0.5", *pane("a-wrk-1", "ses open a-wrk-1")],
    ["split-pane", "-V", "-s", "0.6667", *pane("a-wrk-2", "ses open a-wrk-2")],
    ["split-pane", "-V", "-s", "0.5000", *pane("a-wrk-3", "ses open a-wrk-3")],
    ["move-focus", "up"],
    ["split-pane", "-V", "-s", "0.5", *pane("a-sup-1 desk view", "ses desk view a-sup-1")],
    ["move-focus", "first"],
    ["move-focus", "right"],
    ["split-pane", "-H", "-s", "0.6667", *pane("b-sup-1", "ses open b-sup-1")],
    ["split-pane", "-H", "-s", "0.5", *pane("b-wrk-1", "ses open b-wrk-1")],
    ["move-focus", "up"],
    ["split-pane", "-V", "-s", "0.5", *pane("b-sup-1 desk view", "ses desk view b-sup-1")],
]


def test_default_team_plan_is_unchanged():
    steps = layout.plan(["a", "b"])
    assert steps[2] == ["split-pane", "-V", "-s", "0.6667", *pane("spare", "ses layout spare")]
    steps[2] = OLD_PLAN[2]
    assert steps == OLD_PLAN
    assert layout.plan(["a:team", "b"]) == layout.plan(["a", "b"])


def test_default_team_add_is_unchanged():
    steps, here, _ = layout.add_steps("a", workers=3, preview=False, spare=2)
    assert steps[0] == ["split-pane", "-V", "-s", "0.5000", *pane("spare", "ses layout spare")]
    assert steps[1] == ["move-focus", "left"]
    assert steps[2:] == OLD_PLAN[4:10]
    assert here.argv == ["ses", "open", "a-desk-1"]
    single, _, _ = layout.add_steps("a", workers=3, preview=False, spare=1)
    assert single[0][1] == "-H"


@pytest.mark.parametrize(
    ("spec", "rows"),
    [
        ("sup / wrk", [["sup"], ["wrk"]]),
        ("view+desk", [["view", "desk"]]),
        ('"sup  view / w1 + w2"', [["sup", "view"], ["w1", "w2"]]),
        ("sup // wrk /", [["sup"], ["wrk"]]),
        ("CLAUDE codex", [["claude", "codex"]]),
    ],
)
def test_parse_profile(spec, rows):
    assert layout.parse_profile(spec) == rows


@pytest.mark.parametrize("spec", ["sup / boss", "", " / ", "w0", "sup0"])
def test_parse_profile_errors(spec):
    with pytest.raises(ValueError) as error:
        layout.parse_profile(spec)
    if "boss" in spec:
        assert "valid cells: sup, wrk, sup1, sup2..., w1, w2..., view, desk," in str(error.value)
        assert "claude" in str(error.value) and "sh" in str(error.value)


@pytest.mark.parametrize(
    ("text", "parts"),
    [
        ("mine", ("mine", "")),
        ("exp:solo", ("exp", "solo")),
        ("lab:sup / wrk", ("lab", "sup / wrk")),
        ("C:\\Users\\me\\exp1", ("C:\\Users\\me\\exp1", "")),
        ("C:\\Users\\me\\exp1:new", ("C:\\Users\\me\\exp1", "new")),
    ],
)
def test_split_spec(text, parts):
    assert layout.split_spec(text) == parts


def cells(col):
    return [
        [cell.command or ("shell" if cell.shell else f"({cell.label})") for cell in row]
        for row in col.rows
    ]


def test_builtin_profiles_resolve():
    assert cells(layout.column("a:solo")) == [["ses open a-wrk-2"]]
    assert cells(layout.column("a:pair", workers=2)) == [
        ["ses open a-sup-1"],
        ["ses open a-wrk-1", "ses open a-wrk-2"],
    ]
    assert cells(layout.column("a:shell")) == [["shell"]]
    assert layout.column("a:shell").rows[0][0].cwd == "C:\\p\\a"
    assert cells(layout.column("a:new")) == [["ses new claude -p a"]]
    assert cells(layout.column("a:w2 w9 w5")) == [
        ["ses open a-wrk-2", "ses open a-wrk-9", "ses layout _team-pane a w5 --harness claude"]
    ]


def test_defaults_and_dropped_rows():
    assert layout.column("a").profile == "team"
    assert layout.column("c").profile == "team"
    # c has no workers: the wrk row is dropped.
    assert cells(layout.column("c")) == [
        ["ses layout _desk-pane c desk"],
        ["ses open c-sup-1", "ses layout _desk-pane c view"],
    ]
    solo = layout.column("solo")
    assert solo.profile == "solo" and cells(solo) == [["ses open solo-ses-4"]]
    assert cells(layout.column("c:wrk")) == [["(c: nothing for wrk)"]]
    with pytest.raises(ValueError, match="no project named zzz"):
        layout.column("zzz")


def test_builtin_profile_step_plans():
    def splits(spec):
        steps, _, _ = layout.add_steps(spec, workers=3, preview=False, spare=1)
        return [step[:4] if step[0] == "split-pane" else step for step in steps]

    assert splits("a:solo") == []
    assert splits("a:shell") == []
    assert splits("a:new") == []
    assert splits("a:pair") == [
        ["split-pane", "-H", "-s", "0.5"],
        ["split-pane", "-V", "-s", "0.6667"],
        ["split-pane", "-V", "-s", "0.5000"],
    ]
    assert splits("a:view desk / sup / claude codex") == [
        ["split-pane", "-H", "-s", "0.6667"],
        ["split-pane", "-H", "-s", "0.5"],
        ["split-pane", "-V", "-s", "0.5"],
        ["move-focus", "up"],
        ["move-focus", "up"],
        ["split-pane", "-V", "-s", "0.5"],
    ]


def test_mixed_columns_build_right_to_left():
    steps = layout.plan(["b", "b:solo", "a:pair"])
    # a:pair (2 rows) is built first, two moves right of the first pane; b last.
    firsts = [index for index, step in enumerate(steps) if step == ["move-focus", "first"]]
    assert steps[firsts[0] + 1 : firsts[0] + 3] == [["move-focus", "right"]] * 2
    assert "ses open a-sup-1" in " ".join(steps[2])  # the top of column a
    assert steps[firsts[-1] + 1][:4] == ["split-pane", "-H", "-s", "0.6667"]
    assert len(firsts) == 2  # b:solo is one pane and needs no steps


def test_aligned_columns_step_across_top_rows():
    steps = layout.plan(["a:view desk / wrk", "b:sup / wrk"])
    firsts = [index for index, step in enumerate(steps) if step == ["move-focus", "first"]]
    # Column a's top row has two cells, so b is two moves to the right.
    assert steps[firsts[1] + 1 : firsts[1] + 4] == [["move-focus", "right"]] * 2 + [
        steps[firsts[1] + 3]
    ]
    assert steps[firsts[1] + 3][0] == "split-pane"


def test_folder_projects(tmp_path):
    folder = tmp_path / "exp1"
    folder.mkdir()
    col = layout.column(f"{folder}:new")
    assert col.name == "exp1" and col.profile == "new"
    cell = col.rows[0][0]
    assert cell.argv == ["ses", "new", "claude"] and cell.cwd == str(folder)
    pane_args = layout._cell_pane(cell, preview=False)
    assert pane_args[:2] == ["-d", str(folder)] and pane_args[-1] == "ses new claude"
    assert layout.column(str(folder)).profile == "shell"
    assert cells(layout.column(f"{folder}:sup / sh")) == [["(exp1 supervisor)"], ["shell"]]
    with pytest.raises(ValueError, match="no folder"):
        layout.column(f"{tmp_path / 'missing'}:new")


def test_folder_of_a_project_uses_its_team(tmp_path, monkeypatch):
    monkeypatch.setattr(layout, "project_for_folder", lambda folder: "b")
    col = layout.column(str(tmp_path))
    assert col.profile == "team" and col.name == "b"
    assert cells(layout.column(f"{tmp_path}:claude"))[0][0] == "ses new claude"


def test_saved_profiles_crud(capsys):
    assert layout.profile_main(["set", "review", "sup view / wrk"]) == 0
    assert layout.saved_profiles() == {"review": "sup view / wrk"}
    assert cells(layout.column("a:review", workers=1)) == [
        ["ses open a-sup-1", "ses desk view a-sup-1"],
        ["ses open a-wrk-1"],
    ]
    capsys.readouterr()
    assert layout.profile_main(["list"]) == 0
    listing = capsys.readouterr().out
    assert "team         desk / sup view / wrk" in listing and "review" in listing
    assert layout.profile_main(["set", "team", "sup"]) == 2
    assert layout.profile_main(["set", "sup", "sup"]) == 2
    assert layout.profile_main(["set", "bad", "sup / boss"]) == 2
    assert layout.profile_main(["rm", "solo"]) == 2
    assert layout.profile_main(["rm", "review"]) == 0
    assert layout.saved_profiles() == {}
    assert layout.profile_main(["rm", "review"]) == 2


def test_spare_pane_runs_the_prompt():
    assert layout._spare_pane()[-1] == "ses layout spare"
    assert layout.spare_command(workers=2, preview=True) == "ses layout spare --workers 2 --preview"
    steps = layout.plan(["a"], workers=2, preview=True)
    assert steps[1][-1] == "ses layout spare --workers 2 --preview"
    assert steps[1][:4] == ["split-pane", "-V", "-s", "0.7500"]


def test_spare_prompt_loop(capsys):
    answers = iter(["zzz", 'lab:"sup / boss"', 'a:"sup / wrk"'])
    code = layout.spare_main(["--dry-run", "--columns", "2"], read=lambda prompt: next(answers))
    assert code == 0
    out = capsys.readouterr()
    assert "no project named zzz" in out.err and "unknown cell 'boss'" in out.err
    assert "a (sup / wrk)" in out.out
    assert "this pane becomes: ses open a-sup-1" in out.out
    assert "ses layout spare" in out.out  # the new spare pane gets its own prompt
    assert layout.spare_main([], read=lambda prompt: "  ") == 0

    def interrupted(prompt):
        raise KeyboardInterrupt

    assert layout.spare_main([], read=interrupted) == 0


def test_dry_run_output(capsys):
    assert layout.main(["a", "solo:solo", "c:sup / wrk", "--dry-run"]) == 0
    out = capsys.readouterr().out
    assert "a (team: desk / sup view / wrk)" in out
    assert "  row 2: ses open a-sup-1 | ses desk view a-sup-1" in out
    assert "solo (solo: ses)\n" in out and "  row 1: ses open solo-ses-4" in out
    assert "c (sup / wrk)" in out
    assert "spare (1 column wide)" in out
    assert "  wt -w 0 new-tab --title a-desk-1 powershell -NoExit -Command" in out


def test_preview_opens_nothing():
    text = " ".join(" ".join(step) for step in layout.plan(["a", "b:new"], preview=True))
    assert "ses open" not in text and "ses new" not in text


def test_take_over_marks_session_panes():
    steps = layout.take_over(layout.plan(["a"]))
    text = " ".join(" ".join(step) for step in steps)
    assert "$env:AI_SESSIONS_TAKE_OVER='1'; ses open a-desk-1" in text
    assert "TAKE_OVER='1'; ses desk view" not in text


def test_fresh_project_layout_starts_the_whole_team(monkeypatch):
    empty = dict(desk=None, sup=None, wrk=[], all_wrk=[], newest=None, harness=None)
    monkeypatch.setattr(layout, "team", lambda *args, **kwargs: empty)
    assert cells(layout.column("inference:desk / supervisor view / w1 w2", harness="codex")) == [
        ["ses layout _desk-pane inference desk --codex"],
        [
            "ses layout _team-pane inference sup --harness codex",
            "ses layout _desk-pane inference view",
        ],
        [
            "ses layout _team-pane inference w1 --harness codex",
            "ses layout _team-pane inference w2 --harness codex",
        ],
    ]


def test_model_applies_to_new_team_panes_only(monkeypatch):
    model = "openrouter/qwen/qwen4-35b-a3b"
    monkeypatch.setitem(TEAMS, "fresh", dict(TEAMS["solo"]))
    assert cells(
        layout.column("fresh:desk / sup view / w1 claude", harness="opencode", model=model)
    ) == [
        [f"ses layout _desk-pane fresh desk --opencode --model {model}"],
        [
            f"ses layout _team-pane fresh sup --harness opencode --model {model}",
            "ses layout _desk-pane fresh view",
        ],
        [
            f"ses layout _team-pane fresh w1 --harness opencode --model {model}",
            "ses new claude -p fresh",
        ],
    ]
    assert cells(layout.column("a:desk sup / w1 w5", harness="opencode", model=model)) == [
        ["ses open a-desk-1", "ses open a-sup-1"],
        ["ses open a-wrk-1", f"ses layout _team-pane a w5 --harness opencode --model {model}"],
    ]


def test_numbered_supervisor_profile_resolves_exact_slot(monkeypatch):
    from types import SimpleNamespace

    from ai_sessions import handles

    key = type("Key", (), {"tool": "opencode", "session_id": "ses_sup2"})()
    monkeypatch.setattr(
        handles,
        "HandleStore",
        lambda: SimpleNamespace(
            lookup_members=lambda reference: [key] if reference == "a-sup-2" else None,
            metadata_for=lambda keys: {key: {"handle": "a-sup-2"}},
        ),
    )
    assert cells(layout.column('a:"sup2 / w9 w10"')) == [
        ["ses open a-sup-2"],
        [
            "ses open a-wrk-9",
            "ses layout _team-pane a w10 --harness claude",
        ],
    ]


def test_missing_numbered_supervisor_uses_requested_slot(monkeypatch, tmp_path):
    from types import SimpleNamespace

    from ai_sessions import detached, handles

    key = SimpleNamespace(tool="opencode", session_id="ses_sup2")
    commands = []
    monkeypatch.setattr(
        handles,
        "HandleStore",
        lambda: SimpleNamespace(
            lookup_members=lambda reference: None,
            metadata_for=lambda keys: {},
            current_key=lambda reference: key,
        ),
    )
    monkeypatch.setattr(
        detached, "live_entry", lambda *args: ("fixture", {"pid": 10, "started": 1.0})
    )
    monkeypatch.setattr(layout, "_registry", lambda: tmp_path / "state.sqlite3")
    monkeypatch.setattr(
        layout.subprocess,
        "Popen",
        lambda argv: commands.append(argv[3:]) or SimpleNamespace(poll=lambda: 0, wait=lambda: 0),
    )
    assert cells(layout.column('a:"sup2 / w9 w10"'))[0] == [
        "ses layout _team-pane a sup2 --harness claude"
    ]
    assert layout.main(["_team-pane", "a", "sup2", "--harness", "opencode"]) == 0
    assert commands == [["new", "opencode", "-p", "a", "--role", "sup", "--number", "2"]]


def test_terminal_uses_same_python_as_layout_and_quotes_model(monkeypatch):
    monkeypatch.setattr(layout.sys, "executable", "C:/candidate env/python.exe")
    step = [
        "new-tab",
        *pane(
            "worker",
            layout.Cell(
                "worker", ["ses", "new", "opencode", "--model", "openrouter/qwen/qwen4-35b-a3b#low"]
            ).command,
        ),
    ]
    assert layout._terminal_step(step)[-1] == (
        "& 'C:/candidate env/python.exe' -m ai_sessions new opencode --model "
        "'openrouter/qwen/qwen4-35b-a3b#low'"
    )
    assert "--suppressApplicationTitle" in layout._terminal_step(step)
    takeover = layout.take_over([["new-tab", *pane("worker", "ses open a-wrk-1")]])[0]
    assert layout._terminal_step(takeover)[-1] == (
        "$env:AI_SESSIONS_TAKE_OVER='1'; & 'C:/candidate env/python.exe' -m ai_sessions open a-wrk-1"
    )


@pytest.mark.parametrize(("cell", "handle"), [("w5", "a-wrk-5"), ("sup", "a-sup-1")])
def test_saved_team_pane_creates_once_then_resumes(monkeypatch, tmp_path, cell, handle):
    from types import SimpleNamespace

    from ai_sessions import detached, handles

    class Process:
        def poll(self):
            return None

        def wait(self):
            registered.clear()
            return 0

    commands = []
    registered = set()
    polls = []
    key = SimpleNamespace(tool="opencode", session_id="ses_fixture")

    def team(project):
        return {"sup": handle if cell == "sup" and commands else None}

    def launch(argv):
        commands.append(argv[3:])
        return Process()

    def find_live(tool, session_id):
        polls.append(bool(registered))
        if commands and len(polls) % 2 == 0:
            registered.add(session_id)
        return ("fixture", {"pid": 10, "started": 1.0}) if session_id in registered else None

    monkeypatch.setattr(layout, "team", team)
    monkeypatch.setattr(
        handles,
        "HandleStore",
        lambda: SimpleNamespace(
            lookup_members=lambda _: [key] if commands else [],
            metadata_for=lambda _: {"fixture": {"handle": handle}},
            current_key=lambda _: key,
        ),
    )
    monkeypatch.setattr(detached, "live_entry", find_live)
    monkeypatch.setattr(layout, "_registry", lambda: tmp_path / "state.sqlite3")
    monkeypatch.setattr(layout.subprocess, "Popen", launch)
    monkeypatch.setattr(layout.time, "sleep", lambda _: None)

    model = "openrouter/qwen/qwen4-35b-a3b"
    replay = ["_team-pane", "a", cell, "--harness", "opencode", "--model", model]
    assert layout.main(replay) == 0
    assert not registered
    assert layout.main(replay) == 0
    native_args = ["new", "opencode", "-p", "a", "--role", "sup" if cell == "sup" else "wrk"]
    if cell == "w5":
        native_args += ["--number", "5"]
    assert commands == [[*native_args, "--model", model], ["open", handle]]
    assert len(polls) >= 4


def test_replaying_an_old_worker_slot_resolves_the_current_handle(monkeypatch, tmp_path):
    from types import SimpleNamespace

    from ai_sessions import detached, handles

    canonical = "a-reviewer"
    key = SimpleNamespace(tool="opencode", session_id="ses_fixture")
    monkeypatch.setattr(layout, "_registry", lambda: tmp_path / "state.sqlite3")
    monkeypatch.setattr(
        handles,
        "HandleStore",
        lambda: SimpleNamespace(
            lookup_members=lambda _: [key],
            metadata_for=lambda _: {"fixture": {"handle": canonical}},
            current_key=lambda reference: key if reference == canonical else pytest.fail(reference),
        ),
    )
    monkeypatch.setattr(detached, "live_entry", lambda *args: None)
    commands = []

    def launch(argv):
        commands.append(argv[3:])
        return SimpleNamespace(poll=lambda: 0, wait=lambda: 0)

    monkeypatch.setattr(layout.subprocess, "Popen", launch)
    assert layout.main(["_team-pane", "a", "w5", "--harness", "opencode"]) == 0
    assert commands == [["open", canonical]]
