from ai_sessions.jobqueue import dispatcher, store


def test_a_status_read_during_start_does_not_mark_the_job_lost():
    job = store.Job("j", "command", 1.0, state="starting", machine="local")
    dispatcher.apply_status(job, {"state": "lost", "reason": "no job folder on this machine"})
    assert job.state == "starting" and not job.ended and not job.reason
    job.state = "running"
    dispatcher.apply_status(job, {"state": "lost", "reason": "no job folder on this machine"})
    assert job.state == "lost"
