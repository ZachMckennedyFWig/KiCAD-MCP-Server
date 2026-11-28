"""notifyFile: a worker job writes a completion file when it ends (utils/jobs.py).

A client could only learn that a job finished by calling job_status again and again
(each call waits at most 20 s, so a 20-minute route cost ~60 tool calls). With notifyFile
the job writes a small JSON file, atomically and with LF line endings, that a shell
watcher can block on.
"""

import json
import os
import sys
import threading
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent / "python"))

from utils.call_options import run_with_call_options  # noqa: E402
from utils.jobs import JOBS  # noqa: E402

from utils import notify_file  # noqa: E402


def _read(path: Path) -> dict:
    raw = path.read_bytes()
    assert b"\r\n" not in raw  # LF on every OS
    return json.loads(raw.decode("utf-8"))


@pytest.mark.unit
def test_validate_notify_path(tmp_path):
    good = tmp_path / "done.json"
    assert notify_file.validate_notify_path(str(good)) == (os.path.normpath(str(good)), None)
    assert notify_file.validate_notify_path("relative/done.json")[1].startswith(
        "notifyFile must be an absolute path"
    )
    missing = tmp_path / "nope" / "done.json"
    assert "folder does not exist" in notify_file.validate_notify_path(str(missing))[1]
    assert "names a folder" in notify_file.validate_notify_path(str(tmp_path))[1]
    assert notify_file.validate_notify_path("")[1]
    assert notify_file.validate_notify_path(42)[1]


@pytest.mark.unit
def test_job_writes_notify_file_when_it_succeeds(tmp_path):
    gate = threading.Event()

    def work(ctx):
        ctx.progress(0.5, "half way")
        gate.wait(5)
        return {"success": True, "message": "routed 12 nets", "routed": 12}

    target = tmp_path / "route.done.json"
    job = JOBS.start("notify_test", work, apply_fn=lambda job, params: {"success": True})
    JOBS.set_notify_file(job.id, str(target))
    assert not target.exists()  # still running
    assert job.snapshot()["notifyFile"] == str(target)
    gate.set()
    JOBS.wait(job.id, timeout=5)
    data = _read(target)
    assert data["jobId"] == job.id
    assert data["tool"] == "notify_test"
    assert data["state"] == "succeeded"
    assert data["message"] == "routed 12 nets"
    assert data["result"]["routed"] == 12
    assert isinstance(data["elapsedSeconds"], float)
    assert data["finishedAt"]
    assert "job_apply" in data["next"]
    assert job.snapshot()["notified"] is True
    # No temporary files are left behind.
    assert sorted(p.name for p in tmp_path.iterdir()) == ["route.done.json"]


@pytest.mark.unit
def test_failed_and_cancelled_jobs_notify_too(tmp_path):
    failed = JOBS.start("notify_test", lambda ctx: {"success": False, "message": "no java"})
    JOBS.wait(failed.id, timeout=5)
    # Attached after the job ended: written at once.
    JOBS.set_notify_file(failed.id, str(tmp_path / "failed.json"))
    data = _read(tmp_path / "failed.json")
    assert data["state"] == "failed"
    assert data["error"] == "no java"
    assert "job_status" in data["next"]

    started = threading.Event()

    def slow(ctx):
        started.set()
        while not ctx.cancelled:
            ctx.progress()
            threading.Event().wait(0.02)
        return {"success": True}

    job = JOBS.start("notify_test", slow)
    JOBS.set_notify_file(job.id, str(tmp_path / "cancelled.json"))
    started.wait(5)
    JOBS.cancel(job.id)
    JOBS.wait(job.id, timeout=5)
    assert _read(tmp_path / "cancelled.json")["state"] == "cancelled"


@pytest.mark.unit
def test_large_result_goes_to_a_result_file(tmp_path):
    big = {"success": True, "message": "ok", "rows": ["x" * 50] * 200}
    job = JOBS.start("notify_test", lambda ctx: big)
    JOBS.wait(job.id, timeout=5)
    JOBS.set_notify_file(job.id, str(tmp_path / "big.json"))
    data = _read(tmp_path / "big.json")
    assert "result" not in data
    assert data["resultFile"] == str(tmp_path / "big.result.json")
    assert _read(tmp_path / "big.result.json")["rows"] == big["rows"]


class _Iface:
    board = None
    _last_auto_save_status = None


@pytest.mark.unit
def test_dispatcher_attaches_notify_file_to_an_async_reply(tmp_path):
    seen = {}

    def run(params):
        seen.update(params)
        job = JOBS.start("notify_test", lambda ctx: {"success": True, "message": "done"})
        JOBS.wait(job.id, timeout=5)
        return {"success": True, "async": True, "jobId": job.id}

    target = tmp_path / "n.json"
    out = run_with_call_options(
        _Iface(), "route_nets", {"async": True, "notifyFile": str(target)}, run
    )
    assert "notifyFile" not in seen  # the handler never sees it
    assert out["notifyFile"] == str(target)
    assert _read(target)["state"] == "succeeded"


@pytest.mark.unit
def test_dispatcher_ignores_notify_file_for_a_foreground_reply(tmp_path):
    target = tmp_path / "n.json"
    out = run_with_call_options(
        _Iface(), "route_nets", {"notifyFile": str(target)}, lambda p: {"success": True}
    )
    assert out == {"success": True}
    assert not target.exists()


@pytest.mark.unit
def test_dispatcher_rejects_a_bad_notify_file_before_running(tmp_path):
    ran = []
    out = run_with_call_options(
        _Iface(),
        "autoroute",
        {"async": True, "notifyFile": "done.json"},
        lambda p: ran.append(p) or {"success": True},
    )
    assert out["success"] is False
    assert "invalid notifyFile" in out["message"]
    assert "absolute" in out["errorDetails"]
    assert ran == []
