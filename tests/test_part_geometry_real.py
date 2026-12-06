"""Real-pcbnew tests for the one placement model (utils/part_geometry.py) and the tools that
use it: MCP_ISSUES #91, #92, #124, #134, #63, #96.

Requires KICAD_USE_REAL_PCBNEW=1 and KiCad's stock footprint libraries::

    KICAD_USE_REAL_PCBNEW=1 python -m pytest tests/test_part_geometry_real.py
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


def _fp(pcbnew, board, lib, name, ref, x, y, nets=None, rot=0.0, back=False, value=None):
    from utils.footprint_swap import load_library_footprint

    fp = load_library_footprint(str(_lib(lib)), name)
    fp.SetReference(ref)
    if value:
        fp.SetValue(value)
    fp.SetPosition(_v(pcbnew, x, y))
    board.Add(fp)
    if back:
        fp.Flip(fp.GetPosition(), pcbnew.FLIP_DIRECTION_TOP_BOTTOM)
    if rot:
        fp.SetOrientationDegrees(rot)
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


def _cc(board):
    from commands.component import ComponentCommands

    cc = ComponentCommands.__new__(ComponentCommands)
    cc.board = board
    return cc


def _edit(board):
    from commands.board_edit import BoardEditCommands

    return BoardEditCommands(board)


RECT = [(0, 0), (60, 0), (60, 40), (0, 40)]


def _saved(pcbnew, board, tmp_path, name="b.kicad_pcb"):
    path = tmp_path / name
    pcbnew.SaveBoard(str(path), board)
    return pcbnew.LoadBoard(str(path))


# ------------------------------------------------------------------ the model


def test_virtual_pose_equals_a_real_move(pcbnew, tmp_path):
    from utils import part_geometry as pgm

    board = pcbnew.BOARD()
    fp = _fp(pcbnew, board, "Package_TO_SOT_SMD", "SOT-23-5", "U1", 10, 10, rot=30)
    virtual = pgm.read_part(fp, pads=True, with_body=True).moved(15.3, 7.1, 117)
    fp.SetPosition(_v(pcbnew, 15.3, 7.1))
    fp.SetOrientationDegrees(117)
    real = pgm.read_part(fp, pads=True, with_body=True)
    assert virtual.courtyard["F"].symmetric_difference(real.courtyard["F"]).area < 1e-4
    assert virtual.body.symmetric_difference(real.body).area < 1e-4
    assert real.body_basis == "F.Fab"
    for a, b in zip(virtual.pads, real.pads):
        assert abs(a.x - b.x) < 1e-6 and abs(a.y - b.y) < 1e-6
        assert a.layers["F.Cu"].symmetric_difference(b.layers["F.Cu"]).area < 1e-4


def _rotated_pair(pcbnew, tmp_path):
    """Two SOT-23-5 turned 45 degrees: their bounding boxes overlap, their courtyards,
    bodies and pads do not (MCP_ISSUES #134)."""
    board = pcbnew.BOARD()
    _outline(pcbnew, board, RECT)
    _fp(pcbnew, board, "Package_TO_SOT_SMD", "SOT-23-5", "U1", 20, 20, rot=45)
    _fp(pcbnew, board, "Package_TO_SOT_SMD", "SOT-23-5", "U2", 23.3, 23.3, rot=45)
    return _saved(pcbnew, board, tmp_path)


def test_rotated_parts_are_not_reported_by_their_boxes(pcbnew, tmp_path):
    board = _rotated_pair(pcbnew, tmp_path)
    from utils import part_geometry as pgm

    a = pgm.read_part(board.FindFootprintByReference("U1"))
    b = pgm.read_part(board.FindFootprintByReference("U2"))
    ax0, ay0, ax1, ay1 = a.courtyard["F"].bounds
    bx0, by0, bx1, by1 = b.courtyard["F"].bounds
    assert ax1 > bx0 and ay1 > by0, "the test needs overlapping bounding boxes"
    cc = _cc(board)
    out = cc.check_courtyard_overlaps({})
    assert out["overlaps"] == [], out["overlaps"]
    clr = cc.check_placement_clearance({})
    types = {v["type"] for v in clr["violations"] if {v["a"], v["b"]} == {"U1", "U2"}}
    assert not types & {"body_overlap", "courtyard_overlap", "pad_clearance"}, clr
    coll = _edit(board)._collisions(["U1"], 0.0)
    assert coll["U1"]["overlaps"] == []


def test_dry_run_check_and_virtual_positions_agree_with_the_real_move(pcbnew, tmp_path):
    """MCP_ISSUES #91 / #92: move_components(dryRun), check_courtyard_overlaps(positions=)
    and check_courtyard_overlaps after the real move give the same answer, also for a
    rotated part and with refs naming only the moved part."""
    board = _rotated_pair(pcbnew, tmp_path)
    _fp(pcbnew, board, "Resistor_SMD", "R_0603_1608Metric", "R1", 40, 20)
    cc, ed = _cc(board), _edit(board)
    for x, y, rot in [(22.6, 21.2, 0), (22.6, 21.2, 45), (25.0, 20.0, 90), (24.4, 22.0, 30)]:
        virt = cc.check_courtyard_overlaps({"positions": {"R1": [x, y, rot]}, "refs": ["R1"]})
        dry = ed.move_components({"moves": [{"ref": "R1", "x": x, "y": y, "rotation": rot}],
                                  "dryRun": True})  # fmt: skip
        assert dry["success"], dry
        ed.move_components({"moves": [{"ref": "R1", "x": x, "y": y, "rotation": rot}]})
        real = cc.check_courtyard_overlaps({"refs": ["R1"]})
        want = sorted({o["a"] if o["b"] == "R1" else o["b"] for o in real["overlaps"]})
        got_virt = sorted({o["a"] if o["b"] == "R1" else o["b"] for o in virt["overlaps"]})
        assert got_virt == want, (x, y, rot, virt["overlaps"], real["overlaps"])
        assert dry["parts"][0]["overlaps"] == want, (x, y, rot, dry["parts"])
        for v, r in zip(virt["overlaps"], real["overlaps"]):
            assert abs(v["overlap_area_mm2"] - r["overlap_area_mm2"]) < 1e-3
        ed.move_components({"moves": [{"ref": "R1", "x": 40, "y": 20, "rotation": 0}]})


def test_body_overlap_uses_the_fab_outline(pcbnew, tmp_path):
    """MCP_ISSUES #124: R1 beside U1's lead pads: courtyards overlap a little, the F.Fab
    bodies do not touch; the violation names the outline used."""
    board = pcbnew.BOARD()
    _outline(pcbnew, board, RECT)
    _fp(pcbnew, board, "Package_SO", "SOIC-8_3.9x4.9mm_P1.27mm", "U1", 20, 20)
    _fp(pcbnew, board, "Resistor_SMD", "R_0603_1608Metric", "R1", 20, 23.2)
    board = _saved(pcbnew, board, tmp_path)
    clr = _cc(board).check_placement_clearance({})
    body = [v for v in clr["violations"] if v["type"] == "body_overlap"]
    assert body == [], body
    court = [v for v in clr["violations"] if v["type"] == "courtyard_overlap"]
    assert court and court[0]["areaMm2"] > 0
    # move R1 onto U1's body: now the F.Fab outlines overlap
    _edit(board).move_components({"moves": [{"ref": "R1", "y": 21.5}]})
    clr = _cc(board).check_placement_clearance({})
    body = [v for v in clr["violations"] if v["type"] == "body_overlap"]
    assert body and body[0]["outlines"] == {"U1": "F.Fab", "R1": "F.Fab"}, body


def test_move_with_only_x_moves_the_part(pcbnew, tmp_path):
    """MCP_ISSUES #96: x alone moved nothing and reported success."""
    board = pcbnew.BOARD()
    _outline(pcbnew, board, RECT)
    fp = _fp(pcbnew, board, "Resistor_SMD", "R_0603_1608Metric", "R1", 10, 10)
    ed = _edit(board)
    out = ed.move_components({"moves": [{"ref": "R1", "x": 12.5}]})
    assert out["success"], out
    assert (fp.GetPosition().x / 1e6, fp.GetPosition().y / 1e6) == (12.5, 10.0)
    out = ed.move_components({"moves": [{"ref": "R1", "y": 11}]})
    assert (fp.GetPosition().x / 1e6, fp.GetPosition().y / 1e6) == (12.5, 11.0)
    out = ed.move_components({"moves": [{"ref": "R1", "rotation": 90}]})
    assert fp.GetOrientationDegrees() == 90.0
    bad = ed.move_components({"moves": [{"ref": "R1"}]})
    assert not bad["success"] and "nothing to change" in str(bad["errors"])


def test_avoid_copper_flags_a_pad_on_another_nets_track(pcbnew, tmp_path):
    """MCP_ISSUES #96: R1 moved onto a locked track of another net."""
    board = pcbnew.BOARD()
    _outline(pcbnew, board, RECT)
    n = _nets(pcbnew, board, ["A", "B", "DP"])
    _fp(
        pcbnew, board, "Resistor_SMD", "R_0603_1608Metric", "R1", 10, 10, {"1": n["A"], "2": n["B"]}
    )
    t = _track(pcbnew, board, n["DP"], (30, 5), (30, 35))
    t.SetLocked(True)
    ed = _edit(board)
    plain = ed.move_components({"moves": [{"ref": "R1", "x": 30.8, "y": 20}], "dryRun": True})
    assert plain["parts"][0]["newOverlaps"] == [] and plain["collisionsAdded"] == 0
    out = ed.move_components(
        {"moves": [{"ref": "R1", "x": 30.8, "y": 20}], "dryRun": True, "avoidCopper": True}
    )
    part = out["parts"][0]
    assert out["collisionsAdded"] == 1 and part["copperConflicts"] >= 1, out
    assert part["newCopperConflicts"][0]["withNet"] == "DP"
    rej = ed.move_components(
        {"moves": [{"ref": "R1", "x": 30.8, "y": 20}], "avoidCopper": True,
         "rejectOnCollision": True}
    )  # fmt: skip
    assert not rej["success"]
    ok = ed.move_components(
        {"moves": [{"ref": "R1", "x": 35, "y": 20}], "dryRun": True, "avoidCopper": True}
    )
    assert ok["collisionsAdded"] == 0 and ok["parts"][0]["copperConflicts"] == 0


def test_opposite_sides_only_meet_through_hole_pins(pcbnew, tmp_path):
    """#63 with the polygon model: R2 on the bottom under J1's courtyard but off its pins
    is fine; under a pin it is a through-hole overlap and a pad clearance problem."""
    board = pcbnew.BOARD()
    _outline(pcbnew, board, RECT)
    n = _nets(pcbnew, board, ["A", "B"])
    _fp(pcbnew, board, "Connector_PinHeader_2.54mm", "PinHeader_1x04_P2.54mm_Vertical", "J1",
        10, 10, {"1": n["A"]})  # fmt: skip
    _fp(pcbnew, board, "Resistor_SMD", "R_0603_1608Metric", "R2", 12.4, 11.27, {"1": n["B"]},
        back=True)  # fmt: skip
    board = _saved(pcbnew, board, tmp_path)
    cc = _cc(board)
    assert cc.check_courtyard_overlaps({})["overlaps"] == []
    _edit(board).move_components({"moves": [{"ref": "R2", "x": 10.0}]})
    out = cc.check_courtyard_overlaps({})
    hit = [o for o in out["overlaps"] if {o["a"], o["b"]} == {"J1", "R2"}]
    assert hit and hit[0]["throughHole"] is True and hit[0]["side"] == "B", out
    clr = cc.check_placement_clearance({})
    types = {v["type"] for v in clr["violations"] if {v["a"], v["b"]} == {"J1", "R2"}}
    assert {"courtyard_overlap", "pad_clearance"} <= types, clr


# ------------------------------------------------------------------ find_free_space (exact)


def _routes(board):
    from commands.placement_routes import placement_routes

    return placement_routes(lambda: board)


def test_find_free_space_for_a_part_avoids_copper(pcbnew, tmp_path):
    """MCP_ISSUES #96: the spot nearest (30, 20) sits on a DP track; avoidCopper moves
    it off by the clearance, and move_components(avoidCopper) agrees."""
    from utils import part_geometry as pgm

    board = pcbnew.BOARD()
    _outline(pcbnew, board, RECT)
    n = _nets(pcbnew, board, ["A", "B", "DP"])
    _fp(
        pcbnew, board, "Resistor_SMD", "R_0603_1608Metric", "R1", 10, 10, {"1": n["A"], "2": n["B"]}
    )
    _track(pcbnew, board, n["DP"], (30, 5), (30, 35), width=1.0)
    board = _saved(pcbnew, board, tmp_path)
    find = _routes(board)["find_free_space"]
    plain = find({"ref": "R1", "near": [30, 20], "maxDistanceMm": 4})
    assert plain["found"] and plain["spot"]["distanceMm"] == 0.0, plain
    out = find({"ref": "R1", "near": [30, 20], "maxDistanceMm": 4, "avoidCopper": True,
                "count": 3})  # fmt: skip
    assert out["found"], out
    spot = out["spot"]
    assert spot["distanceMm"] > 0.5 and spot["slackMm"] >= 0, out
    dry = _edit(board).move_components(
        {"moves": [{"ref": "R1", "x": spot["x"], "y": spot["y"], "rotation": spot["rotation"]}],
         "dryRun": True, "avoidCopper": True}
    )  # fmt: skip
    assert dry["parts"][0]["copperConflicts"] == 0, dry
    fp = board.FindFootprintByReference("R1")
    assert fp.GetPosition().x == pcbnew.FromMM(10)  # nothing moved
    part = pgm.read_part(fp)
    assert part.x == 10


def test_find_free_space_test_pad_on_the_back_with_a_routable_path(pcbnew, tmp_path):
    """Wishlist (v3 TP602): a 1 mm test pad on B.Cu within 6 mm of U1.3 with a path."""
    board = pcbnew.BOARD()
    _outline(pcbnew, board, RECT)
    n = _nets(pcbnew, board, ["SIG", "X"])
    _fp(pcbnew, board, "Package_TO_SOT_SMD", "SOT-23-5", "U1", 20, 20, {"3": n["SIG"]})
    _track(pcbnew, board, n["X"], (18, 26), (40, 26), layer=pcbnew.B_Cu)
    board = _saved(pcbnew, board, tmp_path)
    out = _routes(board)["find_free_space"](
        {"width": 1.0, "height": 1.0, "side": "bottom", "near": "U1.3", "maxDistanceMm": 6,
         "avoidCopper": True, "net": "SIG", "routableTo": "U1.3", "count": 2}
    )  # fmt: skip
    assert out["found"], out
    spot = out["spot"]
    assert spot["side"] == "bottom" and spot["distanceMm"] <= 6.0
    assert spot["route"]["routable"] is True, spot
    assert not (25.0 < spot["y"] < 27.0), "the pad must not land on the X track"
