"""route_board end to end with real KiCad, Freerouting and pool workers (spec 3.6).

Requires KICAD_USE_REAL_PCBNEW=1 (and, for the global stage, Java plus a fast Freerouting
build)::

    KICAD_USE_REAL_PCBNEW=1 python -m pytest tests/test_route_board_real.py
"""

import json
import os
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

PYTHON_DIR = Path(__file__).parent.parent / "python"
sys.path.insert(0, str(PYTHON_DIR))
sys.path.insert(0, str(Path(__file__).parent))

pytestmark = [pytest.mark.integration, pytest.mark.real_pcbnew, pytest.mark.slow]


@pytest.fixture(autouse=True)
def require_real_pcbnew() -> None:
    if os.environ.get("KICAD_USE_REAL_PCBNEW") != "1":
        pytest.skip("requires KICAD_USE_REAL_PCBNEW=1")


@pytest.fixture
def pcbnew():
    import pcbnew as real

    return real


def _iface(path):
    from kicad_interface import KiCADInterface

    with patch("kicad_interface.USE_IPC_BACKEND", False):
        iface = KiCADInterface()
    opened = iface.handle_command("open_board", {"boardPath": str(path)})
    assert opened.get("success"), opened
    return iface


def _wait(job_id, timeout=1800):
    from utils.jobs import JOBS

    job = JOBS.wait(job_id, timeout=timeout)
    snap = job.snapshot(log_lines=60)
    assert snap["state"] == "succeeded", json.dumps(snap, default=str)[:4000]
    return snap


def _lines(path):
    with open(path, encoding="utf-8") as fh:
        return [json.loads(x) for x in fh if x.strip()]


def test_skip_global_finishes_the_open_board(pcbnew, tmp_path):
    """No Freerouting: the targeted stage (A* per open net) closes the unrouted board on a
    pool worker, every stage is logged, and job_apply writes the finished board."""
    import test_routing_workflows_real as rw

    board, path = rw._build(pcbnew, tmp_path)
    iface = _iface(path)
    started = iface.handle_command(
        "route_board",
        {
            "skipGlobal": True,
            "finish": ["slivers", "targeted", "completeOpens", "widen", "powerFinish"],
            "workDir": str(tmp_path / "run"),
        },
    )
    assert started["success"] and started["async"], started
    assert "globalJobId" not in started
    snap = _wait(started["jobId"], timeout=900)
    res = snap["result"]
    stages = {r["stage"]: r for r in res["stages"]}
    start = next(c for c in res["candidates"] if c["label"] == "current")["start"]
    assert start["realOpens"] >= 2, res
    assert stages["targeted"]["kept"] is True, res
    assert res["final"]["realOpens"] == 0 and res["final"]["drcErrorCount"] == 0, res
    if "complete_opens" not in started["plan"][2]["tool"] or "skip" in started["plan"][2]:
        assert stages["completeOpens"].get("skipped"), stages
    log = _lines(res["logFile"])
    assert [x["stage"] for x in log][:3] == ["global", "start", "slivers"]
    assert log[-1]["stage"] == "result"
    states = Path(res["states"]) / "current"
    assert (states / "00_start.kicad_pcb").is_file()
    assert any(p.name.endswith("_targeted.kicad_pcb") for p in states.iterdir())
    # the open board is untouched until job_apply
    assert len([t for t in pcbnew.LoadBoard(str(path)).GetTracks()]) == 0
    applied = iface.handle_command("job_apply", {"jobId": started["jobId"]})
    assert applied["success"], applied
    tracks = list(pcbnew.LoadBoard(str(path)).GetTracks())
    assert tracks and len(list(iface.board.GetTracks())) == len(tracks)


def test_global_route_then_finish_top_two(pcbnew, tmp_path):
    """Stage B with two short real Freerouting attempts, both finished side by side."""
    import test_autoroute_quality_real as aqr
    import test_routing_workflows_real as rw

    jar = aqr._jar()
    board, path = rw._build(pcbnew, tmp_path, wall=(2, 24))
    iface = _iface(path)
    started = iface.handle_command(
        "route_board",
        {
            "budgetGlobal": 60,
            "attempts": 2,
            "finishTopK": 2,
            "finish": ["slivers", "targeted", "widen", "viaInPad"],
            "stages": {"global": {"freeroutingJar": jar}},
            "workDir": str(tmp_path / "run"),
        },
    )
    assert started["success"] and started["globalJobId"], started
    snap = _wait(started["jobId"], timeout=1800)
    res = snap["result"]
    assert len(res["global"]["attempts"]) == 2
    labels = [c["label"] for c in res["candidates"]]
    if labels == ["cand1"]:
        # MCP_ISSUES #80: two identical global attempts are finished once, and the reply says so
        assert any("duplicate" in n for n in res.get("notes", [])), res
    else:
        assert labels == ["cand1", "cand2"], res
    assert all(c.get("final") and c["final"]["realOpens"] is not None for c in res["candidates"])
    assert res["best"] in labels
    best = min(
        res["candidates"],
        key=lambda c: (c["final"]["realOpens"], c["final"]["drcErrorCount"]),
    )
    assert res["final"]["realOpens"] == best["final"]["realOpens"]
    for key in ("realOpens", "drcErrorCount", "vias", "trackMm", "underWidthMm", "viaInPad"):
        assert key in res["final"], res["final"]
    assert "trackPerLayer" in res["final"] and "underWidth" in res["final"]
    log = _lines(res["logFile"])
    cands = {x.get("candidate") for x in log if x.get("candidate")}
    assert cands == set(labels)
    assert log[0]["stage"] == "global" and log[-1]["stage"] == "result"
    applied = iface.handle_command("job_apply", {"jobId": started["jobId"]})
    assert applied["success"], applied
    assert list(pcbnew.LoadBoard(str(path)).GetTracks())


@pytest.mark.parametrize("grace", [None, 0.0], ids=["between-stages", "killed"])
def test_cancel_with_a_real_worker_keeps_the_best_and_leaves_no_process(
    pcbnew, tmp_path, monkeypatch, grace
):
    """job_cancel during a real candidate: it stops between stages (or is killed after the
    grace period); the best board so far stays applicable and the worker process is gone."""
    import time

    import test_routing_workflows_real as rw
    from commands import route_board as rb
    from utils import worker_pool as wp
    from utils.jobs import JOBS
    from utils.process_tree import pid_alive

    if grace is not None:
        monkeypatch.setattr(rb, "CANCEL_GRACE_SEC", grace)
    futures = []
    submit = wp.WorkerPool.submit

    def record(self, job):
        futures.append(submit(self, job))
        return futures[-1]

    monkeypatch.setattr(wp.WorkerPool, "submit", record)
    _board, path = rw._build(pcbnew, tmp_path)
    iface = _iface(path)
    started = iface.handle_command(
        "route_board",
        {
            "skipGlobal": True,
            "finish": ["targeted"] + ["powerFinish"],
            "workDir": str(tmp_path / "run"),
        },
    )
    assert started["success"], started
    best = tmp_path / "run" / "candidates" / "current" / "t.final.kicad_pcb"
    deadline = time.time() + 120
    while not best.is_file():
        assert time.time() < deadline, "the candidate never saved its start board"
        time.sleep(0.05)
    JOBS.cancel(started["jobId"])
    snap = _wait(started["jobId"], timeout=300)
    assert snap["result"]["stoppedEarly"] == "cancelled", snap["result"]
    res = futures[0].result(timeout=0)
    pids = [p for p in (res.pid, res.process_pid) if p]
    assert pids
    end = time.time() + 15
    while any(pid_alive(p) for p in pids):
        assert time.time() < end, f"worker still running: {pids}"
        time.sleep(0.2)
    assert not os.path.isdir(res.work_dir)
    applied = iface.handle_command("job_apply", {"jobId": started["jobId"]})
    assert applied["success"], applied
    assert pcbnew.LoadBoard(str(path)) is not None
