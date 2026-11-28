"""Real-pcbnew tests for the routing fixes of the routing2 workstream:

- route_connection with ``from`` alone routes to the nearest copper of the net
  that is not on the start's island (pad, track, filled zone);
- hole clearance / hole-to-hole from the project's rules keep tracks off other
  nets' via drills;
- no via inside an SMD pad of the net unless ``allowViaInPad``;
- route_nets lists every requested net with a status, ``includeLocked`` rips
  and re-routes locked copper (restoring it when the re-route fails),
  ``first`` routes nets first;
- ``keepIf`` (fewerUnconnected / shorter) keeps or reverts the change;
- route_diff_pair ``neckDown`` escapes 0.4 mm-pitch pins.

Requires KICAD_USE_REAL_PCBNEW=1 and KiCad's stock footprint libraries.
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


@pytest.fixture
def base():
    spec = importlib.util.spec_from_file_location(
        "_routing2_real_base", Path(__file__).parent / "test_routing_workflows_real.py"
    )
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _rc(board):
    from commands.astar_router import RouterCommands

    return RouterCommands(board)


def _via(pcbnew, board, net, x, y, size=0.6, drill=0.3, locked=False):
    v = pcbnew.PCB_VIA(board)
    v.SetPosition(pcbnew.VECTOR2I(pcbnew.FromMM(x), pcbnew.FromMM(y)))
    try:
        v.SetWidth(pcbnew.FromMM(size))
    except TypeError:
        v.SetWidth(pcbnew.F_Cu, pcbnew.FromMM(size))
    v.SetDrill(pcbnew.FromMM(drill))
    v.SetNet(net)
    v.SetLocked(locked)
    board.Add(v)
    return v


def _segments(pcbnew, board, net):
    out = []
    for t in board.GetTracks():
        if t.GetNetname() == net and t.GetClass() == "PCB_TRACK":
            a, b = t.GetStart(), t.GetEnd()
            out.append(
                (
                    (pcbnew.ToMM(a.x), pcbnew.ToMM(a.y)),
                    (pcbnew.ToMM(b.x), pcbnew.ToMM(b.y)),
                    pcbnew.ToMM(t.GetWidth()),
                    t.GetLayer(),
                )
            )
    return out


def _vias(pcbnew, board, net):
    return [
        (pcbnew.ToMM(t.GetPosition().x), pcbnew.ToMM(t.GetPosition().y))
        for t in board.GetTracks()
        if t.GetNetname() == net and t.GetClass() == "PCB_VIA"
    ]


SIG = {"net": "SIG", "from": {"ref": "R1", "pad": "2"}, "to": {"ref": "R2", "pad": "1"}}


# ------------------------------------------------------------- from alone (#19)


def test_from_alone_routes_to_the_nearest_other_island(pcbnew, tmp_path, base):
    board, _ = base._build(pcbnew, tmp_path, gnd_zone=False)
    rc = _rc(board)
    res = rc.route_connection({"net": "SIG", "from": {"ref": "R1", "pad": "2"}})
    assert res["success"] is True, res
    assert res["nearest"] is True and res["to"] == "R2.1"
    assert res["written"] is True and base._items(board, "SIG")
    again = rc.route_connection({"net": "SIG", "from": {"ref": "R1", "pad": "2"}})
    assert again["success"] is True and again["alreadyConnected"] is True
    assert "already connected to all copper" in again["message"]


def test_from_alone_prefers_a_closer_track_island(pcbnew, tmp_path, base):
    board, _ = base._build(pcbnew, tmp_path, gnd_zone=False)
    # a floating SIG stub much closer to R1.2 (x 8.9) than R2.1 (x 31.1)
    base._track(pcbnew, board, board.FindNet("SIG"), (14, 12), (14, 18), pcbnew.F_Cu)
    rc = _rc(board)
    res = rc.route_connection(
        {"net": "SIG", "from": {"ref": "R1", "pad": "2"}, "layersAllowed": ["F.Cu"]}
    )
    assert res["success"] is True, res
    assert res["to"].startswith("track (14.000"), res["to"]
    assert res["lengthMm"] < 7.0


def test_from_alone_reaches_a_filled_zone_with_a_via_outside_the_pad(pcbnew, tmp_path, base):
    board, path = base._build(pcbnew, tmp_path)  # GND zone on B.Cu (1..39, 1..29)
    pcbnew.ZONE_FILLER(board).Fill(board.Zones())
    rc = _rc(board)
    res = rc.route_connection({"net": "GND", "from": {"ref": "R1", "pad": "1"}})
    assert res["success"] is True, res
    assert res["to"] == "GND zone on B.Cu" and res["vias"] == 1
    ((vx, vy),) = _vias(pcbnew, board, "GND")
    pad = [p for p in board.FindFootprintByReference("R1").Pads() if p.GetNumber() == "1"][0]
    bb = pad.GetBoundingBox()
    left, right = pcbnew.ToMM(bb.GetLeft()), pcbnew.ToMM(bb.GetRight())
    top, bottom = pcbnew.ToMM(bb.GetTop()), pcbnew.ToMM(bb.GetBottom())
    dx = max(left - vx, 0.0, vx - right)
    dy = max(top - vy, 0.0, vy - bottom)
    assert math.hypot(dx, dy) >= 0.3 - 1e-3  # via annulus (0.6 mm) clear of the pad


def test_to_alone_is_an_error(pcbnew, tmp_path, base):
    board, _ = base._build(pcbnew, tmp_path, gnd_zone=False)
    res = _rc(board).route_connection({"net": "SIG", "to": {"ref": "R2", "pad": "1"}})
    assert res["success"] is False and "to needs a from" in res["errorDetails"]


# ------------------------------------------------------------- hole clearance (#20)


def _write_pro(path, rules):
    pro = Path(str(path)).with_suffix(".kicad_pro")
    pro.write_text(
        json.dumps({"board": {"design_settings": {"rules": rules}}, "meta": {"version": 3}}),
        encoding="utf-8",
    )
    return pro


def test_hole_clearance_keeps_tracks_off_other_nets_drills(pcbnew, tmp_path, base):
    board, path = base._build(pcbnew, tmp_path, gnd_zone=False)
    other = board.FindNet("OTHER")
    # an OTHER wall at x = 20 with a slot between two small vias (0.45 / 0.3 drill):
    # copper clearance 0.1 allows a 0.2 track through the slot, a 0.3 hole clearance not
    base._track(pcbnew, board, other, (20, 0.5), (20, 14.53), pcbnew.F_Cu, width=0.1)
    base._track(pcbnew, board, other, (20, 15.47), (20, 29.5), pcbnew.F_Cu, width=0.1)
    _via(pcbnew, board, other, 20, 14.53, size=0.45, drill=0.3)
    _via(pcbnew, board, other, 20, 15.47, size=0.45, drill=0.3)
    pcbnew.SaveBoard(str(path), board)
    _write_pro(path, {"min_hole_clearance": 0.3, "min_hole_to_hole": 0.25})
    board = pcbnew.LoadBoard(str(path))
    from utils import copper_geometry as cg

    rules = cg.Rules(board)
    assert rules.hole_clearance == pytest.approx(0.3)
    assert rules.hole_to_hole == pytest.approx(0.25)
    req = {**SIG, "layersAllowed": ["F.Cu"], "width": 0.2, "clearance": 0.1, "gridStep": 0.05}
    res = _rc(board).route_connection({**req, "searchMargin": 2, "dryRun": True})
    # boxed in by the hole clearance (the slot is the only way through within the margin)
    assert res["success"] is False, res
    # with no hole rules the slot would be used: zero them in the project
    _write_pro(path, {"min_hole_clearance": 0.0, "min_hole_to_hole": 0.0})
    board2 = pcbnew.LoadBoard(str(path))
    ok = _rc(board2).route_connection({**req, "searchMargin": 2})
    assert ok["success"] is True, ok
    # back with the rules and B.Cu allowed: the route changes layers and keeps 0.3 mm from
    # the drills on both layers, its vias 0.25 mm hole to hole
    _write_pro(path, {"min_hole_clearance": 0.3, "min_hole_to_hole": 0.25})
    board3 = pcbnew.LoadBoard(str(path))
    res = _rc(board3).route_connection({**req, "layersAllowed": ["F.Cu", "B.Cu"]})
    assert res["success"] is True and res["vias"] >= 1, res
    drills = [(20, 14.53), (20, 15.47)]
    for a, b, w, _layer in _segments(pcbnew, board3, "SIG"):
        for vx, vy in drills:
            gap = base._seg_dist((vx, vy), a, b) - w / 2 - 0.15
            assert gap >= 0.3 - 1e-3, (a, b, gap)
    for x, y in _vias(pcbnew, board3, "SIG"):
        for vx, vy in drills:
            assert math.hypot(x - vx, y - vy) - 0.15 - 0.15 >= 0.25 - 1e-3


def test_new_via_keeps_hole_to_hole_from_same_net_vias(pcbnew, tmp_path, base):
    board, path = base._build(pcbnew, tmp_path, gnd_zone=False)
    _write_pro(path, {"min_hole_clearance": 0.25, "min_hole_to_hole": 0.5})
    board = pcbnew.LoadBoard(str(path))
    # a same-net via right next to where the pad's via would go
    _via(pcbnew, board, board.FindNet("SIG"), 10.2, 15.0)
    res = _rc(board).route_connection(
        {
            "net": "SIG",
            "from": {"ref": "R1", "pad": "2"},
            "to": {"x": 12.0, "y": 15.0, "layer": "B.Cu"},
            "dryRun": True,
            "detail": "full",
        }
    )
    assert res["success"] is True, res
    vias = [
        (a["x"], a["y"]) for a, b in zip(res["path"], res["path"][1:]) if a["layer"] != b["layer"]
    ]
    assert vias
    for vx, vy in vias:
        # hole edge to hole edge >= 0.5 (both drills 0.3)
        assert math.hypot(vx - 10.2, vy - 15.0) - 0.3 >= 0.5 - 1e-3


# ------------------------------------------------------------- via in pad (#17)


def test_no_via_in_the_smd_pad_unless_allowed(pcbnew, tmp_path, base):
    board, _ = base._build(pcbnew, tmp_path, gnd_zone=False)
    rc = _rc(board)
    pad = [p for p in board.FindFootprintByReference("R1").Pads() if p.GetNumber() == "2"][0]
    px, py = pcbnew.ToMM(pad.GetPosition().x), pcbnew.ToMM(pad.GetPosition().y)
    req = {
        "net": "SIG",
        "from": {"ref": "R1", "pad": "2"},
        "to": {"x": px, "y": py, "layer": "B.Cu"},
    }
    res = rc.route_connection({**req, "dryRun": True, "detail": "full"})
    assert res["success"] is True, res
    assert res["vias"] == 1
    bb = pad.GetBoundingBox()
    path = res["path"]
    ((vx, vy),) = [(a["x"], a["y"]) for a, b in zip(path, path[1:]) if a["layer"] != b["layer"]]
    dx = max(pcbnew.ToMM(bb.GetLeft()) - vx, 0.0, vx - pcbnew.ToMM(bb.GetRight()))
    dy = max(pcbnew.ToMM(bb.GetTop()) - vy, 0.0, vy - pcbnew.ToMM(bb.GetBottom()))
    assert math.hypot(dx, dy) >= 0.3 - 1e-3, (vx, vy)
    allowed = rc.route_connection({**req, "allowViaInPad": True, "dryRun": True, "detail": "full"})
    assert allowed["success"] is True and allowed["vias"] == 1
    assert allowed["lengthMm"] < res["lengthMm"]


# ------------------------------------------------------------- keepIf


def test_keep_if_fewer_unconnected_keeps_and_reverts(pcbnew, tmp_path, base):
    board, _ = base._build(pcbnew, tmp_path, gnd_zone=False)
    rc = _rc(board)
    dry = rc.route_connection({**SIG, "keepIf": "fewerUnconnected", "dryRun": True})
    assert dry["success"] is True and dry["keepIf"]["wouldKeep"] is True
    assert dry["written"] is False and base._items(board, "SIG") == []
    # a stub to a free point connects nothing: not kept, the board is unchanged
    stub = rc.route_connection(
        {
            "net": "SIG",
            "from": {"ref": "R1", "pad": "2"},
            "to": {"x": 12, "y": 10, "layer": "F.Cu"},
            "keepIf": "fewerUnconnected",
        }
    )
    assert stub["success"] is False and stub["keepIf"]["kept"] is False
    assert stub["written"] is False and base._items(board, "SIG") == []
    assert "Not kept" in stub["message"]
    kept = rc.route_connection({**SIG, "keepIf": "fewerUnconnected"})
    assert kept["success"] is True and kept["written"] is True
    assert kept["keepIf"] == {
        "mode": "fewerUnconnected",
        "before": {"unconnected": 1, "lengthMm": 0.0},
        "after": {"unconnected": 0, "lengthMm": kept["keepIf"]["after"]["lengthMm"]},
        "kept": True,
    }
    assert base._items(board, "SIG")
    bad = rc.route_connection({**SIG, "keepIf": "faster"})
    assert bad["success"] is False and "keepIf" in bad["errorDetails"]


def _locked_detour(pcbnew, board, base):
    """A locked SIG route R1.2 -> R2.1 detouring along y = 3 (about 47 mm)."""
    sig = board.FindNet("SIG")
    pts = [(8.9125, 15), (8.9125, 3), (31.0875, 3), (31.0875, 15)]
    for a, b in zip(pts, pts[1:]):
        base._track(pcbnew, board, sig, a, b, pcbnew.F_Cu).SetLocked(True)


def test_route_nets_lists_every_net_and_reports_locked_copper(pcbnew, tmp_path, base):
    from commands.route_nets import NetsRouter

    # OTHER: a short track and no pads
    board, _ = base._build(pcbnew, tmp_path, wall=(1, 2), gnd_zone=False)
    _locked_detour(pcbnew, board, base)
    nr = NetsRouter(_rc(board))
    res = nr.route_nets({"nets": ["SIG", "BUS1", "OTHER"], "dryRun": True})
    assert res["success"] is True, res
    rows = {r["net"]: r for r in res["nets"]}
    assert set(rows) == {"SIG", "BUS1", "OTHER"}
    assert rows["SIG"]["status"] == "nothingToRoute" and "locked" in rows["SIG"]["reason"]
    assert rows["OTHER"]["status"] == "nothingToRoute"
    assert rows["BUS1"]["status"] == "routed"
    assert res["netsByStatus"] == {"nothingToRoute": ["SIG", "OTHER"], "routed": ["BUS1"]}
    only = nr.route_nets({"nets": ["SIG"]})
    assert only["success"] is True and only["statusCounts"] == {"nothingToRoute": 1}
    assert "includeLocked" in only["nets"][0]["reason"]


def test_route_nets_include_locked_reroutes_shorter(pcbnew, tmp_path, base):
    from commands.route_nets import NetsRouter

    board, _ = base._build(pcbnew, tmp_path, gnd_zone=False)
    _locked_detour(pcbnew, board, base)
    rc = _rc(board)
    nr = NetsRouter(rc)
    before = rc._net_metrics(["SIG"])["SIG"]
    assert before["unconnected"] == 0 and before["lengthMm"] > 40
    res = nr.route_nets(
        {"nets": ["SIG"], "includeLocked": True, "keepIf": "shorter", "layersAllowed": ["F.Cu"]}
    )
    assert res["success"] is True, res
    assert res["nets"][0]["status"] == "routed"
    assert res["keepIf"]["kept"] is True
    assert res["lockedRipped"] == {"nets": ["SIG"], "items": 3, "restoredNets": []}
    after = rc._net_metrics(["SIG"])["SIG"]
    assert after["unconnected"] == 0 and after["lengthMm"] < 25
    assert not any(t.IsLocked() for t in base._items(board, "SIG"))


def test_route_nets_keep_if_shorter_reverts_and_restores_locked(pcbnew, tmp_path, base):
    from commands.route_nets import NetsRouter

    board, _ = base._build(pcbnew, tmp_path, gnd_zone=False)
    rc = _rc(board)
    # a straight locked route: a re-route cannot be shorter
    assert rc.route_connection({**SIG, "layersAllowed": ["F.Cu"], "locked": True})["success"]
    n_before = len(base._items(board, "SIG"))
    length = rc._net_metrics(["SIG"])["SIG"]["lengthMm"]
    res = NetsRouter(rc).route_nets(
        {"nets": ["SIG"], "ripLocked": True, "keepIf": "shorter", "layersAllowed": ["F.Cu"]}
    )
    assert res["success"] is False and res["keepIf"]["kept"] is False, res
    assert "Not kept" in res["message"] and res["written"] is False
    items = base._items(board, "SIG")
    assert len(items) == n_before and all(t.IsLocked() for t in items)
    assert rc._net_metrics(["SIG"])["SIG"]["lengthMm"] == pytest.approx(length, abs=1e-3)


def test_route_nets_restores_locked_copper_of_a_net_that_fails(pcbnew, tmp_path, base):
    from commands.route_nets import NetsRouter

    # an OTHER wall from edge to edge on F.Cu: a re-route on F.Cu alone is impossible
    board, _ = base._build(pcbnew, tmp_path, wall=(0.1, 29.9), gnd_zone=False)
    rc = _rc(board)
    # the old locked SIG route passes under the wall on B.Cu
    sig = board.FindNet("SIG")
    base._track(pcbnew, board, sig, (8.9125, 15), (10.5, 15), pcbnew.F_Cu)
    base._track(pcbnew, board, sig, (10.5, 15), (29.5, 15), pcbnew.B_Cu)
    base._track(pcbnew, board, sig, (29.5, 15), (31.0875, 15), pcbnew.F_Cu)
    _via(pcbnew, board, sig, 10.5, 15)
    _via(pcbnew, board, sig, 29.5, 15)
    for t in base._items(board, "SIG"):
        t.SetLocked(True)
    n_before = len(base._items(board, "SIG"))
    assert rc._net_metrics(["SIG"])["SIG"]["unconnected"] == 0
    res = NetsRouter(rc).route_nets(
        {"nets": ["SIG"], "includeLocked": True, "layersAllowed": ["F.Cu"], "iterations": 2}
    )
    assert res["success"] is False, res
    row = res["nets"][0]
    assert row["status"] == "failed" and row["lockedRestored"] is True and row["reason"]
    assert res["lockedRipped"] == {"nets": ["SIG"], "items": 5, "restoredNets": ["SIG"]}
    items = base._items(board, "SIG")
    assert len(items) == n_before and all(t.IsLocked() for t in items)
    assert rc._net_metrics(["SIG"])["SIG"]["unconnected"] == 0
    assert [t.GetNetname() for t in base._items(board, "OTHER")] == ["OTHER"]


def test_route_nets_first_order_and_validation(pcbnew, tmp_path, base):
    from commands.route_nets import NetsRouter

    board, _ = base._build(pcbnew, tmp_path, gnd_zone=False)
    nr = NetsRouter(_rc(board))
    res = nr.route_nets({"nets": ["BUS1", "BUS2", "SIG"], "first": ["SIG"], "dryRun": True})
    assert res["success"] is True, res
    assert res["routingOrder"][0] == "SIG"
    assert [r["net"] for r in res["nets"]] == ["BUS1", "BUS2", "SIG"]
    bad = nr.route_nets({"nets": ["BUS1"], "first": ["SIG"]})
    assert bad["success"] is False and "first" in bad["errorDetails"]


# ------------------------------------------------------------- diff pair neckDown


def _fine_pitch_board(pcbnew, tmp_path, base):
    """Two DFN-10 (0.4 mm pitch, 0.25 mm pads) facing each other with DP/DN between
    other-net neighbours: a 0.2 mm trace cannot leave the pads at 0.2 mm clearance."""
    from utils.footprint_swap import load_library_footprint

    lib = str(base._footprint_dir("Package_DFN_QFN"))
    board = pcbnew.BOARD()
    for x1, y1, x2, y2 in [(0, 0, 40, 0), (40, 0, 40, 30), (40, 30, 0, 30), (0, 30, 0, 0)]:
        seg = pcbnew.PCB_SHAPE(board)
        seg.SetShape(pcbnew.SHAPE_T_SEGMENT)
        seg.SetStart(base._v(pcbnew, x1, y1))
        seg.SetEnd(base._v(pcbnew, x2, y2))
        seg.SetLayer(pcbnew.Edge_Cuts)
        seg.SetWidth(pcbnew.FromMM(0.1))
        board.Add(seg)
    nets = {}
    for n in ("DP", "DN", "N1", "N2", "N3"):
        item = pcbnew.NETINFO_ITEM(board, n)
        board.Add(item)
        nets[n] = item
    pads = {
        "U1": {"8": "DP", "7": "DN", "9": "N1", "6": "N2", "10": "N3"},
        "U2": {"3": "DP", "4": "DN", "2": "N1", "5": "N2", "1": "N3"},
    }
    for ref, x in (("U1", 10), ("U2", 30)):
        fp = load_library_footprint(lib, "DFN-10_2x2mm_P0.4mm")
        fp.SetReference(ref)
        fp.SetPosition(base._v(pcbnew, x, 15))
        board.Add(fp)
        for pad in fp.Pads():
            if pad.GetNumber() in pads[ref]:
                pad.SetNet(nets[pads[ref][pad.GetNumber()]])
    path = tmp_path / "fine.kicad_pcb"
    pcbnew.SaveBoard(str(path), board)
    return pcbnew.LoadBoard(str(path))


def test_route_diff_pair_neck_down_escapes_fine_pitch_pins(pcbnew, tmp_path, base):
    from commands.diff_pair_router import DiffPairRouter

    board = _fine_pitch_board(pcbnew, tmp_path, base)
    dp = DiffPairRouter(_rc(board))
    req = {
        "positiveNet": "DP",
        "negativeNet": "DN",
        "from": {"positive": {"ref": "U1", "pad": "8"}, "negative": {"ref": "U1", "pad": "7"}},
        "to": {"positive": {"ref": "U2", "pad": "3"}, "negative": {"ref": "U2", "pad": "4"}},
        "width": 0.2,
        "gap": 0.2,
        "layer": "F.Cu",
        "maxSeconds": 60,
    }
    plain = dp.route_diff_pair({**req, "neckDown": False, "dryRun": True})
    assert plain["success"] is False, plain
    assert "neckDown" in plain["errorDetails"]
    res = dp.route_diff_pair({**req, "neckDown": {"width": 0.1, "withinMm": 1.0}})
    assert res["success"] is True, res
    assert res["neckDown"]["width"] == 0.1 and set(res["neckDown"]["nets"]) <= {"DP", "DN"}
    widths = {round(w, 3) for _a, _b, w, _l in _segments(pcbnew, board, "DP")}
    widths |= {round(w, 3) for _a, _b, w, _l in _segments(pcbnew, board, "DN")}
    assert 0.1 in widths and 0.2 in widths
    bad = dp.route_diff_pair({**req, "neckDown": {"width": 0.1, "mode": "sometimes"}})
    assert bad["success"] is False and "neckDown.mode" in bad["errorDetails"]
