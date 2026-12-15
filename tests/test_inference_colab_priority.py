from ai_sessions.jobqueue.scheduler import Gate, Job, Machine, Res, plan


def pool(name="colab"):
    return Machine(
        name,
        "linux",
        96,
        600000,
        12,
        50000,
        paid=True,
        group="colab",
        currency="units",
        max_jobs=12,
        max_rate=3,
    )


def decide(waiting, running=(), observed=0.0, rates=None, balance=500.0):
    m = pool()
    jobs = [*waiting, *running]
    return plan(
        list(waiting),
        list(running),
        [m],
        {"colab": m.usable},
        1000,
        gates={"colab": Gate(balance, "floor", "units", observed)},
        costs={"colab": {j.id: 1 for j in jobs}},
        rates={"colab": rates or {j.id: 2 for j in jobs}},
    )


def job(id, project, **kw):
    return Job(id, Res(1, 1024, 1, 1000), 10, where="colab", project=project, **kw)


def test_inference_exceeds_old_rate_but_not_approved_per_account_rate():
    running = [job("running", "sc2", machine="colab")]
    waiting = [job("good", "inference"), job("exceeds", "inference")]
    r = decide(waiting, running, observed=26, rates={"running": 2, "good": 2, "exceeds": 3})
    assert r.starts == [("good", "colab")]
    assert "exceeds" in r.waiting


def test_sc2_waits_for_inference_even_if_it_has_higher_priority():
    r = decide([job("sc2", "sc2", priority=10), job("inference", "inference", priority=1)])
    assert ("inference", "colab") in r.starts and not any(j == "sc2" for j, _ in r.starts)
    assert "inference" in r.waiting["sc2"].lower()


def test_inference_waits_if_account_rate_unknown_or_floor_insufficient():
    assert not decide([job("i", "inference")], observed=None).starts
    assert not decide([job("i", "inference")], balance=0).starts


def test_inference_can_go_past_ordinary_max_concurrent():
    running = [job(f"r{i}", "inference", machine="colab") for i in range(12)]
    rates = {j.id: 0.1 for j in running}
    rates["next"] = 0.1
    assert decide([job("next", "inference")], running, rates=rates).starts == [("next", "colab")]


def test_unknown_running_rate_and_over_30_first_job_fail_closed():
    running = [job("other", "sc2", machine="colab")]
    assert not decide([job("i", "inference")], running, rates={"i": 2}).starts
    assert not decide([job("i", "inference")], rates={"i": 31}).starts


def test_inference_keeps_project_cap():
    from ai_sessions.jobqueue.scheduler import cap_key

    m = pool()
    i = job("i", "inference")
    result = plan(
        [i],
        [],
        [m],
        {"colab": m.usable},
        1000,
        gates={"colab": Gate(500, "floor", "units", 0)},
        costs={"colab": {"i": 2}},
        rates={"colab": {"i": 1}},
        caps={cap_key(m, "inference"): Gate(1, "project cap", "units")},
    )
    assert not result.starts
    assert "project cap" in result.waiting["i"]


def test_dispatcher_prices_colab_even_without_old_per_pool_limit(monkeypatch):
    from types import SimpleNamespace

    from ai_sessions.jobqueue import dispatcher

    host = SimpleNamespace(paid=True, kind="colab", spec=SimpleNamespace(max_rate=0), entry={})
    provider = SimpleNamespace(job_estimate=lambda entry, item: (None, {"hourly": 2.0}))
    monkeypatch.setattr(dispatcher.providers, "module", lambda _: provider)
    waiting = [SimpleNamespace(id="inference-job")]
    assert dispatcher.paid_rates({"colab": host}, waiting, []) == {"colab": {"inference-job": 2.0}}
