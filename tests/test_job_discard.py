"""job_discard / job_cancel of a finished job (MCP_ISSUES #122) and the job start note (#86)."""

import sys
import threading
import time
from pathlib import Path

PYTHON_DIR = Path(__file__).parent.parent / "python"
sys.path.insert(0, str(PYTHON_DIR))

from commands.job_commands import JobCommands  # noqa: E402
from utils.jobs import JobManager  # noqa: E402


def _wait_state(mgr, job_id, states, timeout=5.0):
    end = time.time() + timeout
    while time.time() < end:
        if mgr.get(job_id).state in states:
            return
        time.sleep(0.01)
    raise AssertionError(f"job never reached {states}")


def _finished_job_with_apply_step(mgr):
    cleaned = []
    job = mgr.start(
        "autoroute",
        lambda ctx: {"success": True, "board": "x"},
        apply_fn=lambda job, params: {"success": True},
        cleanup_fn=lambda job: cleaned.append(job.id),
    )
    _wait_state(mgr, job.id, ("succeeded",))
    return job, cleaned


def test_job_discard_drops_a_finished_unapplied_result(monkeypatch):
    mgr = JobManager()
    monkeypatch.setattr("commands.job_commands.JOBS", mgr)
    monkeypatch.setattr("utils.jobs.JOBS", mgr)
    job, cleaned = _finished_job_with_apply_step(mgr)
    from utils.worker_health import _job_summaries

    blocking = _job_summaries()
    assert blocking and blocking[0]["notApplied"] and blocking[0]["discardWith"] == "job_discard"

    res = JobCommands().job_discard({"jobId": job.id})
    assert res["success"] and res["discarded"]
    assert cleaned == [job.id]
    assert _job_summaries() == []  # restart_worker no longer waits for it
    snap = job.snapshot()
    assert snap["discarded"] is True and "applyStep" not in snap and "result" not in snap
    applied = mgr.apply(job.id, {})
    assert applied["success"] is False and "discarded" in applied["message"]


def test_job_cancel_on_a_finished_unapplied_job_discards_it(monkeypatch):
    mgr = JobManager()
    monkeypatch.setattr("commands.job_commands.JOBS", mgr)
    job, _ = _finished_job_with_apply_step(mgr)
    res = JobCommands().job_cancel({"jobId": job.id})
    assert res["success"] and res.get("discarded") is True
    assert "discarded" in res["message"]


def test_job_discard_cancels_a_running_job(monkeypatch):
    mgr = JobManager()
    monkeypatch.setattr("commands.job_commands.JOBS", mgr)
    gate = threading.Event()

    def work(ctx):
        while not ctx.cancelled:
            time.sleep(0.01)
        ctx.check_cancelled()

    job = mgr.start("demo", work, apply_fn=lambda job, params: {"success": True})
    res = JobCommands().job_discard({"jobId": job.id})
    gate.set()
    assert res["success"] and "cancelled and discarded" in res["message"]
    assert mgr.get(job.id).state == "cancelled"


def test_job_discard_refuses_an_applied_job(monkeypatch):
    mgr = JobManager()
    monkeypatch.setattr("commands.job_commands.JOBS", mgr)
    job, _ = _finished_job_with_apply_step(mgr)
    assert mgr.apply(job.id, {})["success"]
    res = JobCommands().job_discard({"jobId": job.id})
    assert res["success"] is False and "already applied" in res["message"]
    assert JobCommands().job_discard({"jobId": "nope"})["success"] is False


def test_job_start_note_is_the_first_log_line():
    mgr = JobManager()
    mgr.set_start_note(lambda kind, params: f"board X.kicad_pcb | rules for {kind}")
    job = mgr.start("complete_opens", lambda ctx: ctx.log("window 1") or {"success": True})
    _wait_state(mgr, job.id, ("succeeded",))
    snap = job.snapshot()
    assert snap["logTail"][0] == "board X.kicad_pcb | rules for complete_opens"
    assert snap["rules"].startswith("board X")


def test_a_failing_start_note_never_stops_the_job():
    mgr = JobManager()

    def boom(kind, params):
        raise RuntimeError("no board")

    mgr.set_start_note(boom)
    job = mgr.start("demo", lambda ctx: {"success": True})
    _wait_state(mgr, job.id, ("succeeded",))
    assert "rules" not in job.snapshot()
