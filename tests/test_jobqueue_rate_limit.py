from ai_sessions.jobqueue import colab_provider
from ai_sessions.jobqueue.scheduler import Gate, Job, Res, plan

ENTRY = {
    "kind": "colab",
    "gpu_types": {"T4": 1.8, "A100": 15.0},
    "cpu_units_hour": 0.25,
    "max_concurrent": 12,
    "max_units_hour": 3,
    "max_minutes": 720,
}


def _job(job_id, gpu=0, **kw):
    return Job(job_id, Res(1, 1024, gpu, 4096 if gpu else 0), 10, where="colab-b", **kw)


def _plan(jobs, rates, running=()):
    machine = colab_provider.machine("colab-b", ENTRY)
    return plan(
        jobs,
        list(running),
        [machine],
        {"colab-b": Res(64, 262144)},
        1000.0,
        gates={"colab-b": Gate(500.0, "balance")},
        costs={"colab-b": {j.id: 0.1 for j in [*jobs, *running]}},
        rates={"colab-b": rates},
    )


def test_many_cheap_cpu_jobs_fit_under_the_hourly_limit():
    jobs = [_job(f"c{i}") for i in range(14)]
    result = _plan(jobs, {j.id: 0.25 for j in jobs})
    assert len(result.starts) == 12  # 12 x 0.25 = 3.0/hour, also max_concurrent 12
    held = [j.id for j in jobs if j.id not in dict(result.starts)]
    assert len(held) == 2
    assert any("max_concurrent 12" in result.waiting[h] for h in held)


def test_gpu_jobs_are_held_to_the_hourly_limit_with_a_reason():
    jobs = [_job("t1", gpu=1), _job("t2", gpu=1)]
    result = _plan(jobs, {"t1": 1.8, "t2": 1.8})
    assert [s[0] for s in result.starts] == ["t1"]
    assert "3 units/hour" in result.waiting["t2"]


def test_a_lone_expensive_job_may_start_on_an_idle_account():
    result = _plan([_job("a100", gpu=1)], {"a100": 15.0})
    assert result.starts == [("a100", "colab-b")]


def test_running_jobs_count_against_the_limit():
    running = Job("r", Res(1, 1024, 1, 4096), 10, where="colab-b", machine="colab-b", started=900.0)
    result = _plan([_job("c")], {"r": 2.9, "c": 0.25}, running=[running])
    assert result.starts == []
    assert "units/hour" in result.waiting["c"]
