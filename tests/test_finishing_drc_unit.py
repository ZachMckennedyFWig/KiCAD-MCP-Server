"""Stub-level tests of the DRC-checked finishing tools (MCP_UPGRADE_SPEC 3.1, 3.2, 3.8):
utils/drc_delta.py, the pure helpers of commands/widen_class.py, via_nudge.py and
sliver_repair.py, and utils/via_in_pad.fab_option / the touch tolerance."""

import math
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent / "python"))

from commands import sliver_repair, via_nudge, widen_class  # noqa: E402
from utils import copper_geometry as cg  # noqa: E402
from utils import drc_delta  # noqa: E402
from utils import via_in_pad as vip  # noqa: E402


def _v(typ, uuids, sev="error", msg="", pos=None, cat=None):
    items = [{"uuid": u, "pos": {"x": p[0], "y": p[1]} if p else None} for u, p in zip(uuids, pos or [None] * len(uuids))]  # fmt: skip
    out = {"type": typ, "severity": sev, "message": msg, "items": items}
    if cat:
        out["category"] = cat
    return out


# ---------------------------------------------------------------- drc_delta


def test_new_errors_is_a_multiset_difference_by_type_and_items():
    before = [_v("clearance", ["a", "b"]), _v("clearance", ["a", "b"])]
    after = [
        _v("clearance", ["b", "a"]),  # same pair, other order: not new
        _v("clearance", ["a", "b"]),
        _v("clearance", ["a", "b"]),  # a third copy: new
        _v("hole_clearance", ["c", "d"]),
        _v("silk_overlap", ["e", "f"]),
        _v("clearance", ["x", "y"], sev="warning"),  # warnings never count
        _v("unconnected_items", ["p", "q"]),  # opens are not errors here
    ]
    new = drc_delta.new_errors(before, after)
    assert [v["type"] for v in new] == ["clearance", "hole_clearance", "silk_overlap"]
    typed = drc_delta.new_errors(before, after, drc_delta.REVERT_TYPES)
    assert [v["type"] for v in typed] == ["clearance", "hole_clearance"]
    assert drc_delta.named(typed) == {"a", "b", "c", "d"}


def test_metrics_and_new_open_points_without_a_board():
    before = [_v("unconnected_items", ["p", "q"], pos=[(1, 1), (2, 2)])]
    after = before + [
        _v("unconnected_items", ["r", "s"], pos=[(5, 5), (6, 6)]),
        _v("clearance", ["a", "b"]),
    ]
    m = drc_delta.metrics(after)
    assert m["realOpens"] == 2 and m["unconnected"] == 2 and m["crossesBoards"] == 0
    assert m["drcErrorCount"] == 1 and m["drcErrors"] == {"clearance": 1}
    assert drc_delta.new_open_points(before, after) == [(5.0, 5.0), (6.0, 6.0)]
    assert drc_delta.near([(5.0, 5.0)], 6.0, 5.0, 1.5)
    assert not drc_delta.near([(5.0, 5.0)], 7.0, 5.0, 1.5)


def test_parse_clearance_reads_kicad_messages():
    assert drc_delta.parse_clearance(
        "Clearance violation ( clearance 0.1500 mm; actual 0.1481 mm)"
    ) == (0.15, 0.1481)
    assert drc_delta.parse_clearance(
        "Clearance violation (netclass 'PWR' clearance 0.2000 mm; actual 0.1990 mm)"
    ) == (0.2, 0.199)
    assert drc_delta.parse_clearance("Track has unconnected end") is None


# ---------------------------------------------------------------- widen_class


def test_target_width_per_factor():
    assert widen_class.target_width(0.15, 0.3, 1.0, 0.005) == 0.3
    # old + 0.75 x (class - old) = 0.2625, rounded down to the 5 um step
    assert widen_class.target_width(0.15, 0.3, 0.75, 0.005) == pytest.approx(0.26)
    assert widen_class.target_width(0.2, 0.2001, 0.5, 0.005) == pytest.approx(0.2)


def test_retry_factors_are_validated():
    assert widen_class._factors({}) == [1.0, 0.75]
    assert widen_class._factors({"retryFactors": 0.5}) == [0.5]
    for bad in ([], [0], [1.5], ["x"], [True], [0.5] * 6):
        with pytest.raises(ValueError):
            widen_class._factors({"retryFactors": bad})


# ---------------------------------------------------------------- via_nudge


def test_grid_offsets_are_nearest_first_and_within_reach():
    offs = via_nudge.grid_offsets(0.2, 0.05)
    dists = [d for _x, _y, d in offs]
    assert dists == sorted(dists) and max(dists) <= 0.2 + 1e-9
    assert (0.0, 0.0, 0.0) not in offs
    assert offs[0][2] == pytest.approx(0.05)


def test_skip_reason_high_speed_nets_and_classes():
    import re

    rx = re.compile(via_nudge.DEFAULT_SKIP_NETS_REGEX)
    assert via_nudge.skip_reason("USB_DP", ["Default"], rx, [], set()).startswith("highSpeed")
    assert via_nudge.skip_reason("HSE_IN", ["Default"], rx, [], set())
    assert via_nudge.skip_reason("TUSB_DM", ["Default"], rx, [], set())
    assert via_nudge.skip_reason("GND", ["Default"], rx, [], set()) is None
    assert via_nudge.skip_reason("CLK", ["Default"], None, ["CL*"], set())
    assert "USB90" in via_nudge.skip_reason("D_P", ["USB90"], None, [], {"USB90"})

    class R:
        classes = {"Default": {}, "PWR": {}, "USB90": {}, "SATA100": {}}

    assert via_nudge.default_skip_classes(R()) == {"USB90", "SATA100"}


# ---------------------------------------------------------------- sliver_repair


def test_endpoint_moves_segment_then_near_then_other_endpoint():
    a, b = (0.0, 0.0), (4.0, 0.0)
    moves = sliver_repair.endpoint_moves(a, b, (3.0, 0.0), (0.0, 1.0), 0.01)
    assert [m[0] for m in moves] == ["segment", "nearEndpoint", "otherEndpoint"]
    seg = moves[0][1]
    assert seg["a"] == pytest.approx((0.0, 0.01)) and seg["b"] == pytest.approx((4.0, 0.01))
    # the near point sits 3/4 of the way: b moves by 0.01 / 0.75
    assert list(moves[1][1]) == ["b"] and moves[1][1]["b"][1] == pytest.approx(0.01 / 0.75)
    assert list(moves[2][1]) == ["a"] and moves[2][1]["a"][1] == pytest.approx(0.04)
    # a sliver at an endpoint: the far endpoint has no lever and is not tried
    near_end = sliver_repair.endpoint_moves(a, b, (4.0, 0.0), (0.0, 1.0), 0.01)
    assert [m[0] for m in near_end] == ["segment", "nearEndpoint"]


def test_separating_normal_points_from_the_other_copper_to_the_segment():
    pytest.importorskip("shapely")
    from shapely.geometry import box

    pad = box(0.0, 0.0, 1.0, 1.0)
    n, near, d = sliver_repair.separating_normal((-1.0, 1.3), (2.0, 1.3), pad)
    assert n == pytest.approx((0.0, 1.0)) and d == pytest.approx(0.3)
    assert 0.0 <= near[0] <= 1.0 and near[1] == pytest.approx(1.3)
    # a centre line touching the copper still gets a direction away from it
    n2, _near, d2 = sliver_repair.separating_normal((-1.0, 1.0), (2.0, 1.0), pad)
    assert d2 == 0.0 and n2[1] > 0.9


# ---------------------------------------------------------------- via_in_pad


def test_fab_option_names_pofv_only_when_needed():
    assert vip.fab_option(0) is None
    note = vip.fab_option(41)
    assert note["vias"] == 41 and "POFV" in note["option"] and "filled" in note["option"].lower()
    assert "surcharge" in note["note"]


def test_touching_needs_more_than_a_micron_of_overlap():
    pad = cg.Shape("rect", (0.0, 0.0, 1.0, 1.0), ["F.Cu"], "N", "pad")
    r = 0.225
    # copper exactly reaching the pad edge (round-off) is not a touch
    assert vip.classify(pad, 1.0 + r - 0.0005, 0.5, 2 * r, 0.2) is None
    assert vip.classify(pad, 1.0 + r - 0.01, 0.5, 2 * r, 0.2) == "touching"
    assert vip.classify(pad, 0.5, 0.5, 2 * r, 0.2) == "drillInside"
    assert math.isclose(vip.TOUCH_TOL_MM, 0.001)
