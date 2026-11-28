"""Real-pcbnew tests for the copper repair tools: unroute (region / fromDrc / nearPads),
drop_plane_vias, merge_close_vias, merge_routes, fanout_to_planes exclusions and the
B.Cu stub layer, escape_audit, check_decap_orientation and delete_trace uuid prefixes.

Requires KICAD_USE_REAL_PCBNEW=1 and KiCad 10 with the stock footprint libraries::

    KICAD_USE_REAL_PCBNEW=1 python -m pytest tests/test_board_repair_real.py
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


def _track(pcbnew, board, net, a, b, layer=None, width=0.2, locked=False):
    t = pcbnew.PCB_TRACK(board)
    t.SetStart(_v(pcbnew, *a))
    t.SetEnd(_v(pcbnew, *b))
    t.SetWidth(pcbnew.FromMM(width))
    t.SetLayer(pcbnew.F_Cu if layer is None else layer)
    t.SetNet(board.FindNet(net))
    t.SetLocked(locked)
    board.Add(t)
    return t


def _via(pcbnew, board, net, at, size=0.6, drill=0.3, locked=False):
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


@pytest.fixture
def board(pcbnew, tmp_path):
    """50 x 40 mm, 4 layers, a filled GND plane on In1.

    R1 (0603, F.Cu) at (10, 10): pad 1 = A, pad 2 = GND.
    R2 (0603, flipped to B.Cu) at (40, 10): pad 1 = B, pad 2 = GND.
    U1 (MSOP-10, 0.5 mm pitch) at (25, 25): 1 = GND, 2 = A, 3 = B, 4 = +3V3, 5 = GND,
    10 = GND, others no net.
    C1 (0603, rotated 90) left of U1 pins 4/5, pads swapped (GND pad next to pin 4).
    """
    from utils.footprint_swap import load_library_footprint

    b = pcbnew.BOARD()
    b.SetCopperLayerCount(4)
    for x1, y1, x2, y2 in [(0, 0, 50, 0), (50, 0, 50, 40), (50, 40, 0, 40), (0, 40, 0, 0)]:
        seg = pcbnew.PCB_SHAPE(b)
        seg.SetShape(pcbnew.SHAPE_T_SEGMENT)
        seg.SetStart(_v(pcbnew, x1, y1))
        seg.SetEnd(_v(pcbnew, x2, y2))
        seg.SetLayer(pcbnew.Edge_Cuts)
        seg.SetWidth(pcbnew.FromMM(0.1))
        b.Add(seg)
    nets = {}
    for name in ("A", "B", "GND", "+3V3"):
        nets[name] = pcbnew.NETINFO_ITEM(b, name)
        b.Add(nets[name])
    res = str(_lib("Resistor_SMD"))
    for ref, x, y, flip in [("R1", 10, 10, False), ("R2", 40, 10, True)]:
        fp = load_library_footprint(res, "R_0603_1608Metric")
        fp.SetReference(ref)
        fp.SetPosition(_v(pcbnew, x, y))
        b.Add(fp)
        if flip:
            fp.Flip(fp.GetPosition(), pcbnew.FLIP_DIRECTION_LEFT_RIGHT)
        for pad in fp.Pads():
            pad.SetNet(nets["A" if ref == "R1" else "B"] if pad.GetNumber() == "1" else nets["GND"])
    u1 = load_library_footprint(str(_lib("Package_SO")), "MSOP-10_3x3mm_P0.5mm")
    u1.SetReference("U1")
    u1.SetPosition(_v(pcbnew, 25, 25))
    b.Add(u1)
    pin_nets = {"1": "GND", "2": "A", "3": "B", "4": "+3V3", "5": "GND", "10": "GND"}
    for pad in u1.Pads():
        if pad.GetNumber() in pin_nets:
            pad.SetNet(nets[pin_nets[pad.GetNumber()]])
    p4 = [p for p in u1.Pads() if p.GetNumber() == "4"][0].GetPosition()
    p5 = [p for p in u1.Pads() if p.GetNumber() == "5"][0].GetPosition()
    c1 = load_library_footprint(str(_lib("Capacitor_SMD")), "C_0603_1608Metric")
    c1.SetReference("C1")
    c1.SetOrientationDegrees(90)
    c1.SetPosition(pcbnew.VECTOR2I(p4.x - pcbnew.FromMM(2.6), (p4.y + p5.y) // 2))
    b.Add(c1)
    cpads = sorted(c1.Pads(), key=lambda p: p.GetPosition().y)
    # The cap pad level with pin 4 (+3V3) gets GND: swapped.
    cpads[0].SetNet(nets["GND"] if p4.y < p5.y else nets["+3V3"])
    cpads[1].SetNet(nets["+3V3"] if p4.y < p5.y else nets["GND"])

    z = pcbnew.ZONE(b)
    z.SetLayer(pcbnew.In1_Cu)
    z.SetNet(nets["GND"])
    for x, y in [(0.5, 0.5), (49.5, 0.5), (49.5, 39.5), (0.5, 39.5)]:
        z.AppendCorner(_v(pcbnew, x, y), -1)
    b.Add(z)
    pcbnew.ZONE_FILLER(b).Fill(b.Zones())
    path = tmp_path / "t.kicad_pcb"
    pcbnew.SaveBoard(str(path), b)
    loaded = pcbnew.LoadBoard(str(path))
    assert isinstance(loaded, pcbnew.BOARD)
    return loaded


def _repair(board, **kw):
    from commands.board_repair import RepairCommands

    return RepairCommands(lambda: board, **kw)


def _edit(board, **kw):
    from commands.board_edit import BoardEditCommands

    return BoardEditCommands(board, **kw)


def _pad(board, ref, num):
    return [p for p in board.FindFootprintByReference(ref).Pads() if p.GetNumber() == num][0]


# ------------------------------------------------------------------ drop_plane_vias


def test_drop_plane_vias_front_and_back(pcbnew, board):
    n_before = len(board.GetTracks())
    dry = _repair(board).drop_plane_vias(
        {"nets": ["GND"], "items": ["R1.2", "R2.2"], "dryRun": True}
    )
    assert dry["success"] and dry["closedCount"] == 2, dry
    assert len(board.GetTracks()) == n_before

    res = _repair(board).drop_plane_vias({"nets": ["GND"], "items": ["R1.2", "R2.2"]})
    assert res["success"] and res["closedCount"] == 2, res
    by_item = {row["item"]: row for row in res["closed"]}
    assert by_item["R1.2"]["layer"] == "F.Cu"
    assert by_item["R2.2"]["layer"] == "B.Cu"  # the flipped part's pad is on B.Cu
    vias = [t for t in board.GetTracks() if t.GetClass() == "PCB_VIA"]
    stubs = [t for t in board.GetTracks() if t.GetClass() == "PCB_TRACK"]
    assert len(vias) == 2 and len(stubs) == 2
    assert {t.GetLayer() for t in stubs} == {pcbnew.F_Cu, pcbnew.B_Cu}
    for item, pad in (("R1.2", _pad(board, "R1", "2")), ("R2.2", _pad(board, "R2", "2"))):
        px, py = _xy(pcbnew, pad.GetPosition())
        vx, vy = by_item[item]["via"]
        assert 0.3 < math.hypot(vx - px, vy - py) <= 2.0  # outside the pad, within reach
    # an unknown item is reported, not fatal; a non-plane net is refused
    res = _repair(board).drop_plane_vias({"nets": ["GND"], "items": ["R9.1"], "dryRun": True})
    assert res["success"] and res["otherCount"] == 1
    assert _repair(board).drop_plane_vias({"nets": ["NOPE"], "items": ["R1.2"]})["success"] is False


def test_drop_plane_vias_track_end_by_uuid_prefix(pcbnew, board):
    pad = _pad(board, "R1", "2")
    px, py = _xy(pcbnew, pad.GetPosition())
    t = _track(pcbnew, board, "GND", (px, py), (px + 3, py + 3))
    res = _repair(board).drop_plane_vias(
        {"nets": ["GND"], "items": [_uuid(t)[:8]], "dryRun": True, "maxDistanceMm": 1.0}
    )
    assert res["closedCount"] == 1, res
    vx, vy = res["closed"][0]["via"]
    # the dangling end (away from the pad) is served first
    assert math.hypot(vx - (px + 3), vy - (py + 3)) <= 1.0


def test_drop_plane_vias_needs_a_plane(pcbnew, board):
    res = _repair(board).drop_plane_vias({"nets": ["+3V3"], "items": ["U1.4"], "dryRun": True})
    assert res["unclosedCount"] == 1 and "no zone" in res["unclosed"][0]["reason"]


# ------------------------------------------------------------------ merge_close_vias


def test_merge_close_vias(pcbnew, board):
    a = _via(pcbnew, board, "GND", (5, 30), locked=True)
    _via(pcbnew, board, "GND", (5.35, 30))
    t = _track(pcbnew, board, "GND", (2, 30), (5.35, 30))
    _via(pcbnew, board, "A", (8, 30))
    _via(pcbnew, board, "A", (8.4, 30))  # other net pair, filtered out by nets
    res = _repair(board).merge_close_vias({"nets": ["GND"], "dryRun": True})
    assert res["mergedCount"] == 1 and len(board.GetTracks()) == 5
    res = _repair(board).merge_close_vias({"nets": ["GND"]})
    assert res["success"] and res["mergedCount"] == 1, res
    gnd_vias = [
        v for v in board.GetTracks() if v.GetClass() == "PCB_VIA" and v.GetNetname() == "GND"
    ]
    assert [_uuid(v) for v in gnd_vias] == [_uuid(a)]  # the locked via stays
    assert _xy(pcbnew, t.GetEnd()) == pytest.approx((5, 30))  # its end moved onto it
    assert _repair(board).merge_close_vias({"nets": ["GND"]})["mergedCount"] == 0


# ------------------------------------------------------------------ merge_routes


def test_merge_routes_keeps_uuids(pcbnew, board, tmp_path):
    keep_out = _track(pcbnew, board, "A", (1, 38), (8, 38))  # outside the region
    old_in = _track(pcbnew, board, "B", (20, 3), (24, 3))  # replaced
    locked_in = _track(pcbnew, board, "A", (20, 5), (24, 5), locked=True)
    pcbnew.SaveBoard(board.GetFileName(), board)
    src_path = tmp_path / "routed.kicad_pcb"
    src = pcbnew.LoadBoard(board.GetFileName())
    for t in list(src.GetTracks()):
        if _uuid(t) == _uuid(old_in):
            src.Delete(t)
    new_t = _track(pcbnew, src, "B", (20, 4), (26, 4))
    new_v = _via(pcbnew, src, "B", (26, 4))
    extra = pcbnew.NETINFO_ITEM(src, "ONLY_THERE")
    src.Add(extra)
    _track(pcbnew, src, "ONLY_THERE", (21, 7), (23, 7))
    pcbnew.SaveBoard(str(src_path), src)
    want = {_uuid(new_t), _uuid(new_v)}

    region = {"x1": 15, "y1": 1, "x2": 30, "y2": 9}
    cmd = _repair(board)
    dry = cmd.merge_routes({"fromBoard": str(src_path), "region": region, "dryRun": True})
    assert dry["success"], dry
    # without keepLocked the locked track is replaced by its (identical) copy
    assert dry["removed"]["count"] == 2 and dry["added"]["count"] == 3, dry
    assert dry["skipped"]["identicalToKept"] == 0 and dry["skipped"]["missingNets"] == {
        "ONLY_THERE": 1
    }
    res = cmd.merge_routes({"fromBoard": str(src_path), "region": region, "keepLocked": True})
    assert res["success"], res
    assert res["removed"]["count"] == 1 and res["keptLocked"] == 1
    assert res["skipped"]["identicalToKept"] == 1  # the locked track is in both boards
    assert res["added"]["uuidsKept"] == 2
    uuids = {_uuid(t) for t in board.GetTracks()}
    assert want <= uuids
    by_uuid = {_uuid(t): t for t in board.GetTracks()}
    copied = by_uuid[_uuid(new_t)]
    assert copied.GetNetname() == "B" and copied.IsLocked() is False
    assert _xy(pcbnew, copied.GetStart()) == pytest.approx((20, 4))
    assert _xy(pcbnew, copied.GetEnd()) == pytest.approx((26, 4))
    assert pcbnew.ToMM(copied.GetWidth()) == pytest.approx(0.2)
    cv = by_uuid[_uuid(new_v)]
    assert _xy(pcbnew, cv.GetPosition()) == pytest.approx((26, 4))
    assert pcbnew.ToMM(cv.GetDrillValue()) == pytest.approx(0.3)
    assert _uuid(keep_out) in uuids and _uuid(locked_in) in uuids
    assert _uuid(old_in) not in uuids
    pcbnew.SaveBoard(board.GetFileName(), board)
    text = Path(board.GetFileName()).read_text(encoding="utf-8")
    assert all(u in text for u in want)


# ------------------------------------------------------------------ unroute


def test_unroute_region_keepnets_and_near_pads(pcbnew, board):
    _track(pcbnew, board, "A", (2, 20), (6, 20))
    _track(pcbnew, board, "GND", (2, 21), (6, 21))
    _track(pcbnew, board, "B", (2, 22), (6, 22), locked=True)
    res = _edit(board).unroute(
        {"region": {"x1": 1, "y1": 19, "x2": 7, "y2": 23}, "keepNets": ["GND"], "dryRun": True}
    )
    assert res["removed"]["count"] == 1 and res["keptByKeepNets"] == 1
    assert res["skippedLocked"] == 1
    res = _edit(board).unroute(
        {"region": {"x1": 1, "y1": 19, "x2": 7, "y2": 23}, "keepLocked": False, "dryRun": True}
    )
    assert res["removed"]["count"] == 3

    # nearPads: other nets' copper around U1.1 (GND), not U1.1's own net
    p1 = _pad(board, "U1", "1")
    x, y = _xy(pcbnew, p1.GetPosition())
    _track(pcbnew, board, "A", (x - 1.0, y - 0.4), (x - 1.0, y + 3))  # edge 0.9 mm away
    _track(pcbnew, board, "GND", (x - 1.6, y), (x - 3, y))
    _track(pcbnew, board, "B", (x - 6, y), (x - 9, y))  # far away
    res = _edit(board).unroute({"nearPads": ["U1.1"], "radius": 1.0, "dryRun": True})
    assert res["removed"]["count"] == 1 and res["rippedNets"] == ["A"], res
    assert res["rippedNear"] == {"A": ["U1.1"]}
    assert _edit(board).unroute({"nearPads": ["U1.99"], "radius": 1})["success"] is False
    assert _edit(board).unroute({})["success"] is False


def test_unroute_from_drc_report(pcbnew, board, tmp_path):
    bad = _track(pcbnew, board, "A", (2, 30), (6, 30))
    bad_locked = _track(pcbnew, board, "B", (2, 31), (6, 31), locked=True)
    clean = _track(pcbnew, board, "A", (2, 35), (6, 35))
    report = {
        "violations": [
            {
                "type": "clearance",
                "severity": "error",
                "items": [
                    {"uuid": _uuid(bad), "description": "Track [A]"},
                    {"uuid": _uuid(bad_locked), "description": "Track [B]"},
                ],
            },
            {
                "type": "silk_overlap",
                "severity": "warning",
                "items": [{"uuid": _uuid(clean), "description": "Track [A]"}],
            },
        ],
        "unconnected_items": [],
    }
    path = tmp_path / "drc.json"
    path.write_text(json.dumps(report), encoding="utf-8")
    res = _edit(board).unroute({"fromDrc": True, "drcReport": str(path)})
    assert res["success"], res
    assert res["removed"]["count"] == 1 and res["skippedLocked"] == 1
    assert res["drc"]["violationsByType"] == {"clearance": 1}
    uuids = {_uuid(t) for t in board.GetTracks()}
    assert _uuid(bad) not in uuids and _uuid(clean) in uuids and _uuid(bad_locked) in uuids


# ------------------------------------------------------------------ fanout_to_planes


def test_fanout_back_layer_stub_and_exclusions(pcbnew, board):
    from commands.fanout import FanoutCommands

    fan = FanoutCommands(board)
    res = fan.fanout_to_planes({"nets": ["GND"], "refs": ["R2"], "dryRun": True})
    assert res["success"], res
    stubs = [i for i in res["items"] if i["kind"] == "stub"]
    assert stubs and all(i["stub"]["layer"] == "B.Cu" for i in stubs)

    res = fan.fanout_to_planes(
        {"nets": ["GND"], "refs": ["R1", "R2"], "exclude": {"refs": ["R1"]}, "dryRun": True}
    )
    assert res["skipped"]["excluded"] == 1 and {i["pad"] for i in res["items"]} == {"R2.2"}
    r2 = _xy(pcbnew, _pad(board, "R2", "2").GetPosition())
    box = {"x1": r2[0] - 5, "y1": r2[1] - 5, "x2": r2[0] + 5, "y2": r2[1] + 5}
    res = fan.fanout_to_planes(
        {"nets": ["GND"], "refs": ["R2"], "exclude": {"regions": [box]}, "dryRun": True}
    )
    assert res["items"] == [] and res["skipped"]["excluded"] == 1


def test_keepout_inside_a_footprint_blocks_vias(pcbnew, board):
    from utils import copper_geometry as cg

    fp = board.FindFootprintByReference("R1")
    z = pcbnew.ZONE(fp)
    z.SetIsRuleArea(True)
    z.SetDoNotAllowVias(True)
    z.SetDoNotAllowTracks(True)
    z.SetLayerSet(pcbnew.LSET.AllCuMask())
    x, y = _xy(pcbnew, fp.GetPosition())
    for cx, cy in [(x - 4, y - 4), (x + 4, y - 4), (x + 4, y + 4), (x - 4, y + 4)]:
        z.AppendCorner(_v(pcbnew, cx, cy), -1)
    fp.Add(z)
    cu = {lid: board.GetLayerName(lid) for lid in board.GetEnabledLayers().CuStack()}
    assert any(s.meta.get("noVias") for s in cg.keepout_shapes(board, pcbnew, cu))
    res = _repair(board).drop_plane_vias(
        {"nets": ["GND"], "items": ["R1.2"], "dryRun": True, "maxDistanceMm": 2.0}
    )
    assert res["closedCount"] == 0 and res["unclosed"][0]["reason"] == "keepout"


# ------------------------------------------------------------------ pin audits


def test_escape_audit_flags_a_boxed_pin(pcbnew, board):
    res = _repair(board).escape_audit({"refs": ["U1"]})
    assert res["success"] and res["counts"]["boxed"] == 0, res
    p1 = _pad(board, "U1", "1")
    x, y = _xy(pcbnew, p1.GetPosition())
    bb = p1.GetBoundingBox()
    half = pcbnew.ToMM(bb.GetWidth()) / 2
    # wall of A copper in front of pin 1 (outward is -x on the left row) and B under the body
    _track(pcbnew, board, "A", (x - half - 0.35, y - 2), (x - half - 0.35, y + 2))
    _track(pcbnew, board, "B", (x + half + 0.3, y - 2), (x + half + 0.3, y + 2))
    res = _repair(board).escape_audit({"refs": ["U1"]})
    boxed = {b["pin"]: b for b in res["boxed"]}
    assert "U1.1" in boxed, res
    assert set(boxed["U1.1"]["boxedBy"]) >= {"A", "B"}
    assert "U1.1 boxed by" in res["message"]
    assert "U1.10" not in boxed  # the other row escapes


def test_escape_audit_counts_a_pad_touching_its_pour_as_connected(pcbnew, board):
    """#32: the fill meets the pad's edge although the pad centre lies outside it."""
    pad = _pad(board, "R1", "2")
    px, _ = _xy(pcbnew, pad.GetPosition())
    z = pcbnew.ZONE(board)
    z.SetLayer(pcbnew.F_Cu)
    z.SetNet(board.FindNet("GND"))
    z.SetPadConnection(pcbnew.ZONE_CONNECTION_FULL)
    # the pour's right edge cuts through R1.2, short of its centre
    for x, y in [(6, 6), (px - 0.2, 6), (px - 0.2, 14), (6, 14)]:
        z.AppendCorner(_v(pcbnew, x, y), -1)
    board.Add(z)
    # tracks and vias may not escape anywhere near R1, the pour may
    ka = pcbnew.ZONE(board)
    ka.SetIsRuleArea(True)
    ka.SetDoNotAllowTracks(True)
    ka.SetDoNotAllowVias(True)
    ka.SetDoNotAllowZoneFills(False)
    ka.SetDoNotAllowPads(False)
    ka.SetDoNotAllowFootprints(False)
    ls = pcbnew.LSET()
    for lid in board.GetEnabledLayers().CuStack():
        ls.AddLayer(lid)
    ka.SetLayerSet(ls)
    for x, y in [(7, 7), (13, 7), (13, 13), (7, 13)]:
        ka.AppendCorner(_v(pcbnew, x, y), -1)
    board.Add(ka)
    pcbnew.ZONE_FILLER(board).Fill(board.Zones())
    assert not z.HitTestFilledArea(pcbnew.F_Cu, pad.GetPosition(), 0)  # centre not in fill
    res = _repair(board).escape_audit({"refs": ["R1"], "nets": ["GND"], "includeOk": True})
    assert res["success"] and res["counts"]["boxed"] == 0, res
    ok = {r["pin"]: r for r in res["ok"]}
    assert "pour" in ok["R1.2"]["escapes"]
    # without the pour the same pin is boxed in by the keepout
    board.Delete(z)
    res = _repair(board).escape_audit({"refs": ["R1"], "nets": ["GND"]})
    assert res["counts"]["boxed"] == 1, res


def test_check_decap_orientation(pcbnew, board):
    res = _repair(board).check_decap_orientation({"refs": ["U1"]})
    assert res["success"] and res["counts"]["swapped"] == 1, res
    row = res["swapped"][0]
    assert row["cap"] == "C1" and row["ic"] == "U1" and "rotate C1" in row["fix"]
    c1 = board.FindFootprintByReference("C1")
    c1.SetOrientationDegrees(c1.GetOrientationDegrees() + 180)
    res = _repair(board).check_decap_orientation({"refs": ["U1"], "includeOk": True})
    assert res["counts"] == {"checked": 1, "swapped": 0}


# ------------------------------------------------------------------ delete_trace


def test_delete_trace_accepts_a_unique_uuid_prefix(pcbnew, board):
    from commands.routing import RoutingCommands

    t = _track(pcbnew, board, "A", (2, 2), (4, 2))
    rc = RoutingCommands(board)
    assert rc.delete_trace({"traceUuid": "zz"})["success"] is False
    res = rc.delete_trace({"traceUuid": _uuid(t)[:8]})
    assert res["success"] and res["uuid"] == _uuid(t)
    assert all(_uuid(x) != res["uuid"] for x in board.GetTracks())


def test_delete_trace_by_position_names_the_item_and_refuses_ties(pcbnew, board):
    """#23: delete_trace {position} said nothing about what it deleted."""
    from commands.routing import RoutingCommands

    a1 = _track(pcbnew, board, "A", (2, 30), (6, 30), width=0.2)
    a2 = _track(pcbnew, board, "A", (6, 30), (9, 30), width=0.2)
    b = _track(pcbnew, board, "B", (2, 32), (9, 32), width=0.4)
    rc = RoutingCommands(board)
    # too far: 0.8 mm from B's edge with the default 0.5 mm tolerance
    miss = rc.delete_trace({"position": {"x": 4, "y": 33}})
    assert miss["success"] is False and miss["message"] == "No track found"
    assert miss["nearest"]["uuid"] == _uuid(b) and miss["nearest"]["distanceMm"] == 0.8
    # the joint of a1 and a2: a tie, nothing deleted
    tie = rc.delete_trace({"position": {"x": 6, "y": 30}})
    assert tie["success"] is False and len(tie["candidates"]) == 2
    assert {c["uuid"] for c in tie["candidates"]} == {_uuid(a1), _uuid(a2)}
    assert len(board.GetTracks()) >= 3
    # a larger tolerance reaches B; the reply names it
    res = rc.delete_trace({"position": {"x": 4, "y": 33, "unit": "mm"}, "tolerance": 1})
    assert res["success"], res
    d = res["deleted"]
    assert d["uuid"] == _uuid(b) and d["net"] == "B" and d["layer"] == "F.Cu"
    assert d["start"] == [2, 32] and d["end"] == [9, 32] and res["distanceMm"] == 0.8
    assert "B" in res["message"] and _uuid(b) in res["message"]
    assert _uuid(b) not in {_uuid(t) for t in board.GetTracks()}
    # unit defaults to mm (a missing unit used to raise KeyError)
    res = rc.delete_trace({"position": {"x": 3, "y": 30.05}})
    assert res["success"] and res["uuid"] == _uuid(a1)


def test_merge_routes_copies_zones_inside_the_region(pcbnew, board, tmp_path):
    src = pcbnew.LoadBoard(board.GetFileName())
    z = pcbnew.ZONE(src)
    z.SetLayer(pcbnew.F_Cu)
    z.SetNet(src.FindNet("A"))
    for x, y in [(16, 2), (22, 2), (22, 6), (16, 6)]:
        z.AppendCorner(_v(pcbnew, x, y), -1)
    src.Add(z)
    zu = _uuid(z)
    src_path = tmp_path / "zones.kicad_pcb"
    pcbnew.SaveBoard(str(src_path), src)
    region = {"x1": 15, "y1": 1, "x2": 30, "y2": 9}
    res = _repair(board).merge_routes(
        {"fromBoard": str(src_path), "region": region, "includeZones": True}
    )
    assert res["success"] and res["zones"] == {"removed": 0, "added": 1}, res
    zones = {_uuid(x): x for x in board.Zones()}
    assert zu in zones and zones[zu].GetNetname() == "A"
    assert zones[zu].Outline().COutline(0).PointCount() == 4
    # the In1 plane is not inside the region and stays
    assert len(zones) == 2
