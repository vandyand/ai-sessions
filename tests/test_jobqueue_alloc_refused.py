import time
from types import SimpleNamespace

from ai_sessions.jobqueue import colab_provider, dispatcher, store


def hosts():
    def host(name):
        return SimpleNamespace(name=name, spec=SimpleNamespace(group="colab", alias=""))

    return {"colab": host("colab"), "colab-b": host("colab-b")}


def test_refusal_message_counts_as_an_allocation_failure():
    text = (
        "[colab] Allocation refused (precondition failed). This can mean too many active sessions"
    )
    assert colab_provider.allocation_failure(text)


def test_every_pool_refused_waits_then_tries_all_again():
    job = store.Job("j", "command", 1.0, state="running", machine="colab-b", avoid=["colab"])
    before = time.time()
    assert dispatcher.retry_allocation(job, hosts(), {"retry": "allocation", "reason": "refused"})
    assert job.state == "queued" and job.avoid == []
    assert job.retry_after >= before + dispatcher.ALLOC_BACKOFF - 1
    assert "every pool refused" in job.waiting
    job.alloc_retries = dispatcher.ALLOC_RETRIES
    job.state, job.machine = "running", "colab"
    assert not dispatcher.retry_allocation(job, hosts(), {"retry": "allocation"})
