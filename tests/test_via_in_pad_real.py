"""Real-pcbnew tests for vias in SMD pads (MCP_ISSUES #48): the shared detector, the
via_in_pad audit, fix_via_in_pad (plane via, re-route, redundant, restore, dry run), the
run_drc summary count, check_standards' no_via_in_pad and fab_package's check.

Requires KICAD_USE_REAL_PCBNEW=1 and KiCad 10 with the stock footprint libraries::

    KICAD_USE_REAL_PCBNEW=1 python -m pytest tests/test_via_in_pad_real.py
"""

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
    return pcbnew.ToMM(vec.x), pcbnew.ToMM(vec.y)


def _track(pcbnew, board, net, a, b, layer, width=0.2):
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


def _uuid(item):
    return item.m_Uuid.AsString()


def _pad(board, ref, num):
    return [p for p in board.FindFootprintByReference(ref).Pads() if p.GetNumber() == num][0]


def _pad_xy(pcbnew, board, ref, num):
    return _xy(pcbnew, _pad(board, ref, num).GetPosition())


def _vias(board):
    return {_uuid(t): t for t in board.GetTracks() if t.GetClass() == "PCB_VIA"}


@pytest.fixture
def board(pcbnew, tmp_path):
    """60 x 40 mm, 4 layers, a filled GND plane on In1.

    R1 (0805, F.Cu) at (10, 10): 1 = SIG, 2 = GND.   R2 (0805, B.Cu) at (25, 10): 1 = SIG, 2 = GND.
    R3 (0805, F.Cu) at (10, 25): 1 = OTHER, 2 = GND.  U1 (QFN-16 + EP, F.Cu) at (40, 25): EP = GND.
    SIG runs R1.1 -> via in R1.1 -> B.Cu -> R2.1. R2.2 reaches the plane through a via
    beside it. Vias: in R1.2 (GND, drill inside), in R1.1 (SIG, drill inside), on R3.1's edge
    (OTHER, touching), in R3.2 (SIG: another net's pad), in U1's EP (GND, thermal).
    """
    from utils.footprint_swap import load_library_footprint

    b = pcbnew.BOARD()
    b.SetCopperLayerCount(4)
    for x1, y1, x2, y2 in [(0, 0, 60, 0), (60, 0, 60, 40), (60, 40, 0, 40), (0, 40, 0, 0)]:
        seg = pcbnew.PCB_SHAPE(b)
        seg.SetShape(pcbnew.SHAPE_T_SEGMENT)
        seg.SetStart(_v(pcbnew, x1, y1))
        seg.SetEnd(_v(pcbnew, x2, y2))
        seg.SetLayer(pcbnew.Edge_Cuts)
        seg.SetWidth(pcbnew.FromMM(0.1))
        b.Add(seg)
    nets = {}
    for name in ("SIG", "GND", "OTHER"):
        nets[name] = pcbnew.NETINFO_ITEM(b, name)
        b.Add(nets[name])
    res = str(_lib("Resistor_SMD"))
    for ref, x, y, flip, n1 in [
        ("R1", 10, 10, False, "SIG"),
        ("R2", 25, 10, True, "SIG"),
        ("R3", 10, 25, False, "OTHER"),
    ]:
        fp = load_library_footprint(res, "R_0805_2012Metric")
        fp.SetReference(ref)
        fp.SetPosition(_v(pcbnew, x, y))
        b.Add(fp)
        if flip:
            fp.Flip(fp.GetPosition(), pcbnew.FLIP_DIRECTION_LEFT_RIGHT)
        for pad in fp.Pads():
            pad.SetNet(nets[n1] if pad.GetNumber() == "1" else nets["GND"])
    qfn = load_library_footprint(
        str(_lib("Package_DFN_QFN")), "QFN-16-1EP_3x3mm_P0.5mm_EP1.675x1.675mm"
    )
    qfn.SetReference("U1")
    qfn.SetPosition(_v(pcbnew, 40, 25))
    b.Add(qfn)
    for pad in qfn.Pads():
        if pad.GetNumber() == "17":
            pad.SetNet(nets["GND"])

    z = pcbnew.ZONE(b)
    z.SetLayer(pcbnew.In1_Cu)
    z.SetNet(nets["GND"])
    for x, y in [(0.5, 0.5), (59.5, 0.5), (59.5, 39.5), (0.5, 39.5)]:
        z.AppendCorner(_v(pcbnew, x, y), -1)
    b.Add(z)

    r11 = _xy(
        pcbnew,
        [p for p in b.FindFootprintByReference("R1").Pads() if p.GetNumber() == "1"][
            0
        ].GetPosition(),
    )
    r12 = _xy(
        pcbnew,
        [p for p in b.FindFootprintByReference("R1").Pads() if p.GetNumber() == "2"][
            0
        ].GetPosition(),
    )
    r21 = _xy(
        pcbnew,
        [p for p in b.FindFootprintByReference("R2").Pads() if p.GetNumber() == "1"][
            0
        ].GetPosition(),
    )
    r22 = _xy(
        pcbnew,
        [p for p in b.FindFootprintByReference("R2").Pads() if p.GetNumber() == "2"][
            0
        ].GetPosition(),
    )
    r31 = [p for p in b.FindFootprintByReference("R3").Pads() if p.GetNumber() == "1"][0]
    r32 = _xy(
        pcbnew,
        [p for p in b.FindFootprintByReference("R3").Pads() if p.GetNumber() == "2"][
            0
        ].GetPosition(),
    )
    _via(pcbnew, b, "SIG", r11)
    # B.Cu around R1.2's via: R1.1 -> up 3 mm -> across -> down to R2.1
    up_a, up_b = (r11[0], r11[1] - 3.0), (r21[0], r21[1] - 3.0)
    for a, c in ((r11, up_a), (up_a, up_b), (up_b, r21)):
        _track(pcbnew, b, "SIG", a, c, pcbnew.B_Cu)
    _via(pcbnew, b, "GND", r12)
    # R2.2 (B.Cu) reaches the plane through a via beside it
    _via(pcbnew, b, "GND", (r22[0], r22[1] + 2.0))
    _track(pcbnew, b, "GND", r22, (r22[0], r22[1] + 2.0), pcbnew.B_Cu)
    # R3.2 reaches the plane through a via beside it; R3.1 (OTHER) has a via on its edge
    _via(pcbnew, b, "GND", (r32[0], r32[1] + 2.0))
    _track(pcbnew, b, "GND", r32, (r32[0], r32[1] + 2.0), pcbnew.F_Cu)
    bb = r31.GetBoundingBox()
    _via(pcbnew, b, "OTHER", (pcbnew.ToMM(bb.GetLeft()), pcbnew.ToMM(bb.GetCenter().y)))
    # thermal via in the QFN's exposed pad
    _via(pcbnew, b, "GND", (40.0, 25.0))
    pcbnew.ZONE_FILLER(b).Fill(b.Zones())
    path = tmp_path / "vip.kicad_pcb"
    pcbnew.SaveBoard(str(path), b)
    loaded = pcbnew.LoadBoard(str(path))
    assert isinstance(loaded, pcbnew.BOARD)
    return loaded


def _add_other_net_via(pcbnew, board):
    """A SIG via inside R3.2 (GND): a short. Added in memory only, and only for the audit:
    KiCad gives a via inside a pad the pad's net on save and on BuildConnectivity."""
    r32 = _pad_xy(pcbnew, board, "R3", "2")
    return _via(pcbnew, board, "SIG", (r32[0] + 0.1, r32[1]))


def _cmds(board):
    from commands.via_in_pad import ViaInPadCommands

    return ViaInPadCommands(lambda: board)


def _unconnected(board, net):
    from commands.astar_router import RouterCommands

    return RouterCommands(board=board)._net_metrics([net])[net]["unconnected"]


# ------------------------------------------------------------------ detector / audit


def test_audit_classifies_and_skips_exposed_pads(pcbnew, board):
    _add_other_net_via(pcbnew, board)
    res = _cmds(board).via_in_pad({"limit": 20})
    assert res["success"], res
    c = res["counts"]
    assert c["flagged"] == 4, res
    assert c["drillInside"] == 3 and c["touching"] == 1, res
    assert c["otherNet"] == 1 and c["sameNet"] == 3, res
    assert c["exposedSkipped"] == 1, res
    by_pad = {r["pad"]: r for r in res["items"]}
    assert by_pad["R1.1"]["class"] == "drillInside" and by_pad["R1.1"]["net"] == "SIG"
    assert by_pad["R1.2"]["net"] == "GND"
    assert by_pad["R3.1"]["class"] == "touching"
    assert by_pad["R3.2"]["padNet"] == "GND"  # SIG via in a GND pad
    assert len(by_pad["R1.1"]["via"]) == 8
    assert res["byFootprint"]["R_0805_2012Metric"] == 4
    assert any("otherNet" in n for n in res["notes"])

    full = _cmds(board).via_in_pad({"includeExposedPads": True})
    assert full["counts"]["flagged"] == 5 and full["counts"]["exposedSkipped"] == 0

    only = _cmds(board).via_in_pad({"refs": ["R1"], "nets": ["GND"]})
    assert only["counts"]["flagged"] == 1 and only["items"][0]["pad"] == "R1.2"
    boxed = _cmds(board).via_in_pad({"region": {"x0": 0, "y0": 0, "x1": 20, "y1": 15}})
    assert boxed["counts"]["flagged"] == 2


def test_run_drc_summary_and_standards_count_them(pcbnew, board):
    _add_other_net_via(pcbnew, board)
    from commands.design_rules import DesignRuleCommands
    from commands.standards import evaluate
    from utils.standards_profile import normalize_profile

    cmds = DesignRuleCommands.__new__(DesignRuleCommands)
    cmds.board = board
    response = {"message": "Found 0 DRC violations", "summary": {"total": 0}}
    cmds._add_via_in_pad(response)
    vip = response["summary"]["viaInPad"]
    assert vip["flagged"] == 4 and vip["drillInside"] == 3 and vip["exposedSkipped"] == 1
    assert "4 via(s) in SMD pads" in response["message"]

    profile = normalize_profile({"checks": {"no_via_in_pad": True}})
    violations, ran, _skipped, _notes = evaluate(board, profile)
    assert "no_via_in_pad" in ran
    assert [v["type"] for v in violations] == ["via_in_pad"] * 3
    assert {v["severity"] for v in violations} == {"error"}
    profile = normalize_profile({"checks": {"no_via_in_pad": {"touching": True}}})
    violations, _ran, _s, _n = evaluate(board, profile)
    assert len(violations) == 4
    assert sorted(v["severity"] for v in violations) == ["error"] * 3 + ["warning"]


def test_fab_package_check_reads_the_board_file(pcbnew, board):
    from commands.fab_package import via_in_pad_check

    res = via_in_pad_check(Path(board.GetFileName()))
    # the file has no other-net via (it is added in memory only)
    assert res["flagged"] == 3 and res["drillInside"] == 2 and res["otherNet"] == 0, res
    assert "3 via(s) in SMD pads" in res["warning"]


# ------------------------------------------------------------------ fix_via_in_pad


def test_dry_run_plans_and_changes_nothing(pcbnew, board):
    before = set(_vias(board))
    n_tracks = len(board.GetTracks())
    res = _cmds(board).fix_via_in_pad({"dryRun": True})
    assert res["success"] and res["dryRun"], res
    assert set(_vias(board)) == before and len(board.GetTracks()) == n_tracks
    plans = {r["pad"]: r["plan"] for r in res["planned"]}
    assert plans == {"R1.1": "route", "R1.2": "planeVia, else route"}, res
    reasons = {r["pad"]: r["reason"] for r in res["skipped"]}
    assert reasons == {"R3.1": reasons["R3.1"]} and reasons["R3.1"].startswith("touching")
    assert res["_skipAutoSave"] is True


def test_fix_moves_plane_and_signal_vias_out(pcbnew, board):
    gnd_before = _unconnected(board, "GND")
    sig_before = _unconnected(board, "SIG")
    res = _cmds(board).fix_via_in_pad({"maxSeconds": 30})
    assert res["success"], res
    fixed = {r["pad"]: r for r in res["fixed"]}
    assert set(fixed) == {"R1.1", "R1.2"}, res
    assert fixed["R1.2"]["method"] == "planeVia", res
    assert fixed["R1.1"]["method"] == "route" and fixed["R1.1"]["vias"] <= 1, res
    assert fixed["R1.1"]["lengthMm"] <= 3.0 and fixed["R1.1"].get("stubsTrimmed", 0) >= 1, res
    assert "_skipAutoSave" not in res
    assert _unconnected(board, "GND") <= gnd_before
    assert _unconnected(board, "SIG") <= sig_before
    # Nothing same-net and drill-inside is left in a pad
    after = _cmds(board).via_in_pad({})
    assert after["counts"]["drillInside"] == 0 and after["counts"]["touching"] == 1
    # The B.Cu track that came down to the SIG via was trimmed back (no end at the old via)
    r11 = _pad_xy(pcbnew, board, "R1", "1")
    for t in board.GetTracks():
        if t.GetClass() == "PCB_TRACK" and t.GetNetname() == "SIG" and t.GetLayer() == pcbnew.B_Cu:
            for end in (t.GetStart(), t.GetEnd()):
                x, y = _xy(pcbnew, end)
                assert math.hypot(x - r11[0], y - r11[1]) > 1e-3


def test_fix_restores_the_via_when_reconnecting_fails(pcbnew, board):
    before = _vias(board)
    sig_uuid = [u for u, v in before.items() if v.GetNetname() == "SIG"][0]
    n_tracks = len(board.GetTracks())
    res = _cmds(board).fix_via_in_pad({"nets": ["SIG"], "refs": ["R1"], "maxRouteMm": 0.1})
    assert res["success"], res
    assert res["counts"]["restored"] == 1 and res["counts"]["fixed"] == 0, res
    assert "maxRouteMm" in res["restored"][0]["reason"], res
    assert sig_uuid in _vias(board)  # same via, same UUID
    assert len(board.GetTracks()) == n_tracks
    assert _unconnected(board, "SIG") == 0
    assert res["_skipAutoSave"] is True


def test_redundant_via_is_simply_removed(pcbnew, board):
    # A second GND via beside R1.2 with a stub: the via in the pad becomes redundant.
    r12 = _pad_xy(pcbnew, board, "R1", "2")
    _via(pcbnew, board, "GND", (r12[0], r12[1] + 2.5))
    _track(pcbnew, board, "GND", r12, (r12[0], r12[1] + 2.5), pcbnew.F_Cu)
    pcbnew.ZONE_FILLER(board).Fill(board.Zones())
    res = _cmds(board).fix_via_in_pad({"nets": ["GND"]})
    assert res["fixedBy"] == {"removed": 1}, res
    assert _cmds(board).via_in_pad({"nets": ["GND"]})["counts"]["flagged"] == 0


def test_a_via_joining_several_islands_is_restored(pcbnew, board):
    """R1.1's via also carries SIG on In2.Cu to R4.1: removing it would leave three islands."""
    from utils.footprint_swap import load_library_footprint

    fp = load_library_footprint(str(_lib("Resistor_SMD")), "R_0805_2012Metric")
    fp.SetReference("R4")
    fp.SetPosition(_v(pcbnew, 5, 18))
    board.Add(fp)
    for pad in fp.Pads():
        if pad.GetNumber() == "1":
            pad.SetNet(board.FindNet("SIG"))
    r11 = _pad_xy(pcbnew, board, "R1", "1")
    r41 = _pad_xy(pcbnew, board, "R4", "1")
    mid = (r11[0], r11[1] + 6.0)
    _track(pcbnew, board, "SIG", r11, mid, pcbnew.In2_Cu)
    _via(pcbnew, board, "SIG", mid)
    _track(pcbnew, board, "SIG", mid, r41, pcbnew.F_Cu)
    in_pad = [u for u, v in _vias(board).items() if _xy(pcbnew, v.GetPosition()) == r11]
    assert len(in_pad) == 1
    n_tracks = len(board.GetTracks())
    res = _cmds(board).fix_via_in_pad({"refs": ["R1"], "nets": ["SIG"]})
    assert res["counts"]["restored"] == 1, res
    assert "3 islands" in res["restored"][0]["reason"], res
    assert in_pad[0] in _vias(board) and len(board.GetTracks()) == n_tracks
    assert _unconnected(board, "SIG") == 0
