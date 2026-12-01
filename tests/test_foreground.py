"""utils/foreground: the symbol warm-up yields while commands and jobs run."""

import threading
import time

from utils import foreground


def test_busy_nests_and_wait_until_idle_blocks():
    assert not foreground.is_busy()
    with foreground.busy():
        with foreground.busy():
            assert foreground.is_busy()
        assert foreground.is_busy()
        assert foreground.wait_until_idle(max_wait=0.1) is False
    assert not foreground.is_busy()
    assert foreground.wait_until_idle(max_wait=0.1) is True


def test_waiter_resumes_when_work_ends():
    resumed = threading.Event()

    def waiter():
        foreground.wait_until_idle(poll=0.01)
        resumed.set()

    with foreground.busy():
        t = threading.Thread(target=waiter, daemon=True)
        t.start()
        time.sleep(0.1)
        assert not resumed.is_set()
    t.join(2)
    assert resumed.is_set()


def test_job_runner_marks_busy():
    from utils.jobs import JobManager

    seen = []
    mgr = JobManager()
    job = mgr.start("t", lambda ctx: seen.append(foreground.is_busy()) or {"success": True})
    mgr.wait(job.id, 5)
    assert seen == [True]
    assert not foreground.is_busy()
