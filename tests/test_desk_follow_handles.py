"""A desk follows a handle to the newest session behind it (e.g. a Claude account copy)."""

from types import SimpleNamespace

from ai_sessions.desk.observer import follow_handles
from ai_sessions.desk.store import Store
from ai_sessions.references import NativeKey

HOME = "c:\\home"


def source(ident, role):
    return dict(tool="claude", session_id=ident, storage=f"C:/t/{ident}.jsonl", home=HOME,
                title=ident, role=role)  # fmt: skip


class Handles:
    def __init__(self, moves):
        self.moves = moves  # old id -> handle; handle -> current id

    def metadata_for(self, keys):
        return {k: {"handle": self.moves[k.session_id]} for k in keys if k.session_id in self.moves}

    def current_key(self, handle):
        return NativeKey("claude", self.moves[handle], HOME)


def item(ident):
    return SimpleNamespace(tool="claude", session_id=ident, storage=f"C:/t/{ident}.jsonl",
                           title=ident, compressed=False)  # fmt: skip


def test_supervisor_and_team_sources_follow_their_handles(tmp_path):
    store = Store(tmp_path)
    store.create("t-sup-1", [source("old-sup", "supervisor"), source("old-wrk", "team"),
                             source("same", "team")], "fiction")  # fmt: skip
    handles = Handles({"old-sup": "t-sup-1", "t-sup-1": "new-sup",
                       "old-wrk": "t-ses-1", "t-ses-1": "new-wrk"})  # fmt: skip
    moved = follow_handles(store, "t-sup-1", handles=handles,
                           catalog=[item("new-sup"), item("new-wrk")])  # fmt: skip
    assert set(moved) == {0, 1}
    ids = [s["session_id"] for s in store.get("t-sup-1")["sources"]]
    assert ids == ["new-sup", "new-wrk", "same"]
    assert store.get("t-sup-1")["sources"][0]["role"] == "supervisor"


def test_nothing_moves_when_handles_are_current(tmp_path):
    store = Store(tmp_path)
    store.create("d", [source("a", "supervisor")], "fiction")
    before = store.get("d")["revision"]
    assert follow_handles(store, "d", handles=Handles({"a": "h", "h": "a"}), catalog=[]) == {}
    assert store.get("d")["revision"] == before
