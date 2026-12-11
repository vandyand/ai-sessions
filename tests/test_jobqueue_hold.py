import time

from test_jobqueue_cli import IDLE, FakeMachines, QueueTestCase, hosts

from ai_sessions.jobqueue import dispatcher, store


def job(job_id):
    return store.Job(id=job_id, kind="command", created=time.time(), command="x",
                     argv=["x"], cpu=1, mem_mb=256, minutes=1, where="local")  # fmt: skip


class HoldTests(QueueTestCase):
    def test_held_prefix_stays_queued_and_running_jobs_are_untouched(self):
        store.add(job("batch-0"))
        fake = FakeMachines(IDLE)
        dispatcher.tick(call=fake, hosts=hosts(), log=lambda m: None)
        self.assertEqual(store.load()["batch-0"].state, "running")
        code, out = self.run_cli("hold", "batch-")
        self.assertEqual(code, 0, out)
        store.add(job("batch-1"))
        store.add(job("other-1"))
        dispatcher.tick(call=fake, hosts=hosts(), log=lambda m: None)
        jobs = store.load()
        self.assertEqual(jobs["batch-0"].state, "running")
        self.assertEqual(jobs["batch-1"].state, "queued")
        self.assertIn("held", jobs["batch-1"].waiting)
        self.assertEqual(jobs["other-1"].state, "running")
        code, out = self.run_cli("hold")
        self.assertIn("batch-*", out)
        self.assertIn("1 queued", out)
        self.run_cli("hold", "--release", "batch-")
        dispatcher.tick(call=fake, hosts=hosts(), log=lambda m: None)
        self.assertEqual(store.load()["batch-1"].state, "running")
