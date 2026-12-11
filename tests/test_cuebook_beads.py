"""ses cuebook import-beads: mapping, ordering, chunking, reruns (fake vault and API)."""

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from ai_sessions.cuebook import beads_import as bi
from ai_sessions.cuebook import binding, client

NOW = 1_800_000_000.0  # 2027-01-15
FUTURE = "2027-02-01T00:00:00Z"
PAST = "2026-12-01T00:00:00Z"


def issue(iid, status="open", deps=(), **extra):
    row = {
        "_type": "issue",
        "id": iid,
        "title": f"Title {iid}",
        "status": status,
        "priority": "2",
        "issue_type": "task",
        "owner": "x@example.com",
        "created_by": "andrew",
        "created_at": f"2026-11-0{1 + len(iid) % 8}T10:00:00Z",
        "updated_at": "2026-11-09T10:00:00Z",
        "dependencies": [
            {"issue_id": iid, "depends_on_id": target, "type": kind} for kind, target in deps
        ],
    }
    row.update(extra)
    return row


def fixture_rows():
    return [
        # b waits on a (blocks), c is a's child, d was discovered from b (not a wait)
        issue("t-b", deps=[("blocks", "t-a")]),
        issue("t-a", description="Do the thing", notes="n1", labels=["x"]),
        issue(
            "t-c",
            "closed",
            deps=[("parent-child", "t-a")],
            close_reason="Done it",
            closed_at="2026-11-05T12:00:00Z",
        ),
        issue(
            "t-d",
            "in_progress",
            deps=[("discovered-from", "t-b"), ("blocks", "zz-ext")],
            assignee="wrk-1",
            lease_expires_at=FUTURE,
            started_at="2026-11-08T00:00:00Z",
            comments=[
                {
                    "id": "c1",
                    "author": "andrew",
                    "text": "hello",
                    "created_at": "2026-11-08T01:00:00Z",
                }
            ],
        ),
        issue("t-e", "in_progress", assignee="wrk-2", lease_expires_at=PAST),
        issue(
            "t-f",
            "deferred",
            defer_until="2027-03-01T00:00:00Z",
            title="T" * 230,
            description="D" * 1500,
        ),
        {"_type": "memory", "key": "some key!", "value": "remember this"},
    ]


def export_text():
    return "\n".join(json.dumps(r) for r in fixture_rows()) + "\n"


EVENTS = {
    "t-c": [
        {
            "id": "e2",
            "event_type": "closed",
            "actor": "andrew",
            "old_value": "{}",
            "new_value": "Done it",
            "created_at": "2026-11-05T12:00:00Z",
        },
        {
            "id": "e1",
            "event_type": "created",
            "actor": "andrew",
            "old_value": "",
            "new_value": "",
            "created_at": "2026-11-04T12:00:00Z",
        },
    ],
    "t-d": [
        {
            "id": "e3",
            "event_type": "updated",
            "actor": "wrk-1",
            "old_value": '{"id":"t-d"}',
            "new_value": '{"notes":"progress"}',
            "created_at": "2026-11-08T02:00:00Z",
        },
    ],
}


def built(**kw):
    issues, memories = bi.parse_export(export_text())
    return bi.build("proj", "proj/plan", issues, memories, EVENTS, now=NOW, **kw)


def flat(units):
    return [n for u in units for n in u]


class MappingTests(unittest.TestCase):
    def test_mapping(self):
        b = built()
        nodes = {n["id"]: n for n in flat(b.units)}
        a, bb, c = nodes["proj/beads/t-a"], nodes["proj/beads/t-b"], nodes["proj/beads/t-c"]
        self.assertEqual(a["schema"], "cue.task@1")
        self.assertEqual(a["partOf"]["action"], "proj/plan")
        self.assertIn("Do the thing", a["data"]["note"])
        self.assertEqual(a["data"]["ext"]["beads"]["labels"], ["x"])
        self.assertEqual(a["data"]["ext"]["beads"]["priority"], 2)
        self.assertEqual(bb["after"], [{"action": "proj/beads/t-a"}])
        self.assertEqual(c["partOf"]["action"], "proj/beads/t-a")
        done = nodes["proj/beads/t-c/done"]
        self.assertEqual(done["records"], [{"action": "proj/beads/t-c", "outcome": "done"}])
        self.assertIn("2026-11-05T12:00:00Z", done["data"]["note"])
        self.assertIn("Done it", done["data"]["note"])
        self.assertEqual(done["t"], "2026-11-05T12:00:00.000Z")
        # live lease -> take; expired lease -> plain open step
        take = nodes["proj/beads/t-d/take"]
        self.assertEqual(take["data"]["holder"], "wrk-1")
        self.assertEqual(take["data"]["until"], "2027-02-01T00:00:00.000Z")
        self.assertNotIn("proj/beads/t-e/take", nodes)
        # discovered-from and external blocks stay in ext, not waits
        d = nodes["proj/beads/t-d"]
        self.assertNotIn("after", d)
        self.assertEqual(
            d["data"]["ext"]["beads"]["deps"],
            {"discovered-from": ["t-b"], "blocks-external": ["zz-ext"]},
        )
        # long title/description: clipped, full text kept in ext
        f = nodes["proj/beads/t-f"]
        self.assertEqual(len(f["data"]["title"]), 200)
        self.assertEqual(len(f["data"]["ext"]["beads"]["title"]), 230)
        self.assertLessEqual(len(f["data"]["note"]), 1000)
        self.assertEqual(len(f["data"]["ext"]["beads"]["description"]), 1500)
        self.assertEqual(f["data"]["ext"]["beads"]["defer_until"], "2027-03-01T00:00:00Z")
        # history: comments + non-"created" events, chronological
        self.assertEqual(
            nodes["proj/beads/t-c/history/1"]["data"]["ext"]["beads"]["event_type"], "closed"
        )
        self.assertNotIn("proj/beads/t-c/history/2", nodes)
        h1, h2 = nodes["proj/beads/t-d/history/1"], nodes["proj/beads/t-d/history/2"]
        self.assertEqual(h1["data"]["ext"]["beads"]["kind"], "comment")
        self.assertEqual(h2["data"]["ext"]["beads"]["changed"], {"notes": "progress"})
        self.assertEqual(h1["data"]["on"], "2026-11-07")  # 01:00Z is the evening before in ET
        self.assertEqual(set(h1["data"]), {"note", "on", "ext"})
        mem = nodes["proj/memory/some-key"]
        self.assertEqual(mem["data"]["note"], "remember this")
        self.assertEqual(
            b.counts["by_status"], {"open": 2, "closed": 1, "in_progress": 2, "deferred": 1}
        )
        self.assertEqual(b.counts["not_closed"], 5)
        self.assertEqual(b.counts["comments"], 1)
        self.assertEqual(b.counts["history_events"], 2)
        self.assertEqual(bi.validate(b.units, "proj/plan"), [])

    def test_order_puts_targets_first_and_validate_catches_otherwise(self):
        b = built()
        ids = [n["id"] for n in flat(b.units)]
        self.assertLess(ids.index("proj/beads/t-a"), ids.index("proj/beads/t-b"))
        self.assertLess(ids.index("proj/beads/t-a"), ids.index("proj/beads/t-c"))
        self.assertLess(ids.index("proj/beads/t-c"), ids.index("proj/beads/t-c/done"))
        swapped = list(reversed(b.units))
        self.assertTrue(any("not written first" in e for e in bi.validate(swapped, "proj/plan")))

    def test_cycle_edge_is_cut(self):
        rows = [issue("x-a", deps=[("blocks", "x-b")]), issue("x-b", deps=[("blocks", "x-a")])]
        b = bi.build("p", "p/plan", rows, [], {}, now=NOW)
        self.assertEqual(len(b.counts["cycle_edges_cut"]), 1)
        self.assertEqual(bi.validate(b.units, "p/plan"), [])

    def test_open_only_pulls_in_targets(self):
        rows = [
            issue("o-a", "closed", closed_at=PAST, close_reason="r"),
            issue("o-b", deps=[("blocks", "o-a")]),
            issue("o-c", "closed", closed_at=PAST),
        ]
        b = bi.build("p", "p/plan", rows, [{"key": "k", "value": "v"}], {}, now=NOW, open_only=True)
        ids = {n["id"] for n in flat(b.units)}
        self.assertEqual(ids, {"p/beads/o-a", "p/beads/o-a/done", "p/beads/o-b"})
        self.assertEqual(bi.validate(b.units, "p/plan"), [])

    def test_chunks_respect_ops_and_keep_units_whole(self):
        b = built()
        batches = list(bi.chunks(b.units, max_ops=3))
        self.assertTrue(all(len(x) <= 3 for x in batches))
        self.assertEqual(sum(len(x) for x in batches), len(flat(b.units)))
        for batch in batches:  # a /done never lands in a batch without its step
            for node in batch:
                if node["id"].endswith("/done"):
                    self.assertIn(node["id"][:-5], [n["id"] for n in batch])
        small = list(bi.chunks(b.units, max_bytes=1))
        self.assertEqual(len(small), len(b.units))


class FakeSpace:
    """Records batches; answers the id-prefix query, the steps walk and node gets."""

    def __init__(self):
        self.nodes, self.batches = {}, []

    def request(self, key, method, path, body=None, **kw):
        assert key == "cue_admin", "writes must use the admin key"
        if method == "POST" and path.endswith("/batch"):
            ops = body["operations"]
            assert len(ops) <= bi.MAX_OPS
            for op in ops:
                assert op["strict"] and op["version"]["id"] not in self.nodes, "409"
                for rec in op["version"].get("records") or []:
                    in_batch = any(o["version"]["id"] == rec["action"] for o in ops)
                    assert in_batch or rec.get("rev"), "a pin needs rev outside its batch"
            for op in ops:
                version = dict(op["version"], rev="sha256:" + op["version"]["id"])
                self.nodes[version["id"]] = version
            self.batches.append(ops)
            return {"batch": len(self.batches), "results": []}
        if method == "GET" and "/nodes?" in path:
            prefix = path.split("idPrefix=")[1].split("&")[0].replace("%2F", "/")
            hits = [
                {"id": i, "rev": n["rev"]}
                for i, n in sorted(self.nodes.items())
                if i.startswith(prefix)
            ]
            return {"nodes": hits}
        if method == "GET" and "/steps/" in path:
            closed = "state=closed" in path
            steps = []
            for nid, node in self.nodes.items():
                if node["type"] != "Action":
                    continue
                is_closed = nid + "/done" in self.nodes
                if is_closed == closed:
                    steps.append(
                        {
                            "version": node,
                            "take": {} if nid + "/take" not in self.nodes else {"x": 1},
                        }
                    )
            return {"steps": steps}
        if method == "GET" and "/nodes/" in path:
            nid = path.split("/nodes/")[1]
            if nid == "proj/plan":
                return {"id": nid}
            raise client.CuebookError(404, "not found")
        raise AssertionError(f"unexpected {method} {path}")


class RunTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        vault_file = root / "vault.json"
        vault_file.write_text(json.dumps({"CUE_SPACE": "space1", "CUE_ADMIN": "cue_admin"}))
        env = patch.dict(
            os.environ,
            {
                "AI_SESSIONS_CUEBOOK_FAKE_VAULT": str(vault_file),
                "AI_SESSIONS_CUEBOOK_DIR": str(root / "cue"),
            },
        )
        env.start()
        self.addCleanup(env.stop)
        self.project = {"id": "pid", "handle": "proj", "folders": [], "unfiled": False}
        binding.save(
            {
                "pid": {
                    "project": "proj",
                    "space_id": "CUE_SPACE",
                    "admin": "CUE_ADMIN",
                    "writer": "CUE_W",
                    "ses": "CUE_S",
                    "plan": "proj/plan",
                }
            }
        )
        self.space = FakeSpace()
        self.rows = fixture_rows()
        for target, fn in (("request", self.space.request),):
            p = patch.object(client, target, fn)
            p.start()
            self.addCleanup(p.stop)
        p = patch.object(
            bi,
            "export",
            lambda folder: bi.parse_export("\n".join(json.dumps(r) for r in self.rows)),
        )
        p.start()
        self.addCleanup(p.stop)
        p = patch.object(bi, "history", lambda folder, ids: {i: EVENTS.get(i, []) for i in ids})
        p.start()
        self.addCleanup(p.stop)
        p = patch.object(bi.time, "time", lambda: NOW)
        p.start()
        self.addCleanup(p.stop)

    def test_dry_run_needs_no_network(self):
        with patch.object(client, "request", side_effect=AssertionError("network")):
            report = bi.run("proj", "C:/x", dry_run=True)
        self.assertEqual(report["error_count"], 0)
        self.assertEqual(
            set(report["samples"]), {"task", "take", "completion", "observation", "memory"}
        )
        self.assertIn("dry run", bi.summary(report))

    def test_real_run_then_rerun_writes_nothing_then_delta(self):
        report = bi.run(self.project, "C:/x")
        total = len(self.space.nodes)
        self.assertEqual(report["written"], total)
        self.assertEqual(report["skipped"], 0)
        self.assertTrue(report["verify"]["ok"], report["verify"])
        self.assertEqual(report["verify"]["open_steps"], 5)
        self.assertEqual(report["verify"]["taken"], 1)

        again = bi.run(self.project, "C:/x")
        self.assertEqual(again["written"], 0)
        # t-c is closed and recorded done, so its history is not read again (1 node)
        self.assertEqual(again["history_skipped_closed"], 1)
        self.assertEqual(again["skipped"], total - 1)
        self.assertEqual(len(self.space.nodes), total)

        # delta: t-a closed in Beads since, and a new issue waits on it
        self.rows[1] = dict(self.rows[1], status="closed", closed_at="2026-11-10T00:00:00Z")
        self.rows.insert(0, issue("t-new", deps=[("blocks", "t-a")]))
        delta = bi.run(self.project, "C:/x")
        self.assertEqual(delta["written"], 2)
        written = {op["version"]["id"]: op["version"] for op in self.space.batches[-1]}
        self.assertEqual(set(written), {"proj/beads/t-new", "proj/beads/t-a/done"})
        self.assertEqual(
            written["proj/beads/t-a/done"]["records"][0]["rev"], "sha256:proj/beads/t-a"
        )

    def test_unbound_project_refuses_a_real_run(self):
        with self.assertRaises(bi.BeadsError):
            bi.run({"id": "other", "handle": "zz"}, "C:/x")


if __name__ == "__main__":
    unittest.main()
