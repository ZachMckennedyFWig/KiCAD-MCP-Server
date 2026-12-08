"""design_audit (wishlist #30): stages, FAIL vs WARN by stage, baselines, crash isolation,
the report. The tools it calls are canned replies of a fake interface (no pcbnew, no kicad-cli)."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "python"))

from commands import design_audit as da  # noqa: E402
from utils import mcp_project_settings  # noqa: E402

pytestmark = pytest.mark.unit

CLEAN = {
    "run_erc": {"success": True, "counts": {"by_severity": {"error": 0, "warning": 0}, "by_type": {}}},
    "project_status": {"success": True, "parity": {"ok": True, "missingOnBoard": [], "missingInSchematic": []}},
    "check_placement_clearance": {"success": True, "summary": {"text_overlap": 1891}, "violations": []},
    "check_courtyard_overlaps": {"success": True, "overlaps": [], "boundary_violations": [{"ref": "J1"}]},
    "check_mechanical": {"success": True, "violationsCount": 0, "message": "4 rules pass"},
    "audit_escapes": {"success": True, "boxed": 0, "shortSides": []},
    "check_crystal": {"success": True, "counts": {"checked": 1, "flagged": 0, "crossed": 0}},
    "check_decap_orientation": {"success": True, "counts": {"swapped": 0}},
    "check_support_proximity": {"success": True, "tooFarCount": 0},
    "run_drc": {"success": True, "summary": {"total": 0, "realOpens": 0, "crossesBoards": 8}, "violations": []},
    "audit_copper_geometry": {"success": True, "counts": {"freeEnds": 0, "duplicates": 0}},
    "check_current": {"success": True, "summary": {"paths": 3, "flagged": 0}, "settings": {"deltaT": 10}},
    "route_audit": {"success": True, "underWidth": {"segments": 0}, "viaInPad": {"otherNet": 0, "drillInside": 0}},
    "check_standards": {"success": False, "message": "No standards profile found"},
    "check_3d_models": {"success": True, "counts": {"ok": 10, "missing": 0, "none": 2}},
    "order_check": {"success": True, "ready": True, "conditions": []},
}


class FakeIface:
    def __init__(self, board_path, replies=None):
        self.path = str(board_path)
        self.replies = dict(CLEAN, **(replies or {}))
        self.calls = []
        self.board = None

    def _current_board_path(self):
        return self.path

    def handle_command(self, name, params):
        self.calls.append((name, dict(params)))
        r = self.replies[name]
        if isinstance(r, Exception):
            raise r
        return r


@pytest.fixture
def board(tmp_path):
    b = tmp_path / "x.kicad_pcb"
    b.write_text("(kicad_pcb (version 20241229))\n", encoding="utf-8")
    (tmp_path / "x.kicad_pro").write_text("{}", encoding="utf-8")
    (tmp_path / "x.kicad_sch").write_text("(kicad_sch)", encoding="utf-8")
    (tmp_path / "power_paths.json").write_text("[]", encoding="utf-8")
    return b


def _run(board, replies=None, **params):
    iface = FakeIface(board, replies)
    res = da.DesignAudit(iface).design_audit(dict({"boardPath": str(board)}, **params))
    return res, iface, {c["id"]: c for c in res.get("checks") or []}


def test_list_names_every_check_with_its_lesson(board):
    res, _, _ = _run(board, list=True)
    ids = [c["id"] for c in res["checks"]]
    assert ids == [c.id for c in da.CHECKS] and len(set(ids)) == len(ids)
    assert all(c["lesson"] and c["from"] in da.STAGES for c in res["checks"])


def test_clean_board_passes_and_stages_pick_their_checks(board):
    res, iface, by = _run(board, stage="placement")
    assert res["verdict"] == "PASS", res["message"]
    assert "escapes" in by and "drc" not in by and "order" not in by
    assert "run_drc" not in [c[0] for c in iface.calls]
    res, iface, by = _run(board, stage="order")
    assert res["verdict"] == "PASS", res["message"]
    assert "escapes" not in by and {"drc", "copper", "panel", "order"} <= set(by)
    assert by["standards"]["status"] == "SKIP"  # no profile is not a failure
    assert by["opens"]["line"].endswith("(8 between board outlines, by design)")
    assert [c[0] for c in iface.calls].count("run_drc") == 1  # drc and opens share one run


def test_text_overlaps_are_not_body_conflicts_but_keepouts_are(board):
    _, _, by = _run(board, stage="placement")
    assert by["bodies"]["status"] == "PASS"
    bad = {"check_placement_clearance": {"success": True, "summary": {"text_overlap": 5, "keepout_violation": 1},
                                         "violations": [{"type": "keepout_violation", "a": "U6", "b": "TP4"}]}}
    _, _, by = _run(board, bad, stage="placement")
    assert by["bodies"]["status"] == "FAIL" and by["bodies"]["top"] == ["keepout_violation U6/TP4"]


def test_a_finding_warns_before_its_fail_stage_and_fails_from_it(board):
    tiny = {"audit_escapes": {"success": True, "boxed": 3, "shortSides": []}}
    _, _, by = _run(board, tiny, stage="placement")
    assert by["escapes"]["status"] == "WARN" and "why" in by["escapes"]
    _, _, by = _run(board, tiny, stage="routing")
    assert by["escapes"]["status"] == "FAIL"


def test_baseline_accepts_reviewed_counts_and_fails_a_rise(board):
    debris = {"audit_copper_geometry": {"success": True, "counts": {"duplicates": 1, "freeEnds": 0}}}
    res, _, by = _run(board, debris, stage="routing")
    assert by["copper"]["status"] == "WARN" and "no baseline" in by["copper"]["line"]
    res, _, by = _run(board, debris, stage="routing", setBaseline=True)
    assert "copper" in res["baselineRecorded"] and "parity" not in res["baselineRecorded"]
    _, _, by = _run(board, debris, stage="routing")
    assert by["copper"]["status"] == "PASS" and "accepted" in by["copper"]["line"]
    more = {"audit_copper_geometry": {"success": True, "counts": {"duplicates": 1, "freeEnds": 4}}}
    res, _, by = _run(board, more, stage="routing")
    assert by["copper"]["status"] == "FAIL" and "freeEnds 4 > 0" in by["copper"]["line"]
    assert res["verdict"] == "FAIL"


def test_a_crashing_tool_is_an_error_not_the_end_of_the_audit(board):
    res, _, by = _run(board, {"check_crystal": RuntimeError("boom")}, stage="placement")
    assert by["crystal"]["status"] == "ERROR" and "boom" in by["crystal"]["line"]
    assert by["erc"]["status"] == "PASS"
    assert res["verdict"] == "INCOMPLETE"


def test_saved_params_reach_the_tool(board):
    _run(board, stage="routing", checks=["current"], params={"current": {"deltaT": 20}}, persistParams=True)
    _, iface, _ = _run(board, stage="routing", checks=["current"])
    name, p = iface.calls[-1]
    assert name == "check_current" and p["deltaT"] == 20 and p["pathsFile"].endswith("power_paths.json")


def test_panel_missing_rules_and_stale_panel(board, monkeypatch):
    panel = board.parent / "panel" / "p.kicad_pcb"
    panel.parent.mkdir()
    panel.write_text("(kicad_pcb)", encoding="utf-8")
    _, _, by = _run(board, stage="preorder", checks=["rules_files", "panel"], panelPath="panel/p.kicad_pcb")
    assert by["rules_files"]["status"] == "FAIL" and "p.kicad_pcb: no .kicad_pro" in by["rules_files"]["line"]
    import commands.panelize as panelize

    monkeypatch.setattr(panelize, "panel_staleness", lambda p: {"stale": True, "lines": ["x.kicad_pcb changed"]})
    _, _, by = _run(board, stage="preorder", checks=["panel"])  # panelPath was saved
    assert by["panel"]["status"] == "FAIL" and "x.kicad_pcb changed" in by["panel"]["line"]


def test_quick_skips_slow_checks_and_unknown_ids_are_refused(board):
    _, iface, by = _run(board, stage="routing", quick=True)
    assert by["drc"]["status"] == "SKIP" and "run_drc" not in [c[0] for c in iface.calls]
    res, _, _ = _run(board, checks=["nope"])
    assert not res["success"] and "nope" in res["message"]
    assert not _run(board, stage="later")[0]["success"]


def test_report_and_last_run_are_written(board):
    res, _, _ = _run(board, {"run_erc": {"success": True, "counts": {"by_severity": {"error": 2, "warning": 0},
                                                                       "by_type": {"pin_not_connected": 2}}}},
                     stage="placement", reportPath="build/audit.md")
    text = Path(res["reportPath"]).read_text(encoding="utf-8")
    assert "| FAIL | erc |" in text and "Why this check exists" in text
    last = mcp_project_settings.load(str(board))[da.SETTINGS_KEY]["last"]
    assert last["verdict"] == "FAIL" and last["stage"] == "placement"
