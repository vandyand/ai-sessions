import unittest

from ai_sessions.jobqueue.scheduler import (
    Job,
    Machine,
    Res,
    effective_priority,
    expected_end,
    plan,
)

NOW = 1_000_000.0
MIN = 60.0


def box(name="box", cpus=8, mem=16384, budget=1.0, os="linux", gpus=0, vram=0):
    return Machine(name, os, cpus, mem, gpus, vram, budget)


def job(id, cpu=1, mem=256, minutes=1, priority=5, submitted=NOW, **kw):
    return Job(
        id, Res(cpu, mem, kw.pop("gpu", 0), kw.pop("vram", 0)), minutes, priority, submitted, **kw
    )


def running(id, cpu, minutes_left, on="box", total=60, mem=256):
    return Job(id, Res(cpu, mem), total, machine=on, started=NOW - (total - minutes_left) * MIN)


def idle(*machines):
    return {m.name: m.usable for m in machines}


class BackfillTests(unittest.TestCase):
    def test_users_example_short_jobs_backfill_without_delaying_the_big_job(self):
        m = box()
        # Four running jobs; one ends in 20 minutes, the last in 60. 2 CPUs free now.
        busy = [
            running("r20", 2, 20),
            running("r30", 2, 30),
            running("r45", 1, 45),
            running("r60", 1, 60),
        ]
        big = job("big", cpu=8, mem=8000, minutes=120, submitted=NOW - 10)
        shorts = [job(f"s{i}", cpu=1, minutes=1, submitted=NOW + i) for i in range(4)]
        long_small = job("long", cpu=1, minutes=600, submitted=NOW + 10)
        measured = {"box": Res(8, 16384)}
        result = plan([big, *shorts, long_small], busy, [m], measured, NOW)
        # The big job reserves the moment the last running job should end.
        self.assertEqual(result.reservations["big"], ("box", NOW + 60 * MIN))
        # Two 1-minute jobs fill the 2 free CPUs; they end long before the reservation.
        self.assertEqual(result.starts, [("s0", "box"), ("s1", "box")])
        # The rest wait; the 600-minute job would run into the big job's reservation.
        self.assertNotIn("long", dict(result.starts))
        self.assertIn("long", result.waiting)

    def test_backfill_must_not_take_resources_the_reservation_needs(self):
        m = box()
        busy = [running("r", 6, 30)]
        big = job("big", cpu=6, minutes=60, submitted=NOW - 5)
        # 2 CPUs free now; at the reservation 8 free, big needs 6: 2 spare for long jobs.
        long_ok = job("long-ok", cpu=2, minutes=600, submitted=NOW)
        long_more = job("long-more", cpu=1, minutes=600, submitted=NOW + 1)
        result = plan([big, long_ok, long_more], busy, [m], {"box": Res(8, 16384)}, NOW)
        self.assertEqual(result.reservations["big"], ("box", NOW + 30 * MIN))
        self.assertEqual(result.starts, [("long-ok", "box")])
        self.assertIn("long-more", result.waiting)

    def test_overdue_job_is_expected_to_finish_soon(self):
        late = Job("late", Res(8, 100), 10, machine="box", started=NOW - 20 * MIN)
        self.assertEqual(expected_end(late, NOW), NOW + 60)
        stretched = Job("x", Res(1, 1), 100, machine="box", started=NOW - 101 * MIN)
        self.assertEqual(expected_end(stretched, NOW), NOW - 101 * MIN + 125 * MIN)
        result = plan([job("big", cpu=8)], [late], [box()], {"box": Res(8, 16384)}, NOW)
        self.assertEqual(result.reservations["big"], ("box", NOW + 60))

    def test_one_reservation_per_machine_later_blocked_jobs_wait(self):
        m = box()
        busy = [running("r", 8, 30)]
        result = plan(
            [job("a", cpu=4, submitted=NOW), job("b", cpu=4, submitted=NOW + 1)],
            busy,
            [m],
            {"box": Res(8, 16384)},
            NOW,
        )
        self.assertIn("a", result.reservations)
        self.assertNotIn("b", result.reservations)
        self.assertEqual(result.starts, [])


class PriorityTests(unittest.TestCase):
    def test_higher_priority_first_fifo_within_equal(self):
        m = box(cpus=2)
        jobs = [
            job("p5-old", cpu=1, priority=5, submitted=NOW - 100),
            job("p9", cpu=1, priority=9, submitted=NOW),
            job("p5-new", cpu=1, priority=5, submitted=NOW - 50),
            job("p1", cpu=1, priority=1, submitted=NOW - 1000),
        ]
        result = plan(jobs, [], [m], idle(m), NOW, aging_minutes=0)
        self.assertEqual([j for j, _ in result.starts], ["p9", "p5-old"])

    def test_aging_adds_one_per_interval_capped_at_ten(self):
        old = job("old", priority=5, submitted=NOW - 95 * MIN)
        self.assertEqual(effective_priority(old, NOW, 30), 8)
        ancient = job("ancient", priority=9, submitted=NOW - 1000 * MIN)
        self.assertEqual(effective_priority(ancient, NOW, 30), 10)
        self.assertEqual(effective_priority(old, NOW, 0), 5)

    def test_aged_low_priority_job_overtakes_newer_higher_one(self):
        m = box(cpus=1)
        waited = job("waited", priority=3, submitted=NOW - 121 * MIN)  # 3 + 4 = 7
        fresh = job("fresh", priority=6, submitted=NOW)
        result = plan([fresh, waited], [], [m], idle(m), NOW, aging_minutes=30)
        self.assertEqual(result.starts, [("waited", "box")])
        self.assertEqual(result.priority["waited"], 7)


class PlacementTests(unittest.TestCase):
    def setUp(self):
        self.local = box("local", cpus=32, mem=65536, budget=0.5, os="windows", gpus=1, vram=11264)
        self.elite = box("elite", cpus=6, mem=15360, budget=0.75)
        self.pro = box("pro", cpus=6, mem=32768, budget=0.75, os="windows")
        self.all = [self.local, self.elite, self.pro]

    def test_gpu_jobs_only_on_local(self):
        gpu = job("gpu", gpu=1, vram=8192)
        result = plan([gpu], [], self.all, idle(*self.all), NOW)
        self.assertEqual(result.starts, [("gpu", "local")])
        pinned = job("gpu-elite", gpu=1, where="elite")
        result = plan([pinned], [], self.all, idle(*self.all), NOW)
        self.assertEqual(result.starts, [])
        self.assertIn("fits no machine", result.waiting["gpu-elite"])

    def test_os_constraint(self):
        result = plan([job("lin", os="linux")], [], self.all, idle(*self.all), NOW)
        self.assertEqual(result.starts, [("lin", "elite")])
        result = plan([job("win", os="windows")], [], self.all, idle(*self.all), NOW)
        self.assertEqual(result.starts, [("win", "pro")])  # CPU work avoids the GPU machine

    def test_auto_prefers_machine_that_can_start_now(self):
        busy = [running("r", 4.5, 30, on="elite")]
        result = plan([job("x", cpu=2)], busy, self.all, idle(*self.all), NOW)
        self.assertEqual(result.starts, [("x", "pro")])

    def test_auto_reserves_on_the_machine_free_soonest(self):
        busy = [
            running("a", 16, 50, on="local"),
            running("b", 4.5, 10, on="elite"),
            running("c", 4.5, 40, on="pro"),
        ]
        result = plan([job("x", cpu=4)], busy, self.all, idle(*self.all), NOW)
        self.assertEqual(result.reservations["x"], ("elite", NOW + 10 * MIN))

    def test_where_pins_machine(self):
        result = plan([job("x", where="local")], [], self.all, idle(*self.all), NOW)
        self.assertEqual(result.starts, [("x", "local")])

    def test_budget_limits_local_to_half(self):
        result = plan([job("x", cpu=17)], [], self.all, idle(*self.all), NOW)
        self.assertIn("fits no machine", result.waiting["x"])
        self.assertEqual(result.starts, [])


class LoadGateTests(unittest.TestCase):
    def test_measured_load_blocks_start_and_reserves_now(self):
        m = box(cpus=2, mem=3800, budget=0.75)
        result = plan([job("x", cpu=0.5)], [], [m], {"box": Res(0.26, 1000)}, NOW)
        self.assertEqual(result.starts, [])
        self.assertEqual(result.reservations["x"], ("box", NOW))
        self.assertIn("measured load", result.waiting["x"])
        # A tiny job that fits the measured headroom starts.
        result = plan([job("tiny", cpu=0.1, mem=200)], [], [m], {"box": Res(0.26, 1000)}, NOW)
        self.assertEqual(result.starts, [("tiny", "box")])

    def test_busy_machine_sends_auto_job_elsewhere(self):
        small = box("small", cpus=2, mem=3800, budget=0.75)
        big = box("big", cpus=8, mem=16000, budget=0.75)
        measured = {"small": Res(0.2, 900), "big": Res(3, 8000)}
        result = plan([job("x", cpu=1)], [], [small, big], measured, NOW)
        self.assertEqual(result.starts, [("x", "big")])

    def test_unreachable_machine_starts_nothing(self):
        m = box()
        result = plan([job("x")], [], [m], {"box": None}, NOW)
        self.assertEqual(result.starts, [])
        self.assertEqual(result.waiting["x"], "machines unreachable")

    def test_started_jobs_reduce_measured_room_in_the_same_pass(self):
        m = box(cpus=8)
        result = plan(
            [job("a", cpu=2), job("b", cpu=2, submitted=NOW + 1)],
            [],
            [m],
            {"box": Res(3, 9000)},
            NOW,
        )
        self.assertEqual(result.starts, [("a", "box")])


class CeilingTests(unittest.TestCase):
    """Budget caps what queue jobs hold; the ceiling caps the machine's total use."""

    def local(self, ceiling=0.9):
        return Machine("local", "windows", 32, 65536, 1, 11264, 0.5, ceiling)

    def test_todays_busy_pc_admits_a_small_job_under_the_ceiling(self):
        # 25.6 of 32 CPUs busy with work outside the queue, no queue jobs, a 2-CPU job.
        m = self.local()
        room = {"local": Res(28.8 - 25.6, 65536 * 0.9 - 30000)}
        result = plan([job("x", cpu=2, mem=256)], [], [m], room, NOW)
        self.assertEqual(result.starts, [("x", "local")])
        # The old rule (headroom = cpus x budget - load = 16 - 25.6) admitted nothing.
        old = plan([job("x", cpu=2)], [], [m], {"local": Res(0.0, 4000)}, NOW)
        self.assertEqual(old.starts, [])

    def test_load_above_the_ceiling_blocks_and_names_the_machine(self):
        m = self.local(ceiling=0.85)  # 27.2: 25.6 + 2 does not fit
        room = {"local": Res(27.2 - 25.6, 20000)}
        result = plan([job("x", cpu=2)], [], [m], room, NOW)
        self.assertEqual(result.starts, [])
        self.assertEqual(result.busy, {"x": "local"})
        self.assertEqual(result.reservations["x"], ("local", NOW))

    def test_running_reservations_count_against_the_ceiling(self):
        m = self.local()
        # 18 CPUs of outside load leaves 10.8 under the ceiling; 10 are reserved already.
        result = plan(
            [job("x", cpu=2)],
            [running("r", 10, 30, on="local")],
            [m],
            {"local": Res(10.8, 30000)},
            NOW,
        )
        self.assertEqual(result.starts, [])
        self.assertIn("x", result.busy)

    def test_budget_still_caps_queue_jobs_on_an_idle_machine(self):
        m = self.local()
        result = plan(
            [job("x", cpu=2)],
            [running("r", 15, 30, on="local")],
            [m],
            {"local": Res(28.8, 50000)},
            NOW,
        )
        self.assertEqual(result.starts, [])
        self.assertEqual(result.waiting["x"], "waiting for budget to free up")
        self.assertNotIn("x", result.busy)

    def test_memory_ceiling(self):
        m = self.local()
        result = plan([job("x", cpu=1, mem=8000)], [], [m], {"local": Res(20, 5000)}, NOW)
        self.assertEqual(result.starts, [])
        self.assertIn("x", result.busy)


class PinnedHintTests(unittest.TestCase):
    def test_pinned_job_says_which_machine_could_start_it_now(self):
        elite = box("elite", cpus=6, budget=0.75)
        pro = box("pro", cpus=6, budget=0.75, os="windows")
        room = {"elite": Res(0.5, 9000), "pro": Res(4.5, 20000)}
        result = plan([job("x", cpu=2, where="elite")], [], [elite, pro], room, NOW)
        self.assertEqual(result.starts, [])
        self.assertEqual(
            result.hints["x"],
            "pinned to elite; pro could start it now (resubmit with --where auto)",
        )

    def test_no_hint_when_no_other_machine_fits(self):
        elite = box("elite", cpus=6, budget=0.75)
        pro = box("pro", cpus=6, budget=0.75, os="windows")
        room = {"elite": Res(0.5, 9000), "pro": Res(1, 20000)}
        result = plan([job("x", cpu=2, where="elite")], [], [elite, pro], room, NOW)
        self.assertEqual(result.hints, {})
        # A machine that lacks one of the job's needs is not offered either.
        room["pro"] = Res(4.5, 20000)
        pinned = job("y", cpu=2, where="elite", needs=("uv",))
        caps = {"pro": frozenset(), "elite": frozenset({"uv"})}
        result = plan([pinned], [], [elite, pro], room, NOW, capabilities=caps)
        self.assertEqual(result.hints, {})


if __name__ == "__main__":
    unittest.main()
