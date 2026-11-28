"""utils.reply_digest and job_status's summary-first result view."""

import json
import threading
import time

import pytest

from utils import reply_digest as rd

pytestmark = pytest.mark.unit


def _sync_result(n=1420):
    """Shape of a sync_schematic_to_board result: one entry per pad-net change."""
    return {
        "success": True,
        "message": f"Synced {n} pad nets",
        "boardPath": None,
        "padNetChanges": [
            {"ref": f"U{i // 20}", "pad": str(i % 20), "from": "", "to": f"NET_{i}"}
            for i in range(n)
        ],
        "added": [f"R{i}" for i in range(3)],
        "nested": {"warnings": [f"w{i}" for i in range(25)], "ok": True},
    }


def test_digest_value_cuts_lists_and_records_paths():
    short, cut = rd.digest_value(_sync_result(), limit=5)
    assert len(short["padNetChanges"]) == 5 and cut["padNetChanges"] == 1420
    assert cut["nested.warnings"] == 25
    assert short["added"] == ["R0", "R1", "R2"] and "added" not in cut
    long_text, _ = rd.digest_value({"log": "x" * 5000})
    assert long_text["log"].endswith("(5000 chars)")
    wide, cut = rd.digest_value({f"k{i}": i for i in range(100)})
    assert len(wide) == rd.MAX_DICT_KEYS and cut["."] == 100


def test_digest_reply_writes_big_results_to_project_reports(tmp_path):
    pro = tmp_path / "demo.kicad_pro"
    pro.write_text("{}")
    result = _sync_result()
    short = rd.digest_reply(result, {}, name="job-sync", hints=[{"projectPath": str(pro)}])
    assert short["success"] is True and short["message"] == result["message"]
    assert short["truncatedLists"]["padNetChanges"] == 1420
    path = short["fullResultFile"]
    assert path.startswith(str(tmp_path / ".mcp-reports"))
    assert json.loads(open(path, encoding="utf-8").read())["padNetChanges"][-1]["to"] == "NET_1419"
    assert rd.json_size(short) < 3000
    # detail full of a big result: still the digest plus the file (too large to inline)
    full = rd.digest_reply(result, {"detail": "full"}, hints=[str(pro)])
    assert "fullResultFile" in full


def test_digest_reply_leaves_small_results_alone(tmp_path):
    small = {"success": True, "items": list(range(5))}
    assert rd.digest_reply(small, {}) is small
    medium = {"success": True, "items": list(range(50))}
    assert rd.digest_reply(medium, {"detail": "full"}) is medium
    cut = rd.digest_reply(medium, {"limit": 3})
    assert cut["items"] == [0, 1, 2] and cut["truncatedLists"] == {"items": 50}
    assert "fullResultFile" not in cut  # small enough: nothing written


def test_report_falls_back_to_user_dir(tmp_path, monkeypatch):
    monkeypatch.setattr(rd, "_user_report_dir", lambda: tmp_path / "user-reports")
    path = rd.write_report({"a": 1}, "no project here")
    assert path.startswith(str(tmp_path / "user-reports")) and path.endswith(".json")
    assert rd.find_project_dir({"boardPath": str(tmp_path / "missing" / "b.kicad_pcb")}) is None


def test_job_status_summarises_finished_job_results(tmp_path, monkeypatch):
    import commands.job_commands as jc

    from utils import jobs as jobs_mod

    pro = tmp_path / "p.kicad_pro"
    pro.write_text("{}")
    mgr = jobs_mod.JobManager()
    monkeypatch.setattr(jc, "JOBS", mgr)
    job = mgr.start("sync", lambda ctx: _sync_result(), params={"projectPath": str(pro)})
    deadline = time.time() + 5
    while job.state != "succeeded" and time.time() < deadline:
        threading.Event().wait(0.05)
    cmds = jc.JobCommands()
    st = cmds.job_status({"jobId": job.id, "logLines": 0})
    assert st["success"] and st["state"] == "succeeded"
    assert "params" not in st  # inputs are not echoed in the default view
    res = st["result"]
    assert len(res["padNetChanges"]) == 10
    assert res["truncatedLists"]["padNetChanges"] == 1420
    assert res["fullResultFile"].startswith(str(tmp_path / ".mcp-reports"))
    assert len(json.dumps(st)) < 4000
    more = cmds.job_status({"jobId": job.id, "limit": 2})
    assert len(more["result"]["padNetChanges"]) == 2
    full = cmds.job_status({"jobId": job.id, "detail": "full"})
    assert full["params"] == {"projectPath": str(pro)}
