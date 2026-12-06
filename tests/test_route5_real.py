"""Real-pcbnew tests for the round-5 route workstream (route_connection): blockedByLocked and
unlockRadius (MCP_ISSUES #83, #98), rerouteLayers (wishlist "Router speed plan" #9), point
islands and gap endpoints (#85, #119), direct links (#89), via clamp (#90), the plane-target
start probe (#105), ripCrossed, the stuck detector and the save hints (#99).

Requires KICAD_USE_REAL_PCBNEW=1 and KiCad's stock Resistor_SMD library.
"""

import importlib.util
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


@pytest.fixture(autouse=True)
def fresh_stuck():
    from commands.astar_extras import reset_stuck

    reset_stuck()
    yield
    reset_stuck()


@pytest.fixture
def pcbnew():
    import pcbnew as real

    return real


@pytest.fixture
def base():
    spec = importlib.util.spec_from_file_location(
        "_routing_real_base_r5", Path(__file__).parent / "test_routing_workflows_real.py"
    )
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _rc(board):
    from commands.astar_router import RouterCommands

    return RouterCommands(board)


def _v(pcbnew, x, y):
    return pcbnew.VECTOR2I(pcbnew.FromMM(x), pcbnew.FromMM(y))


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


# ------------------------------------------------------------- locked copper (#83, #98)


def test_locked_wall_is_named_and_unlock_radius_routes_through_it(pcbnew, tmp_path, base):
    board, _ = base._build(pcbnew, tmp_path, wall=(0.5, 29.5))
    wall = base._items(board, "OTHER")
    for t in wall:
        t.SetLocked(True)
    rc = _rc(board)
    req = {**SIG, "layersAllowed": ["F.Cu"], "searchMargin": 3}
    fail = rc.route_connection(req)
    assert fail["success"] is False
    locked = fail["diagnostics"]["blockedByLocked"]
    assert locked["nets"] == ["OTHER"] and locked["uuids"] == [wall[0].m_Uuid.AsString()]
    assert any("unlockRadius" in n for n in fail.get("notes", []))
    # plain ripupRadius never takes locked copper
    assert rc.route_connection({**req, "ripupRadius": 13})["ripup"]["ripped"] == 0
    # unlockRadius: rips the locked wall (keepIf defaults to fewerUnconnected) and routes
    res = rc.route_connection({**req, "unlockRadius": 13})
    assert res["success"] is True, res
    assert res["ripup"]["lockedRipped"] == 1 and res["ripup"]["rippedNets"] == ["OTHER"]
    assert res["keepIf"]["kept"] is True
    assert base._items(board, "SIG")
    assert res["_noBackup"] is True  # the in-memory rollback is the checkpoint (#99)


def test_unlock_nets_limits_what_may_be_ripped(pcbnew, tmp_path, base):
    board, _ = base._build(pcbnew, tmp_path, wall=(0.5, 29.5))
    for t in base._items(board, "OTHER"):
        t.SetLocked(True)
    rc = _rc(board)
    req = {**SIG, "layersAllowed": ["F.Cu"], "searchMargin": 3, "unlockRadius": 13}
    res = rc.route_connection({**req, "unlockNets": ["BUS1"]})
    assert res["success"] is False and res["ripup"]["ripped"] == 0
    assert len(base._items(board, "OTHER")) == 1


def test_ripped_locked_net_is_rerouted_at_its_width_on_the_hinted_layer(pcbnew, tmp_path, base):
    """BUS1 (R3.1 - R4.1) is a locked 0.4 mm track straight across the board at y = 25 on
    F.Cu; SIG must cross it from R1.2 to a point below it on F.Cu only. unlockRadius rips
    BUS1, routes SIG, re-routes BUS1 at 0.4 mm on B.Cu (rerouteLayers) and re-locks it."""
    board, _ = base._build(pcbnew, tmp_path, gnd_zone=False)
    r3 = [p for p in board.FindFootprintByReference("R3").Pads() if p.GetNumber() == "1"][0]
    r4 = [p for p in board.FindFootprintByReference("R4").Pads() if p.GetNumber() == "1"][0]
    t = pcbnew.PCB_TRACK(board)
    t.SetStart(r3.GetPosition())
    t.SetEnd(r4.GetPosition())
    t.SetWidth(pcbnew.FromMM(0.4))
    t.SetLayer(pcbnew.F_Cu)
    t.SetNet(board.FindNet("BUS1"))
    t.SetLocked(True)
    board.Add(t)
    board.BuildConnectivity()
    rc = _rc(board)
    req = {
        "net": "SIG",
        "from": {"ref": "R1", "pad": "2"},
        "to": {"x": 15.0, "y": 28.5, "layer": "F.Cu"},
        "layersAllowed": ["F.Cu"],
        "searchMargin": 2,
        "maxSeconds": 60,
    }
    assert rc.route_connection(req)["success"] is False
    res = rc.route_connection(
        {
            **req,
            "unlockRadius": 4,
            # a point target: the open count cannot fall, so keep unless it rises
            "keepIf": "noNewUnconnected",
            "rerouteLayers": {"BUS1": ["F.Cu", "B.Cu"]},
        }
    )
    assert res["success"] is True, res
    row = [r for r in res["ripup"]["rerouted"] if r["net"] == "BUS1"][0]
    assert row["success"] is True and row["widths"] == [0.4]
    assert row["layers"] == ["F.Cu", "B.Cu"]
    bus = [it for it in base._items(board, "BUS1") if it.GetClass() != "PCB_VIA"]
    assert bus and all(abs(pcbnew.ToMM(it.GetWidth()) - 0.4) < 1e-6 for it in bus)
    assert all(it.IsLocked() for it in base._items(board, "BUS1"))


def test_reroute_layers_must_be_a_mapping(pcbnew, tmp_path, base):
    board, _ = base._build(pcbnew, tmp_path)
    res = _rc(board).route_connection({**SIG, "rerouteLayers": ["B.Cu"]})
    assert res["success"] is False and "rerouteLayers" in res["errorDetails"]


# ------------------------------------------------------------- point islands (#85, #119)


def test_from_point_on_its_own_island_routes_to_another_island(pcbnew, tmp_path, base):
    board, _ = base._build(pcbnew, tmp_path, gnd_zone=False)
    base._track(pcbnew, board, board.FindNet("SIG"), (8.9125, 15), (14, 15), pcbnew.F_Cu)
    _via(pcbnew, board, "SIG", 14, 15)
    board.BuildConnectivity()
    rc = _rc(board)
    res = rc.route_connection(
        {"net": "SIG", "from": {"x": 14, "y": 15, "layer": "F.Cu"}, "dryRun": True}
    )
    assert res["success"] is True, res
    assert res["to"] == "R2.1"
    assert res["lengthMm"] > 10  # not 0 mm to the via it starts on
    # two points on the same island are already connected
    same = rc.route_connection(
        {
            "net": "SIG",
            "from": {"x": 14, "y": 15, "layer": "F.Cu"},
            "to": {"x": 11, "y": 15, "layer": "F.Cu"},
        }
    )
    assert same["success"] is True and same["alreadyConnected"] is True


def test_gap_object_routes_island_to_island(pcbnew, tmp_path, base):
    board, _ = base._build(pcbnew, tmp_path, gnd_zone=False)
    rc = _rc(board)
    gap = {
        "gapMm": 21.15,
        "from": {"at": [9.425, 15.0], "kind": "pad", "layers": ["F.Cu"]},
        "to": {"at": [30.575, 15.0], "kind": "pad", "layers": ["F.Cu"]},
        "layer": "F.Cu",
    }
    res = rc.route_connection({"net": "SIG", "gap": gap})
    assert res["success"] is True, res
    assert res["from"].startswith("gap ")
    board.BuildConnectivity()
    assert rc.route_connection({"net": "SIG"})["alreadyConnected"] is True
    bad = rc.route_connection({"net": "SIG", "gap": gap, "from": {"ref": "R1", "pad": "2"}})
    assert bad["success"] is False and "gap replaces" in bad["errorDetails"]


# ------------------------------------------------------------- direct links (#89)


def test_direct_link_any_angle_with_exact_check(pcbnew, tmp_path, base):
    board, _ = base._build(pcbnew, tmp_path, gnd_zone=False)
    rc = _rc(board)
    req = {
        "net": "SIG",
        "from": {"ref": "R1", "pad": "2"},
        "to": {"x": 20, "y": 22, "layer": "F.Cu"},
    }
    res = rc.route_connection({**req, "direct": True})
    assert res["success"] is True, res
    tracks = base._items(board, "SIG")
    assert len(tracks) == 1 and res["segments"] == 1
    a, b = tracks[0].GetStart(), tracks[0].GetEnd()
    ang = math.degrees(math.atan2(b.y - a.y, b.x - a.x)) % 45
    assert 1 < ang < 44  # off the 45-degree grid
    # a wall in the way: refused with the violation, nothing written
    (tmp_path / "w").mkdir()
    board2, _ = base._build(pcbnew, tmp_path / "w", wall=(2, 28), gnd_zone=False)
    rc2 = _rc(board2)
    res2 = rc2.route_connection({**SIG, "direct": True})
    assert res2["success"] is False
    assert res2["diagnostics"]["direct"]["violation"]["obstacle"].endswith("[OTHER]")
    assert base._items(board2, "SIG") == []
    nope = rc.route_connection({"net": "SIG", "from": {"ref": "R1", "pad": "2"}, "direct": True})
    assert nope["success"] is False and "direct needs both ends" in nope["errorDetails"]


# ------------------------------------------------------------- via clamp (#90)


def test_vias_are_raised_to_the_board_minimum(pcbnew, tmp_path, base):
    board, _ = base._build(pcbnew, tmp_path, wall=(0.5, 29.5), gnd_zone=False)
    ds = board.GetDesignSettings()
    ds.m_MinThroughDrill = pcbnew.FromMM(0.3)
    ds.m_ViasMinSize = pcbnew.FromMM(0.5)
    ds.m_ViasMinAnnularWidth = pcbnew.FromMM(0.1)
    res = _rc(board).route_connection({**SIG, "via": {"size": 0.45, "drill": 0.2}})
    assert res["success"] is True, res
    assert any("raised to 0.5/0.3" in n for n in res.get("notes", []))
    vias = [t for t in base._items(board, "SIG") if t.GetClass() == "PCB_VIA"]
    assert vias
    for v in vias:
        assert abs(pcbnew.ToMM(v.GetDrillValue()) - 0.3) < 1e-6
        assert pcbnew.ToMM(v.GetWidth(pcbnew.F_Cu)) >= 0.5 - 1e-6


def test_clamp_via_unit():
    from utils.copper_geometry import clamp_via

    class R:
        min_through_drill = 0.3
        min_via_diameter = 0.45
        min_via_annular = 0.075

    assert clamp_via(R(), 0.6, 0.3) == (0.6, 0.3, None)
    size, drill, note = clamp_via(R(), 0.4, 0.2)
    assert (size, drill) == (0.45, 0.3) and "raised" in note


# ------------------------------------------------------------- plane probe (#105)


def _box_in(pcbnew, board, base, cx, cy, half, layers):
    net = board.FindNet("OTHER")
    if net is None:  # a saved board drops nets no item uses
        net = pcbnew.NETINFO_ITEM(board, "OTHER")
        board.Add(net)
    pts = [
        (cx - half, cy - half),
        (cx + half, cy - half),
        (cx + half, cy + half),
        (cx - half, cy + half),
    ]
    for lay in layers:
        for a, b in zip(pts, pts[1:] + pts[:1]):
            base._track(pcbnew, board, net, a, b, lay)


def test_plane_target_fails_fast_when_the_pad_is_boxed(pcbnew, tmp_path, base):
    """R1.1 (GND) walled in on both layers by an OTHER ring 1 mm around it, too tight for a
    via inside: the plane search answers from the probe at once, with blockers."""
    board, _ = base._build(pcbnew, tmp_path)
    _box_in(pcbnew, board, base, 7.0875, 15, 0.95, [pcbnew.F_Cu, pcbnew.B_Cu])
    pcbnew.ZONE_FILLER(board).Fill(board.Zones())
    board.BuildConnectivity()
    res = _rc(board).route_connection(
        {"net": "GND", "from": {"ref": "R1", "pad": "1"}, "to": {"plane": "B.Cu"}, "maxSeconds": 30}
    )
    assert res["success"] is False
    assert res["diagnostics"]["boxedEnd"] == "start"
    assert "boxed in" in res["errorDetails"]
    assert res["seconds"] < 10
    assert "OTHER" in res["diagnostics"]["blockers"]["byNet"]


# ------------------------------------------------------------- ripCrossed


def test_rip_crossed_rips_exactly_the_crossed_copper(pcbnew, tmp_path, base):
    board, _ = base._build(pcbnew, tmp_path, wall=(0.5, 29.5), gnd_zone=False)
    # a second OTHER track far away must survive
    base._track(pcbnew, board, board.FindNet("OTHER"), (36, 2), (36, 8), pcbnew.F_Cu)
    rc = _rc(board)
    req = {**SIG, "layersAllowed": ["F.Cu"], "searchMargin": 3}
    res = rc.route_connection({**req, "ripCrossed": True})
    assert res["success"] is True, res
    assert res["ripup"]["mode"] == "ripCrossed" and res["ripup"]["ripped"] == 1
    assert res["keepIf"]["kept"] is True
    left = base._items(board, "OTHER")
    assert len(left) == 1 and pcbnew.ToMM(left[0].GetStart().x) == pytest.approx(36)


# ------------------------------------------------------------- stuck detector / save hints


def test_stuck_detector_names_blockers_after_repeated_failures(pcbnew, tmp_path, base):
    board, _ = base._build(pcbnew, tmp_path, wall=(0.5, 29.5))
    for t in base._items(board, "OTHER"):
        t.SetLocked(True)
    rc = _rc(board)
    req = {**SIG, "layersAllowed": ["F.Cu"], "searchMargin": 3, "stuckAfter": 2}
    first = rc.route_connection(req)
    assert first["success"] is False and "stuck" not in first
    assert first["_skipAutoSave"] is True
    second = rc.route_connection(req)
    stuck = second["stuck"]
    assert stuck["pin"] in ("R1.2", "R2.1") and stuck["failures"] == 2
    assert stuck["blockersByKind"]["lockedCopper"]["nets"] == ["OTHER"]
    assert stuck["suggest"][0]["try"] == "unlockRadius"


# ------------------------------------------------------------- fanout_to_planes (#115, #90)


def _wson_board(pcbnew, tmp_path, base):
    from utils.footprint_swap import load_library_footprint

    board, path = base._build(pcbnew, tmp_path, gnd_zone=True)
    fp = load_library_footprint(
        str(base._footprint_dir("Package_SON")),
        "Texas_DSG0008A_WSON-8-1EP_2x2mm_P0.5mm_EP0.9x1.6mm",
    )
    fp.SetReference("U9")
    fp.SetPosition(_v(pcbnew, 20, 8))
    board.Add(fp)
    gnd = board.FindNet("GND")
    for pad in fp.Pads():
        if pad.GetNumber() == "9":
            pad.SetNet(gnd)
    return board


def test_fanout_small_exposed_pad_gets_one_centre_via(pcbnew, tmp_path, base):
    from commands.fanout import FanoutCommands

    board = _wson_board(pcbnew, tmp_path, base)
    res = FanoutCommands(board).fanout_to_planes(
        {"nets": ["GND"], "refs": ["U9"], "regionPolicy": "any", "dryRun": True}
    )
    assert res["success"] is True, res
    items = [i for i in res["items"] if i["pad"] == "U9.9"]
    assert len(items) == 1 and items[0]["kind"] == "exposedPadCentre", res
    assert items[0]["via"] == {"x": 20.0, "y": 8.0}
    assert "U9.9 (GND)" not in res["noRoom"]


def test_fanout_vias_respect_the_board_minimum_drill(pcbnew, tmp_path, base):
    from commands.fanout import FanoutCommands

    board = _wson_board(pcbnew, tmp_path, base)
    ds = board.GetDesignSettings()
    ds.m_MinThroughDrill = pcbnew.FromMM(0.3)
    ds.m_ViasMinSize = pcbnew.FromMM(0.5)
    ds.m_ViasMinAnnularWidth = pcbnew.FromMM(0.1)
    res = FanoutCommands(board).fanout_to_planes(
        {
            "nets": ["GND"],
            "refs": ["U9"],
            "regionPolicy": "any",
            "via": {"size": 0.45, "drill": 0.2},
        }
    )
    assert res["success"] is True and res["viaClamped"], res
    vias = [t for t in board.GetTracks() if t.GetClass() == "PCB_VIA"]
    assert vias and all(abs(pcbnew.ToMM(v.GetDrillValue()) - 0.3) < 1e-6 for v in vias)


# ------------------------------------------------------------- find_via_site (wishlist #13)


def _sites(board, params):
    from commands.via_site import ViaSiteCommands

    return ViaSiteCommands(board).find_via_site(params)


def test_find_via_site_ranks_clear_spots_in_the_plane(pcbnew, tmp_path, base):
    from utils import copper_geometry as cg

    board, _ = base._build(pcbnew, tmp_path, wall=(10, 20))
    res = _sites(
        board, {"near": {"ref": "R1", "pad": "1"}, "radius": 2.0, "connectTo": {"layer": "B.Cu"}}
    )
    assert res["success"] is True, res
    assert res["net"] == "GND" and res["connectTo"] == {"layer": "B.Cu", "zone": True}
    sites = res["sites"]
    assert 1 <= len(sites) <= 5
    assert [s["distMm"] for s in sites] == sorted(s["distMm"] for s in sites if s["stubClear"]) + [
        s["distMm"] for s in sites if not s["stubClear"]
    ]
    shapes, _ = cg.collect_copper(board, pcbnew)
    rules = cg.Rules(board)
    vr = res["via"]["size"] / 2
    for s in sites:
        assert math.hypot(s["x"] - 7.0875, s["y"] - 15) <= 2.0 + 1e-6
        for sh in shapes:
            if sh.net != "GND" and sh.layers:
                assert sh.distance(s["x"], s["y"]) - vr >= rules.clearance("GND", sh.net) - 1e-6
            if sh.net == "GND" and sh.role == "pad":  # avoidSmdPads: never on its own pad
                assert sh.distance(s["x"], s["y"]) >= vr - 1e-6
        for o in sites:
            if o is not s:
                assert math.hypot(s["x"] - o["x"], s["y"] - o["y"]) >= res["via"]["size"] - 1e-6
    assert res["rejected"].get("own SMD pad", 0) > 0
    assert res["rejected"].get("clearance", 0) > 0


def test_find_via_site_allows_via_in_pad_and_reports_why_nothing_fits(pcbnew, tmp_path, base):
    board, _ = base._build(pcbnew, tmp_path)
    on_pad = _sites(
        board,
        {"near": {"ref": "R1", "pad": "1"}, "radius": 0.2, "step": 0.05, "avoidSmdPads": False},
    )
    assert on_pad["success"] is True and on_pad["sites"][0]["distMm"] == 0
    none = _sites(board, {"near": {"ref": "R1", "pad": "1"}, "radius": 0.2, "step": 0.05})
    assert none["success"] is False and "own SMD pad" in none["message"]
    # SIG has no copper on B.Cu: a site must land on a SIG pad, which avoidSmdPads forbids
    sig = _sites(board, {"near": {"x": 20, "y": 15}, "net": "SIG", "connectTo": {"layer": "B.Cu"}})
    assert sig["success"] is False and sig["sites"] == []
    assert sig["rejected"].get("not on SIG copper of B.Cu", 0) > 0
    for bad in (
        {"near": {"x": 20, "y": 15}},  # no net
        {"near": {"x": 20, "y": 15}, "net": "SIG", "connectTo": {"layer": "In9.Cu"}},
        {"near": {"x": 20, "y": 15}, "net": "SIG", "radius": 0},
        {"near": {"x": 20, "y": 15}, "net": "NOPE"},
    ):
        out = _sites(board, bad)
        assert out["success"] is False and out["errorDetails"], bad


def test_find_via_site_raises_the_via_to_the_board_minimum(pcbnew, tmp_path, base):
    board, _ = base._build(pcbnew, tmp_path)
    ds = board.GetDesignSettings()
    ds.m_MinThroughDrill = pcbnew.FromMM(0.4)
    res = _sites(
        board, {"near": {"x": 20, "y": 10}, "net": "SIG", "via": {"size": 0.5, "drill": 0.2}}
    )
    assert res["success"] is True
    assert res["via"]["drill"] == pytest.approx(0.4)
    assert any("raised" in n for n in res["notes"])
    assert res["sites"][0]["distMm"] == 0


# ------------------------------------------------------------- USB-C jumpers (#109)


def _usbc_board(pcbnew, tmp_path, base):
    from utils.footprint_swap import load_library_footprint

    board, path = base._build(pcbnew, tmp_path, gnd_zone=False)
    nets = {}
    for n in ("DP", "DM", "CC1"):
        item = pcbnew.NETINFO_ITEM(board, n)
        board.Add(item)
        nets[n] = item
    fp = load_library_footprint(
        str(base._footprint_dir("Connector_USB")), "USB_C_Receptacle_HRO_TYPE-C-31-M-12"
    )
    fp.SetReference("J1")
    fp.SetPosition(pcbnew.VECTOR2I(pcbnew.FromMM(20), pcbnew.FromMM(20)))
    board.Add(fp)
    for pad in fp.Pads():
        n = {"A6": "DP", "B6": "DP", "A7": "DM", "B7": "DM", "A5": "CC1"}.get(pad.GetNumber())
        if n:
            pad.SetNet(nets[n])
    return board


def test_usbc_jumpers_join_each_b_pin_to_its_a_partner(pcbnew, tmp_path, base):
    from commands.diff_pair_router import DiffPairRouter

    board = _usbc_board(pcbnew, tmp_path, base)
    dp = DiffPairRouter(_rc(board))
    req = {
        "positiveNet": "DP",
        "negativeNet": "DM",
        "usbCJumper": "J1",
        "width": 0.2,
        "via": {"size": 0.45, "drill": 0.2},
    }
    dry = dp.route_diff_pair({**req, "dryRun": True})
    assert dry["success"] is True, dry
    assert base._items(board, "DP") == [] and dry["written"] is False
    res = dp.route_diff_pair(req)
    assert res["success"] is True, res
    rows = {r["net"]: r for r in res["usbCJumper"]}
    assert {r["status"] for r in rows.values()} == {"planned"}
    # the HRO row is A5 B7 A6 A7 B6 B5: both jumpers cross a pin, so both use vias, on
    # opposite sides of the row, and neither touches CC1 (A5)
    assert rows["DP"]["kind"] == rows["DM"]["kind"] == "via"
    assert {rows["DP"]["side"], rows["DM"]["side"]} == {"out", "in"}
    board.BuildConnectivity()
    for net, (a, b) in {"DP": ("A6", "B6"), "DM": ("A7", "B7")}.items():
        fp = board.FindFootprintByReference("J1")
        pa = [p for p in fp.Pads() if p.GetNumber() == a][0]
        pb = [p for p in fp.Pads() if p.GetNumber() == b][0]
        got = {i.m_Uuid.AsString() for i in board.GetConnectivity().GetConnectedItems(pa)}
        assert pb.m_Uuid.AsString() in got, net
    # a second call: nothing left to join
    again = dp.route_diff_pair(req)
    assert {r["status"] for r in again["usbCJumper"]} == {"alreadyConnected"}
    bad = dp.route_diff_pair({**req, "usbCJumper": "J9"})
    assert bad["success"] is False and "J9" in bad["errorDetails"]


# ------------------------------------------------------------- unroute keeps plane drops (#100)


def test_unroute_near_pads_keeps_plane_net_drops(pcbnew, tmp_path, base):
    from commands.board_edit import BoardEditCommands

    board, _ = base._build(pcbnew, tmp_path)  # GND owns a zone on B.Cu
    gnd, bus = board.FindNet("GND"), board.FindNet("BUS1")
    base._track(pcbnew, board, gnd, (7.0875, 15), (7.0875, 13.5), pcbnew.F_Cu)  # R1.1 drop
    base._track(pcbnew, board, bus, (9.5, 13.6), (12, 13.6), pcbnew.F_Cu)
    ed = BoardEditCommands(board)
    res = ed.unroute({"nearPads": ["R1.2"], "radius": 2.0, "dryRun": True})
    assert res["rippedNets"] == ["BUS1"], res
    assert res["keptPlaneNets"] == ["GND"] and res["keptByKeepNets"] == 1
    both = ed.unroute({"nearPads": ["R1.2"], "radius": 2.0, "keepNets": [], "dryRun": True})
    assert both["rippedNets"] == ["BUS1", "GND"]


# ------------------------------------------------------------- exact clearance tie (#110)


def test_exact_check_passes_a_gap_exactly_on_the_rule(pcbnew, tmp_path, base):
    """Pre-existing local patch #110: a gap equal to the clearance passes (KiCad's DRC
    accepts it); 1 um short fails."""
    from commands.astar_router import _Plan

    board, _ = base._build(pcbnew, tmp_path, wall=(2, 12), gnd_zone=False)
    rc = _rc(board)
    ctx = rc._context()
    opts = rc._options(ctx, "SIG", {"width": 0.25})
    clr = ctx["rules"].clearance("SIG", "OTHER")

    def plan_at(x):
        p = _Plan()
        p.points = [(x, 3.0, "F.Cu"), (x, 10.0, "F.Cu")]
        p.tracks = [("F.Cu", (x, 3.0), (x, 10.0), 0.25)]
        p.length = 7.0
        return p

    exact = 20 + 0.125 + clr + 0.125
    assert rc._check(ctx, "SIG", plan_at(exact), opts) == []
    bad = rc._check(ctx, "SIG", plan_at(exact - 0.001), opts)
    assert bad and bad[0]["obstacle"].endswith("[OTHER]")
    assert bad[0]["gapMm"] == pytest.approx(clr - 0.001, abs=1e-5)
