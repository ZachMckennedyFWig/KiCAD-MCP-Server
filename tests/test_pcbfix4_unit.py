"""Stub-level tests for workstream pcbfix4 (spec 4.3 / MCP_ISSUES #55 #63 #64 #65 and the
add_mounting_holes wishlist item). Geometry on real boards: test_pcbfix4_real.py."""

import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

PYTHON_DIR = Path(__file__).parent.parent / "python"
sys.path.insert(0, str(PYTHON_DIR))

from commands import placement_geom as pg  # noqa: E402

pytestmark = pytest.mark.unit


# ------------------------------------------------------------------ spec 4.3 helpers


def test_capacitance_parsing():
    assert pg.capacitance_f("100n") == pytest.approx(100e-9)
    assert pg.capacitance_f("0.1uF") == pytest.approx(100e-9)
    assert pg.capacitance_f("4u7") == pytest.approx(4.7e-6)
    assert pg.capacitance_f("22pF") == pytest.approx(22e-12)
    assert pg.capacitance_f("10uF/16V") == pytest.approx(10e-6)
    assert pg.capacitance_f("100nF 50V") == pytest.approx(100e-9)
    assert pg.capacitance_f("10k") is None and pg.capacitance_f("") is None


def test_support_order_classes():
    def part(ref, value=""):
        return {"ref": ref, "value": value}

    order = [
        pg.support_order_class(part("C1", "100n"), "decoupling"),
        pg.support_order_class(part("C2", "100n"), "flying"),
        pg.support_order_class(part("C3", "10u"), "decoupling"),
        pg.support_order_class(part("Y1", "24MHz"), "local"),
        pg.support_order_class(part("C4", "18p"), "local"),
        pg.support_order_class(part("C5", "1u"), "local"),
        pg.support_order_class(part("R1", "10k"), "local"),
    ]
    assert order == [0, 1, 2, 3, 4, 5, 6]


def test_order_support_parts_puts_owner_first():
    keys = {"D1": (6, "D1"), "R5": (6, "R5"), "C1": (0, "C1"), "C9": (4, "C9"), "Y1": (3, "Y1")}
    out = pg.order_support_parts(list(keys), keys, {"D1": "R5", "C9": "Y1", "R5": "U1"})
    assert out.index("R5") < out.index("D1")
    assert out.index("Y1") < out.index("C9")
    assert out[0] == "C1"
    # a cycle does not hang
    cyc = pg.order_support_parts(["A", "B"], {"A": (1,), "B": (1,)}, {"A": "B", "B": "A"})
    assert sorted(cyc) == ["A", "B"]


def test_links_cross_and_length():
    crossed = [((0, 0), (1, 1)), ((0, 1), (1, 0))]
    straight = [((0, 0), (1, 0)), ((0, 1), (1, 1))]
    assert pg.links_cross(crossed) and not pg.links_cross(straight)
    assert not pg.links_cross(crossed[:1])
    assert pg.links_length(straight) == pytest.approx(2.0)


def _qfn(ref="U1", pitch=0.5, n_side=4):
    """A QFN-like part at the origin: n_side pins per side, an exposed pad in the middle."""
    pads = []
    num = 1
    half = (n_side - 1) * pitch / 2
    e = half + 0.75  # pin row offset from the centre
    for side in ("left", "bottom", "right", "top"):
        for k in range(n_side):
            t = -half + k * pitch
            x, y, w, h = {
                "left": (-e, t, 0.6, 0.25),
                "bottom": (t, e, 0.25, 0.6),
                "right": (e, -t, 0.6, 0.25),
                "top": (-t, -e, 0.25, 0.6),
            }[side]
            pads.append(
                {"num": str(num), "net": f"N{num}", "x": x, "y": y, "w": w, "h": h,
                 "bbox": (x - w / 2, y - h / 2, x + w / 2, y + h / 2)}
            )  # fmt: skip
            num += 1
    pads.append(
        {"num": str(num), "net": "GND", "x": 0.0, "y": 0.0, "w": 1.7, "h": 1.7,
         "bbox": (-0.85, -0.85, 0.85, 0.85)}
    )  # fmt: skip
    return {"ref": ref, "x": 0.0, "y": 0.0, "side": "F", "pads": pads, "padCount": len(pads)}


def test_escape_lanes_fine_pitch_only_and_outward():
    lanes = pg.escape_lanes([_qfn()])
    assert len(lanes) == 16  # the exposed pad has no lane
    by_pin = {lane["pin"]: lane for lane in lanes}
    left = by_pin["1"]["box"]
    assert left[2] == pytest.approx(-1.8) and left[0] == pytest.approx(-3.0)  # 1.2 mm out
    right = by_pin["9"]["box"]
    assert right[0] == pytest.approx(1.8) and right[2] == pytest.approx(3.0)
    assert pg.escape_lanes([_qfn(pitch=1.27)]) == []  # not fine pitch
    assert pg.escape_lanes([_qfn()], skip=["U1"]) == []
    assert pg.pad_pitch(_qfn()) == pytest.approx(0.5)


def test_lane_index_lets_a_part_sit_in_its_own_pins_lane():
    lanes = pg.LaneIndex(pg.escape_lanes([_qfn()]))
    pin1 = [lane for lane in lanes.lanes if lane["pin"] == "1"][0]
    x0, y0, x1, y1 = pin1["box"]
    cap = pg.Shape.rect(x0, y0 + 0.05, x1, y1 - 0.05)  # right in front of pin 1 only
    assert [b["pin"] for b in lanes.blocking(cap, {"OTHER"})] == ["1"]
    assert lanes.blocking(cap, {"N1", "GND"}) == []


def test_neighbour_pins_exclude_exposed_pad():
    qfn = _qfn()
    pin1 = qfn["pads"][0]
    near = pg.neighbour_pins(qfn, (pin1["x"], pin1["y"]))
    assert "GND" not in near  # the exposed pad is not a neighbour
    # 0.5 / 1.0 mm along the row and the corner pin 1.06 mm away (reach 1.3 mm, > 8 pads)
    assert set(near) == {"N1", "N2", "N3", "N16"}


def test_turn_if_crossed_turns_a_swapped_decap():
    from commands.placement import PlacementCommands

    pc = PlacementCommands(lambda: None)
    local = {
        "ref": "C1",
        "shape": pg.Shape.rect(-1.0, -0.5, 1.0, 0.5),
        "pads": [("+5V", (-0.5, 0.0)), ("GND", (0.5, 0.0))],
        "half": [(0.25, 0.25), (0.25, 0.25)],
    }
    plan = {
        "targets": {"+5V": [(0.5, 0.0)], "GND": [(-0.5, 0.0)]},
        "legs": [("+5V", [(0.5, 0.0)])],
    }
    shape = local["shape"].translated(0.0, 2.0)
    best = (2.06, 0.0, 2.0, 0.0, shape)
    idx = pg.SpatialIndex()
    out, turned = pc._turn_if_crossed(local, best, plan, idx, 0.0, None, None, None, set())
    assert turned and out[3] == 180.0
    assert out[0] == pytest.approx(2.0)  # the +5V pad is now right above its pin
    # an obstacle where the turned part would land keeps it as it was (not here: the
    # courtyard is symmetric, so block it with a lane-free courtyard index entry)
    idx.add("X", pg.Shape.rect(-1.0, 1.6, 1.0, 2.4))
    out, turned = pc._turn_if_crossed(local, best, plan, idx, 0.0, None, None, None, set())
    assert not turned and out is best
    # links that do not cross and are not shorter turned round stay
    plan["targets"] = {"+5V": [(-0.5, 0.0)], "GND": [(0.5, 0.0)]}
    out, turned = pc._turn_if_crossed(
        local, best, plan, pg.SpatialIndex(), 0.0, None, None, None, set()
    )
    assert not turned


# ------------------------------------------------------------------ #55 overhang


def test_outside_region_depth_in_a_notch():
    board = pg.board_region([[(0, 0), (50, 0), (50, 30), (20, 30), (20, 15), (0, 15)]])
    inside = pg.Shape.rect(25, 5, 30, 10)
    assert pg.outside_region(inside, board) == (0.0, 0.0)
    notch = pg.Shape.rect(17, 14, 25, 18)  # 3 mm into the notch, 3 mm below its top
    depth, area = pg.outside_region(notch, board)
    assert depth == pytest.approx(3.0, abs=0.05)
    assert area == pytest.approx(3 * 3, abs=1e-6)


def test_overhang_uses_the_board_polygon():
    from commands.placement import overhang

    outline = [[(0, 0), (50, 0), (50, 30), (20, 30), (20, 15), (0, 15)]]
    assert overhang(pg.Shape.rect(17, 14, 25, 18), outline) == pytest.approx(3.0, abs=0.05)
    assert overhang(pg.Shape.rect(25, 5, 30, 10), outline) == 0.0


# ------------------------------------------------------------------ #63 board sides


def _fp(ref, x, y, hw=2.0, hh=1.5, flipped=False, thru=()):
    """Mock footprint: courtyard box around (x, y); ``thru``: through-hole pad boxes."""

    def nm(v):
        return int(round(v * 1e6))

    def box(x0, y0, x1, y1):
        b = MagicMock()
        b.GetLeft.return_value, b.GetTop.return_value = nm(x0), nm(y0)
        b.GetRight.return_value, b.GetBottom.return_value = nm(x1), nm(y1)
        return b

    fp = MagicMock(name=ref)
    fp.GetReference.return_value = ref
    pos = MagicMock()
    pos.x, pos.y = nm(x), nm(y)
    fp.GetPosition.return_value = pos
    fp.IsFlipped.return_value = flipped
    ct = MagicMock()
    ct.OutlineCount.return_value = 1
    ct.BBox.return_value = box(x - hw, y - hh, x + hw, y + hh)
    chain = MagicMock()  # upstream reads each outline's points (BBox(-Width()))
    chain.Width.return_value = 0
    chain.BBox.return_value = box(x - hw, y - hh, x + hw, y + hh)
    ct.Outline.return_value = chain
    fp.GetCourtyard.return_value = ct
    fp.GetBoundingBox.return_value = box(x - hw, y - hh, x + hw, y + hh)
    pads = []
    for b in thru:
        pad = MagicMock()
        pad.GetAttribute.return_value = 0  # PAD_ATTRIB_PTH
        pad.GetBoundingBox.return_value = box(*b)
        pads.append(pad)
    smd = MagicMock()
    smd.GetAttribute.return_value = 1  # PAD_ATTRIB_SMD
    smd.GetBoundingBox.return_value = box(x - 0.5, y - 0.5, x + 0.5, y + 0.5)
    fp.Pads.return_value = pads + [smd]
    return fp


def _overlaps(fps):
    from commands.component import ComponentCommands

    board = MagicMock()
    board.GetFootprints.return_value = fps
    edge = MagicMock()
    edge.GetLeft.return_value, edge.GetTop.return_value = 0, 0
    edge.GetRight.return_value, edge.GetBottom.return_value = 50_000_000, 30_000_000
    board.GetBoardEdgesBoundingBox.return_value = edge
    cc = ComponentCommands.__new__(ComponentCommands)
    cc.board = board
    out = cc.check_courtyard_overlaps({})
    assert out["success"], out
    return out["overlaps"]


def test_courtyards_on_opposite_sides_do_not_overlap():
    hits = _overlaps([_fp("J701", 10, 10, flipped=True), _fp("C701", 11, 10)])
    assert hits == []
    hits = _overlaps([_fp("C1", 10, 10), _fp("C2", 11, 10)])
    assert [(h["a"], h["b"]) for h in hits] == [("C1", "C2")] and "throughHole" not in hits[0]


def test_through_hole_pins_count_on_both_sides():
    j1 = _fp("J1", 10, 10, hw=3, hh=3, thru=[(9.2, 9.2, 10.8, 10.8)])
    under_pin = _fp("R2", 10, 10, hw=1, hh=0.5, flipped=True)
    beside = _fp("R3", 12.3, 12.3, hw=0.6, hh=0.6, flipped=True)  # courtyard only
    hits = _overlaps([j1, under_pin, beside])
    assert [(h["a"], h["b"], h["throughHole"]) for h in hits] == [("J1", "R2", True)]


def test_fp_side_and_through_pads():
    from utils import board_side

    fp = _fp("J1", 0, 0, thru=[(0, 0, 1, 1)])
    assert board_side.fp_side(fp) == "F"
    assert board_side.fp_side(_fp("X", 0, 0, flipped=True)) == "B"
    assert board_side.through_pad_boxes(fp) == [(0.0, 0.0, 1.0, 1.0)]
    assert board_side.box_overlap((0, 0, 1, 1), (1, 0, 2, 1)) is False
    assert board_side.box_overlap((0, 0, 1, 1), (1, 0, 2, 1), 0.1) is True


# ------------------------------------------------------------------ #64 clash check


def test_corner_snap_clash_only_counts_new_shortfalls():
    from commands.finishing import FinishingCommands

    class Model:
        def __init__(self, now, before):
            self.calls = [now, before]

        def max_half_width(self, a, b, layer, net, own, skip=()):
            return self.calls.pop(0), "track NRST"

    def track(width_nm=250_000):
        t = MagicMock()
        t.GetStart.return_value = SimpleNamespace(x=0, y=0)
        t.GetEnd.return_value = SimpleNamespace(x=1_000_000, y=0)
        t.GetWidth.return_value = width_nm
        t.GetNetname.return_value = "VCAP1"
        t.GetLayer.return_value = 0
        t.m_Uuid.AsString.return_value = "u1"
        t.GetOwnClearance.return_value = 0
        return t

    fc = FinishingCommands(SimpleNamespace(board=MagicMock()))
    board = MagicMock()
    board.GetLayerName.return_value = "F.Cu"
    import commands.finishing as fin

    orig = fin.is_arc
    fin.is_arc = lambda t: False
    try:
        # too close now (0.05 < 0.125) and closer than before (0.2): a new clash
        clash = fc._corner_snap_clash(board, Model(0.05, 0.2), [(track(), False)], (2e6, 0))
        assert clash and clash["against"] == "track NRST"
        assert clash["shortfallMm"] == pytest.approx(0.075)
        # just as close before: not new
        assert fc._corner_snap_clash(board, Model(0.05, 0.05), [(track(), False)], (2e6, 0)) is None
        # clear now
        assert fc._corner_snap_clash(board, Model(0.3, 0.3), [(track(), False)], (2e6, 0)) is None
    finally:
        fin.is_arc = orig


# ------------------------------------------------------------------ add_mounting_holes


def test_mounting_hole_positions_and_refs():
    from commands import mounting_holes as mh

    assert mh._positions([[1, 2], {"x": 3, "y": 4}, {"x": 1, "y": 1, "unit": "inch"}]) == [
        (1.0, 2.0),
        (3.0, 4.0),
        (25.4, 25.4),
    ]
    with pytest.raises(ValueError):
        mh._positions([])
    with pytest.raises(ValueError):
        mh._positions([[1, 2, 3]])
    board = MagicMock()
    board.GetFootprints.return_value = [
        SimpleNamespace(GetReference=lambda r=r: r) for r in ("H1", "H3", "MH2", "U1")
    ]
    assert mh._next_refs(board, "H", 3, None) == ["H2", "H4", "H5"]
    assert mh._next_refs(board, "MH", 1, None) == ["MH1"]
    assert mh._next_refs(board, "H", 1, 10) == ["H10"]


def test_fresh_uuids_resets_footprint_and_children():
    from commands import mounting_holes as mh

    fp = MagicMock()
    pad, field = MagicMock(), MagicMock()
    fp.Pads.return_value = [pad]
    fp.GraphicalItems.return_value = []
    fp.Zones.return_value = []
    fp.GetFields.return_value = [field]
    mh.fresh_uuids(fp)
    fp.ResetUuidDirect.assert_called_once()
    pad.ResetUuidDirect.assert_called_once()
    field.ResetUuidDirect.assert_called_once()
