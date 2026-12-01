"""Real-pcbnew tests for the astar4 workstream (spec 2.10 / MCP_ISSUES #57, #60, #61, #25 and
the relaxed path of spec 3.4): relaxed paths, per-class neck-down, DRC-legal copper with
margin (hole clearance, PTH pegs) checked with kicad-cli, off-grid escape channels, the
multi-resolution grid and rerouteWith: 'freerouting'.

Requires KICAD_USE_REAL_PCBNEW=1 and KiCad's stock Resistor_SMD library.
"""

import importlib.util
import json
import math
import os
import sys
from pathlib import Path

import pytest

PYTHON_DIR = Path(__file__).parent.parent / "python"
sys.path.insert(0, str(PYTHON_DIR))

pytestmark = [pytest.mark.integration, pytest.mark.real_pcbnew]


@pytest.fixture(autouse=True)
def require_real_pcbnew() -> None:
    if os.environ.get("KICAD_USE_REAL_PCBNEW") != "1":
        pytest.skip("requires KICAD_USE_REAL_PCBNEW=1")


@pytest.fixture
def pcbnew():
    import pcbnew as real

    return real


def _base():
    spec = importlib.util.spec_from_file_location(
        "_routing_real_base_a4", Path(__file__).parent / "test_routing_workflows_real.py"
    )
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture
def base():
    return _base()


def _rc(board):
    from commands.astar_router import RouterCommands

    return RouterCommands(board)


def _v(pcbnew, x, y):
    return pcbnew.VECTOR2I(pcbnew.FromMM(x), pcbnew.FromMM(y))


def _net(pcbnew, board, name):
    """The net ``name``, added when missing (a saved board drops nets no pad uses)."""
    net = board.FindNet(name)
    if net is None:
        net = pcbnew.NETINFO_ITEM(board, name)
        board.Add(net)
    return net


def _via(pcbnew, board, net, x, y, size=0.6, drill=0.3, locked=False):
    v = pcbnew.PCB_VIA(board)
    v.SetPosition(_v(pcbnew, x, y))
    try:
        v.SetWidth(pcbnew.FromMM(size))
    except TypeError:
        v.SetWidth(pcbnew.F_Cu, pcbnew.FromMM(size))
    v.SetDrill(pcbnew.FromMM(drill))
    v.SetNet(board.FindNet(net))
    v.SetLocked(locked)
    board.Add(v)
    return v


SIG = {"net": "SIG", "from": {"ref": "R1", "pad": "2"}, "to": {"ref": "R2", "pad": "1"}}


# ------------------------------------------------------------------ relaxed path (3.4)


def test_relaxed_path_crosses_the_blocking_nets(pcbnew, tmp_path, base):
    """A full-height wall of OTHER on F.Cu: the hard router must go round nothing (it cannot:
    single layer), the relaxed path goes straight through and names the wall."""
    from commands.astar_router import relaxed_path

    board, _ = base._build(pcbnew, tmp_path, wall=(0.5, 29.5), gnd_zone=False)
    wall = [t for t in board.GetTracks() if t.GetNetname() == "OTHER"]
    assert len(wall) == 1
    wall_uuid = wall[0].m_Uuid.AsString()
    rc = _rc(board)
    hard = rc.route_connection({**SIG, "layersAllowed": ["F.Cu"], "dryRun": True})
    assert hard["success"] is False

    res = relaxed_path(board, "SIG", SIG["from"], SIG["to"], layers=["F.Cu"])
    assert res["success"] is True, res
    assert res["crossedNets"] == {"OTHER": [wall_uuid]}
    assert res["crossedItems"] == 1
    assert res["path"][0]["layer"] == "F.Cu" and len(res["path"]) >= 2
    assert res["lengthMm"] < 30  # straight through, not round the board
    assert [t for t in board.GetTracks() if t.GetNetname() == "SIG"] == []  # never written

    # route_connection relaxed mode (Code Mode: kicad.route_connection(relaxed=True))
    rc_res = rc.route_connection({**SIG, "layersAllowed": ["F.Cu"], "relaxed": True})
    assert rc_res["success"] is True and rc_res["written"] is False
    assert rc_res["relaxed"]["crossedNets"] == {"OTHER": [wall_uuid]}
    assert rc_res["path"]


def test_relaxed_path_keeps_locked_copper_hard(pcbnew, tmp_path, base):
    from commands.astar_router import relaxed_path

    board, _ = base._build(pcbnew, tmp_path, wall=(0.5, 29.5), gnd_zone=False)
    for t in board.GetTracks():
        t.SetLocked(True)
    res = relaxed_path(board, "SIG", SIG["from"], SIG["to"], layers=["F.Cu"])
    assert res["success"] is False
    # with B.Cu it goes under the locked wall and crosses nothing
    res2 = relaxed_path(board, "SIG", SIG["from"], SIG["to"], layers=["F.Cu", "B.Cu"])
    assert res2["success"] is True, res2
    assert res2["crossedNets"] == {}


# ------------------------------------------------------- off-grid channel / multi-res (#60)


def _channel_board(pcbnew, tmp_path, base, xc=8.9375):
    """SIG pad R1.2 (8.9125, 15; copper x 8.4 .. 9.425) boxed in by OTHER copper (0.2 mm
    tracks) except a 0.6 mm long channel straight up whose legal centreline window is
    ``xc`` +- 0.0075 (15 um wide; 8.9375 lies between the 0.025 mm grid lines 8.925 and
    8.95, so no grid line of 0.1/0.05/0.025 fits; 9.4375 is just beside the pad edge)."""
    from utils import copper_geometry as cg

    board, path = base._build(pcbnew, tmp_path, gnd_zone=False)
    other = _net(pcbnew, board, "OTHER")
    w = 0.2
    rules = cg.Rules(board).for_net("SIG")
    need = rules["clearance"] + rules["track_width"] / 2 + w / 2
    xl, xr = xc - need - 0.0075, xc + need + 0.0075  # half window 0.0075
    x_right = max(9.8, xr + 0.45)
    for a, b in [
        ((xl, 13.95), (8.0, 13.95)),
        ((8.0, 13.95), (8.0, 16.05)),
        ((8.0, 16.05), (x_right, 16.05)),
        ((x_right, 16.05), (x_right, 13.95)),
        ((x_right, 13.95), (xr, 13.95)),
        ((xl, 13.95), (xl, 13.35)),
        ((xr, 13.95), (xr, 13.35)),
    ]:
        base._track(pcbnew, board, other, a, b, pcbnew.F_Cu, width=w)
    pcbnew.SaveBoard(str(path), board)
    return pcbnew.LoadBoard(str(path)), path


@pytest.mark.parametrize("xc", [8.9375, 9.4375])
def test_off_grid_channel_narrower_than_the_grid_routes(pcbnew, tmp_path, base, xc):
    board, path = _channel_board(pcbnew, tmp_path, base, xc)
    rc = _rc(board)
    req = {**SIG, "layersAllowed": ["F.Cu"], "maxSeconds": 120}
    off = rc.route_connection({**req, "channelEscapes": False, "dryRun": True})
    assert off["success"] is False  # the grid alone cannot leave the pad
    res = rc.route_connection({**req, "detail": "full"})
    assert res["success"] is True, res
    assert any(a.get("channelEscape") for a in res["stats"]["attempts"]), res["stats"]
    # the stub runs on the exact free centreline (xc +- 0.0075)
    tracks = [t for t in board.GetTracks() if t.GetNetname() == "SIG"]
    xs = [
        pcbnew.ToMM(t.GetStart().x)
        for t in tracks
        if abs(t.GetStart().x - t.GetEnd().x) < 10
        and min(t.GetStart().y, t.GetEnd().y)
        < pcbnew.FromMM(13.6)
        < max(t.GetStart().y, t.GetEnd().y)
    ]
    assert xs and all(xc - 0.0075 <= x <= xc + 0.0075 for x in xs), xs
    _assert_drc_clean(board, path, {"SIG"})


def test_multires_grid_is_bounded_and_routes(pcbnew, tmp_path, base):
    board, _ = base._build(pcbnew, tmp_path, wall=(2, 24))
    rc = _rc(board)
    req = {**SIG, "layersAllowed": ["F.Cu"], "gridStep": 0.02, "dryRun": True, "detail": "full"}
    res = rc.route_connection({**req, "multiRes": True, "searchMargin": 14})
    assert res["success"] is True, res
    mr = res["stats"]["attempts"][-1]["multiRes"]
    assert mr["fineStep"] == 0.02 and mr["coarseStep"] > 0.02
    assert mr["cells"] < mr["fineCells"] / 3, mr
    assert res["lengthMm"] > 27  # around the wall end


def _assert_drc_clean(board, path, nets, types=("clearance", "hole_clearance", "track_width")):
    """kicad-cli DRC (hidden) on the in-memory board: no violation of ``types`` touching
    copper of ``nets``."""
    from utils import hidden_windows
    from utils.route_audit import drc_report_for_board

    hidden_windows.install()
    report, info = drc_report_for_board(board, str(path), refill=True)
    assert report is not None, info
    uuids = {t.m_Uuid.AsString() for t in board.GetTracks() if t.GetNetname() in nets}
    bad = [
        v
        for v in report.get("violations", [])
        if v.get("type") in types and any(i.get("uuid") in uuids for i in v.get("items", []))
    ]
    assert not bad, json.dumps(bad[:3], indent=1)


# ------------------------------------------------------------------ #25 defensive


def test_anchor_on_the_window_border_does_not_index_off_the_grid(pcbnew, tmp_path, base):
    """MCP_ISSUES #25: connected copper of the start ending right on the search window's edge
    put a start anchor on the blocked border ring; expanding it stepped off the grid
    (IndexError on the last layer). Such anchors are now outside the window."""
    board, path = base._build(pcbnew, tmp_path, gnd_zone=False)
    sig = board.FindNet("SIG")
    # a SIG stub from R2.1 (31.0875, 15) to the window's right edge (searchMargin 3)
    base._track(pcbnew, board, sig, (31.0875, 15.0), (34.0875, 15.0), pcbnew.F_Cu)
    rc = _rc(board)
    res = rc.route_connection(
        {
            "net": "SIG",
            "from": {"ref": "R2", "pad": "1"},
            "to": {"ref": "R1", "pad": "2"},
            "layersAllowed": ["F.Cu"],
            "searchMargin": 3,
            "dryRun": True,
        }
    )
    assert res["success"] is True, res
    # the planner directly: a lone start anchor on the border is reported, not a crash
    ctx = rc._context()
    opts = rc._options(ctx, "SIG", {"layersAllowed": ["F.Cu"]})
    plan, st = rc._plan(
        ctx,
        "SIG",
        [(20.0, 15.0, "F.Cu")],
        [(12.0, 15.0, "F.Cu")],
        opts,
        (),
        (10.0, 10.0, 20.0, 20.0),
    )
    assert plan is None and "outside the search window" in st["reason"]


# ------------------------------------------------------------- DRC mismatches (2.10, #57)


def _project(path, default=None, classes=(), patterns=(), rules=None, dru=None, neck=None):
    """Write <board>.kicad_pro (net classes, patterns, board rules), optionally a .kicad_dru
    and the MCP neckDown settings next to the board file ``path``."""
    from utils import mcp_project_settings
    from utils.kicad_project import new_project_settings

    pro = Path(str(path)[: -len(".kicad_pcb")] + ".kicad_pro")
    data = new_project_settings(pro.name)
    if default:
        data["net_settings"]["classes"][0].update(default)
    base_cls = dict(data["net_settings"]["classes"][0])
    for i, cls in enumerate(classes):
        entry = dict(base_cls, priority=i)
        entry.update(cls)
        data["net_settings"]["classes"].append(entry)
    data["net_settings"]["netclass_patterns"] = [{"netclass": c, "pattern": p} for p, c in patterns]
    if rules:
        data["board"].setdefault("design_settings", {}).setdefault("rules", {}).update(rules)
    pro.write_text(json.dumps(data, indent=2), encoding="utf-8")
    if dru is not None:
        Path(str(pro)[: -len(".kicad_pro")] + ".kicad_dru").write_text(dru, encoding="utf-8")
    if neck is not None:
        mcp_project_settings.update(str(path), "neckDown", neck)


def _sig_tracks(pcbnew, board, net="SIG"):
    return [t for t in board.GetTracks() if t.GetNetname() == net and t.GetClass() != "PCB_VIA"]


def _pocket_board(pcbnew, tmp_path, base, slot_half):
    """R1.2 (SIG) inside a closed F.Cu ring of OTHER copper, so the route must drop a via
    inside the ring. On B.Cu, OTHER copper leaves only a slot at y = 15 whose centre is
    ``slot_half`` mm from the slot's copper edges. Rules: clearance 0.1, via 0.5/0.25,
    min_hole_clearance 0.25: a via there needs 0.25 + 0.1 = 0.35 from copper (copper rule)
    but 0.125 + 0.25 = 0.375 (hole rule)."""
    board, path = base._build(pcbnew, tmp_path, gnd_zone=False)
    other = _net(pcbnew, board, "OTHER")
    ring = [((7.9, 13.0), (10.6, 13.0)), ((10.6, 13.0), (10.6, 17.0))]
    ring += [((10.6, 17.0), (7.9, 17.0)), ((7.9, 17.0), (7.9, 13.0))]
    for a, b in ring:
        base._track(pcbnew, board, other, a, b, pcbnew.F_Cu, width=0.2)
    yb, yc = 15.0 - slot_half - 0.1, 15.0 + slot_half + 0.1
    for y, w in ((13.6, 1.0), (yb, 0.2), (yc, 0.2), (16.4, 1.0)):
        base._track(pcbnew, board, other, (7.9, y), (10.6, y), pcbnew.B_Cu, width=w)
    pcbnew.SaveBoard(str(path), board)
    _project(
        path,
        default={"clearance": 0.1, "track_width": 0.15, "via_diameter": 0.5, "via_drill": 0.25},
        rules={
            "min_hole_clearance": 0.25,
            "min_hole_to_hole": 0.25,
            "min_clearance": 0.0,
            "min_track_width": 0.1,
        },
    )
    return pcbnew.LoadBoard(str(path)), path


@pytest.mark.parametrize("slot_half", [0.37, 0.41])
def test_new_via_keeps_hole_clearance_from_other_copper(pcbnew, tmp_path, base, slot_half):
    """#57 'tracks 0.242-0.249 mm from other nets' via drills': the via's own drill must
    keep min_hole_clearance from other-net copper. A 0.37 mm slot is copper-legal for a
    0.5/0.25 via (0.35) but not hole-legal (0.375): the router must not use it; a 0.41 mm
    slot is legal for both. Either way kicad-cli DRC finds nothing on SIG."""
    board, path = _pocket_board(pcbnew, tmp_path, base, slot_half)
    rc = _rc(board)
    res = rc.route_connection({**SIG, "maxSeconds": 120})
    if slot_half > 0.4:
        assert res["success"] is True, res
        assert res["vias"] >= 2
    vias = [t for t in board.GetTracks() if t.GetNetname() == "SIG" and t.GetClass() == "PCB_VIA"]
    for v in vias:  # no via inside the pocket's slot unless hole-legal
        y = pcbnew.ToMM(v.GetPosition().y)
        x = pcbnew.ToMM(v.GetPosition().x)
        if 7.9 < x < 10.6 and 13.0 < y < 17.0:
            assert slot_half > 0.39, (x, y)
    _assert_drc_clean(board, path, {"SIG"})


def test_route_nets_final_check_accepts_its_own_vias(pcbnew, tmp_path, base):
    """The check of the written copper runs on a model that already holds the new vias:
    a via's own drill is not a hole-to-hole violation (route_nets with layer changes)."""
    from commands.route_nets import NetsRouter

    board, path = _pocket_board(pcbnew, tmp_path, base, 0.41)
    rc = _rc(board)
    out = NetsRouter(rc).route_nets({"nets": ["SIG"], "maxSeconds": 120})
    row = [r for r in out["nets"] if r["net"] == "SIG"][0]
    assert row["status"] == "routed", row
    assert row["vias"] >= 2
    _assert_drc_clean(board, path, {"SIG"})


def test_neck_down_is_per_class_and_only_near_pads(pcbnew, tmp_path, base):
    """#57: the neck-down of the net's own class (not Default's), only within withinMm of a
    pad; a class without a neckDown is never necked even when Default has one."""
    board, path = base._build(pcbnew, tmp_path, gnd_zone=False)
    _project(
        path,
        classes=[
            {"name": "NK_WIDE", "track_width": 0.4, "clearance": 0.15},
            {"name": "NK_PLAIN", "track_width": 0.3, "clearance": 0.15},
        ],
        patterns=[("SI.", "NK_WIDE"), ("BUS\\d", "NK_PLAIN")],
        neck={
            "Default": {"width": 0.1, "withinMm": 1.0, "mode": "always"},
            "NK_WIDE": {"width": 0.2, "withinMm": 1.0, "mode": "always"},
        },
    )
    board = pcbnew.LoadBoard(str(path))
    rc = _rc(board)
    res = rc.route_connection({**SIG, "layersAllowed": ["F.Cu"]})
    assert res["success"] is True, res
    assert "NK_WIDE" in res["neckDown"]["source"] and res["neckDown"]["width"] == 0.2
    pads = [
        (pcbnew.ToMM(p.GetPosition().x), pcbnew.ToMM(p.GetPosition().y))
        for fp in board.GetFootprints()
        for p in fp.Pads()
        if p.GetNetname() == "SIG"
    ]
    widths = set()
    for t in _sig_tracks(pcbnew, board):
        w = round(pcbnew.ToMM(t.GetWidth()), 4)
        widths.add(w)
        if w < 0.4:
            for q in (t.GetStart(), t.GetEnd()):
                x, y = pcbnew.ToMM(q.x), pcbnew.ToMM(q.y)
                assert min(math.hypot(x - px, y - py) for px, py in pads) <= 1.0 + 1e-3
    assert widths <= {0.4, 0.2} and 0.4 in widths, widths
    longest_neck = max(
        (t.GetLength() / 1e6 for t in _sig_tracks(pcbnew, board) if t.GetWidth() < 390000),
        default=0,
    )
    assert longest_neck <= 2.0 + 1e-3  # never an 8.1 mm segment at neck width
    # BUS1's class has no neckDown: Default's 0.1 must not be used
    res2 = rc.route_connection(
        {"net": "BUS1", "from": {"ref": "R3", "pad": "1"}, "to": {"ref": "R4", "pad": "1"}}
    )
    assert res2["success"] is True, res2
    assert "neckDown" not in res2
    bus = {round(pcbnew.ToMM(t.GetWidth()), 4) for t in _sig_tracks(pcbnew, board, "BUS1")}
    assert bus == {0.3}, bus
    _assert_drc_clean(board, path, {"SIG", "BUS1"}, types=("clearance", "hole_clearance"))


def _peg_footprint(pcbnew, board, x, y, net):
    """A SATA-shell style GND peg: plated oval slot 0.9 x 2.4 in an oval pad 1.6 x 3.2, pad
    rotated 270 in a footprint rotated -90 (J401 of BC_Player v2)."""
    fp = pcbnew.FOOTPRINT(board)
    fp.SetReference("J9")
    pad = pcbnew.PAD(fp)
    pad.SetNumber("15")
    pad.SetAttribute(pcbnew.PAD_ATTRIB_PTH)
    pad.SetShape(pcbnew.F_Cu, pcbnew.PAD_SHAPE_OVAL)
    pad.SetSize(pcbnew.F_Cu, pcbnew.VECTOR2I(pcbnew.FromMM(1.6), pcbnew.FromMM(3.2)))
    pad.SetDrillShape(pcbnew.PAD_DRILL_SHAPE_OBLONG)
    pad.SetDrillSize(pcbnew.VECTOR2I(pcbnew.FromMM(0.9), pcbnew.FromMM(2.4)))
    pad.SetLayerSet(pad.PTHMask())
    fp.Add(pad)
    board.Add(fp)
    fp.SetPosition(_v(pcbnew, x, y))
    pad.SetOrientationDegrees(270)
    fp.SetOrientationDegrees(-90)
    pad.SetNet(net)
    return fp


def test_via_keeps_class_clearance_from_a_pth_peg(pcbnew, tmp_path, base):
    """#57 'a via 0.174 mm from a PTH peg against a 0.2 mm class clearance': a PWR_HI-like
    class (regex pattern, clearance 0.2, via 0.8/0.4) routed past an oval-slot GND peg in a
    rotated footprint, under a full-height F.Cu wall, is DRC-clean."""
    board, path = base._build(pcbnew, tmp_path, wall=(0.5, 29.5), gnd_zone=False)
    _peg_footprint(pcbnew, board, 21.6, 15.0, board.FindNet("GND"))
    pcbnew.SaveBoard(str(path), board)
    _project(
        path,
        classes=[
            {
                "name": "PEG_HI",
                "track_width": 0.3,
                "clearance": 0.2,
                "via_diameter": 0.8,
                "via_drill": 0.4,
            }
        ],
        patterns=[("S[I]G", "PEG_HI")],
        rules={"min_hole_clearance": 0.25, "min_hole_to_hole": 0.25},
    )
    board = pcbnew.LoadBoard(str(path))
    rc = _rc(board)
    res = rc.route_connection({**SIG, "maxSeconds": 120})
    assert res["success"] is True, res
    assert res["vias"] >= 2
    _assert_drc_clean(board, path, {"SIG"})


def test_written_copper_is_checked_with_the_dru_rules(pcbnew, tmp_path, base):
    """A .kicad_dru clearance rule the grid does not know (SIG to OTHER >= 3 mm): the copper
    as written fails the exact check, so route_connection reverts it and route_nets rejects
    the net; the board keeps no SIG copper."""
    board, path = base._build(pcbnew, tmp_path, wall=(2, 24), gnd_zone=False)
    rule = (
        "(version 1)\n"
        '(rule "sig_far"\n'
        "  (condition \"A.NetName == 'SIG' && B.NetName == 'OTHER'\")\n"
        "  (constraint clearance (min 3mm)))\n"
    )
    _project(path, dru=rule)
    board = pcbnew.LoadBoard(str(path))
    rc = _rc(board)
    res = rc.route_connection({**SIG, "layersAllowed": ["F.Cu"]})
    assert res["success"] is False and res["written"] is False, res
    assert res["drcCheck"]["count"] >= 1 and res["drcCheck"]["nets"] == ["SIG"]
    assert _sig_tracks(pcbnew, board) == []

    from commands.route_nets import NetsRouter

    out = NetsRouter(rc).route_nets({"nets": ["SIG"], "layersAllowed": ["F.Cu"]})
    row = [r for r in out["nets"] if r["net"] == "SIG"][0]
    assert row["status"] == "rejected" and ".kicad_dru" in row["reason"], row
    assert _sig_tracks(pcbnew, board) == []


# ------------------------------------------------- rerouteWith: 'freerouting' (#61)


def _reroute_board(pcbnew, tmp_path, base, b_keepout):
    """SIG (R1.2 -> R2.1, F.Cu only) is cut by OTHER's F.Cu track R5.1 -> R6.1 at x = 20.
    With ``b_keepout`` rule areas forbid tracks on B.Cu and on F.Cu beyond SIG's ends, so
    nothing can cross SIG."""
    from utils.footprint_swap import load_library_footprint

    board, path = base._build(pcbnew, tmp_path, gnd_zone=False)
    lib = str(base._footprint_dir("Resistor_SMD"))
    other = _net(pcbnew, board, "OTHER")
    for ref, y in (("R5", 4.0), ("R6", 26.0)):
        fp = load_library_footprint(lib, "R_0805_2012Metric")
        fp.SetReference(ref)
        fp.SetFPID(pcbnew.LIB_ID("Resistor_SMD", "R_0805_2012Metric"))
        fp.SetPosition(_v(pcbnew, 20.9125, y))
        board.Add(fp)
        for pad in fp.Pads():
            pad.SetNet(other if pad.GetNumber() == "1" else _net(pcbnew, board, "GND"))
    # full height, so SIG cannot go round it on F.Cu
    base._track(pcbnew, board, other, (20.0, 0.8), (20.0, 29.2), pcbnew.F_Cu)
    if b_keepout:
        # no tracks on B.Cu, nor on F.Cu beyond SIG's ends: OTHER cannot cross SIG again
        for layer, (x0, x1) in (
            (pcbnew.B_Cu, (-1, 41)),
            (pcbnew.F_Cu, (-1, 8.3)),
            (pcbnew.F_Cu, (31.7, 41)),
        ):
            zone = pcbnew.ZONE(board)
            zone.SetIsRuleArea(True)
            zone.SetLayer(layer)
            zone.SetDoNotAllowTracks(True)
            zone.SetDoNotAllowVias(True)
            zone.SetDoNotAllowPads(False)
            zone.SetDoNotAllowZoneFills(False)
            outline = zone.Outline()
            outline.NewOutline()
            for x, y in [(x0, -1), (x1, -1), (x1, 31), (x0, 31)]:
                outline.Append(pcbnew.FromMM(x), pcbnew.FromMM(y))
            board.Add(zone)
    pcbnew.SaveBoard(str(path), board)
    (Path(str(path)[: -len(".kicad_pcb")] + ".kicad_pro")).write_text("{}\n", encoding="utf-8")
    return path


def _iface(path):
    from unittest.mock import patch

    from kicad_interface import KiCADInterface
    from utils import hidden_windows

    hidden_windows.install()
    with patch("kicad_interface.USE_IPC_BACKEND", False):
        iface = KiCADInterface()
    opened = iface.handle_command("open_board", {"boardPath": str(path)})
    assert opened.get("success"), opened
    return iface


def _freerouting_ready():
    from commands.freerouting import FreeroutingCommands

    try:
        return bool(FreeroutingCommands(None).check_freerouting({}).get("ready"))
    except Exception:
        return False


@pytest.mark.parametrize("b_keepout", [False, True])
def test_reroute_with_freerouting_keeps_or_reverts(pcbnew, tmp_path, base, b_keepout):
    """#61: rip within ripupRadius, route the stuck net with A*, Freerouting re-routes the
    ripped net, the keep rule decides. Without the B.Cu keepout OTHER crosses SIG on B.Cu:
    one open fewer, kept. With it OTHER cannot be re-routed: no fewer opens, reverted to the
    checkpoint (the board is as before)."""
    if not _freerouting_ready():
        pytest.skip("Freerouting (java + jar) is not available")
    path = _reroute_board(pcbnew, tmp_path, base, b_keepout)
    iface = _iface(path)
    tracks_before = sorted(t.m_Uuid.AsString() for t in iface.board.GetTracks())
    res = iface.handle_command(
        "route_connection",
        {
            **SIG,
            "layersAllowed": ["F.Cu"],
            "ripupRadius": 12,
            "rerouteWith": "freerouting",
            "rerouteSeconds": 30,
        },
    )
    rip = res.get("ripup") or {}
    assert rip.get("rerouteWith") == "freerouting" and rip.get("rippedNets") == ["OTHER"], res
    keep = res["keep"]
    opens = keep["before"]["realOpens"]
    assert opens >= 1, keep
    board = iface.board
    if not b_keepout:
        assert res["success"] is True and keep["kept"] is True and res["written"] is True, res
        assert keep["after"]["realOpens"] == opens - 1
        nets = {t.GetNetname() for t in board.GetTracks()}
        assert {"SIG", "OTHER"} <= nets
    else:
        dbg = [
            (t.GetNetname(), board.GetLayerName(t.GetLayer()), t.GetClass())
            for t in board.GetTracks()
            if t.GetNetname() == "OTHER"
        ]
        assert res["success"] is False and keep["kept"] is False, (rip, keep, dbg)
        assert rip.get("reverted")
        # reverted to the checkpoint: the same copper as before the call
        assert sorted(t.m_Uuid.AsString() for t in board.GetTracks()) == tracks_before
