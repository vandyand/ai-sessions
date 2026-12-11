from ai_sessions.jobqueue import colab_provider as c


def test_overlap_is_per_pool_and_time():
    book = {
        "a": {"pool": "colab-b", "started": 100, "ended": 200},
        "b": {"pool": "colab-b", "started": 150, "ended": None},  # still running
        "c": {"pool": "colab", "started": 100, "ended": 300},  # other pool
        "d": {"pool": "colab-b", "started": 10, "ended": 90},  # ended before a began
    }
    assert c.overlapped(book, "a", now=210)
    assert not c.overlapped(book, "c", now=310)
    assert not c.overlapped(book, "d", now=95)


def test_cost_prefers_actual_then_estimate_then_expected():
    assert c.cost_of({"actual": 0.06, "estimate": 0.1, "expected": 0.2, "ended": 1}) == 0.06
    assert c.cost_of({"actual": None, "estimate": 0.03, "expected": 0.2, "ended": 1}) == 0.03
    assert c.cost_of({"actual": None, "expected": 0.2, "ended": 1}) == 0.2
    assert c.cost_of({"actual": None, "estimate": 0.03, "expected": 0.2}) == 0.0
