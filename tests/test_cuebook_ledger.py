"""ses cuebook ledger: spool, drain, idempotent resend and the choke-point events."""

import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from urllib.error import URLError

from ai_sessions.cuebook import binding, client, events, ledger


class LedgerCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        vault_file = root / "vault.json"
        vault_file.write_text(
            json.dumps(
                {"CUEBOOK_SELF_PROJ_SES_KEY": "cue_kses_x", "CUEBOOK_SELF_PROJ_SPACE_ID": "s1"}
            )
        )
        env = patch.dict(
            os.environ,
            {
                "AI_SESSIONS_CUEBOOK": "1",
                "AI_SESSIONS_CUEBOOK_FAKE_VAULT": str(vault_file),
                "AI_SESSIONS_CUEBOOK_DIR": str(root / "cue"),
            },
        )
        env.start()
        self.addCleanup(env.stop)
        self.addCleanup(self.tmp.cleanup)
        self.work = root / "work"
        self.work.mkdir()
        self.project = {"id": "id-proj", "handle": "proj", "folders": [str(self.work)]}
        self.other = {"id": "id-other", "handle": "other", "folders": [str(root / "x")]}
        self._patch(binding, "projects", lambda: [self.project, self.other])
        self._patch(ledger, "BACKGROUND", False)
        self._patch(ledger, "_keys", {})
        self._patch(ledger, "_backoff", {})
        self._patch(ledger, "_warned", set())
        binding.bind(
            self.project, ses="CUEBOOK_SELF_PROJ_SES_KEY", space_id="CUEBOOK_SELF_PROJ_SPACE_ID"
        )
        self.store: dict[str, dict] = {}
        self.down = False
        self.batches = 0

        def write_batch(key, space, nodes, strict=True, **kw):
            self._check(key, space)
            self.batches += 1
            if any(n["id"] in self.store for n in nodes):
                raise client.CuebookError(409, "exists")
            for node in nodes:
                self.store[node["id"]] = node
            return {}

        def request(key, method, path, body=None, **kw):
            self._check(key, space="s1")
            if body["id"] in self.store:
                raise client.CuebookError(409, "exists")
            self.store[body["id"]] = body
            return {}

        self._patch(client, "write_batch", write_batch)
        self._patch(client, "request", request)

    def _patch(self, target, name, value):
        p = patch.object(target, name, value)
        p.start()
        self.addCleanup(p.stop)

    def _check(self, key, space):
        if self.down:
            raise URLError("offline")
        assert (key, space) == ("cue_kses_x", "s1")

    def spool(self):
        return ledger.spool_dir() / "proj.jsonl"


class SpoolTests(LedgerCase):
    def test_spool_then_drain_in_order(self):
        for n in range(3):
            self.assertEqual(
                ledger.emit("proj", "job", f"j{n}/done", {"n": n, "gone": None, "x": {"y": None}}),
                f"ses/events/job/j{n}/done",
            )
        self.assertEqual(len(self.spool().read_text().splitlines()), 3)
        self.assertEqual(ledger.drain(), 3)
        self.assertEqual(list(self.store), [f"ses/events/job/j{n}/done" for n in range(3)])
        node = self.store["ses/events/job/j0/done"]
        self.assertEqual(node["schema"], "cue.observation@1")
        self.assertEqual(set(node["data"]), {"note", "ext"})
        self.assertEqual(node["data"]["ext"]["n"], 0)
        self.assertNotIn("gone", node["data"]["ext"])
        self.assertEqual(node["data"]["ext"]["x"], {})
        self.assertEqual(self.spool().read_text(), "")  # compacted
        self.assertEqual(ledger.drain(), 0)

    def test_network_failure_then_idempotent_resend(self):
        ledger.emit(str(self.work / "sub"), "job", "a/done", {})
        self.down = True
        self.assertEqual(ledger.drain(), 0)
        self.assertEqual(len(self.spool().read_text().splitlines()), 1)
        self.down = False
        ledger._backoff.clear()
        # the same event emitted again (a retried hook) plus a new one
        ledger.emit("proj", "job", "a/done", {})
        ledger.emit("proj", "job", "b/done", {})
        self.assertEqual(ledger.drain(), 2)
        self.assertEqual(sorted(self.store), ["ses/events/job/a/done", "ses/events/job/b/done"])

    def test_already_sent_409_counts_as_sent(self):
        ledger.emit("proj", "job", "a/done", {})
        self.store["ses/events/job/a/done"] = {"id": "x"}
        ledger.emit("proj", "job", "b/done", {})
        self.assertEqual(ledger.drain(), 2)  # batch 409 -> one by one; a is 409, b lands
        self.assertIn("ses/events/job/b/done", self.store)
        self.assertEqual(self.spool().read_text(), "")

    def test_unbound_and_unknown_projects_drop(self):
        self.assertIsNone(ledger.emit("other", "job", "a", {}))
        self.assertIsNone(ledger.emit("nobody-here", "job", "a", {}))
        self.assertIsNone(ledger.emit(None, "job", "a", {}))
        self.assertFalse(ledger.spool_dir().exists() and any(ledger.spool_dir().iterdir()))

    def test_disabled_is_a_no_op(self):
        with patch.dict(os.environ, {"AI_SESSIONS_CUEBOOK": "0"}):
            self.assertIsNone(ledger.emit("proj", "job", "a", {}))

    def test_emit_never_raises(self):
        with patch.object(binding, "projects", side_effect=RuntimeError("boom")):
            self.assertIsNone(ledger.emit("proj", "job", "a", {}))
        self.assertIsNone(ledger.emit("proj", "job", "a", {"bad": object()}) and None)
        with patch.object(ledger, "spool_dir", side_effect=OSError("disk")):
            self.assertIsNone(ledger.emit("proj", "job", "a", {}))

    def test_spool_cap(self):
        with patch.object(ledger, "SPOOL_LIMIT", 600):
            self.assertIsNotNone(ledger.emit("proj", "job", "a", {}))
            ids = [ledger.emit("proj", "job", f"b{n}", {"pad": "x" * 200}) for n in range(5)]
        self.assertIn(None, ids)
        self.assertLessEqual(self.spool().stat().st_size, 600)
        self.assertIn("proj", ledger._warned)

    def test_ids_are_sanitized_and_bounded(self):
        self.assertEqual(ledger.node_id("job", "a b/c:d//e"), "ses/events/job/a_b/c_d/e")
        long = ledger.node_id("job", "x" * 400)
        self.assertLessEqual(len(long), 256)
        self.assertEqual(long, ledger.node_id("job", "x" * 400))


class EventTests(LedgerCase):
    def test_job_result_from_owner_handle_and_cwd(self):
        job = SimpleNamespace(
            id="sc2-x",
            kind="command",
            machine="colab-b",
            owner_handle="",
            cwd=str(self.work),
            state="done",
            reason="",
            exit_code=0,
            cpu=1.0,
            mem_mb=512.0,
            minutes=10.0,
            cpu_seconds=30.0,
            peak_mem_mb=100.0,
            elapsed=720.0,
            gpu_type="T4",
            cost_estimate=1.0,
            cost_actual=0.4,
            cost_unit="units",
            branch="",
        )
        self.assertEqual(events.job_result(job, 1.0), "ses/events/job/sc2-x/done")
        ledger.drain()
        node = self.store["ses/events/job/sc2-x/done"]
        self.assertEqual(
            node["data"]["note"], "Job sc2-x done on colab-b in 12 min (exit 0), 0.40 CU"
        )
        self.assertEqual(node["data"]["ext"]["cost_actual"], 0.4)
        self.assertEqual(node["data"]["ext"]["minutes_actual"], 12.0)
        with patch("ai_sessions.handles.HandleStore.project_for_handle", return_value="proj"):
            job.cwd, job.owner_handle, job.id = "", "proj-wrk-2", "y"
            self.assertEqual(events.job_result(job, 1.0), "ses/events/job/y/done")

    def test_desk_request_and_launch(self):
        current = {
            "id": "q1",
            "revision": 2,
            "turn": 3,
            "state": "answered",
            "answer": "approve",
            "actor": "a",
            "request": {"kind": "approval", "question": "Ship it?"},
            "updated_at": 5.0,
        }
        nid = events.desk_request("proj", str(self.work), "answer", current)
        self.assertEqual(nid, "ses/events/desk/desk-request/proj/q1/r2.t3")
        session = SimpleNamespace(
            session_id="abc", handle="proj-wrk-1", project_handle="proj", resume_target=""
        )
        self.assertTrue(events.launch(session, "claude", str(self.work), 7.0))
        ledger.drain()
        self.assertIn("approve", self.store[nid]["data"]["note"])
        launch = [n for n in self.store.values() if n["data"]["ext"]["kind"] == "launch"][0]
        self.assertNotIn("argv", launch["data"]["ext"])

    def test_observer_digest_is_marked_inferred(self):
        snapshot = {
            "name": "proj",
            "cwd": str(self.work),
            "revision": 4,
            "observed_at": 9.0,
            "overview": {"now": "Release 2 is blocked on review."},
            "review": "long review",
            "decisions": [{"key": "k1", "status": "pending", "question": "Merge?"}],
        }
        nid = events.observer_digest(snapshot)
        self.assertEqual(nid, "ses/inferred/digest/proj/r4")
        ledger.drain()
        node = self.store[nid]
        self.assertTrue(node["data"]["ext"]["inferred"])
        self.assertIn("(inferred)", node["data"]["note"])
        with self.assertRaises(ValueError):
            ledger.node_id("x", "y", "plan")


if __name__ == "__main__":
    unittest.main()
