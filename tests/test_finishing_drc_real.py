"""Real-pcbnew tests of the DRC-checked finishing tools: widen_tracks {toClassWidth}
(spec 3.1), fix_via_in_pad {mode: 'nudge'} (spec 3.2, MCP_ISSUES #66/#73), repair_slivers
(spec 3.8, MCP_ISSUES #74), and the exact rounded-rect geometry of the via-in-pad detector.

DRC is stubbed (``utils.drc_delta.board_violations``) except in the repair_slivers end-to-end
test, which runs kicad-cli. Needs shapely, so run it with the server's venv Python::

    KICAD_USE_REAL_PCBNEW=1 .venv/Scripts/python.exe -m pytest tests/test_finishing_drc_real.py
"""

import json
import math
import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent / "python"))

pytestmark = [pytest.mark.integration, pytest.mark.real_pcbnew]


@pytest.fixture(autouse=True)
def require_real_pcbnew() -> None:
    if os.environ.get("KICAD_USE_REAL_PCBNEW") != "1":
        pytest.skip("requires KICAD_USE_REAL_PCBNEW=1")


@pytest.fixture
def pcbnew():
    import pcbnew as real

    return real


PRO = {
    "board": {"design_settings": {"rules": {"min_hole_clearance": 0.25}}},
    "net_settings": {
        "classes": [
            {
                "name": "Default",
                "clearance": 0.15,
                "track_width": 0.15,
                "via_diameter": 0.45,
                "via_drill": 0.2,
                "priority": 2147483647,
            },
            {
                "name": "PWR",
                "clearance": 0.15,
                "track_width": 0.2,
                "via_diameter": 0.5,
                "via_drill": 0.25,
                "priority": 0,
            },
        ],
        "netclass_patterns": [{"netclass": "PWR", "pattern": "\\+3V3"}],
    },
}


def _lib(name: str) -> Path:
    for base in [
        os.environ.get("KICAD10_FOOTPRINT_DIR") or "",
        r"C:\Program Files\KiCad\10.0\share\kicad\footprints",
        "/usr/share/kicad/footprints",
        "/Applications/KiCad/KiCad.app/Contents/SharedSupport/footprints",
    ]:
        if base and (Path(base) / f"{name}.pretty").is_dir():
            return Path(base) / f"{name}.pretty"
    pytest.skip(f"KiCad footprint library {name} not found")


def _v(pcbnew, x, y):
    return pcbnew.VECTOR2I(pcbnew.FromMM(x), pcbnew.FromMM(y))


def _xy(pcbnew, vec):
    return (pcbnew.ToMM(vec.x), pcbnew.ToMM(vec.y))


def _uuid(item):
    return item.m_Uuid.AsString()


def _track(pcbnew, board, net, a, b, layer, width=0.15):
    t = pcbnew.PCB_TRACK(board)
    t.SetStart(_v(pcbnew, *a))
    t.SetEnd(_v(pcbnew, *b))
    t.SetWidth(pcbnew.FromMM(width))
    t.SetLayer(layer)
    t.SetNet(board.FindNet(net))
    board.Add(t)
    return t


def _via(pcbnew, board, net, at, size=0.45, drill=0.2, locked=False):
    v = pcbnew.PCB_VIA(board)
    v.SetPosition(_v(pcbnew, *at))
    try:
        v.SetWidth(pcbnew.FromMM(size))
    except TypeError:
        v.SetWidth(pcbnew.F_Cu, pcbnew.FromMM(size))
    v.SetDrill(pcbnew.FromMM(drill))
    v.SetNet(board.FindNet(net))
    v.SetLocked(locked)
    board.Add(v)
    return v


def _pad(board, ref, num):
    return [p for p in board.FindFootprintByReference(ref).Pads() if p.GetNumber() == num][0]


def _tracks(board):
    return {_uuid(t): t for t in board.GetTracks()}


@pytest.fixture
def board(pcbnew, tmp_path):
    """40 x 30 mm, 2 layers, saved with a project (PWR class: +3V3, 0.2 mm).

    R1 (0805, F.Cu) at (10, 10): 1 = +3V3, 2 = SIG.  R2 (0805, B.Cu) at (30, 10): 1 = SIG,
    2 = OTHER.  R3 (0805, F.Cu) at (10, 22): 1 = USB_DP, 2 = OTHER.
    """
    from utils.footprint_swap import load_library_footprint

    b = pcbnew.BOARD()
    for a, c in [((0, 0), (40, 0)), ((40, 0), (40, 30)), ((40, 30), (0, 30)), ((0, 30), (0, 0))]:
        seg = pcbnew.PCB_SHAPE(b)
        seg.SetShape(pcbnew.SHAPE_T_SEGMENT)
        seg.SetStart(_v(pcbnew, *a))
        seg.SetEnd(_v(pcbnew, *c))
        seg.SetLayer(pcbnew.Edge_Cuts)
        seg.SetWidth(pcbnew.FromMM(0.1))
        b.Add(seg)
    nets = {}
    for name in ("+3V3", "SIG", "OTHER", "USB_DP"):
        nets[name] = pcbnew.NETINFO_ITEM(b, name)
        b.Add(nets[name])
    res = str(_lib("Resistor_SMD"))
    for ref, x, y, flip, n1, n2 in [
        ("R1", 10, 10, False, "+3V3", "SIG"),
        ("R2", 30, 10, True, "SIG", "OTHER"),
        ("R3", 10, 22, False, "USB_DP", "OTHER"),
    ]:
        fp = load_library_footprint(res, "R_0805_2012Metric")
        fp.SetReference(ref)
        fp.SetFPID(pcbnew.LIB_ID("Resistor_SMD", "R_0805_2012Metric"))
        fp.SetPosition(_v(pcbnew, x, y))
        b.Add(fp)
        if flip:
            fp.Flip(fp.GetPosition(), pcbnew.FLIP_DIRECTION_LEFT_RIGHT)
        for pad in fp.Pads():
            pad.SetNet(nets[n1] if pad.GetNumber() == "1" else nets[n2])
    path = tmp_path / "t.kicad_pcb"
    (tmp_path / "t.kicad_pro").write_text(json.dumps(PRO), encoding="utf-8")
    pcbnew.SaveBoard(str(path), b, True)
    return pcbnew.LoadBoard(str(path))


class FakeDrc:
    """Stand-in for drc_delta.board_violations: returns the queued violation lists in turn
    (the last one repeats)."""

    def __init__(self, *results):
        self.results = list(results) or [[]]
        self.calls = 0

    def __call__(self, board, board_path=None, timeout=900):
        r = self.results[min(self.calls, len(self.results) - 1)]
        self.calls += 1
        return (r(board) if callable(r) else r), {"zonesRefilled": True}


def _err(typ, uuids, msg=""):
    return {"type": typ, "severity": "error", "message": msg,
            "items": [{"uuid": u} for u in uuids]}  # fmt: skip


def _unconnected(pcbnew, board):
    board.BuildConnectivity()
    return board.GetConnectivity().GetUnconnectedCount(True)


# ---------------------------------------------------------------- via_in_pad geometry


def test_via_near_a_roundrect_corner_is_not_flagged(pcbnew, board):
    """The detector used the rounded rectangle's bounding box: a via beside the rounded
    corner was reported as touching the pad (60 false positives on a lab board)."""
    from utils import via_in_pad as vip

    pad = _pad(board, "R1", "2")
    assert pad.GetShape(pcbnew.F_Cu) == pcbnew.PAD_SHAPE_ROUNDRECT
    bb = pad.GetBoundingBox()
    right, top = pcbnew.ToMM(bb.GetRight()), pcbnew.ToMM(bb.GetTop())
    rr = pcbnew.ToMM(pad.GetRoundRectCornerRadius(pcbnew.F_Cu))
    assert rr > 0.1
    cx, cy = right - rr, top + rr  # centre of the corner arc
    d = rr + 0.225 + 0.03  # 0.03 mm clear of the real copper
    at = (cx + d / math.sqrt(2), cy - d / math.sqrt(2))
    assert math.hypot(at[0] - right, at[1] - top) < 0.225  # inside the bounding box's reach
    v = _via(pcbnew, board, "SIG", at)
    c = v.GetPosition()
    assert not pad.HitTest(c, pcbnew.FromMM(0.225) - 1000)  # KiCad agrees: no overlap
    scan = vip.scan_board(board, pcbnew=pcbnew)
    assert [h for h in scan["hits"] if h["via"] == _uuid(v)] == []
    # and a via that does overlap the flat edge still counts
    v2 = _via(pcbnew, board, "SIG", (right + 0.2, (top + pcbnew.ToMM(bb.GetBottom())) / 2))
    hits = [h for h in vip.scan_board(board, pcbnew=pcbnew)["hits"] if h["via"] == _uuid(v2)]
    assert hits and hits[0]["class"] == "touching"


# ---------------------------------------------------------------- nudge


def _nudge_setup(pcbnew, board):
    """SIG: R1.2 (F.Cu) -> via in the pad -> B.Cu -> via at (20, 20) -> F.Cu -> via in R2.1
    (a B.Cu pad) -> B.Cu pad."""
    r1 = pcbnew.ToMM(_pad(board, "R1", "2").GetPosition().x), 10.0
    r2 = pcbnew.ToMM(_pad(board, "R2", "1").GetPosition().x), 10.0
    v1 = _via(pcbnew, board, "SIG", r1)
    v2 = _via(pcbnew, board, "SIG", r2)
    _via(pcbnew, board, "SIG", (20, 20))
    _track(pcbnew, board, "SIG", r1, (20, 20), pcbnew.B_Cu)
    _track(pcbnew, board, "SIG", (20, 20), r2, pcbnew.F_Cu)
    return v1, v2, r1, r2


def test_nudge_moves_vias_out_of_f_and_b_pads_with_stubs(pcbnew, board, monkeypatch):
    from commands.via_in_pad import ViaInPadCommands
    from utils import drc_delta
    from utils import via_in_pad as vip

    v1, v2, r1, r2 = _nudge_setup(pcbnew, board)
    u1, u2 = _uuid(v1), _uuid(v2)
    unc0 = _unconnected(pcbnew, board)
    n_tracks = len(list(board.GetTracks()))
    fake = FakeDrc([])
    monkeypatch.setattr(drc_delta, "board_violations", fake)
    res = ViaInPadCommands(lambda: board).fix_via_in_pad({"mode": "nudge"})
    assert res["success"], res
    assert res["counts"]["nudged"] == 2 and res["counts"]["reverted"] == 0
    assert res["viaInPad"] == {"before": 2, "after": 0}
    assert res["needsPofv"]["count"] == 0 and "fabNote" not in res["needsPofv"]
    assert res["keepRule"]["kept"] and fake.calls == 2
    live = _tracks(board)
    assert u1 in live and u2 in live  # moved in place: UUIDs kept
    for u, old in ((u1, r1), (u2, r2)):
        new = _xy(pcbnew, live[u].GetPosition())
        assert 0.3 < math.hypot(new[0] - old[0], new[1] - old[1]) < 2.0
    assert len(list(board.GetTracks())) == n_tracks + 4  # a pad-layer and a far-layer stub each
    stubs_b = [
        t for t in board.GetTracks()
        if t.GetClass() == "PCB_TRACK" and t.GetLayer() == pcbnew.B_Cu
        and _xy(pcbnew, t.GetStart()) == pytest.approx(r2, abs=1e-4)
    ]  # fmt: skip
    assert stubs_b, "the B.Cu pad gets its stub on B.Cu"
    assert _unconnected(pcbnew, board) == unc0
    scan = vip.scan_board(board, pcbnew=pcbnew)
    assert not [h for h in scan["hits"] if h["sameNet"]]


def test_nudge_puts_back_a_move_named_in_a_new_drc_error(pcbnew, board, monkeypatch):
    from commands.via_in_pad import ViaInPadCommands
    from utils import drc_delta

    v1, v2, r1, _r2 = _nudge_setup(pcbnew, board)
    u1 = _uuid(v1)
    n_tracks = len(list(board.GetTracks()))
    fake = FakeDrc([], [_err("hole_clearance", [u1, "x"])], [])
    monkeypatch.setattr(drc_delta, "board_violations", fake)
    res = ViaInPadCommands(lambda: board).fix_via_in_pad({"mode": "nudge"})
    assert res["counts"]["nudged"] == 1 and res["counts"]["reverted"] == 1, res
    assert res["reverted"][0]["reason"].startswith("hole_clearance")
    assert fake.calls == 3  # before, after, verify
    live = _tracks(board)
    assert _xy(pcbnew, live[u1].GetPosition()) == pytest.approx(r1, abs=1e-4)
    assert len(list(board.GetTracks())) == n_tracks + 2  # only v2's stubs remain
    assert res["needsPofv"]["count"] == 1 and "POFV" in res["needsPofv"]["fabNote"]["option"]


def test_nudge_reverts_moves_near_a_new_open_and_skips_high_speed(pcbnew, board, monkeypatch):
    from commands.via_in_pad import ViaInPadCommands
    from utils import drc_delta

    v1, v2, r1, _r2 = _nudge_setup(pcbnew, board)
    usb = _via(pcbnew, board, "USB_DP", _xy(pcbnew, _pad(board, "R3", "1").GetPosition()))
    locked = _via(pcbnew, board, "OTHER", _xy(pcbnew, _pad(board, "R3", "2").GetPosition()),
                  locked=True)  # fmt: skip
    opened = {"type": "unconnected_items", "severity": "error", "category": "unconnected_items",
              "items": [{"uuid": "p1", "pos": {"x": r1[0] + 0.5, "y": r1[1]}},
                        {"uuid": "p2", "pos": {"x": 25, "y": 25}}]}  # fmt: skip
    fake = FakeDrc([], [opened], [])
    monkeypatch.setattr(drc_delta, "board_violations", fake)
    res = ViaInPadCommands(lambda: board).fix_via_in_pad({"mode": "nudge"})
    assert res["counts"]["skipped"] == 2
    assert set(res["skippedBy"]) == {"highSpeed", "locked (keepLocked)"}
    assert res["counts"]["reverted"] == 1 and res["reverted"][0]["reason"].startswith("newOpen")
    assert _xy(pcbnew, _tracks(board)[_uuid(v1)].GetPosition()) == pytest.approx(r1, abs=1e-4)
    assert _uuid(usb) in _tracks(board) and _uuid(locked) in _tracks(board)


def test_nudge_dry_run_plans_without_drc_or_changes(pcbnew, board, monkeypatch):
    from commands.via_in_pad import ViaInPadCommands
    from utils import drc_delta

    v1, _v2, r1, _r2 = _nudge_setup(pcbnew, board)
    n_tracks = len(list(board.GetTracks()))
    monkeypatch.setattr(drc_delta, "board_violations", lambda *a, **k: pytest.fail("no DRC"))
    res = ViaInPadCommands(lambda: board).fix_via_in_pad({"mode": "nudge", "dryRun": True})
    assert res["dryRun"] and res["counts"]["planned"] == 2 and res["_skipAutoSave"]
    assert len(list(board.GetTracks())) == n_tracks
    assert _xy(pcbnew, v1.GetPosition()) == pytest.approx(r1, abs=1e-4)


# ---------------------------------------------------------------- widen_tracks {toClassWidth}


def _widen_setup(pcbnew, board):
    t1 = _track(pcbnew, board, "+3V3", (5, 20), (15, 20), pcbnew.F_Cu)
    t2 = _track(pcbnew, board, "+3V3", (5, 26), (15, 26), pcbnew.F_Cu)
    neck = _track(pcbnew, board, "+3V3", (15, 26), (15.4, 26), pcbnew.F_Cu)
    sig = _track(pcbnew, board, "SIG", (20, 26), (30, 26), pcbnew.F_Cu)  # Default class
    return t1, t2, neck, sig


def _width(pcbnew, board, item):
    return round(pcbnew.ToMM(_tracks(board)[_uuid(item)].GetWidth()), 4)


def test_widen_to_class_width_reverts_drc_named_and_retries_at_75(pcbnew, board, monkeypatch):
    from commands.board_repair import RepairCommands
    from utils import drc_delta

    t1, t2, neck, sig = _widen_setup(pcbnew, board)
    u1 = _uuid(t1)
    fake = FakeDrc(
        [], [_err("clearance", [u1, "other"], "Clearance violation (clearance 0.15 mm; actual 0.14 mm)")], []
    )  # fmt: skip
    monkeypatch.setattr(drc_delta, "board_violations", fake)
    res = RepairCommands(lambda: board).widen_tracks({"toClassWidth": True})
    assert res["success"], res
    assert res["powerClasses"] == ["PWR"]
    assert res["widenedByFactor"] == {"1.0": 1, "0.75": 1}
    assert res["counts"]["candidates"] == 2 and res["counts"]["widened"] == 2
    assert res["reverted"][0]["uuid"] == u1[:8] and res["reverted"][0]["reason"].startswith(
        "clearance"
    )
    assert res["underWidth"]["before"] == 20.0 and res["underWidth"]["after"] == 10.0
    assert res["keepRule"]["kept"] and res["drc"]["runs"] == 4
    assert _width(pcbnew, board, t2) == 0.2
    assert _width(pcbnew, board, t1) == 0.185  # 0.15 + 0.75 x 0.05, down to the 5 um step
    assert _width(pcbnew, board, neck) == 0.15  # shorter than minLen: a pad neck-down
    assert _width(pcbnew, board, sig) == 0.15  # not a power class


def test_widen_to_class_width_reverts_all_when_drc_rises(pcbnew, board, monkeypatch):
    from commands.board_repair import RepairCommands
    from utils import drc_delta

    t1, t2, _neck, _sig = _widen_setup(pcbnew, board)
    fake = FakeDrc([], [_err("solder_mask_bridge", ["a", "b"])])
    monkeypatch.setattr(drc_delta, "board_violations", fake)
    res = RepairCommands(lambda: board).widen_tracks({"toClassWidth": True})
    assert res["keepRule"]["kept"] is False and "DRC errors rose" in res["keepRule"]["reason"]
    assert res["counts"]["widened"] == 0 and res.get("_skipAutoSave")
    assert _width(pcbnew, board, t1) == 0.15 and _width(pcbnew, board, t2) == 0.15


def test_widen_class_mode_dry_run_and_validation(pcbnew, board, monkeypatch):
    from commands.board_repair import RepairCommands
    from utils import drc_delta

    _widen_setup(pcbnew, board)
    monkeypatch.setattr(drc_delta, "board_violations", lambda *a, **k: pytest.fail("no DRC"))
    rc = RepairCommands(lambda: board)
    res = rc.widen_tracks({"toClassWidth": True, "dryRun": True})
    assert res["dryRun"] and res["counts"]["planned"] == 2
    assert {r["newWidth"] for r in res["planned"]} == {0.2}
    bad = rc.widen_tracks({"toClassWidth": True, "classes": ["NOPE"]})
    assert bad["success"] is False and "unknown net class" in bad["errorDetails"]
    assert rc.widen_tracks({"targetWidth": 0.3})["success"] is False  # nets still required


# ---------------------------------------------------------------- repair_slivers


def _sliver_setup(pcbnew, board, gap=0.148):
    """An OTHER track running above R1.2's flat top edge, ``gap`` mm from its copper."""
    pad = _pad(board, "R1", "2")
    bb = pad.GetBoundingBox()
    cx = pcbnew.ToMM(pad.GetPosition().x)
    top = pcbnew.ToMM(bb.GetTop())
    y = top - gap - 0.075
    return pad, _track(pcbnew, board, "OTHER", (cx - 3, y), (cx + 3, y), pcbnew.F_Cu), y


def test_repair_slivers_dry_run_plans_a_segment_move(pcbnew, board, monkeypatch):
    pytest.importorskip("shapely")
    from commands.board_repair import RepairCommands
    from utils import drc_delta

    pad, t, y = _sliver_setup(pcbnew, board)
    msg = "Clearance violation (netclass 'Default' clearance 0.1500 mm; actual 0.1480 mm)"
    fake = FakeDrc([_err("clearance", [_uuid(pad), _uuid(t)], msg)])
    monkeypatch.setattr(drc_delta, "board_violations", fake)
    res = RepairCommands(lambda: board).repair_slivers({"dryRun": True})
    assert res["counts"] == {"slivers": 1, "fixed": 1, "failed": 0, "unfixable": 0}, res
    assert res["fixed"][0]["method"] == "segment" and res["fixed"][0]["moveMm"] == 0.007
    assert fake.calls == 1 and res["_skipAutoSave"]
    assert pcbnew.ToMM(t.GetStart().y) == pytest.approx(y, abs=1e-6)  # put back


def test_repair_slivers_fixes_a_real_drc_sliver(pcbnew, board):
    pytest.importorskip("shapely")
    from commands.board_repair import RepairCommands
    from utils.kicad_cli import resolve_kicad_cli

    if not resolve_kicad_cli():
        pytest.skip("kicad-cli not found")
    pad, t, y = _sliver_setup(pcbnew, board)
    res = RepairCommands(lambda: board).repair_slivers({})
    assert res["success"], res
    assert res["counts"]["slivers"] == 1 and res["counts"]["fixed"] == 1, res
    assert res["drc"]["before"]["drcErrors"].get("clearance") == 1
    assert not res["drc"]["after"]["drcErrors"].get("clearance")
    assert res["keepRule"]["kept"]
    moved = _tracks(board)[_uuid(t)]
    assert pcbnew.ToMM(moved.GetStart().y) == pytest.approx(y - 0.007, abs=2e-4)
    shape = moved.GetEffectiveShape(pcbnew.F_Cu)
    assert not shape.Collide(pad.GetEffectiveShape(pcbnew.F_Cu), pcbnew.FromMM(0.15))
