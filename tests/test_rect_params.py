"""Every rectangle parameter accepts both spellings (MCP_ISSUES #34).

``query_region`` took ``{x0, y0, x1, y1}`` while ``run_drc {region}``,
``unroute``, ``cleanup_dangling`` and ``place_supporting_parts {zone}`` took
``{x1, y1, x2, y2}``, so ``x1`` was the left edge in one tool and the right edge
in the other.
"""

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent / "python"))

from commands import board_query, finishing_geom  # noqa: E402
from commands.autoroute_pipeline import normalize_region  # noqa: E402
from utils import check_summary, drc_summary, poly2d  # noqa: E402
from utils.rect_params import rect_from_mapping  # noqa: E402

pytestmark = pytest.mark.unit

NEW = {"x1": 10, "y1": 20, "x2": 30, "y2": 5}
OLD = {"x0": 10, "y0": 20, "x1": 30, "y1": 5}
BOX = (10.0, 5.0, 30.0, 20.0)


@pytest.mark.parametrize("spec", [NEW, OLD])
def test_both_spellings_give_the_same_box(spec):
    assert rect_from_mapping(spec) == BOX


def test_no_rectangle_keys_is_none():
    assert rect_from_mapping({"polygon": [[0, 0], [1, 0], [1, 1]]}) is None


@pytest.mark.parametrize(
    "spec, says",
    [
        ({"x0": 0, "y0": 0, "x2": 1, "y2": 1}, "mixes"),
        ({"x1": 0, "y1": 0}, "only one corner"),
        ({"x1": 0, "y1": 0, "x2": 1}, "missing y2"),
        ({"x0": 0, "y0": "a", "x1": 1, "y1": 1}, "numbers"),
    ],
)
def test_bad_rectangles_are_refused_with_both_spellings_named(spec, says):
    with pytest.raises(ValueError) as exc:
        rect_from_mapping(spec)
    assert says in str(exc.value)
    assert "{x0, y0, x1, y1}" in str(exc.value) and "{x1, y1, x2, y2}" in str(exc.value)


@pytest.mark.parametrize("spec", [NEW, OLD])
def test_every_parser_accepts_both(spec):
    nm = 1_000_000
    assert finishing_geom.parse_region(spec) == tuple(int(v * nm) for v in BOX)
    assert check_summary.parse_region(spec) == BOX
    assert drc_summary.parse_region_spec(spec) == BOX
    assert sorted(normalize_region(spec)) == sorted([(10, 5), (30, 5), (30, 20), (10, 20)])
    assert sorted(poly2d.parse_polygon(spec)) == sorted([(10, 5), (30, 5), (30, 20), (10, 20)])
    regions, err = board_query.parse_regions({"r": spec})
    assert err is None and sorted(regions["r"]) == sorted([(10, 5), (30, 5), (30, 20), (10, 20)])


@pytest.mark.parametrize("spec", [NEW, OLD])
def test_query_region_window_accepts_both(spec):
    window, err = board_query._parse_window(dict(spec))
    assert err is None
    assert tuple(window[:4]) == BOX


def test_query_region_window_without_corners_is_an_error():
    window, err = board_query._parse_window({})
    assert window is None and err["success"] is False
