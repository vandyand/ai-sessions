import subprocess
import sys
import time

import pytest

from ai_sessions.jobqueue import remote


def test_returns_output_and_code():
    r = remote.bounded_run([sys.executable, "-c", "import sys; print(sys.stdin.read()); sys.exit(3)"],
                           input=b"hi", timeout=30)  # fmt: skip
    assert r.returncode == 3 and r.stdout.strip() == b"hi"


def test_a_hung_child_is_ended_within_the_bound():
    start = time.time()
    with pytest.raises(subprocess.TimeoutExpired):
        remote.bounded_run([sys.executable, "-c", "import time; time.sleep(60)"], timeout=1)
    assert time.time() - start < 20
