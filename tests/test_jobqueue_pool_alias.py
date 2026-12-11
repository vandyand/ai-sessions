from ai_sessions.jobqueue import colab_provider, scheduler


def test_colab_pool_has_an_alias_that_pins_it_alone():
    a = colab_provider.machine("colab", {"max_concurrent": 2})
    b = colab_provider.machine("colab-b", {"max_concurrent": 2})
    assert a.alias == "colab-a" and b.alias == ""
    # --where colab: any Colab pool
    assert scheduler.where_matches("colab", a) and scheduler.where_matches("colab", b)
    # --where colab-a: only the pool named colab
    assert scheduler.where_matches("colab-a", a)
    assert not scheduler.where_matches("colab-a", b)
    # --where colab-b: only that pool
    assert scheduler.where_matches("colab-b", b) and not scheduler.where_matches("colab-b", a)
    assert scheduler.pinned_to("colab-a", a)
