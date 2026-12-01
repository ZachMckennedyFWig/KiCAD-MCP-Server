"""Real-pcbnew tests for the placement / sync / cleanup fixes of workstream pcbfix4:

* MCP_ISSUES #65 + spec 4.3: place_supporting_parts (skip, flying-cap midpoint, escape
  lanes, crossed-link rule, chained owners, zones / keepouts)
* #63: overlap checks compare courtyards on the same side; through-hole pins on both
* #55: check_mechanical measures the overhang outside the board polygon
* #64: cleanup_dangling keeps a corner via whose joint would clash with other-net copper
* wishlist add_mounting_holes: copies of a template with fresh UUIDs

Requires KICAD_USE_REAL_PCBNEW=1 and KiCad's stock footprint libraries::

    KICAD_USE_REAL_PCBNEW=1 python -m pytest tests/test_pcbfix4_real.py
"""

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


def _lib(lib: str) -> Path:
    for base in (
        os.environ.get("KICAD10_FOOTPRINT_DIR") or "",
        r"C:\Program Files\KiCad\10.0\share\kicad\footprints",
        "/usr/share/kicad/footprints",
        "/Applications/KiCad/KiCad.app/Contents/SharedSupport/footprints",
    ):
        if base and (Path(base) / f"{lib}.pretty").is_dir():
            return Path(base) / f"{lib}.pretty"
    pytest.skip(f"KiCad footprint library {lib} not found")


def _v(pcbnew, x, y):
    return pcbnew.VECTOR2I(pcbnew.FromMM(x), pcbnew.FromMM(y))


def _outline(pcbnew, board, pts):
    for a, b in zip(pts, pts[1:] + pts[:1]):
        s = pcbnew.PCB_SHAPE(board)
        s.SetShape(pcbnew.SHAPE_T_SEGMENT)
        s.SetStart(_v(pcbnew, *a))
        s.SetEnd(_v(pcbnew, *b))
        s.SetLayer(pcbnew.Edge_Cuts)
        s.SetWidth(pcbnew.FromMM(0.1))
        board.Add(s)


def _nets(pcbnew, board, names):
    out = {}
    for n in names:
        item = pcbnew.NETINFO_ITEM(board, n)
        board.Add(item)
        out[n] = item
    return out


def _fp(pcbnew, board, lib, name, ref, x, y, nets=None, value=None, back=False):
    from utils.footprint_swap import load_library_footprint

    fp = load_library_footprint(str(_lib(lib)), name)
    fp.SetReference(ref)
    if value:
        fp.SetValue(value)
    fp.SetPosition(_v(pcbnew, x, y))
    board.Add(fp)
    if back:
        fp.Flip(fp.GetPosition(), pcbnew.FLIP_DIRECTION_TOP_BOTTOM)
    for pad in fp.Pads():
        net = (nets or {}).get(str(pad.GetNumber()))
        if net is not None:
            pad.SetNet(net)
    return fp


def _track(pcbnew, board, net, a, b, width=0.25, layer=None):
    t = pcbnew.PCB_TRACK(board)
    t.SetStart(_v(pcbnew, *a))
    t.SetEnd(_v(pcbnew, *b))
    t.SetWidth(pcbnew.FromMM(width))
    t.SetLayer(pcbnew.F_Cu if layer is None else layer)
    t.SetNet(net)
    board.Add(t)
    return t


def _pad_xy(fp, num):
    p = [p for p in fp.Pads() if p.GetNumber() == num][0].GetPosition()
    return p.x / 1e6, p.y / 1e6


def _routes(board):
    from commands.placement_routes import placement_routes

    return placement_routes(lambda: board)


RECT = [(0, 0), (50, 0), (50, 30), (0, 30)]


# ------------------------------------------------------------------ place_supporting_parts


def _qfn_board(pcbnew, tmp_path):
    """U1 QFN-16 (0.5 mm pitch) at (15, 15): pin 1 +5V, pin 5 / EP GND, pins 9/10
    BOOT/SW, the rest signals. Far away: C1 (BOOT-SW flying cap), C2 (+5V decap), R5
    (SIG2 -> LEDA), D1 (LEDA -> GND, owned by R5), R9 on two nets nothing else has."""
    board = pcbnew.BOARD()
    _outline(pcbnew, board, RECT)
    names = ["+5V", "GND", "BOOT", "SW", "LEDA", "LONELY", "LONELY2"]
    names += [f"S{i}" for i in (2, 3, 4, 6, 7, 8, 11, 12, 13, 14, 15, 16)]
    n = _nets(pcbnew, board, names)
    pin_net = {"1": "+5V", "5": "GND", "9": "BOOT", "10": "SW", "17": "GND"}
    u1 = _fp(pcbnew, board, "Package_DFN_QFN", "QFN-16-1EP_3x3mm_P0.5mm_EP1.7x1.7mm", "U1", 15, 15)
    for pad in u1.Pads():
        num = str(pad.GetNumber())
        name = pin_net.get(num) or f"S{num}"
        if name in n:
            pad.SetNet(n[name])
    cap, res = "Capacitor_SMD", "Resistor_SMD"
    _fp(pcbnew, board, cap, "C_0402_1005Metric", "C1", 44, 26, {"1": n["BOOT"], "2": n["SW"]},
        "100n")  # fmt: skip
    _fp(pcbnew, board, cap, "C_0402_1005Metric", "C2", 40, 26, {"1": n["+5V"], "2": n["GND"]},
        "100n")  # fmt: skip
    _fp(pcbnew, board, res, "R_0402_1005Metric", "R5", 36, 26, {"1": n["S2"], "2": n["LEDA"]})
    _fp(pcbnew, board, "LED_SMD", "LED_0603_1608Metric", "D1", 32, 26,
        {"1": n["GND"], "2": n["LEDA"]})  # fmt: skip
    _fp(pcbnew, board, res, "R_0402_1005Metric", "R9", 28, 26,
        {"1": n["LONELY"], "2": n["LONELY2"]})  # fmt: skip
    path = tmp_path / "qfn.kicad_pcb"
    pcbnew.SaveBoard(str(path), board)
    return pcbnew.LoadBoard(str(path))


def test_place_supporting_parts_rules_of_spec_4_3(pcbnew, tmp_path):
    from commands import placement_board as pb
    from commands import placement_geom as pg
    from commands.pin_audit import check_decap_orientation

    board = _qfn_board(pcbnew, tmp_path)
    r = _routes(board)
    res = r["place_supporting_parts"](
        {"ic": "U1", "refs": ["C1", "C2", "R5", "D1", "R9"], "avoidCopper": False,
         "detail": "full"}
    )  # fmt: skip
    assert res["success"], res
    # #65: the part that shares no net is skipped, the others are placed
    assert [s["ref"] for s in res["skipped"]] == ["R9"]
    placed = {p["ref"]: p for p in res["placed"]}
    assert set(placed) == {"C1", "C2", "R5", "D1"}, res
    order = [p["ref"] for p in res["placed"]]
    # order: 100 nF decap, flying cap, then the resistor and the LED it owns
    assert order.index("C2") < order.index("C1") < order.index("R5") < order.index("D1")
    assert placed["D1"]["kind"] == "chain" and placed["D1"]["owner"] == "R5"
    assert res["escapeLanes"] > 0
    # #65: the flying cap sits at its two pins (BOOT pin 9, SW pin 10), each pad close
    u1 = board.FindFootprintByReference("U1")
    c1 = board.FindFootprintByReference("C1")
    assert placed["C1"]["pin"] == "9/10"
    boot, sw = _pad_xy(u1, "9"), _pad_xy(u1, "10")
    c_boot, c_sw = _pad_xy(c1, "1"), _pad_xy(c1, "2")
    assert pg._dist(boot, c_boot) < 2.0 and pg._dist(sw, c_sw) < 2.0, (boot, sw, c_boot, c_sw)
    # escape lanes: no placed part sits in front of a pin of a net it does not carry
    parts = pb.read_parts(board)
    lanes = pg.LaneIndex(pg.escape_lanes([p for p in parts if p["ref"] == "U1"]))
    for p in parts:
        if p["ref"] in placed:
            nets = {pad["net"] for pad in p["pads"]}
            assert not lanes.blocking(p["shape"], nets), p["ref"]
    # crossed-link rule: no swapped decap
    assert check_decap_orientation(board, {})["counts"]["swapped"] == 0


def test_place_supporting_parts_zones_and_keepouts(pcbnew, tmp_path):
    board = _qfn_board(pcbnew, tmp_path)
    r = _routes(board)
    left = {"x1": 8, "y1": 10, "x2": 13, "y2": 20}
    right = {"x1": 17, "y1": 10, "x2": 22, "y2": 20}
    res = r["place_supporting_parts"](
        {"ic": "U1", "refs": ["C2"], "zones": [left, right], "keepouts": [right],
         "avoidCopper": False, "keepEscapeLanes": False, "dryRun": True}
    )  # fmt: skip
    assert res["success"] and res["keepouts"] == 1, res
    c2 = res["placed"][0]
    assert 8 <= c2["x"] <= 13, c2  # the right block is kept out
    # without the keep-out the nearer block on the pin side may be used, but never
    # anything outside both blocks
    res = r["place_supporting_parts"](
        {"ic": "U1", "refs": ["C2"], "zones": [left, right], "avoidCopper": False,
         "keepEscapeLanes": False, "dryRun": True}
    )  # fmt: skip
    c2 = res["placed"][0]
    assert 8 <= c2["x"] <= 13 or 17 <= c2["x"] <= 22, c2


# ------------------------------------------------------------------ #63 board sides


def _sides_board(pcbnew, tmp_path, r2_back_x):
    """J1 1x4 pin header (THT, top) at (10, 10); R1 (top) elsewhere, R2 (bottom) near J1."""
    board = pcbnew.BOARD()
    _outline(pcbnew, board, RECT)
    n = _nets(pcbnew, board, ["A", "B"])
    _fp(pcbnew, board, "Connector_PinHeader_2.54mm", "PinHeader_1x04_P2.54mm_Vertical", "J1",
        10, 10, {"1": n["A"]})  # fmt: skip
    _fp(pcbnew, board, "Resistor_SMD", "R_0603_1608Metric", "R1", 30.0, 20.0)
    _fp(pcbnew, board, "Resistor_SMD", "R_0603_1608Metric", "R2", r2_back_x, 11.27,
        {"1": n["B"]}, back=True)  # fmt: skip
    path = tmp_path / "sides.kicad_pcb"
    pcbnew.SaveBoard(str(path), board)
    return pcbnew.LoadBoard(str(path))


def _component_cmds(board):
    from commands.component import ComponentCommands

    cc = ComponentCommands.__new__(ComponentCommands)
    cc.board = board
    return cc


def test_overlap_checks_compare_same_side_only(pcbnew, tmp_path):
    from commands.board_edit import BoardEditCommands

    # R2 on the bottom under J1's courtyard but clear of its pins: no overlap
    board = _sides_board(pcbnew, tmp_path, 12.4)
    cc = _component_cmds(board)
    out = cc.check_courtyard_overlaps({})
    assert [(o["a"], o["b"]) for o in out["overlaps"]] == [], out["overlaps"]
    clr = cc.check_placement_clearance({})
    assert not [v for v in clr["violations"] if {v["a"], v["b"]} == {"J1", "R2"}], clr
    coll = BoardEditCommands(board)._collisions(["R2"], 0.0)
    assert coll["R2"]["overlaps"] == []
    res = _routes(board)["resolve_overlaps"]({"refs": ["R2"], "dryRun": True})
    assert res["movedCount"] == 0 if "movedCount" in res else not res["moved"], res


def test_overlap_checks_count_through_hole_pins_on_both_sides(pcbnew, tmp_path):
    from commands.board_edit import BoardEditCommands

    # R2 on the bottom right under J1's pin 2: through-hole pins count on both sides
    board = _sides_board(pcbnew, tmp_path, 10.0)
    cc = _component_cmds(board)
    out = cc.check_courtyard_overlaps({})
    hit = [o for o in out["overlaps"] if {o["a"], o["b"]} == {"J1", "R2"}]
    assert hit and hit[0]["throughHole"] is True, out
    clr = cc.check_placement_clearance({})
    types = {v["type"] for v in clr["violations"] if {v["a"], v["b"]} == {"J1", "R2"}}
    assert "courtyard_overlap" in types and "pad_clearance" in types, clr
    assert BoardEditCommands(board)._collisions(["R2"], 0.0)["R2"]["overlaps"] == ["J1"]
    res = _routes(board)["resolve_overlaps"]({"refs": ["R2"], "dryRun": True})
    assert [m["ref"] for m in res["moved"]] == ["R2"], res


# ------------------------------------------------------------------ #55 notch overhang


def test_check_mechanical_overhang_in_a_notch(pcbnew, tmp_path):
    """The board has a notch at the bottom left (x < 20, y > 15). R1's courtyard hangs
    about 2.8 mm into it; the bbox ray-cast used to report the distance across the
    board instead (J401: 90.955 mm)."""
    board = pcbnew.BOARD()
    _outline(pcbnew, board, [(0, 0), (50, 0), (50, 30), (20, 30), (20, 15), (0, 15)])
    _fp(pcbnew, board, "Resistor_SMD", "R_2512_6332Metric", "R1", 21.0, 16.0)
    path = tmp_path / "notch.kicad_pcb"
    pcbnew.SaveBoard(str(path), board)
    board = pcbnew.LoadBoard(str(path))
    res = _routes(board)["check_mechanical"](
        {"rules": [{"refs": ["R1"], "allowOverhang": True}], "save": False}
    )
    assert res["success"], res
    over = res["acceptedOverhangs"]
    assert [o["ref"] for o in over] == ["R1"]
    assert 2.0 < over[0]["overhangMm"] < 3.5, over
    assert over[0]["outsideAreaMm2"] > 1.0
    res = _routes(board)["check_mechanical"]({"rules": [], "save": False})
    v = [x for x in res["violations"] if x.get("ref") == "R1"]
    assert v and v[0]["overhangMm"] < 3.5


# ------------------------------------------------------------------ #64 corner vias


def _corner_board(pcbnew, with_b_track):
    """R1.1 -> 0.8 mm track ending 0.3 mm above a one-layer via -> 0.8 mm track starting
    0.3 mm right of it -> R2.1. Snapping both ends to the via centre widens the copper
    at the via; a net-B track 0.7 mm left of the via clears the old copper (0.218 mm)
    but not the joint (0.175 mm, needs 0.2)."""
    board = pcbnew.BOARD()
    _outline(pcbnew, board, [(0, 0), (40, 0), (40, 30), (0, 30)])
    n = _nets(pcbnew, board, ["A", "B"])
    r1 = _fp(pcbnew, board, "Resistor_SMD", "R_0603_1608Metric", "R1", 10, 6, {"1": n["A"]})
    r2 = _fp(pcbnew, board, "Resistor_SMD", "R_0603_1608Metric", "R2", 22, 15, {"1": n["A"]})
    x1, y1 = _pad_xy(r1, "1")
    x2, y2 = _pad_xy(r2, "1")
    vx, vy = x1, y2
    _track(pcbnew, board, n["A"], (x1, y1), (vx, vy - 0.3), width=0.8)
    _track(pcbnew, board, n["A"], (vx + 0.3, vy), (x2, y2), width=0.8)
    v = pcbnew.PCB_VIA(board)
    v.SetPosition(_v(pcbnew, vx, vy))
    v.SetWidth(pcbnew.FromMM(0.6))
    v.SetDrill(pcbnew.FromMM(0.3))
    v.SetNet(n["A"])
    board.Add(v)
    if with_b_track:
        _track(pcbnew, board, n["B"], (vx - 0.7, vy - 0.05), (vx - 0.7, vy + 3))
    board.BuildConnectivity()
    return board


class _Iface:
    def __init__(self, board):
        self.board = board


def _vias(pcbnew, board):
    return [t for t in board.GetTracks() if isinstance(t, pcbnew.PCB_VIA)]


def test_cleanup_dangling_keeps_corner_via_when_joint_would_clash(pcbnew):
    from commands.finishing import FinishingCommands

    board = _corner_board(pcbnew, with_b_track=True)
    res = FinishingCommands(_Iface(board)).cleanup_dangling({"nets": ["A"]})
    assert res["success"], res
    assert res["replacedCornerVias"] == 0 and res["keptCornerVias"] == 1, res
    kept = res["cornerViasKept"][0]
    assert kept["reason"] == "clearance" and "B" in kept["against"], kept
    assert 0 < kept["shortfallMm"] < 0.05
    assert res["clearanceNew"]["count"] == 0
    assert len(_vias(pcbnew, board)) == 1


def test_cleanup_dangling_replaces_corner_via_when_clear(pcbnew):
    from commands.finishing import FinishingCommands

    board = _corner_board(pcbnew, with_b_track=False)
    res = FinishingCommands(_Iface(board)).cleanup_dangling({"nets": ["A"]})
    assert res["success"], res
    assert res["replacedCornerVias"] == 1 and res["keptCornerVias"] == 0, res
    assert res["clearanceNew"] == {"count": 0, "items": []}
    assert _vias(pcbnew, board) == []


# ------------------------------------------------------------------ add_mounting_holes


class _Lib:
    def find_footprint(self, spec):
        lib, name = spec.split(":", 1)
        return str(_lib(lib)), name


def _all_uuids(board):
    from commands.mounting_holes import board_uuids

    return board_uuids(board)


def test_add_mounting_holes_fresh_uuids(pcbnew, tmp_path):
    from commands.mounting_holes import add_mounting_holes
    from utils import uuid_audit

    board = pcbnew.BOARD()
    _outline(pcbnew, board, RECT)
    lib = _Lib()
    dry = add_mounting_holes(
        board, lib, {"positions": [[3, 3], [47, 3]], "footprint": "MountingHole:MountingHole_3.2mm_M3",
                     "dryRun": True}
    )  # fmt: skip
    assert dry["success"] and [p["ref"] for p in dry["placed"]] == ["H1", "H2"]
    assert len(list(board.GetFootprints())) == 0
    res = add_mounting_holes(
        board, lib, {"positions": [[3, 3], {"x": 47, "y": 3}, [47, 27]],
                     "footprint": "MountingHole:MountingHole_3.2mm_M3_Pad_Via"}
    )  # fmt: skip
    assert res["success"] and res["uuidsUnique"], res
    assert [p["ref"] for p in res["placed"]] == ["H1", "H2", "H3"]
    # copies of a board footprint (FOOTPRINT(template) would share its UUIDs)
    res2 = add_mounting_holes(board, lib, {"positions": [[3, 27]], "template": "H1"})
    assert res2["success"] and res2["placed"][0]["ref"] == "H4", res2
    plain = add_mounting_holes(board, lib, {"positions": [[25, 3]], "diameter": 2.2})
    assert plain["success"] and plain["placed"][0]["ref"] == "H5"
    h4 = board.FindFootprintByReference("H4")
    assert abs(h4.GetPosition().x / 1e6 - 3) < 1e-6 and abs(h4.GetPosition().y / 1e6 - 27) < 1e-6
    ids = []
    for fp in board.GetFootprints():
        ids.append(fp.m_Uuid.AsString())
        ids += [p.m_Uuid.AsString() for p in fp.Pads()]
    assert len(ids) == len(set(ids))
    path = tmp_path / "holes.kicad_pcb"
    pcbnew.SaveBoard(str(path), board)
    assert uuid_audit.scan_file(str(path)) is None


def test_add_mounting_holes_errors(pcbnew):
    from commands.mounting_holes import add_mounting_holes

    board = pcbnew.BOARD()
    assert not add_mounting_holes(board, None, {"positions": []})["success"]
    assert not add_mounting_holes(board, None, {"positions": [[1, 1]]})["success"]
    bad = add_mounting_holes(board, None, {"positions": [[1, 1]], "template": "H9"})
    assert not bad["success"] and "H9" in bad["message"]
