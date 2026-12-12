import subprocess
import sys
import time
from unittest.mock import Mock

import pytest

from ai_sessions.jobqueue import dispatcher, remote


def test_returns_output_and_code():
    r = remote.bounded_run([sys.executable, "-c", "import sys; print(sys.stdin.read()); sys.exit(3)"],
                           input=b"hi", timeout=30)  # fmt: skip
    assert r.returncode == 3 and r.stdout.strip() == b"hi"


def test_a_hung_child_is_ended_within_the_bound():
    start = time.time()
    with pytest.raises(subprocess.TimeoutExpired):
        remote.bounded_run([sys.executable, "-c", "import time; time.sleep(60)"], timeout=1)
    assert time.time() - start < 20


@pytest.mark.skipif(sys.platform != "win32", reason="synchronous stdin writes in Windows Popen")
def test_timeout_includes_writing_to_a_nonreading_child():
    start = time.monotonic()
    with pytest.raises(subprocess.TimeoutExpired):
        remote.bounded_run(
            [sys.executable, "-c", "import time; time.sleep(15)"],
            input=b"x" * (1024 * 1024),
            timeout=0.25,
        )
    assert time.monotonic() - start < 10


def test_timed_out_pro_probe_leaves_other_machines_available(monkeypatch):
    pro = Mock(local=False, paid=False)
    local = Mock(local=True, paid=False)
    local_sample = {"cpu": 1, "mem_mb": 512}
    free = dispatcher.scheduler.Res(1, 512)

    def probe(host, operation, payload, timeout):
        assert operation == "probe"
        if host is pro:
            assert timeout == dispatcher.SSH_PROBE_TIMEOUT
            raise remote.RemoteError("pro: timed out")
        assert timeout == 60
        return local_sample

    monkeypatch.setattr(dispatcher, "headroom", Mock(return_value=free))
    measured, probes = dispatcher.measure({"pro": pro, "local": local}, call=probe)
    assert measured == {"pro": None, "local": free}
    assert probes == {"pro": {"error": "pro: timed out"}, "local": local_sample}
