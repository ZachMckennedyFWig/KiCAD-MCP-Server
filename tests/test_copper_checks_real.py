"""Real-pcbnew tests for check_region, return_vias and net_topology
(commands/region_check.py, return_vias.py, net_topology.py).

Requires KICAD_USE_REAL_PCBNEW=1::

    KICAD_USE_REAL_PCBNEW=1 python -m pytest tests/test_copper_checks_real.py
"""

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


def _v(pcbnew, x, y):
    return pcbnew.VECTOR2I(pcbnew.FromMM(x), pcbnew.FromMM(y))


def _board(pcbnew, nets, w=40, h=30):
    b = pcbnew.BOARD()
    b.SetCopperLayerCount(2)
    for x1, y1, x2, y2 in [(0, 0, w, 0), (w, 0, w, h), (w, h, 0, h), (0, h, 0, 0)]:
        seg = pcbnew.PCB_SHAPE(b)
        seg.SetShape(pcbnew.SHAPE_T_SEGMENT)
        seg.SetStart(_v(pcbnew, x1, y1))
        seg.SetEnd(_v(pcbnew, x2, y2))
        seg.SetLayer(pcbnew.Edge_Cuts)
        seg.SetWidth(pcbnew.FromMM(0.1))
        b.Add(seg)
    for n in nets:
        b.Add(pcbnew.NETINFO_ITEM(b, n))
    return b


def _track(pcbnew, b, net, a, c, width=0.2, layer=None):
    t = pcbnew.PCB_TRACK(b)
    t.SetStart(_v(pcbnew, *a))
    t.SetEnd(_v(pcbnew, *c))
    t.SetWidth(pcbnew.FromMM(width))
    t.SetLayer(pcbnew.F_Cu if layer is None else layer)
    t.SetNet(b.FindNet(net))
    b.Add(t)
    return t


def _via(pcbnew, b, net, at, size=0.6, drill=0.3):
    v = pcbnew.PCB_VIA(b)
    v.SetPosition(_v(pcbnew, *at))
    try:
        v.SetWidth(pcbnew.FromMM(size))
    except TypeError:
        v.SetWidth(pcbnew.F_Cu, pcbnew.FromMM(size))
    v.SetDrill(pcbnew.FromMM(drill))
    v.SetNet(b.FindNet(net))
    b.Add(v)
    return v


def _part(pcbnew, b, ref, at, pads, tht=False):
    """pads = [(number, net, dx, dy, w, h)]."""
    fp = pcbnew.FOOTPRINT(b)
    fp.SetReference(ref)
    fp.SetPosition(_v(pcbnew, *at))
    b.Add(fp)
    for num, net, dx, dy, w, h in pads:
        pad = pcbnew.PAD(fp)
        pad.SetNumber(num)
        if tht:
            pad.SetAttribute(pcbnew.PAD_ATTRIB_PTH)
            pad.SetShape(pcbnew.PAD_SHAPE_CIRCLE)
            pad.SetDrillSize(_v(pcbnew, 0.4, 0.4))
            pad.SetLayerSet(pad.PTHMask())
        else:
            pad.SetAttribute(pcbnew.PAD_ATTRIB_SMD)
            pad.SetShape(pcbnew.PAD_SHAPE_RECT)
            ls = pcbnew.LSET()
            ls.AddLayer(pcbnew.F_Cu)
            pad.SetLayerSet(ls)
        pad.SetSize(_v(pcbnew, w, h))
        fp.Add(pad)
        pad.SetPosition(_v(pcbnew, at[0] + dx, at[1] + dy))
        if net:
            pad.SetNet(b.FindNet(net))
    return fp


def _zone(pcbnew, b, net, layer, box):
    z = pcbnew.ZONE(b)
    z.SetLayer(layer)
    z.SetNet(b.FindNet(net))
    x0, y0, x1, y1 = box
    for x, y in [(x0, y0), (x1, y0), (x1, y1), (x0, y1)]:
        z.AppendCorner(_v(pcbnew, x, y), -1)
    b.Add(z)
    return z


# ------------------------------------------------------------------ check_region


def test_check_region_finds_short_clearance_edge_and_hole(pcbnew):
    from commands.region_check import RegionCheckCommands, region_violations

    b = _board(pcbnew, ["A", "B", "C"])
    a = _track(pcbnew, b, "A", (5, 10), (15, 10))  # 0.2 wide
    _track(pcbnew, b, "B", (5, 10.35), (15, 10.35))  # gap 0.15 < 0.2: clearance
    _track(pcbnew, b, "C", (10, 8), (10, 12), layer=pcbnew.F_Cu)  # crosses A: short
    _via(pcbnew, b, "B", (20, 0.4))  # 0.1 from the edge: edge
    _track(pcbnew, b, "A", (30, 20), (35, 20))  # far away, clean
    cmds = RegionCheckCommands(lambda: b)
    out = cmds.check_region({"region": [4, 7, 16, 13], "detail": "full"})
    assert out["success"] and not out["clean"], out
    kinds = out["byKind"]
    assert kinds.get("short", 0) >= 2 and kinds.get("clearance", 0) >= 1, out
    clr = [r for r in out["items"] if r["kind"] == "clearance"][0]
    assert clr["gapMm"] == pytest.approx(0.15, abs=1e-3) and clr["requiredMm"] >= 0.2
    assert a.m_Uuid.AsString() in {u for r in out["items"] for u in r["uuids"]}
    edge = cmds.check_region({"region": [19, 0, 21, 2]})
    assert edge["byKind"] == {"edge": 1}, edge
    clean = cmds.check_region({"region": [29, 19, 36, 21]})
    assert clean["clean"] and clean["checked"]["tracks"] == 1
    # items mode, and the in-process helper
    by_item = cmds.check_region({"items": [a.m_Uuid.AsString()[:8]]})
    assert by_item["violations"] >= 2 and by_item["checked"] == {"tracks": 1, "vias": 0}
    rows = region_violations(b, (4, 7, 16, 13), nets=["B"])
    assert {r["net"] for r in rows} == {"B"} and rows


def test_check_region_measures_rounded_pads_on_their_polygon(pcbnew):
    from commands.region_check import region_violations

    b = _board(pcbnew, ["A", "B"])
    fp = _part(pcbnew, b, "U1", (10, 10), [("1", "B", 0, 0, 2.0, 2.0)])
    pad = list(fp.Pads())[0]
    pad.SetShape(pcbnew.PAD_SHAPE_ROUNDRECT)
    pad.SetRoundRectRadiusRatio(0.5)  # a circle of radius 1 in effect
    # a diagonal track past the corner: 0.25 from the rounded copper, 0.0x from the bbox
    d = 1.0 + 0.25 + 0.1  # centre distance from the pad centre, along the diagonal
    off = d / 2**0.5
    _track(pcbnew, b, "A", (10 + off - 2, 10 + off + 2), (10 + off + 2, 10 + off - 2))
    assert region_violations(b, (8, 8, 14, 14)) == []


# ------------------------------------------------------------------ return_vias


def test_return_vias_places_a_ground_via_once_and_skips_single_layer_vias(pcbnew):
    from commands.return_vias import ReturnViaCommands

    b = _board(pcbnew, ["SIG", "ONE", "GND"])
    _zone(pcbnew, b, "GND", pcbnew.B_Cu, (1, 1, 39, 29))
    _track(pcbnew, b, "SIG", (5, 15), (15, 15))
    _via(pcbnew, b, "SIG", (15, 15))
    _track(pcbnew, b, "SIG", (15, 15), (25, 15), layer=pcbnew.B_Cu)
    _track(pcbnew, b, "ONE", (5, 5), (10, 5))
    _via(pcbnew, b, "ONE", (10, 5))  # copper on F.Cu only: no layer change
    cmds = ReturnViaCommands(lambda: b)
    dry = cmds.return_vias({"nets": ["SIG", "ONE"], "dryRun": True})
    assert dry["success"] and dry["dryRun"] and dry["_skipAutoSave"], dry
    assert dry["groundNet"] == "GND" and dry["layerChanging"] == 1 and dry["placed"] == 1
    spot = dry["placedVias"][0]
    assert spot["distanceMm"] <= 1.0
    assert sum(1 for t in b.GetTracks() if t.GetNetname() == "GND") == 0  # nothing written
    out = cmds.return_vias({"nets": ["SIG"]})
    assert out["placed"] == 1 and "_skipAutoSave" not in out
    gvias = [t for t in b.GetTracks() if t.GetClass() == "PCB_VIA" and t.GetNetname() == "GND"]
    assert len(gvias) == 1
    p = gvias[0].GetPosition()
    import math

    dist = math.hypot(pcbnew.ToMM(p.x) - 15, pcbnew.ToMM(p.y) - 15)
    assert dist <= 1.0 + 1e-6
    # the placed via is legal by the region checker
    from commands.region_check import region_violations

    assert region_violations(b, (13, 13, 17, 17)) == []
    again = cmds.return_vias({"nets": ["SIG"]})
    assert again["alreadyServed"] == 1 and again["placed"] == 0 and again["_skipAutoSave"]


def test_return_vias_reports_a_via_without_room(pcbnew):
    from commands.return_vias import ReturnViaCommands

    b = _board(pcbnew, ["SIG", "X", "GND"])
    _zone(pcbnew, b, "GND", pcbnew.B_Cu, (1, 1, 39, 29))
    _track(pcbnew, b, "SIG", (5, 15), (15, 15))
    _via(pcbnew, b, "SIG", (15, 15))
    _track(pcbnew, b, "SIG", (15, 15), (25, 15), layer=pcbnew.B_Cu)
    # a big X pad ring around the via on both layers walls every spot within 1 mm
    for k, (dx, dy) in enumerate([(-1.2, 0), (1.2, 0), (0, -1.2), (0, 1.2)]):
        _part(pcbnew, b, f"J{k}", (15 + dx, 15 + dy), [("1", "X", 0, 0, 1.6, 1.6)], tht=True)
    out = ReturnViaCommands(lambda: b).return_vias({"nets": ["SIG"], "dryRun": True})
    assert out["placed"] == 0 and out["noRoom"] == 1, out
    row = out["withoutRoom"][0]
    assert row["net"] == "SIG" and row["reason"]


# ------------------------------------------------------------------ net_topology


def test_net_topology_flags_a_near_end_load_on_a_series_terminated_clock(pcbnew):
    from commands.net_topology import NetTopologyCommands

    b = _board(pcbnew, ["CLK_RAW", "CLK", "GND", "SDA"], w=80)
    big = [(str(i), "", 0, i * 0.5, 0.3, 0.3) for i in range(2, 6)]
    _part(pcbnew, b, "X1", (5, 10), [("1", "CLK_RAW", 0, 0, 0.4, 0.4)] + big)
    _part(
        pcbnew, b, "R1", (7, 10), [("1", "CLK_RAW", 0, 0, 0.4, 0.4), ("2", "CLK", 1, 0, 0.4, 0.4)]
    )
    _part(pcbnew, b, "U1", (12, 10), [("1", "CLK", 0, 0, 0.4, 0.4)] + big)  # near end
    _part(pcbnew, b, "U2", (60, 10), [("1", "CLK", 0, 0, 0.4, 0.4)] + big)  # far end
    _track(pcbnew, b, "CLK_RAW", (5, 10), (7, 10))
    _track(pcbnew, b, "CLK", (8, 10), (60, 10))
    # SDA runs 0.3 mm (edge to edge 0.1) beside CLK for 20 mm: coupling
    _track(pcbnew, b, "SDA", (20, 10.3), (40, 10.3), width=0.1)
    _zone(pcbnew, b, "GND", pcbnew.B_Cu, (1, 1, 79, 29))
    filler = pcbnew.ZONE_FILLER(b)
    filler.Fill(b.Zones())
    cmds = NetTopologyCommands(lambda: b)
    out = cmds.net_topology({"nets": ["CLK"], "report": "trees"})
    assert out["success"], out
    row = out["trees"]["items"][0]
    assert row["driver"] == "R1.2" and row["termination"]["sourceDriver"] == "X1.1"
    assert row["termination"]["terminationFromDriverMm"] == pytest.approx(2.0, abs=0.01)
    assert row["loads"]["U1.1"] == pytest.approx(4.0, abs=0.01)
    assert row["loads"]["U2.1"] == pytest.approx(52.0, abs=0.01)
    assert [f["flag"] for f in row["flags"]] == ["nearEndLoad"]
    cp = cmds.net_topology(
        {
            "report": "coupling",
            "groups": {"clock": ["CLK*"], "bus": ["SDA"]},
            "victims": ["bus"],
            "aggressors": ["clock"],
        }
    )
    pair = cp["coupling"]["items"][0]
    assert pair["victim"] == "SDA" and pair["aggressor"] == "CLK"
    assert pair["parallelMm"] == pytest.approx(20.0, abs=0.01)
    assert pair["minGapMm"] == pytest.approx(0.15, abs=0.01)
    assert pair["refPlane"]["SDA"].startswith("B.Cu (GND)")
