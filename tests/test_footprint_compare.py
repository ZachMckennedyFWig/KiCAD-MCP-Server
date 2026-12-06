"""compare_footprints, body-hugging courtyards and import_lcsc_footprint comparisons.

MCP_ISSUES #135 (EasyEDA's EC11 encoder slots 0.65-0.75 mm too far out), wishlist #21 (courtyard
rectangle around the mounting tabs) and #27 (compare instead of failing on "exists").
"""

import copy
import json
import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent / "python"))

from commands import easyeda_import as ee  # noqa: E402
from commands import footprint_compare as fc  # noqa: E402

FIXTURES = Path(__file__).parent / "fixtures" / "easyeda"
STOCK_DIR = Path(
    os.environ.get("KICAD10_FOOTPRINT_DIR", r"C:\Program Files\KiCad\10.0\share\kicad\footprints")
)
EC11_STOCK = (
    STOCK_DIR / "Rotary_Encoder.pretty" / "RotaryEncoder_Alps_EC11E-Switch_Vertical_H20mm.kicad_mod"
)

MOD = """(footprint "T"
  (fp_rect (start -2 -1) (end 2 1) (stroke (width 0.1) (type solid)) (layer "F.Fab"))
  (fp_rect (start -2.5 -1.5) (end 2.5 1.5) (stroke (width 0.05) (type solid)) (layer "F.CrtYd"))
  (pad "1" thru_hole rect (at -1.27 0) (size 1.2 1.2) (drill 0.6) (layers "*.Cu" "*.Mask"))
  (pad "2" thru_hole circle (at 1.27 0) (size 1.2 1.2) (drill 0.6) (layers "*.Cu" "*.Mask"))
  (pad "3" smd roundrect (at 0 0.8 90) (size 0.6 0.3) (layers "F.Cu" "F.Paste" "F.Mask"))
  (model "${KIPRJMOD}/x.step" (offset (xyz 0 0 0)))
)
"""


def _geo(text=MOD):
    return fc.geometry_from_text(text)


def _moved(geo, rot, dx, dy):
    out = copy.deepcopy(geo)
    for p in out["pads"]:
        p["x"], p["y"] = fc._rotate(p["x"], p["y"], rot)
        p["x"] += dx
        p["y"] += dy
        p["angle"] = (p["angle"] + rot) % 360
    return out


@pytest.fixture(autouse=True)
def _isolated(tmp_path, monkeypatch):
    monkeypatch.setattr(ee, "cache_dir", lambda: tmp_path / "cache" / "easyeda")
    ee.reset_rate_limit()

    def no_network(url):  # pragma: no cover
        raise AssertionError(f"network access in a test: {url}")

    monkeypatch.setattr(ee, "http_get", no_network)
    yield


@pytest.mark.unit
def test_text_geometry_reads_pads_drills_layers_and_models():
    geo = _geo()
    pads = {p["number"]: p for p in geo["pads"]}
    assert pads["1"]["drill"] == [0.6, 0.6] and pads["1"]["type"] == "thru_hole"
    assert pads["3"]["angle"] == 90 and pads["3"]["side"] == "front"
    assert geo["layers"]["F.CrtYd"]["bbox"] == [-2.5, -1.5, 2.5, 1.5]
    assert geo["models"] == ["x.step"]


@pytest.mark.unit
@pytest.mark.parametrize("rot", [0.0, 90.0, 180.0, 270.0])
def test_alignment_finds_rotation_and_shift(rot):
    a = _geo()
    b = _moved(a, rot, 3.0, -2.0)
    cmp = fc.compare_geometry(a, b)
    assert cmp["pads"]["matched"] == 3 and cmp["flagged"] == []
    assert cmp["pads"]["maxOffsetMm"] < 1e-3


@pytest.mark.unit
def test_pad_offset_over_threshold_is_flagged_and_size_drill_differences_listed():
    a = _geo()
    b = copy.deepcopy(a)
    b["pads"][0]["x"] += 0.3
    b["pads"][1]["drill"] = [0.8, 0.8]
    cmp = fc.compare_geometry(a, b, align=False)
    rows = {r["pad"]: r for r in cmp["flagged"]}
    assert rows["1"]["offsetMm"] == pytest.approx(0.3)
    assert rows["2"]["differences"] == ["drill 0.8 -> 0.6"]
    assert cmp["same"] is False
    lines = fc.change_summary(cmp)
    assert any("drill 0.8 -> 0.6" in line for line in lines)


@pytest.mark.unit
def test_same_frame_change_summary_groups_pads():
    """The #79 case: the library changed a drill 0.2 -> 0.3 on several pads."""
    old = _geo(MOD.replace("(drill 0.6)", "(drill 0.2)"))
    new = _geo(MOD.replace("(drill 0.6)", "(drill 0.3)"))
    cmp = fc.compare_geometry(new, old, align=False)
    assert fc.change_summary(cmp) == ["drill 0.2 -> 0.3 on 2 pads (1, 2)"]
    assert fc.compare_geometry(old, old, align=False)["same"] is True


@pytest.mark.unit
def test_compare_footprints_tool_on_files(tmp_path):
    a = tmp_path / "a.kicad_mod"
    b = tmp_path / "b.kicad_mod"
    a.write_text(MOD)
    b.write_text(MOD.replace("(at 1.27 0)", "(at 1.77 0)"))
    r = fc.compare_footprints({"a": str(a), "b": str(b)})
    assert r["success"] and r["same"] is False
    assert r["flaggedCount"] >= 1 and "off by more than 0.2 mm" in r["message"]
    bad = fc.compare_footprints({"a": str(a)})
    assert bad["success"] is False


@pytest.mark.unit
def test_body_courtyard_hugs_body_pads_and_tabs():
    pads = [
        {"x": -2.54, "y": 7.25, "w": 1.8, "h": 1.8},
        {"x": 0.0, "y": 7.25, "w": 1.8, "h": 1.8},
        {"x": 2.54, "y": 7.25, "w": 1.8, "h": 1.8},
        {"x": 6.25, "y": 0.0, "w": 2.7, "h": 3.7},  # mounting tabs
        {"x": -6.25, "y": 0.0, "w": 2.7, "h": 3.7},
    ]
    poly = fc.body_courtyard([-6.0, -6.0, 6.0, 6.0], pads, margin=0.25)
    assert poly is not None and len(poly) >= 8
    xs = [p[0] for p in poly]
    ys = [p[1] for p in poly]
    assert max(xs) == pytest.approx(7.85, abs=0.01) and max(ys) == pytest.approx(8.4, abs=0.01)
    assert fc.polygon_area(poly) < 15.7 * 14.65  # smaller than the rectangle around it all


def _fetch_ec11(lcsc, refresh=False):
    data = json.loads((FIXTURES / "C361165.json").read_text(encoding="utf-8"))
    return ee.validate_payload(data, lcsc), "fixture"


def _project(tmp_path):
    pro = tmp_path / "proj" / "proj.kicad_pro"
    pro.parent.mkdir(parents=True)
    pro.write_text("{}", encoding="utf-8")
    return pro


@pytest.mark.unit
def test_import_body_courtyard_and_compare_to(tmp_path):
    pro = _project(tmp_path)
    args = {"lcsc": "C361165", "projectPath": str(pro), "register": False, "compareStock": False}
    keep = ee.import_lcsc_footprint(args, fetch=_fetch_ec11)
    assert keep["success"] and keep["summary"]["courtyard"] == "rectangle"
    assert any("courtyard='body'" in w for w in keep["warnings"])  # offered
    body = ee.import_lcsc_footprint(dict(args, courtyard="body", overwrite=True), fetch=_fetch_ec11)
    assert body["summary"]["courtyard"] == "body"
    text = Path(body["path"]).read_text(encoding="utf-8")
    assert "(fp_poly (pts" in text and '(layer "F.CrtYd")' in text
    info = body["summary"]["courtyardBody"]
    assert info["areaMm2"] < 0.8 * info["rectangleMm2"]
    if not EC11_STOCK.is_file():
        pytest.skip("KiCad stock Rotary_Encoder library not installed")
    cmp = ee.import_lcsc_footprint(
        dict(args, overwrite=True, compareTo=str(EC11_STOCK)), fetch=_fetch_ec11
    )
    over = [r for r in cmp["compareTo"]["flagged"] if r["offsetMm"] > 0.2]
    assert {r["pad"] for r in over} == {"MP"}  # the mounting slots, 0.65 mm out
    assert all(r["offsetMm"] == pytest.approx(0.65, abs=0.02) for r in over)
