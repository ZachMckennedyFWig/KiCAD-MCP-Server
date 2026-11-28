"""import_lcsc_symbol: EasyEDA schematic symbol -> project .kicad_sym (wishlist 2026-11-28).

No network: EasyEDA answers are trimmed real API answers (tests/fixtures/easyeda) or
a hand-made multi-unit answer. The written library is read back with the repo's
symbol loader and, when kicad-cli is installed, upgraded and plotted by KiCad.
"""

from __future__ import annotations

import copy
import json
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "python"))

from commands import easyeda_import as ee  # noqa: E402
from commands import easyeda_symbol as es  # noqa: E402
from commands.dynamic_symbol_loader import DynamicSymbolLoader  # noqa: E402
from commands.symbol_pins import _parse_symbol_pins  # noqa: E402

pytestmark = pytest.mark.unit

FIXTURES = Path(__file__).parent / "fixtures" / "easyeda"


@pytest.fixture(autouse=True)
def _isolated(tmp_path, monkeypatch):
    monkeypatch.setattr(ee, "cache_dir", lambda: tmp_path / "cache" / "easyeda")
    ee.reset_rate_limit()

    def no_network(url):  # pragma: no cover - a test reaching here is a bug
        raise AssertionError(f"network access in a test: {url}")

    monkeypatch.setattr(ee, "http_get", no_network)
    DynamicSymbolLoader.clear_library_caches()
    yield
    ee.reset_rate_limit()
    DynamicSymbolLoader.clear_library_caches()


def _data(lcsc):
    return json.loads((FIXTURES / f"{lcsc}.json").read_text(encoding="utf-8"))


def fetch(lcsc, refresh=False):
    return ee.validate_payload(_data(lcsc), lcsc), "fixture"


def _project(tmp_path: Path, kicad10: bool = False) -> Path:
    pro = tmp_path / "proj" / "proj.kicad_pro"
    pro.parent.mkdir(parents=True)
    pro.write_text("{}", encoding="utf-8")
    if kicad10:
        (pro.parent / "proj.kicad_sch").write_text(
            '(kicad_sch\n\t(version 20260306)\n\t(generator "eeschema")\n)\n', encoding="utf-8"
        )
    return pro


def _pins(pro: Path, name: str):
    loader = DynamicSymbolLoader(project_path=pro.parent)
    return _parse_symbol_pins(loader, "LCSC", name)


def _symbol_block(text: str, name: str) -> str:
    start = text.index(f'(symbol "{name}"')
    end = text.find('\n\t(symbol "', start + 5)
    return text[start : end if end != -1 else len(text)]


def test_usb_c_symbol_matches_the_imported_footprint(tmp_path):
    pro = _project(tmp_path)
    fp = ee.import_lcsc_footprint({"lcsc": "C165948", "projectPath": str(pro)}, fetch=fetch)
    assert fp["success"], fp
    res = es.import_lcsc_symbol({"lcsc": "C165948", "projectPath": str(pro)}, fetch=fetch)
    assert res["success"], res
    assert res["symbol"] == "LCSC:TYPE-C-31-M-12"
    assert res["footprint"] == fp["footprint"]
    assert "Footprint LCSC:USB-C_SMD-TYPE-C-31-M-12_1" in res["message"]
    lib = pro.parent / "LCSC.kicad_sym"
    raw = lib.read_bytes()
    assert b"\r\n" not in raw
    assert (pro.parent / "sym-lib-table").read_text(encoding="utf-8").count('(name "LCSC")') == 1

    pins = _pins(pro, "TYPE-C-31-M-12")
    numbers = {p["number"] for p in pins}
    pad_numbers = set(re.findall(r'\(pad "([^"]+)"', Path(fp["path"]).read_text(encoding="utf-8")))
    assert numbers == pad_numbers  # every pin has a pad and every pad a pin
    by = {p["number"]: p for p in pins}
    assert (by["A1"]["x"], by["A1"]["y"]) == (by["B12"]["x"], by["B12"]["y"])
    assert by["A1"]["name"] == by["B12"]["name"] == "GND"
    assert by["SH"]["name"] == "SHIELD"
    assert by["A5"]["name"] == "CC1"
    for p in pins:  # 100 mil grid
        assert abs(p["x"] / 2.54 - round(p["x"] / 2.54)) < 1e-6, p
        assert abs(p["y"] / 2.54 - round(p["y"] / 2.54)) < 1e-6, p
    text = raw.decode("utf-8")
    block = _symbol_block(text, "TYPE-C-31-M-12")
    assert block.count("(hide yes)") >= 4  # stacked B12/A12/B9/A9 hidden
    assert '(property "LCSC" "C165948"' in block
    assert '(property "Reference" "J"' in block  # EasyEDA "USBC" -> KiCad "J"
    assert '(property "Datasheet" "https://lcsc.com/' in block
    assert res["renamedPins"]["A1B12"] == ["A1", "B12"]
    assert len(res["collapsedMountPins"]) == 3


def test_body_rectangle_touches_pin_ends(tmp_path):
    pro = _project(tmp_path)
    es.import_lcsc_symbol({"lcsc": "C165948", "projectPath": str(pro)}, fetch=fetch)
    block = _symbol_block(
        (pro.parent / "LCSC.kicad_sym").read_text(encoding="utf-8"), "TYPE-C-31-M-12"
    )
    (x0, y0), (x1, y1) = [
        tuple(map(float, m))
        for m in re.findall(r"\((?:start|end) (-?[\d.]+) (-?[\d.]+)\)", block)[:2]
    ]
    for x, y, ang, length in re.findall(
        r"\(pin \w+ \w+ \(at (-?[\d.]+) (-?[\d.]+) (\d+)\) \(length ([\d.]+)\)", block
    ):
        ex = float(x) + {0: 1, 180: -1}.get(int(ang), 0) * float(length)
        assert min(x0, x1) - 1e-6 <= ex <= max(x0, x1) + 1e-6
        assert min(y0, y1) <= float(y) <= max(y0, y1)


def test_switch_symbol_gets_a_body_and_pin_types(tmp_path):
    pro = _project(tmp_path)
    res = es.import_lcsc_symbol({"lcsc": "C221726", "projectPath": str(pro)}, fetch=fetch)
    assert res["success"], res
    block = _symbol_block((pro.parent / "LCSC.kicad_sym").read_text(encoding="utf-8"), "KSC221JLFS")
    assert "(rectangle" in block
    assert "(pin_names (offset 0) (hide yes))" in block  # names are just the numbers
    assert {p["number"] for p in _pins(pro, "KSC221JLFS")} == {"1", "2", "3", "4"}
    assert "warnings" in res and "Footprint left empty" in res["warnings"][0]


def test_mount_pins_follow_the_footprint(tmp_path):
    pro = _project(tmp_path)
    for lcsc in ("C160404", "C202373", "C265101"):
        fp = ee.import_lcsc_footprint({"lcsc": lcsc, "projectPath": str(pro)}, fetch=fetch)
        res = es.import_lcsc_symbol({"lcsc": lcsc, "projectPath": str(pro)}, fetch=fetch)
        assert res["success"], res
        name = res["symbol"].split(":")[1]
        numbers = {p["number"] for p in _pins(pro, name)}
        pads = set(re.findall(r'\(pad "([^"]+)"', Path(fp["path"]).read_text(encoding="utf-8")))
        assert numbers == pads, lcsc
        assert "MP" in numbers


def test_rename_pins_false_keeps_easyeda_numbers(tmp_path):
    pro = _project(tmp_path)
    res = es.import_lcsc_symbol(
        {"lcsc": "C165948", "projectPath": str(pro), "renamePins": False}, fetch=fetch
    )
    assert res["success"], res
    numbers = {p["number"] for p in _pins(pro, "TYPE-C-31-M-12")}
    assert {"A1B12", "1", "2", "3", "4"} <= numbers and "SH" not in numbers


def test_kicad10_project_gets_kicad10_format(tmp_path):
    pro = _project(tmp_path, kicad10=True)
    res = es.import_lcsc_symbol({"lcsc": "C318884", "projectPath": str(pro)}, fetch=fetch)
    assert res["success"], res
    text = (pro.parent / "LCSC.kicad_sym").read_text(encoding="utf-8")
    assert "(version 20251024)" in text and '(generator_version "10.0")' in text
    assert "(in_pos_files yes)" in text


def test_overwrite_and_batch(tmp_path):
    pro = _project(tmp_path)
    args = {"lcsc": "C318884", "projectPath": str(pro)}
    assert es.import_lcsc_symbol(args, fetch=fetch)["success"]
    again = es.import_lcsc_symbol(args, fetch=fetch)
    assert again["success"] is False and "overwrite" in again["message"]
    assert es.import_lcsc_symbol(dict(args, overwrite=True), fetch=fetch)["success"]
    text = (pro.parent / "LCSC.kicad_sym").read_text(encoding="utf-8")
    assert text.count('(symbol "TS-1187A-B-A-B"') == 1
    batch = es.import_lcsc_symbol(
        {"lcsc": ["C431535", "C19271988", "C318884"], "projectPath": str(pro)}, fetch=fetch
    )
    assert batch["imported"] == 2 and batch["failed"] == 1
    assert {r["lcsc"]: r["success"] for r in batch["results"]} == {
        "C431535": True,
        "C19271988": True,
        "C318884": False,
    }
    loader = DynamicSymbolLoader(project_path=pro.parent)
    for name in ("TS-1187A-B-A-B", "PJ-320D", "GAQY212GSX"):
        assert loader.extract_symbol_from_library("LCSC", name)


def test_explicit_library_path_name_and_footprint(tmp_path):
    pro = _project(tmp_path)
    res = es.import_lcsc_symbol(
        {
            "lcsc": "C431535",
            "projectPath": str(pro),
            "library": "libs/Parts",
            "name": "Jack PJ320D",
            "reference": "J",
            "footprint": "Connector_Audio:Jack_3.5mm_PJ320D_Horizontal",
        },
        fetch=fetch,
    )
    assert res["success"], res
    assert res["symbol"] == "Parts:Jack_PJ320D"
    text = (pro.parent / "libs" / "Parts.kicad_sym").read_text(encoding="utf-8")
    assert '(property "Reference" "J"' in text
    assert '"Connector_Audio:Jack_3.5mm_PJ320D_Horizontal"' in text


def _multi_unit():
    """Hand-made two-unit answer in the shape of EasyEDA's ``subparts`` (a dual op-amp)."""
    data = copy.deepcopy(_data("C19271988"))
    r = data["result"]

    def pin(num, name, x, y, rot, path, typ="0"):
        return (
            f"P~show~{typ}~{num}~{x}~{y}~{rot}~id{num}~0^^{x}~{y}^^{path}~#880000^^"
            f"1~{x}~{y}~0~{name}~start~~~#0000FF^^1~{x}~{y}~0~{num}~end~~~#0000FF^^0~0~0^^0~M 0 0"
        )

    unit_a = {
        "head": {"x": 400, "y": 300, "c_para": {"pre": "U?", "name": "DUAL-OPAMP"}},
        "shape": [
            "R~390~280~0~0~20~40~#880000~1~0~none~r1~0~",
            pin("3", "+", 380, 290, "180", "M 380 290 h 10", "1"),
            pin("2", "-", 380, 310, "180", "M 380 310 h 10", "1"),
            pin("1", "OUT", 420, 300, "0", "M 420 300 h -10", "2"),
            pin("8", "V+", 400, 270, "90", "M 400 270 v 10", "4"),
            pin("4", "V-", 400, 330, "270", "M 400 330 v -10", "4"),
        ],
    }
    unit_b = {
        "head": {"x": 400, "y": 300},
        "shape": [
            "R~390~280~0~0~20~40~#880000~1~0~none~r2~0~",
            pin("5", "+", 380, 290, "180", "M 380 290 h 10", "1"),
            pin("6", "-", 380, 310, "180", "M 380 310 h 10", "1"),
            pin("7", "OUT", 420, 300, "0", "M 420 300 h -10", "2"),
        ],
    }
    r["subparts"] = [{"dataStr": unit_a}, {"dataStr": unit_b}]
    r["dataStr"] = {"head": {"x": 0, "y": 0}, "shape": []}
    return data


def test_multi_unit_symbol(tmp_path):
    pro = _project(tmp_path)
    data = _multi_unit()

    def mfetch(lcsc, refresh=False):
        return ee.validate_payload(data, lcsc), "fixture"

    res = es.import_lcsc_symbol(
        {"lcsc": "C19271988", "projectPath": str(pro), "name": "DUAL"}, fetch=mfetch
    )
    assert res["success"], res
    assert res["units"] == 2 and res["pins"] == 8
    text = (pro.parent / "LCSC.kicad_sym").read_text(encoding="utf-8")
    assert '(symbol "DUAL_1_1"' in text and '(symbol "DUAL_2_1"' in text
    pins = {p["number"]: p for p in _pins(pro, "DUAL")}
    assert set(pins) == {str(n) for n in range(1, 9)}
    assert pins["3"]["type"] == "input" and pins["1"]["type"] == "output"
    assert pins["8"]["type"] == "power_in"
    assert pins["3"]["angle"] == 0 and pins["1"]["angle"] == 180
    assert pins["8"]["angle"] == 270 and pins["4"]["angle"] == 90  # V+ on top, pointing down
    assert pins["8"]["y"] > pins["4"]["y"]


def test_multi_unit_without_shapes_is_refused(tmp_path):
    pro = _project(tmp_path)
    data = _multi_unit()
    data["result"]["subparts"][1] = {"dataStr": {"head": {}}}

    def mfetch(lcsc, refresh=False):
        return ee.validate_payload(data, lcsc), "fixture"

    res = es.import_lcsc_symbol({"lcsc": "C19271988", "projectPath": str(pro)}, fetch=mfetch)
    assert res["success"] is False and "multi-unit" in res["message"]
    assert not (pro.parent / "LCSC.kicad_sym").exists()


def test_part_without_symbol_is_refused(tmp_path):
    pro = _project(tmp_path)
    data = _data("C318884")
    del data["result"]["dataStr"]

    def mfetch(lcsc, refresh=False):
        return ee.validate_payload(data, lcsc), "fixture"

    res = es.import_lcsc_symbol({"lcsc": "C318884", "projectPath": str(pro)}, fetch=mfetch)
    assert res["success"] is False and "no schematic symbol" in res["message"]


def test_nickname_without_project_is_refused():
    res = es.import_lcsc_symbol({"lcsc": "C318884", "library": "Mine"}, fetch=fetch)
    assert res["success"] is False and "projectPath" in res["message"]


def test_pin_path_parsing():
    assert es._path_ends("M 495 260 h 10") == ((495.0, 260.0), (505.0, 260.0))
    assert es._path_ends("M400,330V320") == ((400.0, 330.0), (400.0, 320.0))
    assert es._path_ends("M 1 2 L 3 4") == ((1.0, 2.0), (3.0, 4.0))
    assert es._path_ends("") is None


def test_kicad_cli_loads_the_library(tmp_path):
    from utils.kicad_cli import resolve_kicad_cli

    cli = resolve_kicad_cli()
    if cli is None:
        pytest.skip("kicad-cli not found")
    pro = _project(tmp_path, kicad10=True)
    lcscs = [p.stem for p in sorted(FIXTURES.glob("C*.json")) if p.stem != "C9999001"]
    res = es.import_lcsc_symbol({"lcsc": lcscs, "projectPath": str(pro)}, fetch=fetch)
    assert res["imported"] == len(lcscs), res
    lib = tmp_path / "copy.kicad_sym"
    shutil.copy(pro.parent / "LCSC.kicad_sym", lib)
    for cmd in (
        [cli, "sym", "upgrade", str(lib), "-o", str(tmp_path / "up.kicad_sym"), "--force"],
        [cli, "sym", "export", "svg", str(lib), "-o", str(tmp_path / "svg")],
    ):
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=180,
            check=False,
            stdin=subprocess.DEVNULL,
        )
        assert proc.returncode == 0, proc.stdout + proc.stderr
    assert len(list((tmp_path / "svg").glob("*.svg"))) >= len(lcscs)
    upgraded = (tmp_path / "up.kicad_sym").read_text(encoding="utf-8")
    assert '(number "B12"' in upgraded


def test_library_path_without_project(tmp_path):
    lib = tmp_path / "loose" / "Mine.kicad_sym"
    res = es.import_lcsc_symbol({"lcsc": "C318884", "library": str(lib)}, fetch=fetch)
    assert res["success"], res
    assert res["symbol"] == "Mine:TS-1187A-B-A-B" and res["footprint"] is None
    assert "registration" not in res
    assert lib.read_text(encoding="utf-8").startswith("(kicad_symbol_lib")
