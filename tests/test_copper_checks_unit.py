"""Unit tests (no pcbnew) for check_region / return_vias / net_topology geometry:
commands/region_check.py, commands/return_vias.py, commands/net_topology.py."""

import math
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent / "python"))

pytestmark = pytest.mark.unit

from commands import net_topology as nt  # noqa: E402
from commands import region_check as rc  # noqa: E402
from commands import return_vias as rv  # noqa: E402
from utils import copper_geometry as cg  # noqa: E402

# --------------------------------------------------------------------------- region_check


def test_capsule_meets_box_by_its_copper_not_its_bbox():
    box = (0.0, 0.0, 1.0, 1.0)
    diag = cg.Shape("capsule", (-1.0, 3.5, 3.5, -1.0, 0.05), {"F.Cu"}, "A", "track")
    assert not rc._shape_hits_box(diag, box)  # bbox overlaps, copper passes the corner
    fat = cg.Shape("capsule", (-1.0, 3.5, 3.5, -1.0, 0.6), {"F.Cu"}, "A", "track")
    assert rc._shape_hits_box(fat, box)
    via = cg.Shape("circle", (1.2, 0.5, 0.25), {"F.Cu"}, "A", "via")
    assert rc._shape_hits_box(via, box)


def test_gap_and_where_point_at_the_closest_approach():
    trk = cg.Shape("capsule", (0.0, 0.0, 10.0, 0.0, 0.1), {"F.Cu"}, "A", "track")
    pad = cg.Shape("rect", (4.0, 0.3, 5.0, 1.0), {"F.Cu"}, "B", "pad")
    assert rc._gap(trk, pad) == pytest.approx(0.2)
    at = rc._where(trk, pad)
    assert 4.0 <= at[0] <= 5.0 and at[1] == pytest.approx(0.0)
    via = cg.Shape("circle", (4.5, -0.6, 0.3), {"F.Cu"}, "C", "via")
    assert rc._gap(via, trk) == pytest.approx(0.2)
    assert rc._centre_gap(via, trk, 0.15) == pytest.approx(0.35)


def test_parse_box_forms_and_errors():
    assert rc._parse_box([3, 4, 1, 2]) == (1.0, 2.0, 3.0, 4.0)
    assert rc._parse_box({"x1": 0, "y1": 0, "x2": 2, "y2": 3}) == (0.0, 0.0, 2.0, 3.0)
    with pytest.raises(ValueError):
        rc._parse_box("nope")


def test_check_region_refuses_without_region_or_items():
    cmds = rc.RegionCheckCommands(lambda: object())
    out = cmds.check_region({})
    assert out["success"] is False and "region" in out["errorDetails"]
    assert (
        rc.RegionCheckCommands(lambda: None).check_region({"region": [0, 0, 1, 1]})["success"]
        is False
    )
    assert cmds.check_region({"region": [0, 0, 1, 1], "nets": "A"})["success"] is False


# --------------------------------------------------------------------------- return_vias


def test_ring_candidates_go_outward_and_stay_in_the_annulus():
    pts = rv.ring_candidates(1.0, 2.0, 0.6, 1.0, step=0.1, angles=12)
    ds = [d for _x, _y, d in pts]
    assert ds == sorted(ds)
    assert ds[0] == pytest.approx(0.6) and ds[-1] <= 1.0 + 1e-9
    for x, y, d in pts:
        assert math.hypot(x - 1.0, y - 2.0) == pytest.approx(d)
    assert rv.ring_candidates(0, 0, 1.2, 1.0) == []


def test_return_vias_validates_params():
    cmds = rv.ReturnViaCommands(lambda: object())
    assert cmds.return_vias({"maxDistance": 50})["success"] is False
    assert cmds.return_vias({"nets": "A"})["success"] is False
    assert cmds.return_vias({"viaSize": -1})["success"] is False
    assert rv.ReturnViaCommands(lambda: None).return_vias({})["success"] is False


# --------------------------------------------------------------------------- net_topology


def _sq(cx, cy, h=0.3):
    def contains(x, y, layer):
        return abs(x - cx) <= h and abs(y - cy) <= h

    return contains


def test_tree_lengths_branch_point_and_t_junction():
    # driver D at (0,0) -> trunk to (10,0); load A at (10,0); a T at (5,0) down to via (5,4),
    # then B.Cu to load B at (8,4) (a THT pad on both layers)
    tracks = [
        ("t1", (0.0, 0.0), (10.0, 0.0), 0.2, "F.Cu"),
        ("t2", (5.0, 0.0), (5.0, 4.0), 0.2, "F.Cu"),  # T onto t1's middle
        ("t3", (5.0, 4.0), (8.0, 4.0), 0.2, "B.Cu"),
    ]
    vias = [("v1", (5.0, 4.0), 0.3)]
    pads = [
        ("U1.1", (0.0, 0.0), _sq(0, 0), {"F.Cu"}),
        ("U2.1", (10.0, 0.0), _sq(10, 0), {"F.Cu"}),
        ("U3.1", (8.0, 4.0), _sq(8, 4), {"F.Cu", "B.Cu"}),
    ]
    g = nt.build_graph(tracks, vias, pads)
    rep = nt.tree_report(g, "U1.1", ["U2.1", "U3.1"])
    assert rep["lengths"]["U2.1"] == pytest.approx(10.0)
    assert rep["lengths"]["U3.1"] == pytest.approx(5 + 4 + 3)
    assert [b["at"] for b in rep["branchPoints"]] == [[5.0, 0.0]]
    assert rep["branchPoints"][0]["fromDriverMm"] == pytest.approx(5.0)


def test_unreached_load_is_none_and_zone_chords_join():
    tracks = [("t1", (0.0, 0.0), (2.0, 0.0), 0.2, "F.Cu")]
    pads = [
        ("U1.1", (0.0, 0.0), _sq(0, 0), {"F.Cu"}),
        ("U2.1", (6.0, 0.0), _sq(6, 0), {"F.Cu"}),
    ]
    g = nt.build_graph(tracks, [], pads)
    assert nt.tree_report(g, "U1.1", ["U2.1"])["lengths"]["U2.1"] is None
    zone = ("F.Cu", lambda x, y: 1.5 <= x <= 7.0 and abs(y) < 1)
    g2 = nt.build_graph(tracks, [], pads, [zone])
    assert nt.tree_report(g2, "U1.1", ["U2.1"])["lengths"]["U2.1"] == pytest.approx(6.0)


def test_parallel_overlap_length_gap_and_angle():
    ov = nt.parallel_overlap((0, 0), (10, 0), 0.2, (2, 0.5), (14, 0.5), 0.2, 0.5)
    assert ov[0] == pytest.approx(8.0) and ov[1] == pytest.approx(0.3)
    assert nt.parallel_overlap((0, 0), (10, 0), 0.2, (2, 0.9), (14, 0.9), 0.2, 0.5) is None
    assert nt.parallel_overlap((0, 0), (10, 0), 0.2, (2, 0.3), (2, 5), 0.2, 0.5) is None
    assert nt.parallel_overlap((0, 0), (10, 0), 0.2, (12, 0.3), (15, 0.3), 0.2, 0.5) is None


def test_group_of_globs_then_classes():
    class R:
        def class_of(self, n):
            return "PWR" if n.startswith("+") else "Default"

    groups = {"clock": ["*CLK*"], "analog": ["AUD_*"]}
    assert nt._group_of("MCLK", groups, R()) == "clock"
    assert nt._group_of("AUD_L", groups, R()) == "analog"
    assert nt._group_of("SDA", groups, R()) is None
    assert nt._group_of("+5V", None, R()) == "PWR"


def test_net_topology_validates_params():
    cmds = nt.NetTopologyCommands(lambda: object())
    assert cmds.net_topology({"groups": {"a": "X"}})["success"] is False
    assert cmds.net_topology({"report": "nope"})["success"] is False
    assert cmds.net_topology({"couplingMm": 0})["success"] is False
