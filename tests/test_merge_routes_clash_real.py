"""Real-pcbnew tests for merge_routes' clash check (MCP_ISSUES #88): copper copied back from
an older board copy must clear the copper the board holds now.

Requires KICAD_USE_REAL_PCBNEW=1::

    KICAD_USE_REAL_PCBNEW=1 python -m pytest tests/test_merge_routes_clash_real.py
"""

import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent / "python"))
sys.path.insert(0, str(Path(__file__).parent))

pytestmark = [pytest.mark.integration, pytest.mark.real_pcbnew]


@pytest.fixture(autouse=True)
def require_real_pcbnew() -> None:
    if os.environ.get("KICAD_USE_REAL_PCBNEW") != "1":
        pytest.skip("requires KICAD_USE_REAL_PCBNEW=1")


from test_board_repair_real import (  # noqa: E402
    _repair,
    _track,
    _uuid,
    _via,
    board,  # noqa: F401  (fixture)
    pcbnew,  # noqa: F401  (fixture)
)

REGION = {"x1": 15, "y1": 1, "x2": 30, "y2": 9}
# merge_routes replaces every item in the region; a nets filter (#88: merge_routes(MCLK,
# HP_DRP)) leaves the other nets' newer copper in place, which the copies must clear.


@pytest.fixture
def clash_setup(pcbnew, board, tmp_path):  # noqa: F811
    """The board has an old B track in the region; the source routed B differently, and
    since the source was saved the board got an A track crossing that new B route, plus a
    +3V3 track 0.1 mm beside its via."""
    old_b = _track(pcbnew, board, "B", (20, 3), (24, 3))
    pcbnew.SaveBoard(board.GetFileName(), board)
    src = pcbnew.LoadBoard(board.GetFileName())
    for t in list(src.GetTracks()):
        if _uuid(t) == _uuid(old_b):
            src.Delete(t)
    new_b = _track(pcbnew, src, "B", (18, 6), (27, 6))
    new_v = _via(pcbnew, src, "B", (27, 6))
    src_path = tmp_path / "older.kicad_pcb"
    pcbnew.SaveBoard(str(src_path), src)
    # added on the board after the source was saved
    cross = _track(pcbnew, board, "A", (22, 2), (22, 8))
    beside = _track(pcbnew, board, "+3V3", (26, 6.5), (29, 6.5))  # via gap 0.1 mm
    return {
        "src": str(src_path),
        "old_b": _uuid(old_b),
        "new_b": _uuid(new_b),
        "new_v": _uuid(new_v),
        "cross": _uuid(cross),
        "beside": _uuid(beside),
    }


def _uuids(board):
    return {_uuid(t) for t in board.GetTracks()}


def test_find_clashes_names_shorts_and_clearance(pcbnew, board, clash_setup):  # noqa: F811
    from commands.merge_routes import find_clashes

    src = pcbnew.LoadBoard(clash_setup["src"])
    copies = [
        t for t in src.GetTracks() if _uuid(t) in (clash_setup["new_b"], clash_setup["new_v"])
    ]
    staying = list(board.GetTracks())
    found = {c["uuid"]: c for c in find_clashes(board, copies, staying)}
    track_c = found[clash_setup["new_b"]]
    assert track_c["short"] is True and track_c["gapMm"] < 0
    assert "[A]" in track_c["with"] and track_c["at"] == pytest.approx([22, 6], abs=0.2)
    via_c = found[clash_setup["new_v"]]
    assert via_c["short"] is False and "[+3V3]" in via_c["with"]
    assert 0 < via_c["gapMm"] < via_c["requiredMm"]


def test_merge_routes_skips_clashing_nets_by_default(pcbnew, board, clash_setup):  # noqa: F811
    cmd = _repair(board)
    dry = cmd.merge_routes(
        {"fromBoard": clash_setup["src"], "region": REGION, "nets": ["B"], "dryRun": True}
    )
    assert dry["success"] and dry["clashes"]["count"] == 2, dry
    assert dry["clashes"]["shorts"] == 1 and dry["clashes"]["skippedNets"] == ["B"]
    assert clash_setup["old_b"] in _uuids(board)
    res = cmd.merge_routes({"fromBoard": clash_setup["src"], "region": REGION, "nets": ["B"]})
    assert res["success"], res
    assert res["clashes"]["skippedNets"] == ["B"]
    now = _uuids(board)
    # B keeps its board copper; its clashing source route is not copied; A and +3V3 stay
    assert clash_setup["old_b"] in now and clash_setup["new_b"] not in now
    assert clash_setup["cross"] in now and clash_setup["beside"] in now


def test_merge_routes_refuse_changes_nothing(pcbnew, board, clash_setup):  # noqa: F811
    cmd = _repair(board)
    before = _uuids(board)
    dry = cmd.merge_routes(
        {
            "fromBoard": clash_setup["src"],
            "region": REGION,
            "nets": ["B"],
            "onClash": "refuse",
            "dryRun": True,
        }
    )
    assert dry["success"] and dry["wouldRefuse"] is True
    res = cmd.merge_routes(
        {"fromBoard": clash_setup["src"], "region": REGION, "nets": ["B"], "onClash": "refuse"}
    )
    assert res["success"] is False and res["clashes"]["count"] == 2, res
    assert _uuids(board) == before


def test_merge_routes_report_merges_and_lists(pcbnew, board, clash_setup):  # noqa: F811
    res = _repair(board).merge_routes(
        {"fromBoard": clash_setup["src"], "region": REGION, "nets": ["B"], "onClash": "report"}
    )
    assert res["success"] and res["clashes"]["count"] == 2, res
    assert "skippedNets" not in res["clashes"]
    now = _uuids(board)
    assert clash_setup["new_b"] in now and clash_setup["old_b"] not in now


def test_merge_routes_without_clashes_reports_zero(pcbnew, board, tmp_path):  # noqa: F811
    pcbnew.SaveBoard(board.GetFileName(), board)
    src = pcbnew.LoadBoard(board.GetFileName())
    _track(pcbnew, src, "B", (18, 6), (27, 6))
    path = tmp_path / "clean.kicad_pcb"
    pcbnew.SaveBoard(str(path), src)
    res = _repair(board).merge_routes({"fromBoard": str(path), "region": REGION, "nets": ["B"]})
    assert res["success"] and res["clashes"]["count"] == 0 and res["added"]["count"] == 1, res
    assert (
        _repair(board).merge_routes(
            {"fromBoard": str(path), "region": REGION, "nets": ["B"], "onClash": "bogus"}
        )["success"]
        is False
    )
