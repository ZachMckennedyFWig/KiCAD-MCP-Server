"""import_lcsc_footprint pad numbers KiCad symbols can map (MCP_ISSUES #51) and the
3D model status in its replies (MCP_ISSUES #52).

No network: the EasyEDA answers are real cached API answers trimmed to pads,
symbol pins and body (tests/fixtures/easyeda/C*.json, JLCEDA/EasyEDA official
library) and the KiCad symbols / stock footprints the symbol mode matches against
are written into the temporary project (the tests against KiCad's installed
libraries skip when they are missing).
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "python"))

from commands import easyeda_import as ee  # noqa: E402
from commands import easyeda_pads as ep  # noqa: E402

pytestmark = pytest.mark.unit

FIXTURES = Path(__file__).parent / "fixtures" / "easyeda"
STEP = b"ISO-10303-21;\nHEADER;\nENDSEC;\n"


@pytest.fixture(autouse=True)
def _isolated(tmp_path, monkeypatch):
    monkeypatch.setattr(ee, "cache_dir", lambda: tmp_path / "cache" / "easyeda")
    ee.reset_rate_limit()

    def no_network(url):  # pragma: no cover - a test reaching here is a bug
        raise AssertionError(f"network access in a test: {url}")

    monkeypatch.setattr(ee, "http_get", no_network)
    yield
    ee.reset_rate_limit()


def fetch(lcsc, refresh=False):
    data = json.loads((FIXTURES / f"{lcsc}.json").read_text(encoding="utf-8"))
    return ee.validate_payload(data, lcsc), "fixture"


def _project(tmp_path: Path) -> Path:
    pro = tmp_path / "proj" / "proj.kicad_pro"
    pro.parent.mkdir(parents=True)
    pro.write_text("{}", encoding="utf-8")
    return pro


def _pads(text: str):
    """[(number, x, y)] of the pads in a .kicad_mod."""
    return [
        (m.group(1), float(m.group(2)), float(m.group(3)))
        for m in re.finditer(r'\(pad "([^"]*)" \w+ \w+ \(at (-?[\d.]+) (-?[\d.]+)', text)
    ]


def _import(tmp_path, lcsc, **kw):
    pro = kw.pop("pro", None) or _project(tmp_path)
    getter = kw.pop("getter", None)
    args = {"lcsc": lcsc, "projectPath": str(pro), **kw}
    return ee.import_lcsc_footprint(args, fetch=fetch, getter=getter)


# --------------------------------------------------------------------------- #
# Default renaming
# --------------------------------------------------------------------------- #


def test_usb_c_combined_pads_split_and_shell_named_sh(tmp_path):
    res = _import(tmp_path, "C165948")
    assert res["success"], res
    pads = _pads(Path(res["path"]).read_text(encoding="utf-8"))
    numbers = [p[0] for p in pads]
    assert not {"A1B12", "B1A12", "A4B9", "B4A9", "1", "2", "3", "4"} & set(numbers)
    assert numbers.count("SH") == 4
    for a, b in (("A1", "B12"), ("B1", "A12"), ("A4", "B9"), ("B4", "A9")):
        pa = next(p for p in pads if p[0] == a)
        pb = next(p for p in pads if p[0] == b)
        assert pa[1:] == pb[1:], (a, b)  # stacked: same spot
    assert res["pads"]["mapping"]["A1B12"] == "A1/B12"
    assert res["pads"]["mapping"]["1"] == "SH"
    assert set(res["pads"]["mountPads"]) == {"1", "2", "3", "4"}
    assert "EH" in res["pads"]["mountPads"]["1"]
    assert res["summary"]["pads"] == 20
    assert "8 pad number(s) renamed" in res["message"]


def test_rename_pads_false_keeps_easyeda_numbers(tmp_path):
    res = _import(tmp_path, "C165948", renamePads=False)
    assert res["success"], res
    numbers = [p[0] for p in _pads(Path(res["path"]).read_text(encoding="utf-8"))]
    assert {"A1B12", "B4A9", "1", "4"} <= set(numbers) and "SH" not in numbers
    assert "pads" not in res


@pytest.mark.parametrize(
    "lcsc,mount",
    [
        ("C160404", {"5", "6"}),  # JST SH: above the 4P of the package name
        ("C265101", {"0"}),  # JST PH: pad 0
        ("C13744", {"17", "18"}),  # FFC 16P
        ("C202373", {"4", "5"}),  # RK09K: EasyEDA pins named EH
        ("C139794", {"7", "8"}),  # SKRHABE010: the only pins named by number
    ],
)
def test_mounting_pads_become_mp(tmp_path, lcsc, mount):
    res = _import(tmp_path, lcsc)
    assert res["success"], res
    numbers = [p[0] for p in _pads(Path(res["path"]).read_text(encoding="utf-8"))]
    assert set(res["pads"]["mountPads"]) == mount
    assert not mount & set(numbers)
    assert numbers.count("MP") >= len(mount)


@pytest.mark.parametrize("lcsc", ["C221726", "C318884", "C431535", "C19271988"])
def test_parts_without_mounting_pads_are_untouched(tmp_path, lcsc):
    res = _import(tmp_path, lcsc)
    assert res["success"], res
    assert "pads" not in res
    assert "renamed" not in res["message"]


def test_mount_pad_name_override(tmp_path):
    res = _import(tmp_path, "C160404", mountPadName="SH")
    numbers = [p[0] for p in _pads(Path(res["path"]).read_text(encoding="utf-8"))]
    assert numbers.count("SH") == 2


def test_pad_map_overrides_default(tmp_path):
    res = _import(tmp_path, "C431535", padMap={"1": "S", "2": "R2", "3": "R1", "4": "T"})
    assert res["success"], res
    numbers = sorted(p[0] for p in _pads(Path(res["path"]).read_text(encoding="utf-8")) if p[0])
    assert numbers == ["R1", "R2", "S", "T"]


def test_split_combined_only_splits_letter_digit_runs():
    assert ep.split_combined("A1B12") == ["A1", "B12"]
    assert ep.split_combined("B4A9") == ["B4", "A9"]
    for n in ("A1", "12", "SH", "SH1", "EP", "GND", ""):
        assert ep.split_combined(n) is None


# --------------------------------------------------------------------------- #
# symbol: 'Lib:Name' (hermetic: project symbols and stock footprints)
# --------------------------------------------------------------------------- #

_PIN = (
    '(pin passive line (at {x} {y} 0) (length 2.54) (name "{name}" (effects (font (size 1.27 '
    '1.27)))) (number "{num}" (effects (font (size 1.27 1.27)))))'
)


def _symbol(name: str, pins) -> str:
    body = "\n".join(
        "\t\t\t" + _PIN.format(x=-5.08, y=-2.54 * i, name=nm, num=num)
        for i, (num, nm) in enumerate(pins)
    )
    return (
        f'\t(symbol "{name}" (in_bom yes) (on_board yes)\n'
        f'\t\t(property "Reference" "X" (at 0 0 0) (effects (font (size 1.27 1.27))))\n'
        f'\t\t(property "Value" "{name}" (at 0 0 0) (effects (font (size 1.27 1.27))))\n'
        f'\t\t(symbol "{name}_1_1"\n{body}\n\t\t)\n\t)\n'
    )


USB_PINS = [
    ("A1", "GND"),
    ("A4", "VBUS"),
    ("A5", "CC1"),
    ("A6", "D+"),
    ("A7", "D-"),
    ("A8", "SBU1"),
    ("A9", "VBUS"),
    ("A12", "GND"),
    ("B1", "GND"),
    ("B4", "VBUS"),
    ("B5", "CC2"),
    ("B6", "D+"),
    ("B7", "D-"),
    ("B8", "SBU2"),
    ("B9", "VBUS"),
    ("B12", "GND"),
    ("SH", "SHIELD"),
]


def _symbol_project(tmp_path: Path) -> Path:
    pro = _project(tmp_path)
    lib = pro.parent / "T.kicad_sym"
    lib.write_text(
        "(kicad_symbol_lib (version 20241209) (generator test)\n"
        + _symbol("SW", [("1", "1"), ("2", "2")])
        + _symbol("JACK4", [("S", ""), ("T", ""), ("R1", ""), ("R2", "")])
        + _symbol("JACK3", [("S", ""), ("T", ""), ("R", "")])
        + _symbol("USBC", USB_PINS)
        + _symbol(
            "CONN4MP",
            [("1", "Pin_1"), ("2", "Pin_2"), ("3", "Pin_3"), ("4", "Pin_4")] + [("MP", "MountPin")],
        )
        + _symbol("SW_ABCD", [("1", "A"), ("2", "B"), ("3", "C"), ("4", "D")])
        + ")\n",
        encoding="utf-8",
    )
    (pro.parent / "sym-lib-table").write_text(
        '(sym_lib_table (version 7) (lib (name "T")(type "KiCad")'
        '(uri "${KIPRJMOD}/T.kicad_sym")(options "")(descr "")))\n',
        encoding="utf-8",
    )
    from commands.dynamic_symbol_loader import DynamicSymbolLoader

    DynamicSymbolLoader.clear_library_caches()
    return pro


def _stock(dirpath: Path, name: str, pads) -> Path:
    dirpath.mkdir(parents=True, exist_ok=True)
    lines = [f'(footprint "{name}" (layer "F.Cu")']
    for num, x, y, kind in pads:
        size = "(size 1 1)"
        if kind == "np":
            lines.append(
                f'\t(pad "" np_thru_hole circle (at {x} {y}) {size} (drill 1) (layers "*.Cu"))'
            )
        else:
            lines.append(f'\t(pad "{num}" smd rect (at {x} {y}) {size} (layers "F.Cu"))')
    lines.append(")")
    path = dirpath / f"{name}.kicad_mod"
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


KSC_PADS = [("1", -2.9, -2.0, ""), ("1", 2.9, -2.0, ""), ("2", -2.9, 2.0, ""), ("2", 2.9, 2.0, "")]
PJ320D_PADS = [
    ("", -4.775, 0.0, "np"),
    ("", 2.225, 0.0, "np"),
    ("R1", -0.175, -3.25, ""),
    ("R2", -3.175, -3.25, ""),
    ("S", 4.925, 3.25, ""),
    ("T", 3.825, -3.25, ""),
]
TS1187_PADS = [
    ("1", -3.0, -1.875, ""),
    ("1", 3.0, -1.875, ""),
    ("2", -3.0, 1.875, ""),
    ("2", 3.0, 1.875, ""),
]


def _no_stock_index(monkeypatch, entries=()):
    monkeypatch.setattr(
        ep,
        "_footprint_index",
        lambda project_dir: [(n, s, p, ep._name_pattern(s)) for n, s, p in entries],
    )


def test_symbol_usb_c_maps_by_number_with_stacked_pads(tmp_path, monkeypatch):
    _no_stock_index(monkeypatch)
    pro = _symbol_project(tmp_path)
    res = _import(tmp_path, "C165948", pro=pro, symbol="T:USBC")
    assert res["success"], res
    numbers = {p[0] for p in _pads(Path(res["path"]).read_text(encoding="utf-8")) if p[0]}
    assert numbers == {n for n, _ in USB_PINS}
    assert res["pads"]["method"] == "number"
    assert res["pads"]["mountPadName"] == "SH"
    assert "pinsWithoutPad" not in res["pads"]
    # EasyEDA calls D+ "DP1": reported, numbers decide.
    assert res["pads"]["nameDifferences"]["A6"] == "DP1 vs D+"


def test_symbol_switch_pairs_by_stock_position(tmp_path, monkeypatch):
    _no_stock_index(monkeypatch)
    pro = _symbol_project(tmp_path)
    stock = _stock(tmp_path / "stock", "SW_Push_1P1T_NO_CK_KSC6xxJ", KSC_PADS)
    res = _import(tmp_path, "C221726", pro=pro, symbol="T:SW", stockFootprint=str(stock))
    assert res["success"], res
    assert res["pads"]["method"] == "position"
    # The user's hand-made table: 3+4 -> 1, 1+2 -> 2.
    assert res["pads"]["mapping"] == {"1": "2", "3": "1", "4": "1"}
    assert "symmetric" in res["pads"]
    numbers = sorted(p[0] for p in _pads(Path(res["path"]).read_text(encoding="utf-8")) if p[0])
    assert numbers == ["1", "1", "2", "2"]


def test_symbol_switch_found_by_part_number(tmp_path, monkeypatch):
    stock_dir = tmp_path / "stock"
    entries = [
        (
            "Button_Switch_SMD",
            "SW_Push_1P1T_NO_CK_KSC6xxJ",
            _stock(stock_dir, "SW_Push_1P1T_NO_CK_KSC6xxJ", KSC_PADS),
        ),
        (
            "Button_Switch_SMD",
            "SW_Push_1P1T_XKB_TS-1187A",
            _stock(stock_dir, "SW_Push_1P1T_XKB_TS-1187A", TS1187_PADS),
        ),
        ("Symbol", "Gauge_10mm_SilkScreenTop", _stock(stock_dir, "Gauge_10mm_SilkScreenTop", [])),
    ]
    _no_stock_index(monkeypatch, entries)
    pro = _symbol_project(tmp_path)
    res = _import(tmp_path, "C318884", pro=pro, symbol="T:SW")
    assert res["success"], res
    assert res["pads"]["stockFootprint"] == "Button_Switch_SMD:SW_Push_1P1T_XKB_TS-1187A"
    assert res["pads"]["mapping"] == {"2": "1", "3": "2", "4": "2"}
    # KSC221J: KiCad's KSC6xxJ placeholder name still matches the part number prefix.
    res = _import(tmp_path, "C221726", pro=pro, symbol="T:SW", overwrite=True)
    assert res["success"], res
    assert res["pads"]["stockFootprint"] == "Button_Switch_SMD:SW_Push_1P1T_NO_CK_KSC6xxJ"


def test_symbol_jack_maps_contacts_by_position(tmp_path, monkeypatch):
    _no_stock_index(monkeypatch)
    pro = _symbol_project(tmp_path)
    stock = _stock(tmp_path / "stock", "Jack_3.5mm_PJ320D_Horizontal", PJ320D_PADS)
    res = _import(tmp_path, "C431535", pro=pro, symbol="T:JACK4", stockFootprint=str(stock))
    assert res["success"], res
    assert res["pads"]["mapping"] == {"1": "S", "2": "R2", "3": "R1", "4": "T"}
    assert res["pads"]["residualMm"] < 0.6


def test_symbol_unmappable_pads_refuse_without_writing(tmp_path, monkeypatch):
    _no_stock_index(monkeypatch)
    pro = _symbol_project(tmp_path)
    res = _import(tmp_path, "C221726", pro=pro, symbol="T:SW")
    assert res["success"] is False
    assert "padMap" in res["message"] and "3, 4" in res["message"]
    assert res["pads"]["unmappedPads"] == ["3", "4"]
    assert not (pro.parent / "LCSC.pretty").exists()


def test_symbol_stock_pads_not_in_symbol_refuse(tmp_path, monkeypatch):
    _no_stock_index(monkeypatch)
    pro = _symbol_project(tmp_path)
    stock = _stock(tmp_path / "stock", "Jack_3.5mm_PJ320D_Horizontal", PJ320D_PADS)
    res = _import(tmp_path, "C431535", pro=pro, symbol="T:JACK3", stockFootprint=str(stock))
    assert res["success"] is False
    assert "R1, R2 are not pins" in res["pads"]["stockCandidates"][0]["error"]


def test_symbol_ambiguous_orientation_refuses(tmp_path, monkeypatch):
    """A square of four pads fits a square stock footprint at 0 and 90 deg, pairing the
    pads differently: refused, not guessed."""
    _no_stock_index(monkeypatch)
    pro = _symbol_project(tmp_path)
    data = json.loads((FIXTURES / "C221726.json").read_text(encoding="utf-8"))
    shapes = data["result"]["packageDetail"]["dataStr"]["shape"]
    head = data["result"]["packageDetail"]["dataStr"]["head"]
    x0, y0 = float(head["x"]), float(head["y"])
    square = []
    for num, (dx, dy) in zip("1234", [(-8, -8), (8, -8), (8, 8), (-8, 8)]):
        square.append(f"PAD~RECT~{x0 + dx}~{y0 + dy}~4~4~1~~{num}~0~~0~sq{num}~0~~Y~0")
    data["result"]["packageDetail"]["dataStr"]["shape"] = square + [
        s for s in shapes if not s.startswith("PAD")
    ]
    stock = _stock(
        tmp_path / "stock",
        "SQ",
        [
            ("1", -2.032, -2.032, ""),
            ("1", 2.032, -2.032, ""),
            ("2", -2.032, 2.032, ""),
            ("2", 2.032, 2.032, ""),
        ],
    )

    def sq_fetch(lcsc, refresh=False):
        return ee.validate_payload(data, lcsc), "fixture"

    res = ee.import_lcsc_footprint(
        {
            "lcsc": "C221726",
            "projectPath": str(pro),
            "symbol": "T:SW",
            "stockFootprint": str(stock),
        },
        fetch=sq_fetch,
    )
    assert res["success"] is False
    assert "pass stockFootprint or padMap" in res["message"] or "padMap" in res["message"]
    assert "several orientations" in res["pads"]["stockCandidates"][0]["error"]


def test_symbol_names_decide_when_unique(tmp_path, monkeypatch):
    _no_stock_index(monkeypatch)
    pro = _symbol_project(tmp_path)
    res = _import(tmp_path, "C318884", pro=pro, symbol="T:SW_ABCD")
    assert res["success"], res
    assert res["pads"]["method"] == "name"


def test_symbol_mounting_pads_follow_symbol(tmp_path, monkeypatch):
    _no_stock_index(monkeypatch)
    pro = _symbol_project(tmp_path)
    res = _import(tmp_path, "C160404", pro=pro, symbol="T:CONN4MP")
    assert res["success"], res
    numbers = sorted(p[0] for p in _pads(Path(res["path"]).read_text(encoding="utf-8")) if p[0])
    assert numbers == ["1", "2", "3", "4", "MP", "MP"]


def test_symbol_not_found(tmp_path, monkeypatch):
    _no_stock_index(monkeypatch)
    pro = _symbol_project(tmp_path)
    res = _import(tmp_path, "C160404", pro=pro, symbol="T:NOPE")
    assert res["success"] is False and "T:NOPE" in res["message"]


# --------------------------------------------------------------------------- #
# Against KiCad's installed libraries (skipped without them)
# --------------------------------------------------------------------------- #


def _kicad_symbol_lib(name: str):
    from commands.dynamic_symbol_loader import DynamicSymbolLoader

    try:
        return DynamicSymbolLoader().find_library_file(name)
    except Exception:  # pragma: no cover - discovery is best effort
        return None


@pytest.mark.parametrize(
    "lcsc,symbol,expected",
    [
        ("C165948", "Connector:USB_C_Receptacle_USB2.0_16P", {"A1B12": "A1/B12", "1": "SH"}),
        ("C221726", "Switch:SW_Push", {"1": "2", "3": "1", "4": "1"}),
        ("C318884", "Switch:SW_Push", {"2": "1", "3": "2", "4": "2"}),
        ("C431535", "Connector_Audio:AudioJack4", {"1": "S", "2": "R2", "3": "R1", "4": "T"}),
    ],
)
def test_symbol_mode_against_kicad_libraries(tmp_path, lcsc, symbol, expected):
    if _kicad_symbol_lib(symbol.split(":")[0]) is None:
        pytest.skip("KiCad symbol libraries not installed")
    if lcsc != "C165948":
        from commands.library import LibraryManager

        if not LibraryManager().get_library_path("Button_Switch_SMD"):
            pytest.skip("KiCad footprint libraries not installed")
    res = _import(tmp_path, lcsc, symbol=symbol)
    assert res["success"], res
    for k, v in expected.items():
        assert res["pads"]["mapping"][k] == v


def test_generated_footprints_load_in_kicad_cli(tmp_path):
    from utils.kicad_cli import resolve_kicad_cli

    cli = resolve_kicad_cli()
    if cli is None:
        pytest.skip("kicad-cli not found")
    pro = _project(tmp_path)
    res = ee.import_lcsc_footprint(
        {"lcsc": ["C165948", "C160404", "C265101"], "projectPath": str(pro)}, fetch=fetch
    )
    assert res["imported"] == 3, res
    lib = pro.parent / "LCSC.pretty"
    out = tmp_path / "up.pretty"
    shutil.copytree(lib, tmp_path / "copy.pretty")
    proc = subprocess.run(
        [cli, "fp", "upgrade", str(tmp_path / "copy.pretty"), "-o", str(out), "--force"],
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
        stdin=subprocess.DEVNULL,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    text = (out / "USB-C_SMD-TYPE-C-31-M-12_1.kicad_mod").read_text(encoding="utf-8")
    assert '(pad "B12"' in text and '(pad "SH"' in text


# --------------------------------------------------------------------------- #
# 3D model status (MCP_ISSUES #52)
# --------------------------------------------------------------------------- #


def test_model_none_is_reported(tmp_path):
    res = _import(tmp_path, "C19271988", model3d=True)
    assert res["success"], res
    assert res["model"] == "none"
    assert "no 3D model" in res["message"]
    assert "(model " not in Path(res["path"]).read_text(encoding="utf-8")


def test_model_written_and_failed(tmp_path):
    pro = _project(tmp_path)
    ok = ee.import_lcsc_footprint(
        {"lcsc": "C318884", "projectPath": str(pro), "model3d": True},
        fetch=fetch,
        getter=lambda url: STEP,
    )
    assert ok["model"] == "written" and "3D model written" in ok["message"]
    bad = ee.import_lcsc_footprint(
        {"lcsc": "C431535", "projectPath": str(pro), "model3d": True},
        fetch=fetch,
        getter=lambda url: b"<html>nope</html>",
    )
    assert bad["success"] and bad["model"] == "failed"
    assert "not a STEP" in bad["modelError"] and "FAILED" in bad["message"]
    plain = ee.import_lcsc_footprint({"lcsc": "C160404", "projectPath": str(pro)}, fetch=fetch)
    assert plain["model"] == "notRequested"


def test_batch_counts_models(tmp_path):
    pro = _project(tmp_path)
    res = ee.import_lcsc_footprint(
        {"lcsc": ["C318884", "C19271988"], "projectPath": str(pro), "model3d": True},
        fetch=fetch,
        getter=lambda url: STEP,
    )
    assert res["imported"] == 2
    assert res["models"] == {"written": 1, "none": 1}
    assert "3D models: 1 written, 1 none (C19271988)" in res["message"]
    by = {r["lcsc"]: r for r in res["results"]}
    assert by["C19271988"]["model"] == "none" and by["C318884"]["model"] == "written"


def test_symbol_pins_without_pad_are_warned(tmp_path, monkeypatch):
    _no_stock_index(monkeypatch)
    pro = _symbol_project(tmp_path)
    res = _import(tmp_path, "C318884", pro=pro, symbol="T:CONN4MP")
    assert res["success"], res
    assert res["pads"]["pinsWithoutPad"] == ["MP"]
    assert any("with no pad: MP" in w for w in res["warnings"])


@pytest.mark.real_pcbnew
def test_stacked_and_mounting_pads_load_in_pcbnew(tmp_path):
    import os

    if os.environ.get("KICAD_USE_REAL_PCBNEW") != "1":
        pytest.skip("needs KICAD_USE_REAL_PCBNEW=1")
    import pcbnew

    res = _import(tmp_path, "C165948")
    fp = pcbnew.FootprintLoad(str(Path(res["path"]).parent), "USB-C_SMD-TYPE-C-31-M-12_1")
    assert fp is not None
    pos = {}
    for p in fp.Pads():
        pos.setdefault(p.GetNumber(), []).append(
            (round(pcbnew.ToMM(p.GetPosition().x), 3), round(pcbnew.ToMM(p.GetPosition().y), 3))
        )
    assert pos["A1"] == pos["B12"] and pos["B4"] == pos["A9"]
    assert len(pos["SH"]) == 4 and "A1B12" not in pos
