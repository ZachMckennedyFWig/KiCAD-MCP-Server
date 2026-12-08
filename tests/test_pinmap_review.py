"""audit_imported_footprints (MCP_ISSUES #140, wishlist #29): grouping, review records,
geometry hashes, datasheet page scoring. No network, no pcbnew."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "python"))

from commands import pinmap_review as pr  # noqa: E402
from utils import mcp_project_settings  # noqa: E402

pytestmark = pytest.mark.unit


def _fp(ref, lib, at="10 20 0", props="", pads=None, descr=""):
    pads = pads or [("1", 0.5, 0.5, "R"), ("2", 0.5, -0.5, "A")]
    pad_text = "\n".join(
        f'    (pad "{n}" smd rect (at {x} {y} 0) (size 0.6 0.5) (layers "F.Cu") (net {i + 1} "{net}"))'
        for i, (n, x, y, net) in enumerate(pads)
    )
    d = f'    (descr "{descr}")\n' if descr else ""
    return f"""  (footprint "{lib}" (layer "F.Cu") (uuid "u{ref}") (at {at})
{d}    (property "Reference" "{ref}" (at 0 0 0) (layer "F.SilkS"))
    (property "Value" "v" (at 0 0 0) (layer "F.Fab"))
{props}{pad_text}
  )
"""


EASY = '    (property "LCSC" "C965840" (at 0 0 0) (layer "F.Fab"))\n' \
       '    (property "EasyEDA Footprint" "LED-ARRAY" (at 0 0 0) (layer "F.Fab"))\n'


def _board(tmp_path, *fps, lib_table=True):
    b = tmp_path / "b.kicad_pcb"
    b.write_text("(kicad_pcb (version 20241229)\n" + "".join(fps) + ")\n", encoding="utf-8")
    if lib_table:
        (tmp_path / "fp-lib-table").write_text(
            '(fp_lib_table (version 7)\n  (lib (name "BC")(type "KiCad")(uri "${KIPRJMOD}/BC.pretty")(options "")(descr ""))\n)\n',
            encoding="utf-8",
        )
    return b


def _audit(params):
    return pr.PinmapReview(iface=None).audit_imported_footprints(params)


def test_groups_only_imported_and_project_library_footprints(tmp_path):
    b = _board(
        tmp_path,
        _fp("D1", "LCSC:LED4", props=EASY),
        _fp("D2", "LCSC:LED4", props=EASY, at="20 20 90"),
        _fp("U1", "BC:MyQFN", props='    (property "LCSC" "C1" (at 0 0 0) (layer "F.Fab"))\n'),
        _fp("R1", "Resistor_SMD:R_0603_1608Metric"),
    )
    res = _audit({"boardPath": str(b)})
    assert res["success"] and not res["ok"]
    by_ref = {p["refs"][0]: p for p in res["parts"]}
    assert set(by_ref) == {"D1", "U1"}
    assert by_ref["D1"]["refs"] == ["D1", "D2"]  # one review per footprint + LCSC
    assert by_ref["D1"]["origin"] == "import_lcsc_footprint marker"
    assert by_ref["U1"]["origin"] == "project library BC"
    assert res["counts"] == {"unreviewed": 2}


def test_reviews_are_recorded_validated_and_go_stale_when_pads_move(tmp_path):
    b = _board(tmp_path, _fp("D1", "LCSC:LED4", props=EASY))
    res = _audit({"boardPath": str(b), "reviews": [
        {"ref": "D1", "verdict": "issue"},  # issue needs a note
        {"ref": "X9", "verdict": "ok"},  # no such part
        {"ref": "D1", "verdict": "maybe"},  # bad verdict
    ]})
    assert not res["success"] and len(res["errors"]) == 3
    res = _audit({"boardPath": str(b), "reviews": [{"ref": "D1", "verdict": "issue", "note": "G/B swapped"}]})
    assert res["success"] and res["ok"] and res["counts"] == {"issue": 1}
    assert "G/B swapped" in res["message"]
    rec = mcp_project_settings.load(str(b))[pr.SETTINGS_KEY]
    assert list(rec.values())[0]["verdict"] == "issue"
    # pad 2 moves: the review no longer covers this footprint
    _board(tmp_path, _fp("D1", "LCSC:LED4", props=EASY, pads=[("1", 0.5, 0.5, "R"), ("2", 0.6, -0.5, "A")]))
    res = _audit({"boardPath": str(b)})
    assert not res["ok"] and res["parts"][0]["status"] == "changed"


def test_hash_ignores_nets_and_placement_but_not_numbering():
    a = [{"number": "3", "x": 1, "y": 0, "w": 1, "h": 1, "angle": 0}, {"number": "4", "x": -1, "y": 0, "w": 1, "h": 1, "angle": 0}]
    swapped = [dict(a[0], number="4"), dict(a[1], number="3")]
    assert pr.geometry_hash(a) == pr.geometry_hash(list(reversed(a)))
    assert pr.geometry_hash(a) != pr.geometry_hash(swapped)


def test_pad_number_sort_mixes_numbers_and_names():
    nums = ["10", "2", "EP", "A1", "1", "", "B12", "MP"]
    assert sorted(nums, key=pr._num_key)[:3] == ["1", "2", "10"]


def test_shared_pad_numbers_are_reported(tmp_path):
    pads = [("1", -2, 0, "A"), ("1", 2, 0, "A"), ("2", -2, 1, "B"), ("2", 2, 1, "B")]
    b = _board(tmp_path, _fp("SW1", "LCSC:KEY", props=EASY, pads=pads))
    part = _audit({"boardPath": str(b)})["parts"][0]
    assert part["sharedNumbers"] == {"1": 2, "2": 2}


class _Page:
    def __init__(self, text, lines=0, image_frac=0.0):
        self._t, self._l, self._i = text, lines, image_frac

        class R:  # noqa: N801
            width, height, x0, y0, x1, y1 = 100.0, 100.0, 0.0, 0.0, 100.0, 100.0

        self.rect = R()

    def get_text(self):
        return self._t

    def get_drawings(self):
        return [{"items": [("l",)] * self._l}]

    def get_image_info(self):
        s = 100.0 * self._i ** 0.5
        return [{"bbox": (0, 0, s, s)}] if self._i else []


def test_page_scoring_prefers_the_drawing_over_a_cover_page_feature_list():
    doc = [
        _Page("features: outline dimensions (l/w/h) 1.6*1.5 mm, package: tape", lines=20),
        _Page("electrical characteristics", lines=60),
        _Page("外形尺寸 outline dimension  备注：以上尺寸单位均为mm tolerance ±0.1", lines=20, image_frac=0.5),
    ]
    assert pr.score_pages(doc)[0][1] == 2


def test_no_board_fails(tmp_path):
    assert not _audit({"boardPath": str(tmp_path / "missing.kicad_pcb")})["success"]
