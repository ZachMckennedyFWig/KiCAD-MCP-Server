"""apply_design_file: bulk schematic authoring from a design file (wishlist #2).

The libraries are project-local (sym-lib-table next to the root schematic), so the tests run
without a KiCad install; the end-to-end check against KiCad's netlist needs kicad-cli.
"""

import json
import re
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent / "python"))
sys.path.insert(0, str(Path(__file__).parent))

import _connectivity_fixtures as fx  # noqa: E402
from commands.design_file import (  # noqa: E402
    DesignError,
    DesignFileCommands,
    SymbolInfo,
    load_design_file,
    normalize_design,
)
from utils.kicad_cli import resolve_kicad_cli  # noqa: E402

needs_cli = pytest.mark.skipif(resolve_kicad_cli() is None, reason="kicad-cli not installed")

# A two-unit part: unit 1 = A, unit 2 = B, power pins common (unit 0).
LIB_DUAL = """
    (symbol "test:DUAL" (in_bom yes) (on_board yes)
      (property "Reference" "U" (at 0 2.54 0) (effects (font (size 1.27 1.27))))
      (property "Value" "DUAL" (at 0 -2.54 0) (effects (font (size 1.27 1.27))))
      (property "Footprint" "Package_SO:SOIC-8" (at 0 0 0) (effects (font (size 1.27 1.27)) hide))
      (symbol "DUAL_0_1"
        (pin power_in line (at 0 7.62 270) (length 2.54) (name "V+" (effects (font (size 1.27 1.27)))) (number "8" (effects (font (size 1.27 1.27)))))
      )
      (symbol "DUAL_1_1"
        (rectangle (start -2.54 2.54) (end 2.54 -2.54) (stroke (width 0) (type default)) (fill (type none)))
        (pin input line (at -5.08 0 0) (length 2.54) (name "IN" (effects (font (size 1.27 1.27)))) (number "1" (effects (font (size 1.27 1.27)))))
        (pin output line (at 5.08 0 180) (length 2.54) (name "OUT" (effects (font (size 1.27 1.27)))) (number "2" (effects (font (size 1.27 1.27)))))
      )
      (symbol "DUAL_2_1"
        (rectangle (start -2.54 2.54) (end 2.54 -2.54) (stroke (width 0) (type default)) (fill (type none)))
        (pin input line (at -5.08 0 0) (length 2.54) (name "IN" (effects (font (size 1.27 1.27)))) (number "3" (effects (font (size 1.27 1.27)))))
        (pin output line (at 5.08 0 180) (length 2.54) (name "OUT" (effects (font (size 1.27 1.27)))) (number "4" (effects (font (size 1.27 1.27)))))
      )
    )"""


def _lib_file(blocks: str, lib: str) -> str:
    # Library files name symbols without the "lib:" prefix.
    body = re.sub(r'\(symbol "[^":]+:', '(symbol "', blocks)
    return f'(kicad_symbol_lib (version 20231120) (generator "test")\n{body}\n)\n'


def _project(tmp_path: Path) -> Path:
    """An empty project with project-local 'test', 'Device' and 'power' libraries."""
    (tmp_path / "lib").mkdir(parents=True, exist_ok=True)
    (tmp_path / "lib" / "test.kicad_sym").write_text(
        _lib_file(fx.LIB_IC + fx.LIB_REG + LIB_DUAL, "test"), encoding="utf-8"
    )
    (tmp_path / "lib" / "Device.kicad_sym").write_text(
        _lib_file(fx.LIB_R, "Device"), encoding="utf-8"
    )
    (tmp_path / "lib" / "power.kicad_sym").write_text(
        _lib_file(fx.LIB_FLAG + fx.LIB_3V3, "power"), encoding="utf-8"
    )
    rows = "".join(
        f'  (lib (name "{n}")(type "KiCad")(uri "${{KIPRJMOD}}/lib/{n}.kicad_sym")'
        '(options "")(descr ""))\n'
        for n in ("test", "Device", "power")
    )
    (tmp_path / "sym-lib-table").write_text(f"(sym_lib_table\n  (version 7)\n{rows})\n")
    (tmp_path / "proj.kicad_pro").write_text("{}", encoding="utf-8")
    return tmp_path / "proj.kicad_sch"


DESIGN = {
    "order": ["power", "logic"],
    "sheets": {
        "power": [
            {"ref": "U1", "lib": "test:REG", "value": "LDO", "nets": {"VIN": "VBUS", "2": "+3V3"}},
            {"ref": "R1", "lib": "Device:R", "value": "10k", "nets": {"1": "+3V3", "2": "EN"}},
        ],
        "logic": {
            "title": "Logic",
            "components": [
                {
                    "reference": "U2",
                    "symbol": "test:IC",
                    "value": "MCU",
                    "footprint": "Package_SO:SOIC-8",
                    "nets": {"VDD": "+3V3", "EN": "EN"},
                    "lcsc": "C123",
                },
                {
                    "reference": "U3",
                    "symbol": "test:DUAL",
                    "nets": {"1": "EN", "2": "OUT_A", "V+": "+3V3", "3": None},
                    "nc": ["4"],
                },
                {"reference": "R2", "symbol": "Device:R", "nets": {"1": "OUT_A", "2": "VBUS"}},
            ],
        },
    },
}


def _write_design(tmp_path: Path, design=DESIGN, name="design.json") -> Path:
    p = tmp_path / name
    p.write_text(json.dumps(design), encoding="utf-8")
    return p


def _apply(tmp_path: Path, **extra):
    root = _project(tmp_path)
    design = extra.pop("design_path", None) or _write_design(tmp_path)
    return root, DesignFileCommands().apply_design_file(
        {"path": str(design), "schematicPath": str(root), "assert": False, **extra}
    )


# --------------------------------------------------------------------------- parsing


@pytest.mark.unit
def test_symbol_info_units_and_bbox():
    info = SymbolInfo("test:DUAL", LIB_DUAL.strip().replace('"test:DUAL"', '"test:DUAL"'))
    assert info.units == [1, 2]
    assert {p["number"]: p["unit"] for p in info.pins} == {"8": 0, "1": 1, "2": 1, "3": 2, "4": 2}
    assert info.default_fp == "Package_SO:SOIC-8"
    assert [p["number"] for p in info.unit_pins(2, include_common=False)] == ["3", "4"]
    assert info.bbox(1)[0] <= -5.08 and info.bbox(1)[3] >= 7.62  # common pin counted


@pytest.mark.unit
def test_normalize_aliases_and_order(tmp_path):
    sheets = normalize_design(DESIGN, "proj")
    assert [s["name"] for s in sheets] == ["power", "logic"]
    u2 = sheets[1]["components"][0]
    assert u2["ref"] == "U2" and u2["fields"] == {"LCSC": "C123"}
    assert sheets[1]["title"] == "Logic"
    assert sheets[0]["file"] == "power.kicad_sch"
    flat = normalize_design({"components": DESIGN["sheets"]["power"]}, "proj")
    assert flat[0]["file"] is None
    with pytest.raises(DesignError):
        normalize_design({"sheets": {"a": [{"ref": "R1", "lib": "NoColon"}]}}, "p")


@pytest.mark.unit
def test_load_yaml_and_python(tmp_path):
    yaml = pytest.importorskip("yaml")
    y = tmp_path / "d.yaml"
    y.write_text(yaml.safe_dump(DESIGN), encoding="utf-8")
    assert load_design_file(y)["order"] == ["power", "logic"]
    # The design.py style: SHEETS/ORDER plus helper functions and an nc *set*.
    py = tmp_path / "d.py"
    py.write_text(
        "SHEETS = {}\nORDER = ['s']\n_cur = SHEETS.setdefault('s', [])\n"
        "def part(ref, lib, value, fp, nets, nc=()):\n"
        "    _cur.append(dict(ref=ref, lib=lib, value=value, fp=fp,\n"
        "                     nets={str(k): v for k, v in nets.items()}, nc=set(nc)))\n"
        "part('R1', 'Device:R', '1k', None, {1: 'A', 2: 'B'}, nc=())\n"
        "if __name__ == '__main__':\n    raise SystemExit('must not run')\n",
        encoding="utf-8",
    )
    data = load_design_file(py)
    assert data["order"] == ["s"] and data["sheets"]["s"][0]["nets"] == {"1": "A", "2": "B"}
    bad = tmp_path / "bad.py"
    bad.write_text("X = 1\n", encoding="utf-8")
    with pytest.raises(DesignError):
        load_design_file(bad)


# --------------------------------------------------------------------------- generation


@pytest.mark.unit
def test_dry_run_counts_and_writes_nothing(tmp_path):
    root, r = _apply(tmp_path, dryRun=True)
    assert r["success"], r
    assert r["componentsPlaced"] == 5 + r["pwrFlagsAdded"]
    assert r["unitsPlaced"] == 6 + r["pwrFlagsAdded"]  # U3 has two units
    assert r["noConnectFlags"] == 2
    assert r["sheetsAddedToRoot"] == 2
    # VBUS only feeds a power input (U1 VIN); +3V3 is driven by U1's power output.
    assert r["pwrFlagsAdded"] == 1
    assert not root.exists() and not (tmp_path / "power.kicad_sch").exists()
    assert len(json.dumps(r)) < 2000


@pytest.mark.unit
def test_apply_writes_pin_exact_labels_and_hierarchy(tmp_path):
    root, r = _apply(tmp_path)
    assert r["success"], r
    assert r["problemsCount"] == 0, r["problems"]
    root_text = root.read_text(encoding="utf-8")
    assert root_text.count("(sheet (at") == 2
    assert '"Sheetfile" "logic.kicad_sch"' in root_text
    logic = (tmp_path / "logic.kicad_sch").read_text(encoding="utf-8")
    # U2 (test:IC): pin 1 VDD at lib (-5.08, 0) -> label at (X-5.08, Y) facing away (180)
    m = re.search(r'\(symbol \(lib_id "test:IC"\) \(at ([\d.]+) ([\d.]+) 0\)', logic)
    x, y = float(m.group(1)), float(m.group(2))
    pat = r'\(global_label "\+3V3" \(shape passive\) \(at ([\d.]+) ([\d.]+) (\d+)\)'
    labels = [(float(a), float(b), int(c)) for a, b, c in re.findall(pat, logic)]
    assert any(abs(lx - (x - 5.08)) < 1e-6 and ly == y and la == 180 for lx, ly, la in labels)
    # U3 placed as two units, the explicit NC pins flagged
    assert len(re.findall(r'\(symbol \(lib_id "test:DUAL"\)', logic)) == 2
    assert logic.count("(no_connect") == 2
    assert '(property "LCSC" "C123"' in logic
    # every symbol carries an instance path under the root
    root_uuid = re.search(r"\(uuid ([0-9a-f-]{36})\)", root_text).group(1)
    assert f'(path "/{root_uuid}/' in logic
    power = (tmp_path / "power.kicad_sch").read_text(encoding="utf-8")
    assert power.count('(lib_id "power:PWR_FLAG")') == r["pwrFlagsAdded"]


@pytest.mark.unit
def test_merge_is_idempotent_and_replace_keeps_uuids(tmp_path):
    root, first = _apply(tmp_path)
    logic = tmp_path / "logic.kicad_sch"
    uuids = set(
        re.findall(r"\(symbol \(lib_id[^\n]*\n[^\n]*\n\s*\(uuid ([0-9a-f-]{36})", logic.read_text())
    )
    again = DesignFileCommands().apply_design_file(
        {"path": str(tmp_path / "design.json"), "schematicPath": str(root), "assert": False}
    )
    assert again["componentsPlaced"] == 0 and again["skippedExisting"] == first["componentsPlaced"]
    assert again["sheetsAddedToRoot"] == 0
    replaced = DesignFileCommands().apply_design_file(
        {
            "path": str(tmp_path / "design.json"),
            "schematicPath": str(root),
            "assert": False,
            "mode": "replace",
        }
    )
    assert replaced["componentsPlaced"] == first["componentsPlaced"]
    assert replaced.get("backupDir")
    after = set(
        re.findall(r"\(symbol \(lib_id[^\n]*\n[^\n]*\n\s*\(uuid ([0-9a-f-]{36})", logic.read_text())
    )
    assert uuids == after and uuids


@pytest.mark.unit
def test_merge_appends_new_parts_below_existing(tmp_path):
    root, _ = _apply(tmp_path)
    design = json.loads(json.dumps(DESIGN))
    design["sheets"]["logic"]["components"].append(
        {"reference": "R9", "symbol": "Device:R", "nets": {"1": "EN", "2": "VBUS"}}
    )
    p = _write_design(tmp_path, design, "design2.json")
    r = DesignFileCommands().apply_design_file(
        {"path": str(p), "schematicPath": str(root), "assert": False, "sheets": ["logic"]}
    )
    assert r["componentsPlaced"] == 1 and r["labelsPlaced"] == 2
    text = (tmp_path / "logic.kicad_sch").read_text()
    assert text.count('(property "Reference" "R9"') == 1
    assert text.count('(symbol "Device:R"') == 1  # lib symbol embedded once


@pytest.mark.unit
def test_problems_strict_and_missing_symbols(tmp_path):
    design = {
        "sheets": {
            "s": [{"ref": "R1", "lib": "Device:R", "nets": {"1": "A", "7": "B"}}],
        }
    }
    root = _project(tmp_path)
    p = _write_design(tmp_path, design)
    r = DesignFileCommands().apply_design_file(
        {"path": str(p), "schematicPath": str(root), "assert": False, "dryRun": True}
    )
    assert r["problemsCount"] == 2  # unknown pin 7, pin 2 unassigned
    strict = DesignFileCommands().apply_design_file(
        {"path": str(p), "schematicPath": str(root), "strict": True}
    )
    assert strict["success"] is False and not root.exists()
    p2 = _write_design(tmp_path, {"sheets": {"s": [{"ref": "X1", "lib": "nolib:Nope"}]}}, "m.json")
    missing = DesignFileCommands().apply_design_file({"path": str(p2), "schematicPath": str(root)})
    assert missing["success"] is False and "could not be loaded" in missing["message"]
    dup = _write_design(
        tmp_path,
        {
            "sheets": {
                "a": [{"ref": "R1", "lib": "Device:R"}],
                "b": [{"ref": "R1", "lib": "Device:R"}],
            }
        },
        "dup.json",
    )
    r = DesignFileCommands().apply_design_file({"path": str(dup), "schematicPath": str(root)})
    assert r["success"] is False and "duplicate" in r["message"]


@needs_cli
def test_end_to_end_netlist_matches_the_design(tmp_path):
    root, r = _apply(tmp_path, **{"assert": True, "saveExpectationsAs": "design"})
    assert r["success"], r
    check = r["connectivity"]
    assert check["passed"] is True, check
    assert check["checkedPins"] >= 12
    assert (tmp_path / ".kicad-mcp" / "connectivity.json").exists()


@pytest.mark.unit
def test_flat_design_goes_on_the_root_sheet(tmp_path):
    root = _project(tmp_path)
    root.write_text(fx.schematic(fx.symbol("test:IC", "U9", "IC", 50.8, 50.8)), encoding="utf-8")
    p = _write_design(
        tmp_path,
        {"components": [{"ref": "R5", "lib": "Device:R", "nets": {"1": "A", "2": "B"}}]},
        "flat.json",
    )
    r = DesignFileCommands().apply_design_file(
        {"path": str(p), "schematicPath": str(root), "assert": False, "labelType": "local"}
    )
    assert r["success"] and r["componentsPlaced"] == 1 and r["sheetsAddedToRoot"] == 0
    text = root.read_text(encoding="utf-8")
    assert text.count('(property "Reference" "R5"') == 1 and '(label "A"' in text
    assert '(property "Reference" "U9"' in text  # existing content kept
    # placed below the existing symbol
    y = float(re.search(r'\(lib_id "Device:R"\) \(at [\d.]+ ([\d.]+)', text).group(1))
    assert y > 50.8


# --------------------------------------------------------------------------- sheetDir


@pytest.mark.unit
def test_sheet_dir_normalisation():
    from commands.design_file import normalize_sheet_dir

    assert normalize_sheet_dir(None) is None and normalize_sheet_dir("") is None
    assert normalize_sheet_dir(".") is None
    assert normalize_sheet_dir("sch") == "sch"
    assert normalize_sheet_dir(r"sch\v2/") == "sch/v2"
    for bad in ("/abs", "C:/x", r"C:\x", r"\abs", "../out", "sch/../../x"):
        with pytest.raises(DesignError):
            normalize_sheet_dir(bad)
    sheets = normalize_design(dict(DESIGN, sheets=dict(DESIGN["sheets"])), "proj", "sch")
    assert [s["file"] for s in sheets] == ["sch/power.kicad_sch", "sch/logic.kicad_sch"]
    custom = normalize_design(
        {"sheets": [{"name": "a", "file": "A.kicad_sch", "components": []},
                    {"name": "b", "file": "other/B.kicad_sch", "components": []}]},
        "proj",
        "sch",
    )  # fmt: skip
    assert [s["file"] for s in custom] == ["sch/A.kicad_sch", "other/B.kicad_sch"]


def _sym_uuids(path: Path) -> set:
    return set(
        re.findall(r"\(symbol \(lib_id[^\n]*\n[^\n]*\n\s*\(uuid ([0-9a-f-]{36})", path.read_text())
    )


@pytest.mark.unit
def test_sheet_dir_writes_subfolder_and_reruns_in_place(tmp_path):
    root, r = _apply(tmp_path, sheetDir="sch")
    assert r["success"], r
    assert r["sheetDir"] == "sch"
    assert sorted(s["file"] for s in r["sheets"]) == ["sch/logic.kicad_sch", "sch/power.kicad_sch"]
    assert (tmp_path / "sch" / "power.kicad_sch").is_file()
    assert (
        not (tmp_path / "power.kicad_sch").exists() and not (tmp_path / "logic.kicad_sch").exists()
    )
    root_text = root.read_text(encoding="utf-8")
    assert '"Sheetfile" "sch/logic.kicad_sch"' in root_text
    assert "\\" not in re.search(r'"Sheetfile" "([^"]*)"', root_text).group(1)
    root_uuid = re.search(r"\(uuid ([0-9a-f-]{36})\)", root_text).group(1)
    logic = tmp_path / "sch" / "logic.kicad_sch"
    assert f'(path "/{root_uuid}/' in logic.read_text()
    uuids = _sym_uuids(logic)
    # re-run: same files updated in place, nothing added to the root
    again = DesignFileCommands().apply_design_file(
        {"path": str(tmp_path / "design.json"), "schematicPath": str(root), "assert": False,
         "sheetDir": "sch"}
    )  # fmt: skip
    assert again["success"] and again["sheetsAddedToRoot"] == 0 and again["componentsPlaced"] == 0
    assert again["skippedExisting"] == r["componentsPlaced"]
    replaced = DesignFileCommands().apply_design_file(
        {"path": str(tmp_path / "design.json"), "schematicPath": str(root), "assert": False,
         "sheetDir": "sch", "mode": "replace"}
    )  # fmt: skip
    assert replaced["sheetsAddedToRoot"] == 0 and _sym_uuids(logic) == uuids
    assert root.read_text(encoding="utf-8").count("(sheet (at") == 2
    backup = Path(replaced["backupDir"])
    assert (backup / "sch" / "logic.kicad_sch").is_file()  # relative layout kept


@pytest.mark.unit
def test_sheet_dir_moves_sheets_of_an_earlier_flat_run(tmp_path):
    root, first = _apply(tmp_path)
    logic_old = tmp_path / "logic.kicad_sch"
    uuids = _sym_uuids(logic_old)
    sheet_uuids = re.findall(
        r"\(sheet \(at[^\n]*\n[^\n]*\n\s*\(uuid ([0-9a-f-]{36})", root.read_text()
    )
    r = DesignFileCommands().apply_design_file(
        {"path": str(tmp_path / "design.json"), "schematicPath": str(root), "assert": False,
         "sheetDir": "sch"}
    )  # fmt: skip
    assert r["success"], r
    assert sorted(m["to"] for m in r["movedSheets"]) == [
        "sch/logic.kicad_sch",
        "sch/power.kicad_sch",
    ]
    assert r["sheetsAddedToRoot"] == 0 and r["componentsPlaced"] == 0
    assert not logic_old.exists() and not (tmp_path / "power.kicad_sch").exists()
    logic_new = tmp_path / "sch" / "logic.kicad_sch"
    assert _sym_uuids(logic_new) == uuids
    text = root.read_text(encoding="utf-8")
    assert text.count("(sheet (at") == 2 and '"Sheetfile" "sch/power.kicad_sch"' in text
    assert re.findall(r"\(sheet \(at[^\n]*\n[^\n]*\n\s*\(uuid ([0-9a-f-]{36})", text) == sheet_uuids
    assert (Path(r["backupDir"]) / "logic.kicad_sch").is_file()


def _hidden_run(args):
    import subprocess

    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    return subprocess.run(
        args, capture_output=True, text=True, timeout=180, stdin=subprocess.DEVNULL,
        creationflags=flags,
    )  # fmt: skip


@needs_cli
def test_sheet_dir_netlist_and_erc_with_kicad_cli(tmp_path):
    flat_dir, sub_dir = tmp_path / "flat", tmp_path / "sub"
    for d in (flat_dir, sub_dir):
        d.mkdir()
    _, flat = _apply(flat_dir, **{"assert": True})
    root, sub = _apply(sub_dir, **{"assert": True, "sheetDir": "sch"})
    assert sub["connectivity"]["passed"] is True, sub["connectivity"]
    assert sub["connectivity"]["checkedPins"] == flat["connectivity"]["checkedPins"]
    cli = resolve_kicad_cli()
    reports = {}
    for name, sch in (("flat", flat_dir / "proj.kicad_sch"), ("sub", root)):
        out = tmp_path / f"{name}.json"
        _hidden_run([cli, "sch", "erc", "--format", "json", "--output", str(out), str(sch)])
        data = json.loads(out.read_text(encoding="utf-8"))
        sheets = data.get("sheets") or []
        kinds = sorted(v.get("type", "") for s in sheets for v in s.get("violations", []))
        reports[name] = (sorted(s.get("path", "") for s in sheets), kinds)
    # same hierarchy (root + 2 sheets) and the same findings as the flat layout
    assert len(reports["sub"][0]) == 3
    assert reports["sub"] == reports["flat"]
