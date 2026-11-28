"""check_3d_models (audit) and attach_lcsc_models (EasyEDA STEP placement by pad matching).

MCP_ISSUES #40 + wishlist. No network: EasyEDA answers come from the synthetic
fixture and the STEP download is a fake getter.
"""

from __future__ import annotations

import json
import math
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "python"))

from commands import easyeda_import as ee  # noqa: E402
from commands import model3d_tools as m3  # noqa: E402
from utils.board_footprints import iter_footprints  # noqa: E402

pytestmark = pytest.mark.unit

FIXTURE = Path(__file__).parent / "fixtures" / "easyeda" / "C9999001.json"
STEP = b"ISO-10303-21;\nHEADER;\nENDSEC;\n"


@pytest.fixture(autouse=True)
def _isolated(tmp_path, monkeypatch):
    monkeypatch.setattr(ee, "cache_dir", lambda: tmp_path / "cache" / "easyeda")
    ee.reset_rate_limit()

    def no_network(url):  # pragma: no cover - a test reaching here is a bug
        raise AssertionError(f"network access in a test: {url}")

    monkeypatch.setattr(ee, "http_get", no_network)
    model_dir = tmp_path / "kicad3d"
    model_dir.mkdir()
    monkeypatch.setattr(m3, "default_3dmodel_dir", lambda: str(model_dir))
    from utils.platform_helper import PlatformHelper

    monkeypatch.setattr(PlatformHelper, "load_kicad_env_vars", staticmethod(lambda: {}))
    monkeypatch.setattr(PlatformHelper, "find_kicad_3rd_party_dir", staticmethod(lambda: None))
    for var in [k for k in __import__("os").environ if k.startswith("KICAD")]:
        monkeypatch.delenv(var, raising=False)
    yield
    ee.reset_rate_limit()


def _fetch(lcsc, refresh=False):
    return ee.validate_payload(json.loads(FIXTURE.read_text(encoding="utf-8")), lcsc), "fixture"


# --------------------------------------------------------------------------- #
# check_3d_models
# --------------------------------------------------------------------------- #


def _board(tmp_path: Path) -> Path:
    proj = tmp_path / "proj"
    (proj / "models").mkdir(parents=True)
    (proj / "models" / "r.step").write_bytes(STEP)
    diode_dir = tmp_path / "kicad3d" / "Diode_SMD.3dshapes"
    diode_dir.mkdir(parents=True)
    (diode_dir / "D_SOD-123.step").write_bytes(STEP)

    def fp(ref, lib, models=""):
        return (
            f'  (footprint "{lib}" (layer "F.Cu") (at 0 0)\n'
            f'    (property "Reference" "{ref}" (at 0 0 0) (layer "F.SilkS"))\n'
            f'    (pad "1" smd rect (at 0 0) (size 1 1) (layers "F.Cu"))\n{models}  )\n'
        )

    def model(path, hide=""):
        return f'    (model "{path}"{hide} (offset (xyz 0 0 0)) (scale (xyz 1 1 1)) (rotate (xyz 0 0 0)))\n'

    text = (
        '(kicad_pcb (version 20240108) (generator "pcbnew")\n'
        + fp("R1", "Resistor_SMD:R_0603", model("${KIPRJMOD}/models/r.step"))
        + fp("R2", "Resistor_SMD:R_0603", model("${KIPRJMOD}/models/r.step"))
        + fp(
            "J1",
            "Connector_Audio:Jack_3.5mm_PJ320D_Horizontal",
            model("${KICAD10_3DMODEL_DIR}/Connector_Audio.3dshapes/Jack_3.5mm_PJ320D.step"),
        )
        + fp("J2", "Vendor:X", model("${MY_VENDOR_LIB}/x.step"))
        + fp(
            "D1",
            "Diode_SMD:D_SOD-123",
            model("${KICAD9_3DMODEL_DIR}/Diode_SMD.3dshapes/D_SOD-123.wrl"),
        )
        + fp("C1", "Capacitor_SMD:C_0402")
        + fp("H1", "MountingHole:M3", model("${KIPRJMOD}/models/r.step", " (hide yes)"))
        + ")\n"
    )
    board = proj / "proj.kicad_pcb"
    board.write_text(text, encoding="utf-8")
    return board


def test_check_3d_models_audit(tmp_path):
    board = _board(tmp_path)
    res = m3.check_3d_models({"boardPath": str(board)})
    assert res["success"], res
    assert res["counts"] == {
        "footprints": 7,
        "ok": 3,
        "missing": 1,
        "unresolved": 1,
        "none": 1,
        "hidden": 1,
    }
    missing = {g["footprint"]: g for g in res["missing"]}
    jack = missing["Connector_Audio:Jack_3.5mm_PJ320D_Horizontal"]
    assert jack["refs"] == ["J1"] and jack["expected"].endswith("Jack_3.5mm_PJ320D.step")
    assert missing["Vendor:X"]["unresolvedVariables"] == ["MY_VENDOR_LIB"]
    assert res["noModel"] == [{"footprint": "Capacitor_SMD:C_0402", "count": 1, "refs": ["C1"]}]
    assert "attach_lcsc_models" in res["hint"]
    full = m3.check_3d_models({"boardPath": str(board), "detail": "full", "refs": ["D1"]})
    (d1,) = full["footprints"]
    # A missing .wrl resolves to the .step of the same name, like KiCad's STEP export.
    assert d1["status"] == "ok" and d1["models"][0]["resolved"].endswith("D_SOD-123.step")
    # The loaded board is the default target.
    assert m3.check_3d_models({}, loaded_board=str(board))["counts"]["footprints"] == 7
    assert not m3.check_3d_models({})["success"]


# --------------------------------------------------------------------------- #
# Pad matching
# --------------------------------------------------------------------------- #


def _header_pads(rows=2, cols=8, pitch=2.54):
    """2x8 header numbered like KiCad's (odd top row, even bottom row), y down."""
    pads = []
    for c in range(cols):
        for r in range(rows):
            pads.append({"number": str(c * rows + r + 1), "x": c * pitch, "y": r * pitch})
    return pads


def _transform(pads, theta, tx, ty):
    """Rotate CCW (y up) by theta and translate; pads stay y down."""
    out = []
    for p in pads:
        x, y = m3._rot(theta, p["x"], -p["y"])
        out.append(dict(p, x=round(x + tx, 6), y=round(-(y + ty), 6)))
    return out


@pytest.mark.parametrize("theta", [0.0, 90.0, 180.0, 270.0])
def test_match_pads_recovers_rotation_by_number(theta):
    e = _header_pads()
    k = _transform(e, theta, 3.0, -1.5)
    m = m3.match_pads(e, k)
    assert m["ok"], m
    assert m["theta"] == theta and m["tx"] == pytest.approx(3.0) and m["ty"] == pytest.approx(-1.5)
    assert m["residual"] == pytest.approx(0, abs=1e-6)
    # The 180 deg twin of a 2x8 header has the same outline but not the same numbers.
    twin = next(c for c in m["candidates"] if c["theta"] == (theta + 180) % 360)
    assert twin["residual"] > 5


def test_match_pads_refuses_without_enough_numbers():
    e = _header_pads(1, 1)
    assert "cannot be determined" in m3.match_pads(e, e)["error"]
    k = [dict(p, number="A" + p["number"]) for p in _header_pads()]
    res = m3.match_pads(_header_pads(), k)
    assert not res["ok"] and res["matched"] == 0
    bent = _transform(_header_pads(), 90, 0, 0)
    bent[0] = dict(bent[0], x=bent[0]["x"] + 2)
    res = m3.match_pads(_header_pads(), bent)
    assert not res["ok"] and "do not match" in res["error"]


def test_model_transform_rotates_offset_and_z():
    match = {"theta": 90.0, "tx": 1.0, "ty": 2.0}
    t = m3.model_transform({"offset": (1.0, 0.0, 0.5), "rotation": (0, 0, 270)}, match, True)
    assert t["offset"] == (pytest.approx(1.0), pytest.approx(3.0), pytest.approx(-0.5))
    assert t["rotate"] == (0.0, 0.0, 180.0)


# --------------------------------------------------------------------------- #
# attach_lcsc_models
# --------------------------------------------------------------------------- #


def _kicad_footprint(tmp_path: Path, theta: float, tx: float, ty: float, lcsc="C9999001"):
    """A footprint whose pads are the fixture's EasyEDA pads turned by theta."""
    conv, _info, _w = ee.convert(
        json.loads(FIXTURE.read_text(encoding="utf-8"))["result"]["packageDetail"]["dataStr"]
    )
    pads = _transform([p for p in conv.pads if p["number"]], theta, tx, ty)
    lines = "".join(
        f'\t(pad "{p["number"]}" smd rect (at {p["x"]} {p["y"]}) (size 0.5 0.5) (layers "F.Cu"))\n'
        for p in pads
    )
    pretty = tmp_path / "proj" / "Mine.pretty"
    pretty.mkdir(parents=True)
    f = pretty / "Thing.kicad_mod"
    f.write_text(
        '(footprint "Thing"\n\t(version 20240108)\n\t(layer "F.Cu")\n'
        f'\t(property "LCSC" "{lcsc}" (at 0 0 0) (layer "F.Fab") (hide yes))\n'
        '\t(model "${KIPRJMOD}/old/gone.step"\n\t\t(offset (xyz 0 0 0))\n\t)\n'
        f"{lines})\n",
        encoding="utf-8",
    )
    return f, conv


def test_attach_lcsc_models_library_mode(tmp_path):
    f, conv = _kicad_footprint(tmp_path, 90.0, 1.0, -2.0)
    calls = []

    def getter(url):
        calls.append(url)
        return STEP

    params = {"footprintPath": str(f.parent), "projectPath": str(tmp_path / "proj")}
    dry = m3.attach_lcsc_models(dict(params, dryRun=True), fetch=_fetch, getter=getter)
    assert dry["counts"]["done"] == 1 and calls == []
    res = m3.attach_lcsc_models(params, fetch=_fetch, getter=getter)
    assert res["success"], res
    (item,) = res["results"]
    assert item["status"] == "attached" and item["match"]["theta"] == 90.0
    assert item["match"]["residual"] == pytest.approx(0, abs=1e-3)
    ox, oy, _ = conv.model["offset"]
    ex, ey = m3._rot(90.0, ox, oy)
    assert item["offset"][:2] == (
        pytest.approx(ex + 1.0, abs=1e-3),
        pytest.approx(ey - 2.0, abs=1e-3),
    )
    assert item["rotate"][2] == pytest.approx((conv.model["rotation"][2] - 90) % 360)
    assert calls == [ee.STEP_URL.format(uuid=conv.model["uuid"])]
    assert Path(item["modelFile"]).read_bytes() == STEP
    text = f.read_text(encoding="utf-8")
    assert text.count("(") == text.count(")")
    (fp,) = iter_footprints(text)
    paths = [m["path"] for m in fp["models"]]
    assert paths[-1] == "${KIPRJMOD}/Mine.3dshapes/TEST-PKG_SYNTH_C9999001.step"
    assert "${KIPRJMOD}/old/gone.step" in paths  # replaceExisting not set: kept
    assert fp["models"][-1]["rotate"][2] == pytest.approx(item["rotate"][2])
    # Second run: the model now resolves, so onlyMissing skips the footprint.
    again = m3.attach_lcsc_models(params, fetch=_fetch, getter=getter)
    assert again["results"][0]["status"].startswith("skipped: already has a model")
    # replaceExisting + onlyMissing false: exactly one model left.
    m3.attach_lcsc_models(
        dict(params, onlyMissing=False, replaceExisting=True), fetch=_fetch, getter=getter
    )
    (fp,) = iter_footprints(f.read_text(encoding="utf-8"))
    assert len(fp["models"]) == 1


def test_attach_lcsc_models_board_mode_only_computes(tmp_path):
    f, conv = _kicad_footprint(tmp_path, 270.0, 0.0, 0.0)
    (fp,) = iter_footprints(f.read_text(encoding="utf-8"))
    body = f.read_text(encoding="utf-8").split("\n", 1)[1]
    proj = tmp_path / "proj"
    board = proj / "proj.kicad_pcb"
    board.write_text(
        '(kicad_pcb (version 20240108)\n  (footprint "Mine:Thing" (layer "F.Cu") (at 5 5 0)\n'
        '\t(property "Reference" "U4" (at 0 0 0) (layer "F.SilkS"))\n' + body + ")\n",
        encoding="utf-8",
    )
    res = m3.attach_lcsc_models(
        {"boardPath": str(board), "refs": ["U4"]}, fetch=_fetch, getter=lambda url: STEP
    )
    assert res["mode"] == "board" and res["counts"]["done"] == 1, res
    (item,) = res["results"]
    assert item["ref"] == "U4" and item["status"] == "computed"
    assert item["match"]["theta"] == 270.0
    assert "add_component_3d_model" in res["hint"]
    assert "(model" not in board.read_text(encoding="utf-8").split("gone.step")[-1]


def test_attach_lcsc_models_reports_failures(tmp_path):
    f, _conv = _kicad_footprint(tmp_path, 0.0, 0.0, 0.0, lcsc="")
    res = m3.attach_lcsc_models({"footprintPath": str(f)}, fetch=_fetch, getter=lambda u: STEP)
    assert res["results"][0]["status"].startswith("skipped: no LCSC")
    res = m3.attach_lcsc_models(
        {"footprintPath": str(f), "lcsc": "C9999001", "tolerance": 0.3},
        fetch=_fetch,
        getter=lambda u: b"<html>",
    )
    (item,) = res["results"]
    assert item["status"] == "failed" and "not a STEP" in item["error"]
    assert not m3.attach_lcsc_models({})["success"]
    assert math.isfinite(m3.match_pads(_header_pads(), _header_pads())["residual"])


# --------------------------------------------------------------------------- #
# MCP_ISSUES #51/#52: parts without a model, renumbered imported footprints
# --------------------------------------------------------------------------- #

FIXTURES = Path(__file__).parent / "fixtures" / "easyeda"


def _fixture_fetch(lcsc, refresh=False):
    data = json.loads((FIXTURES / f"{lcsc}.json").read_text(encoding="utf-8"))
    return ee.validate_payload(data, lcsc), "fixture"


def test_attach_lcsc_models_part_without_model_is_skipped_not_failed(tmp_path):
    proj = tmp_path / "proj"
    proj.mkdir()
    (proj / "proj.kicad_pro").write_text("{}", encoding="utf-8")
    imp = ee.import_lcsc_footprint(
        {"lcsc": "C19271988", "projectPath": str(proj)}, fetch=_fixture_fetch
    )
    assert imp["model"] == "none"
    res = m3.attach_lcsc_models(
        {"footprintPath": imp["path"]}, fetch=_fixture_fetch, getter=lambda u: STEP
    )
    (item,) = res["results"]
    assert item["model"] == "none" and item["status"].startswith("skipped: EasyEDA has no")
    assert res["counts"]["noModel"] == 1 and res["counts"]["failed"] == 0
    assert "1 with no EasyEDA 3D model: C19271988" in res["message"]


def test_attach_lcsc_models_matches_renumbered_import_by_position(tmp_path, monkeypatch):
    """A switch imported with symbol pins (1-4 -> 1,1,2,2) no longer matches EasyEDA's
    numbers; its EasyEDA marker lets the pads match by position."""
    from commands import easyeda_pads as ep

    proj = tmp_path / "proj"
    proj.mkdir()
    (proj / "proj.kicad_pro").write_text("{}", encoding="utf-8")
    monkeypatch.setattr(ep, "_footprint_index", lambda project_dir: [])
    imp = ee.import_lcsc_footprint(
        {
            "lcsc": "C318884",
            "projectPath": str(proj),
            "padMap": {"1": "1", "2": "1", "3": "2", "4": "2"},
        },
        fetch=_fixture_fetch,
    )
    assert imp["success"], imp
    res = m3.attach_lcsc_models(
        {"footprintPath": imp["path"], "projectPath": str(proj)},
        fetch=_fixture_fetch,
        getter=lambda u: STEP,
    )
    (item,) = res["results"]
    assert item["status"] == "attached", item
    assert item["model"] == "written" and item["match"]["method"] == "position"
    assert item["match"]["theta"] == 0.0
