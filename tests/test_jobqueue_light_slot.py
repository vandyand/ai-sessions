from ai_sessions.jobqueue.scheduler import LIGHT_SLOTS, Job, Machine, Res, plan

NOW = 1_000_000.0


def box():
    return Machine("local", "windows", 32, 65536, 0, 0, 0.9)


def job(id, cpu, minutes=60, submitted=NOW, mem=256):
    return Job(id, Res(cpu, mem), minutes, 5, submitted)


def test_controllers_start_past_measured_cpu_load_and_a_reservation():
    m = box()
    big = job("heavy", 20, submitted=NOW - 10)  # waits for load and reserves the machine
    ctl = [job(f"ctl{i}", 0.5, submitted=NOW + i) for i in range(LIGHT_SLOTS + 2)]
    busy = {"local": Res(0.0, 30000)}  # CPU over the ceiling, memory free
    result = plan([big, *ctl], [], [m], busy, NOW)
    started = [jid for jid, _ in result.starts]
    assert "heavy" not in started
    assert started == [f"ctl{i}" for i in range(LIGHT_SLOTS)]


def test_controllers_still_need_memory_and_running_ones_count():
    m = box()
    running = [
        Job(f"r{i}", Res(0.5, 256), 60, 5, NOW, machine="local", started=NOW)
        for i in range(LIGHT_SLOTS)
    ]
    result = plan([job("ctl", 0.5)], running, [m], {"local": Res(0.0, 30000)}, NOW)
    assert result.starts == []
    result = plan([job("ctl", 0.5, mem=4096)], [], [m], {"local": Res(0.0, 1000)}, NOW)
    assert result.starts == []


def test_one_cpu_jobs_still_wait_for_load():
    m = box()
    result = plan([job("one", 1)], [], [m], {"local": Res(0.0, 30000)}, NOW)
    assert result.starts == []


def test_small_controller_uses_memory_actually_free():
    m = box()
    reserved_full = {"local": Res(0.0, 0.0)}  # reservations fill the memory room
    result = plan(
        [job("ctl", 0.5, mem=1024)], [], [m], reserved_full, NOW, free_now={"local": 3000}
    )
    assert result.starts == [("ctl", "local")]
    # too little really free, or a bigger reservation: waits
    result = plan([job("ctl", 0.5, mem=1024)], [], [m], reserved_full, NOW, free_now={"local": 500})
    assert result.starts == []
    result = plan(
        [job("big", 0.5, mem=2048)], [], [m], reserved_full, NOW, free_now={"local": 9000}
    )
    assert result.starts == []
    # each start takes from what is free
    two = [job("a", 0.5, mem=1024), job("b", 0.5, mem=1024, submitted=NOW + 1)]
    result = plan(two, [], [m], reserved_full, NOW, free_now={"local": 1500})
    assert result.starts == [("a", "local")]
