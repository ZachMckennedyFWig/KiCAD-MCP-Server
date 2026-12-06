"""import_lcsc_footprint: EasyEDA -> KiCad footprint conversion, caching and rate limiting.

No test touches the network: the API answer is a synthetic fixture in the
EasyEDA product-API format (tests/fixtures/easyeda/C9999001.json) covering
rect/oval/round/polygon pads, a duplicate pad number, a slot, bottom and NPTH
pads, holes, silkscreen lines/circles/arcs, regions, a fab rectangle and a 3D
model node. HTTP is replaced by fake getters.
"""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "python"))

from commands import easyeda_import as ee  # noqa: E402

pytestmark = pytest.mark.unit

FIXTURE = Path(__file__).parent / "fixtures" / "easyeda" / "C9999001.json"


@pytest.fixture(autouse=True)
def _isolated(tmp_path, monkeypatch):
    monkeypatch.setattr(ee, "cache_dir", lambda: tmp_path / "cache" / "easyeda")
    ee.reset_rate_limit()

    def no_network(url):  # pragma: no cover - a test reaching here is a bug
        raise AssertionError(f"network access in a test: {url}")

    monkeypatch.setattr(ee, "http_get", no_network)
    yield
    ee.reset_rate_limit()


def _payload():
    return json.loads(FIXTURE.read_text(encoding="utf-8"))


def _fake_fetch(lcsc, refresh=False):
    return ee.validate_payload(_payload(), lcsc), "fixture"


def _project(tmp_path: Path) -> Path:
    pro = tmp_path / "proj" / "proj.kicad_pro"
    pro.parent.mkdir(parents=True)
    pro.write_text("{}", encoding="utf-8")
    return pro


def _pads(text: str):
    return re.findall(r'\(pad "([^"]*)" (\w+) (\w+) \(at ([-\d. ]+)\)', text)


def test_converter_pads_holes_and_graphics():
    data = _payload()["result"]["packageDetail"]["dataStr"]
    conv = ee.Converter(data).run()
    by_num = {}
    for p in conv.pads:
        by_num.setdefault(p["number"], []).append(p)

    # Duplicate EasyEDA number "1`" becomes a second pad "1"; rotation is negated.
    assert len(by_num["1"]) == 2
    assert conv.duplicate_numbers == ["1"]
    first, second = by_num["1"]
    assert (first["x"], first["y"]) == (-2.54, 0.0)
    assert first["w"] == pytest.approx(1.016) and first["h"] == pytest.approx(0.508)
    assert second["rot"] == 270

    # Slot along the pad's long (Y) axis: drill oval 0.8 x 1.2.
    slot = by_num["2"][0]
    assert slot["layer"] == "11" and slot["shape"] == "oval"
    assert slot["drill"] == ("oval", pytest.approx(0.8), pytest.approx(1.2))

    rnd = by_num["3"][0]
    assert rnd["shape"] == "circle" and rnd["drill"] == ("round", pytest.approx(0.762))

    # L-shaped polygon pad: the anchor moved inside the copper.
    poly = by_num["4"][0]
    assert poly["shape"] == "custom" and len(poly["polygon"]) == 6
    assert ee.point_in_polygon(0.0, 0.0, poly["polygon"])
    assert (poly["x"], poly["y"]) != (6.096, 1.524)
    # Closed polygon repeated its first point: dropped.
    assert len(by_num["5"][0]["polygon"]) == 4

    assert by_num["6"][0]["layer"] == "2"
    npth = by_num[""][0]
    assert npth["plated"] is False and npth["drill"][0] == "round"

    assert conv.holes == [(0.0, 5.08, pytest.approx(1.016))]
    assert conv.model["uuid"] == "0123456789abcdef0123456789abcdef"
    assert conv.model["offset"][:2] == (pytest.approx(0.508), pytest.approx(-0.254))
    assert conv.model["rotation"] == (0, 0, 270)
    # Board-outline track, lead-shape region and text are not copied.
    assert conv.skipped == {"TRACK@10": 1, "SOLIDREGION@100": 1, "TEXT": 1}


def test_arc_conversion_has_a_mid_point_on_the_circle():
    data = _payload()["result"]["packageDetail"]["dataStr"]
    conv = ee.Converter(data).run()
    arcs = [g for g in conv.graphics if g.strip().startswith("(fp_arc")]
    assert len(arcs) == 1
    nums = [float(v) for v in re.findall(r"-?\d+\.?\d*", arcs[0].split("(stroke")[0])]
    (sx, sy), (mx, my), (ex, ey) = nums[0:2], nums[2:4], nums[4:6]
    assert (sx, sy) == (pytest.approx(-1.27), pytest.approx(2.54))
    assert (ex, ey) == (pytest.approx(1.27), pytest.approx(2.54))
    # Sweep 1 from left to right in screen coordinates passes through y = 2.54 - r
    # (above the chord, y down) and the mid point is on the circle of radius 1.27.
    assert mx == pytest.approx(0.0, abs=1e-3)
    assert abs(my - 2.54) == pytest.approx(1.27, abs=1e-3)


def test_render_and_import_into_project_library(tmp_path):
    pro = _project(tmp_path)
    result = ee.import_lcsc_footprint(
        {"lcsc": "C9999001", "projectPath": str(pro)}, fetch=_fake_fetch
    )
    assert result["success"], result
    assert result["footprint"] == "LCSC:TEST-PKG_SYNTH"
    out = Path(result["path"])
    assert out == pro.parent / "LCSC.pretty" / "TEST-PKG_SYNTH.kicad_mod"
    text = out.read_text(encoding="utf-8")
    assert text.startswith('(footprint "TEST-PKG_SYNTH"')
    assert text.count("(") == text.count(")")
    assert "JLCEDA/EasyEDA Official Library" in text
    assert "(attr through_hole)" in text
    pads = _pads(text)
    kinds = sorted({(k, s) for _n, k, s, _a in pads})
    assert ("smd", "custom") in kinds and ("thru_hole", "oval") in kinds
    assert ("np_thru_hole", "circle") in kinds
    assert "(drill oval 0.8 1.2)" in text
    assert '(layers "B.Cu" "B.Paste" "B.Mask")' in text
    assert "(primitives (gr_poly" in text
    assert '(layer "F.CrtYd")' in text and '(layer "F.Fab")' in text
    assert '(layer "F.SilkS")' in text
    summary = result["summary"]
    assert summary["pads"] == 8 and summary["polygonPads"] == 2 and summary["slots"] == 1
    assert summary["sharedPadNumbers"] == ["1"]
    # Registered in the project's fp-lib-table with a ${KIPRJMOD} URI.
    table = (pro.parent / "fp-lib-table").read_text(encoding="utf-8")
    assert '(name "LCSC")' in table and "${KIPRJMOD}/LCSC.pretty" in table
    assert result["registration"]["success"] is True


def test_existing_footprint_needs_overwrite(tmp_path):
    pro = _project(tmp_path)
    args = {"lcsc": "C9999001", "projectPath": str(pro), "name": "My Part"}
    assert ee.import_lcsc_footprint(args, fetch=_fake_fetch)["footprint"] == "LCSC:My_Part"
    path = pro.parent / "LCSC.pretty" / "My_Part.kicad_mod"
    text = path.read_text()
    i = text.index("(size ", text.index("(pad "))
    path.write_text(text[:i] + "(size 9 9" + text[text.index(")", i) :])
    before = path.read_text()
    # Not overwritten: the new import is compared with the library copy instead (wishlist #27).
    again = ee.import_lcsc_footprint(args, fetch=_fake_fetch)
    assert again["success"] is True and again["written"] is False
    assert "overwrite" in again["message"]
    assert path.read_text() == before
    assert again["existing"]["same"] is False
    again_new = ee.import_lcsc_footprint(dict(args, overwrite=True), fetch=_fake_fetch)
    assert again_new["success"] and again_new["written"] is True
    assert path.read_text() != before


def test_library_path_and_model3d(tmp_path):
    pro = _project(tmp_path)
    calls = []

    def getter(url):
        calls.append(url)
        return b"ISO-10303-21;\nHEADER;\nENDSEC;\n"

    result = ee.import_lcsc_footprint(
        {
            "lcsc": "C9999001",
            "projectPath": str(pro),
            "library": "parts/Ext",
            "model3d": True,
        },
        fetch=_fake_fetch,
        getter=getter,
    )
    assert result["success"], result
    assert result["footprint"] == "Ext:TEST-PKG_SYNTH"
    assert Path(result["path"]).parent == pro.parent / "parts" / "Ext.pretty"
    step = pro.parent / "parts" / "Ext.3dshapes" / "TEST-PKG_SYNTH.step"
    assert step.is_file()
    assert calls == [ee.STEP_URL.format(uuid="0123456789abcdef0123456789abcdef")]
    text = Path(result["path"]).read_text(encoding="utf-8")
    assert '(model "${KIPRJMOD}/parts/Ext.3dshapes/TEST-PKG_SYNTH.step"' in text
    assert result["model3d"]["reference"].startswith("${KIPRJMOD}/")


def test_fetch_caches_valid_answers_only(tmp_path):
    calls = []

    def getter(url):
        calls.append(url)
        return FIXTURE.read_bytes()

    result, source = ee.fetch_component("c9999001", getter=getter)
    assert source == "network" and result["title"] == "TEST-PART-1"
    assert calls == [ee.API_URL.format(lcsc="C9999001")]
    result, source = ee.fetch_component("9999001", getter=getter)
    assert source == "cache" and len(calls) == 1
    # A part without a footprint is reported and not cached.
    empty = json.dumps({"success": True, "result": {}}).encode()
    with pytest.raises(ee.EasyEdaError, match="no component"):
        ee.fetch_component("C1", getter=lambda url: empty)
    assert not (ee.cache_dir() / "C1.json").exists()


def test_html_error_page_pauses_requests(tmp_path):
    html = b"<!DOCTYPE HTML><HTML><TITLE>ERROR: 403</TITLE></HTML>"
    with pytest.raises(ee.EasyEdaError, match="blocked"):
        ee.fetch_component("C2", getter=lambda url: html)
    with pytest.raises(ee.EasyEdaError, match="retry in"):
        ee._throttle()


def test_throttle_waits_after_burst():
    clock = [1000.0]
    slept = []

    def now():
        return clock[0]

    def sleep(s):
        slept.append(s)
        clock[0] += s

    for _ in range(ee.BURST):
        ee._throttle(sleep=sleep, now=now)
        clock[0] += 1.0
    assert slept == []
    # 7th request inside the window: waits until the oldest leaves it.
    clock[0] = 1000.0 + ee.WINDOW_S - 5.0
    ee._throttle(sleep=sleep, now=now)
    assert slept and slept[0] == pytest.approx(5.0)
    # Far too soon for another burst: refused instead of blocking for long.
    ee.reset_rate_limit()
    for _ in range(ee.BURST):
        ee._recent.append(clock[0])
    clock[0] += 1.0
    with pytest.raises(ee.EasyEdaError, match="Rate limit"):
        ee._throttle(sleep=sleep, now=now, max_wait=20)
    # With the default bound (one window) the same request waits instead.
    slept.clear()
    ee._throttle(sleep=sleep, now=now)
    assert slept and slept[0] == pytest.approx(ee.WINDOW_S - 1.0)


def test_bad_inputs(tmp_path):
    assert ee.import_lcsc_footprint({"lcsc": "XYZ"}, fetch=_fake_fetch)["success"] is False
    res = ee.import_lcsc_footprint({"lcsc": "C9999001"}, fetch=_fake_fetch)
    assert res["success"] is False and "projectPath" in res["message"]
    res = ee.import_lcsc_footprint({"lcsc": "C9999001", "library": "Nick"}, fetch=_fake_fetch)
    assert res["success"] is False and "nickname" in res["message"]


def test_svg_path_sampling():
    pts = ee.path_points("M0 0 L10 0 A5 5 0 0 1 10 10 L0 10 Z")
    assert pts[0] == (0.0, 0.0) and (0.0, 10.0) in pts
    assert any(p[0] > 14.9 for p in pts)  # arc bulges to x = 15


@pytest.mark.real_pcbnew
def test_generated_footprint_loads_in_pcbnew(tmp_path):
    import os

    if os.environ.get("KICAD_USE_REAL_PCBNEW") != "1":
        pytest.skip("needs KICAD_USE_REAL_PCBNEW=1")
    import pcbnew

    pro = _project(tmp_path)
    result = ee.import_lcsc_footprint(
        {"lcsc": "C9999001", "projectPath": str(pro)}, fetch=_fake_fetch
    )
    fp = pcbnew.FootprintLoad(str(Path(result["path"]).parent), "TEST-PKG_SYNTH")
    assert fp is not None
    pads = {(p.GetNumber(), round(pcbnew.ToMM(p.GetPosition().x), 3)) for p in fp.Pads()}
    assert ("1", -2.54) in pads and ("1", 2.54) in pads
    slot = next(p for p in fp.Pads() if p.GetNumber() == "2")
    assert round(pcbnew.ToMM(slot.GetDrillSize().x), 3) == 0.8
    assert round(pcbnew.ToMM(slot.GetDrillSize().y), 3) == 1.2
    custom = [p for p in fp.Pads() if p.GetShape(pcbnew.F_Cu) == pcbnew.PAD_SHAPE_CUSTOM]
    assert len(custom) == 2
