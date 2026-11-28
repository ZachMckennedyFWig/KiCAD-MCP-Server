"""fab_package JLC fixes (MCP_ISSUES Part 3 #7-#9, Part 4 #28/#29).

BOM grouping by LCSC number, Standard-PCBA-only parts, EasyEDA footprints exempt
from the rotation table, the "verify in JLC preview" list, persisted rotation
overrides, DNP hand-solder refs, cross-board nets and mechanical parts. The last
test runs the whole tool with kicad-cli replaced by a fake (no process starts).
"""

from __future__ import annotations

import csv
import json
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "python"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from commands import fab_package as fp_mod  # noqa: E402
from commands.fab_package import (  # noqa: E402
    accept_violation,
    bom_rows,
    build_cpl,
    cross_board_nets,
    easyeda_refs,
    mechanical_refs,
    merged_settings,
    parse_netlist_parts,
    plan_assembly,
    rotation_rules,
    rotation_verify_list,
    standard_only_parts,
    write_assembly_files,
)
from utils.board_footprints import footprints_by_ref  # noqa: E402

pytestmark = pytest.mark.unit

BOARD = """(kicad_pcb (version 20240108) (generator "pcbnew")
  (footprint "LCSC:QFN-16_L3.0-W3.0-P0.50-BL-EP1.7" (layer "F.Cu") (at 10 10 90)
    (property "Reference" "U1" (at 0 0 0) (layer "F.SilkS"))
    (property "EasyEDA Footprint" "C2040" (at 0 0 0) (layer "F.Fab") (hide yes))
    (attr smd)
    (pad "1" smd rect (at -1.45 -0.75) (size 0.3 0.8) (layers "F.Cu") (net 1 "/SDA"))
    (pad "2" smd rect (at -1.45 -0.25) (size 0.3 0.8) (layers "F.Cu") (net 2 "GND"))
  )
  (footprint "Package_DFN_QFN:QFN-20-1EP_4x4mm_P0.5mm_EP2.5x2.5mm" (layer "F.Cu") (at 20 10)
    (property "Reference" "U2" (at 0 0 0) (layer "F.SilkS"))
    (attr smd)
    (pad "1" smd rect (at -2 -1) (size 0.3 0.8) (layers "F.Cu") (net 1 "/SDA"))
  )
  (footprint "Connector:Ribbon_2x05" (layer "F.Cu") (at 30 10)
    (property "Reference" "J701" (at 0 0 0) (layer "F.SilkS"))
    (attr through_hole)
    (pad "1" thru_hole rect (at 0 0) (size 1.7 1.7) (drill 1) (layers "*.Cu") (net 1 "/SDA"))
    (pad "2" thru_hole oval (at 2.54 0) (size 1.7 1.7) (drill 1) (layers "*.Cu") (net 2 "GND"))
  )
  (footprint "Connector:Ribbon_2x05" (layer "F.Cu") (at 80 10)
    (property "Reference" "J801" (at 0 0 0) (layer "F.SilkS"))
    (attr through_hole)
    (pad "1" thru_hole rect (at 0 0) (size 1.7 1.7) (drill 1) (layers "*.Cu") (net 1 "/SDA"))
    (pad "2" thru_hole oval (at 2.54 0) (size 1.7 1.7) (drill 1) (layers "*.Cu") (net 3 "/B/G"))
  )
  (footprint "MountingHole:MountingHole_3.2mm_M3" (layer "F.Cu") (at 5 5)
    (property "Reference" "H1" (at 0 0 0) (layer "F.SilkS"))
    (attr exclude_from_pos_files exclude_from_bom)
    (pad "" np_thru_hole circle (at 0 0) (size 3.2 3.2) (drill 3.2) (layers "*.Cu"))
  )
  (footprint "Diode_SMD:D_SOD-123" (layer "F.Cu") (at 40 10)
    (property "Reference" "D1" (at 0 0 0) (layer "F.SilkS"))
    (attr smd)
    (pad "1" smd rect (at -1.6 0) (size 0.9 1.2) (layers "F.Cu"))
    (pad "2" smd rect (at 1.6 0) (size 0.9 1.2) (layers "F.Cu"))
  )
  (footprint "Capacitor_SMD:CP_Elec_6.3x7.7" (layer "F.Cu") (at 50 10)
    (property "Reference" "C5" (at 0 0 0) (layer "F.SilkS"))
    (attr smd)
    (pad "1" smd rect (at -2.7 0) (size 3.3 1.6) (layers "F.Cu"))
    (pad "2" smd rect (at 2.7 0) (size 3.3 1.6) (layers "F.Cu"))
  )
  (footprint "Resistor_SMD:R_0603_1608Metric" (layer "B.Cu") (at 60 10)
    (property "Reference" "R1" (at 0 0 0) (layer "B.SilkS"))
    (attr smd)
    (pad "1" smd rect (at -0.8 0) (size 0.8 0.9) (layers "B.Cu"))
    (pad "2" smd rect (at 0.8 0) (size 0.8 0.9) (layers "B.Cu"))
  )
  (footprint "Resistor_SMD:R_0603_1608Metric" (layer "F.Cu") (at 62 10)
    (property "Reference" "R2" (at 0 0 0) (layer "F.SilkS"))
    (attr smd)
    (pad "1" smd rect (at -0.8 0) (size 0.8 0.9) (layers "F.Cu"))
  )
)
"""

NETLIST = """<?xml version="1.0" encoding="utf-8"?>
<export version="E"><components>
  <comp ref="U1"><value>MCU</value><footprint>LCSC:QFN-16_L3.0-W3.0-P0.50-BL-EP1.7</footprint>
    <fields><field name="LCSC">C2040</field></fields></comp>
  <comp ref="U2"><value>PHY</value>
    <footprint>Package_DFN_QFN:QFN-20-1EP_4x4mm_P0.5mm_EP2.5x2.5mm</footprint>
    <fields><field name="LCSC">C99020</field></fields></comp>
  <comp ref="J701"><value>RIB</value><footprint>Connector:Ribbon_2x05</footprint>
    <fields><field name="LCSC">C99021</field></fields></comp>
  <comp ref="J801"><value>RIB</value><footprint>Connector:Ribbon_2x05</footprint>
    <property name="dnp"/><fields><field name="LCSC">C99021</field></fields></comp>
  <comp ref="D1"><value>1N4148W</value><footprint>Diode_SMD:D_SOD-123</footprint>
    <fields><field name="LCSC">C81598</field></fields></comp>
  <comp ref="C5"><value>100uF</value><footprint>Capacitor_SMD:CP_Elec_6.3x7.7</footprint>
    <fields><field name="LCSC">C72478</field></fields></comp>
  <comp ref="R1"><value>100nF</value><footprint>Resistor_SMD:R_0603_1608Metric</footprint>
    <fields><field name="LCSC">C25804</field></fields></comp>
  <comp ref="R2"><value>100nF50V</value>
    <footprint>Resistor_SMD:R_0603_1608Metric_Pad1</footprint>
    <fields><field name="LCSC">c25804</field></fields></comp>
</components></export>
"""

POS = (
    "Ref,Val,Package,PosX,PosY,Rot,Side\n"
    '"U1","MCU","QFN-16_L3.0-W3.0-P0.50-BL-EP1.7",10,-10,90,top\n'
    '"U2","PHY","QFN-20-1EP_4x4mm_P0.5mm_EP2.5x2.5mm",20,-10,0,top\n'
    '"J701","RIB","Ribbon_2x05",30,-10,0,top\n'
    '"D1","1N4148W","D_SOD-123",40,-10,0,top\n'
    '"C5","100uF","CP_Elec_6.3x7.7",50,-10,0,top\n'
    '"R1","100nF","R_0603_1608Metric",60,-10,0,bottom\n'
    '"R2","100nF50V","R_0603_1608Metric",62,-10,0,top\n'
)


def _fps():
    return footprints_by_ref(BOARD)


def test_board_footprint_scan():
    fps = _fps()
    assert set(fps) == {"U1", "U2", "J701", "J801", "H1", "D1", "C5", "R1", "R2"}
    assert fps["U1"]["properties"]["EasyEDA Footprint"] == "C2040"
    assert fps["U1"]["at"] == (10.0, 10.0, 90.0)
    assert fps["H1"]["attrs"] == ["exclude_from_pos_files", "exclude_from_bom"]
    assert fps["R1"]["layer"] == "B.Cu"
    assert [(p["number"], p["net"]) for p in fps["J801"]["pads"]] == [("1", "/SDA"), ("2", "/B/G")]


def test_bom_groups_by_lcsc_number_and_reports_conflicts():
    parts = parse_netlist_parts(NETLIST)
    plan = plan_assembly(parts, hand=[], excluded=[])
    rows = bom_rows(plan)
    c25804 = [r for r in rows if r[3] == "C25804"]
    assert len(c25804) == 1 and c25804[0][1] == "R1,R2"
    assert len(rows) == len({r[3] for r in rows})  # one row per LCSC number
    (conflict,) = plan["lcscConflicts"]
    assert conflict["lcsc"] == "C25804"
    assert conflict["values"] == ["100nF", "100nF50V"]
    assert set(conflict["footprints"]) == {"R_0603_1608Metric", "R_0603_1608Metric_Pad1"}
    # Parts without an LCSC number are still reported, not grouped into the BOM.
    parts.append(dict(parts[-1], ref="R9", lcsc=""))
    assert "R9" in [m["ref"] for m in plan_assembly(parts, [], [])["missingLcsc"]]


def test_hand_solder_keeps_dnp_and_flags_unknown_refs(tmp_path):
    parts = parse_netlist_parts(NETLIST)
    asm = write_assembly_files(
        parts,
        POS,
        _fps(),
        ["J701", "J801", "J999"],
        [],
        rotation_rules("default"),
        {},
        tmp_path,
        "demo",
    )
    plan = asm["plan"]
    assert plan["handSolderDnp"] == ["J801"] and plan["unknownHandSolder"] == ["J999"]
    with open(asm["files"]["handSolder"], newline="", encoding="utf-8") as fh:
        rows = list(csv.reader(fh))
    assert rows[0][-1] == "Note"
    by_ref = {r[1]: r for r in rows[1:]}
    assert by_ref["J701"][4] == "1" and by_ref["J701"][5] == ""
    assert by_ref["J801"][5].startswith("DNP")
    assert any("J999" in w and "not in the design" in w for w in asm["warnings"])
    assert any("J801" in w and "DNP" in w for w in asm["warnings"])
    assert "J701" not in plan["placed"] and "J801" not in plan["placed"]


def test_easyeda_footprints_skip_the_rotation_table_and_verify_list(tmp_path):
    fps = _fps()
    assert easyeda_refs(fps) == {"U1": "import_lcsc_footprint marker"}
    rows, corrections, _ = build_cpl(
        POS, ["U1", "U2"], rotation_rules("default"), {}, easyeda_refs(fps)
    )
    by_ref = {r[0]: r for r in rows}
    assert by_ref["U1"][4] == "90.000000"  # EasyEDA: already JLC orientation
    assert by_ref["U2"][4] == "270.000000"  # stock QFN: table +270
    assert [c["ref"] for c in corrections] == ["U2"]
    # An explicit override still wins over the EasyEDA exemption.
    rows, _, _ = build_cpl(POS, ["U1"], rotation_rules("default"), {"U1": 90}, easyeda_refs(fps))
    assert rows[0][4] == "180.000000"

    placed = ["U1", "U2", "J701", "D1", "C5", "R1", "R2"]
    verify = {v["ref"]: v["reason"] for v in rotation_verify_list(placed, POS, fps)}
    assert set(verify) == {"U1", "U2", "D1", "C5"}
    assert verify["U1"].startswith("multi") and "diode" in verify["D1"]
    assert "capacitor" in verify["C5"]
    asm = write_assembly_files(
        parse_netlist_parts(NETLIST),
        POS,
        fps,
        [],
        [],
        rotation_rules("default"),
        {},
        tmp_path,
        "x",
    )
    text = " ".join(asm["warnings"])
    assert "Verify in JLC's placement preview" in text and "polarised 2-pin: C5, D1" in text
    assert "EasyEDA/LCSC footprint(s) kept their KiCad rotation" in text


def test_easyeda2kicad_footprints_are_recognised():
    from commands.easyeda_import import easyeda_origin

    assert easyeda_origin({"libId": "easyeda2kicad:SOT-23-3_L2.9-W1.3"}) == "easyeda2kicad library"
    model = {"path": "${EASYEDA2KICAD}/easyeda2kicad.3dshapes/SOT-23.wrl"}
    assert easyeda_origin({"libId": "My:SOT", "models": [model]}) == "easyeda2kicad 3D model"
    assert easyeda_origin({"libId": "Package_TO_SOT_SMD:SOT-23", "tags": "easyeda"}) is None


def test_rotation_overrides_are_persisted_and_reused(tmp_path):
    board = tmp_path / "demo.kicad_pcb"
    board.write_text(BOARD, encoding="utf-8")
    ov, fab, written, errors = merged_settings(
        board,
        {"rotationOverrides": {"U7": 0, "U2": 90}, "crossBoardNets": [["J701", "J801"]]},
        persist=True,
    )
    assert not errors and ov == {"U7": 0.0, "U2": 90.0}
    assert written and Path(written).name == "demo.kicad_mcp.json"
    assert b"\r\n" not in Path(written).read_bytes()
    # The next run without the option reuses them; null removes one.
    ov, fab, _, _ = merged_settings(board, {}, persist=True)
    assert ov == {"U7": 0.0, "U2": 90.0} and fab["crossBoardNets"] == [["J701", "J801"]]
    ov, _, _, _ = merged_settings(board, {"rotationOverrides": {"U2": None}}, persist=True)
    assert ov == {"U7": 0.0}
    assert merged_settings(board, {}, persist=False)[0] == {"U7": 0.0}
    # persist=False never writes.
    merged_settings(board, {"rotationOverrides": {"Q1": 45}}, persist=False)
    assert merged_settings(board, {}, persist=False)[0] == {"U7": 0.0}
    _, _, _, errors = merged_settings(board, {"rotationOverrides": {"U1": "x"}}, persist=True)
    assert errors


def test_cross_board_nets_and_mechanical_parts_are_accepted():
    fps = _fps()
    nets, warns = cross_board_nets([["J701", "J801"], "/RIBBON_*", ["J701", "J404"]], fps)
    assert nets == ["/RIBBON_*", "/SDA"] and any("J404" in w for w in warns)
    mech = mechanical_refs(fps)
    assert mech == ["H1"]
    assert mechanical_refs(fps, ["D"]) == ["D1", "H1"]
    unconnected = {
        "category": "unconnected_items",
        "type": "unconnected_items",
        "items": [
            {"description": "Pad 1 [/SDA] of J701 on F.Cu"},
            {"description": "Track [/SDA] on F.Cu, length 3 mm"},
        ],
    }
    assert accept_violation(unconnected, nets, mech) == "cross-board net"
    other = dict(
        unconnected, items=[{"description": "Pad 2 [GND] of J701"}, {"description": "Via [GND]"}]
    )
    assert accept_violation(other, nets, mech) is None
    parity_hole = {
        "category": "schematic_parity",
        "type": "extra_footprint",
        "items": [{"description": "Footprint H1"}],
    }
    assert accept_violation(parity_hole, nets, mech) == "mechanical footprint"
    parity_real = dict(parity_hole, items=[{"description": "Footprint H10"}])
    assert accept_violation(parity_real, nets, mech) is None


def test_standard_only_parts_from_footprint_without_catalog():
    plan = plan_assembly(parse_netlist_parts(NETLIST), [], [])
    items = standard_only_parts(plan, None, _fps())
    by_lcsc = {i["lcsc"]: i for i in items}
    assert set(by_lcsc) == {"C72478", "C99021"}  # SMD electrolytic + THT ribbon connector
    assert by_lcsc["C72478"]["category"] == "aluminium_electrolytic_smd"
    assert by_lcsc["C99021"]["category"] == "through_hole"
    assert "handSolder" in by_lcsc["C72478"]["suggest"]


def test_assembly_class_table():
    from commands.jlc_assembly_class import classify

    elec = {
        "subcategory": "Aluminum Electrolytic Capacitors - SMD",
        "description": "100uF 16V",
        "assembly": "SMT",
    }
    assert classify(elec)["category"] == "aluminium_electrolytic_smd"
    polymer = dict(elec, subcategory="Polymer Aluminum Capacitors", description="Polymer 100uF")
    assert classify(polymer) is None
    assert classify({"subcategory": "Pin Headers", "assembly": "THT"})["category"] == "through_hole"
    assert classify({"subcategory": "Chip Resistor - Surface Mount", "assembly": "SMT"}) is None
    assert classify(None, "Capacitor_SMD:CP_Elec_8x10.5")["category"] == (
        "aluminium_electrolytic_smd"
    )
    assert classify(None, "Capacitor_SMD:C_0402_1005Metric") is None
    assert classify(None, "Connector:Ribbon_2x05", smd=False)["category"] == "through_hole"


def _fake_project(tmp_path: Path) -> Path:
    proj = tmp_path / "demo"
    proj.mkdir()
    (proj / "demo.kicad_pro").write_text("{}", encoding="utf-8")
    (proj / "demo.kicad_pcb").write_text(BOARD, encoding="utf-8")
    symbols = "".join(
        f'  (symbol (lib_id "Device:R") (at 0 0 0) (property "Reference" "{r}" (at 0 0 0)))\n'
        for r in ("U1", "U2", "J701", "J801", "D1", "C5", "R1", "R2")
    )
    (proj / "demo.kicad_sch").write_text(
        f'(kicad_sch (version 20231120) (generator "eeschema")\n{symbols})\n', encoding="utf-8"
    )
    return proj


DRC = {
    "violations": [],
    "unconnected_items": [
        {
            "type": "unconnected_items",
            "severity": "error",
            "description": "Missing connection between items",
            "items": [
                {"description": "Pad 1 [/SDA] of J701 on F.Cu", "pos": {"x": 30, "y": 10}},
                {"description": "Pad 1 [/SDA] of J801 on F.Cu", "pos": {"x": 80, "y": 10}},
            ],
        }
    ],
    "schematic_parity": [
        {
            "type": "extra_footprint",
            "severity": "error",
            "description": "Footprint has no corresponding symbol",
            "items": [{"description": "Footprint H1", "pos": {"x": 5, "y": 5}}],
        }
    ],
}


def _fake_run(cmd, timeout):
    out = cmd[cmd.index("--output") + 1]
    if cmd[1:4] == ["pcb", "export", "gerbers"]:
        Path(out, "demo-F_Cu.gtl").write_text("G04*", encoding="utf-8")
    elif cmd[1:4] == ["pcb", "export", "drill"]:
        Path(out.rstrip("\\/"), "demo-PTH.drl").write_text("M48", encoding="utf-8")
    elif cmd[1:4] == ["pcb", "export", "pos"]:
        Path(out).write_text(POS, encoding="utf-8")
    elif cmd[1:3] == ["pcb", "drc"]:
        Path(out).write_text(json.dumps(DRC), encoding="utf-8")
    elif cmd[1:3] == ["sch", "erc"]:
        Path(out).write_text(json.dumps({"violations": []}), encoding="utf-8")
    return subprocess.CompletedProcess(cmd, 0, "", "")


def test_fab_package_end_to_end_with_fake_cli(tmp_path, monkeypatch):
    """Cross-board nets and a mechanical hole do not block the order, EasyEDA parts
    keep their rotation, overrides and accepted nets persist between runs."""
    from test_jlc_sourcing import make_v2_db

    from utils import kicad_cli

    proj = _fake_project(tmp_path)
    monkeypatch.setattr(fp_mod, "_run", _fake_run)
    monkeypatch.setattr(fp_mod, "export_netlist_xml", lambda cli, sch, t: NETLIST)
    monkeypatch.setattr(kicad_cli, "resolve_kicad_cli", lambda: "kicad-cli")
    db = make_v2_db(tmp_path / "cdfer.sqlite3")
    base = {"boardPath": str(proj / "demo.kicad_pcb"), "outputDir": str(tmp_path / "out")}

    blocked = fp_mod.fab_package(dict(base, options={"dbPath": str(db)}))
    assert blocked["success"], blocked
    assert any(b.startswith("DRC") for b in blocked["blockers"])
    assert blocked["checks"]["parity"]["ok"] is True  # H1 is mechanical
    assert blocked["checks"]["parity"]["ignoredMechanical"] == ["H1"]
    assert blocked["checks"]["drc"]["accepted"]["byReason"] == {"mechanical footprint": 1}

    res = fp_mod.fab_package(
        dict(
            base,
            options={
                "dbPath": str(db),
                "crossBoardNets": [["J701", "J801"]],
                "rotationOverrides": {"D1": 180},
            },
        )
    )
    assert res["success"], res
    assert not any(b.startswith("DRC") for b in res["blockers"]), res["blockers"]
    drc_out = res["checks"]["drc"]
    assert drc_out["accepted"]["byReason"] == {"cross-board net": 1, "mechanical footprint": 1}
    assert drc_out["crossBoardNets"] == ["/SDA"]
    assert res["counts"]["lcscConflicts"] == 1 and res["counts"]["standardOnlyLines"] == 1
    warnings = " ".join(res["warnings"])
    assert "C25804" in warnings and "Standard PCBA" in warnings and "both sides" in warnings
    with open(res["files"]["bom"], newline="", encoding="utf-8") as fh:
        bom = list(csv.reader(fh))
    assert len(bom) - 1 == len({r[3] for r in bom[1:]})
    with open(res["files"]["cpl"], newline="", encoding="utf-8") as fh:
        cpl = {r[0]: r for r in csv.reader(fh)}
    assert cpl["U1"][4] == "90.000000" and cpl["D1"][4] == "180.000000"
    assert res["rotationVerify"] and res["rotationOverrides"] == {"D1": 180.0}
    # Settings were saved: a run without options still accepts the ribbon nets.
    again = fp_mod.fab_package(dict(base, options={"dbPath": str(db)}))
    assert not any(b.startswith("DRC") for b in again["blockers"])
    assert again["rotationOverrides"] == {"D1": 180.0}
