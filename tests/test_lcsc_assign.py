"""assign_lcsc / suggest_divider against a tiny catalog and a one-sheet schematic.

The catalog uses the downloader's source-cache layout (``jlc_components`` with
``attributes`` JSON). Nets come from a patched ``load_part_nets`` so no test
needs kicad-cli.
"""

from __future__ import annotations

import json
import sqlite3
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "python"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from _bom_fixtures import ROOT_UUID, symbol  # noqa: E402
from commands import lcsc_assign as la  # noqa: E402
from commands.bom_tools import collect_parts  # noqa: E402

from utils import net_voltage as nv  # noqa: E402

pytestmark = pytest.mark.unit

RES = la.RES_SUB
MLCC = la.MLCC_SUB


def _p(price: float) -> str:
    return f"1-:{price}"


# lcsc, subcategory, package, lib, preferred, stock, price, mfr, attrs
CATALOG = [
    (
        25804,
        RES,
        "0603",
        "base",
        0,
        900_000,
        _p(0.002),
        "R10K",
        {"Resistance": "10kΩ", "Tolerance": "±1%"},
    ),
    (
        99001,
        RES,
        "0603",
        "expand",
        0,
        9_000_000,
        _p(0.001),
        "R10KX",
        {"Resistance": "10kΩ", "Tolerance": "±0.1%"},
    ),
    (
        25900,
        RES,
        "0402",
        "base",
        0,
        500_000,
        _p(0.001),
        "R4K7",
        {"Resistance": "4.7kΩ", "Tolerance": "±1%"},
    ),
    (
        25744,
        RES,
        "0402",
        "base",
        0,
        500_000,
        _p(0.001),
        "R10K2",
        {"Resistance": "10kΩ", "Tolerance": "±1%"},
    ),
    (
        25752,
        RES,
        "0402",
        "base",
        0,
        500_000,
        _p(0.001),
        "R12K",
        {"Resistance": "12kΩ", "Tolerance": "±1%"},
    ),
    (
        25779,
        RES,
        "0402",
        "base",
        0,
        500_000,
        _p(0.001),
        "R33K",
        {"Resistance": "33kΩ", "Tolerance": "±1%"},
    ),
    (
        25741,
        RES,
        "0402",
        "base",
        0,
        500_000,
        _p(0.001),
        "R100K",
        {"Resistance": "100kΩ", "Tolerance": "±1%"},
    ),
    (
        25768,
        RES,
        "0402",
        "base",
        0,
        500_000,
        _p(0.001),
        "R22K",
        {"Resistance": "22kΩ", "Tolerance": "±1%"},
    ),
    (
        17168,
        RES,
        "0402",
        "base",
        0,
        500_000,
        _p(0.001),
        "R0",
        {"Resistance": "0Ω", "Tolerance": "±1%"},
    ),
    (
        93946,
        RES,
        "0402",
        "expand",
        0,
        50_000,
        _p(0.001),
        "R130K",
        {"Resistance": "130kΩ", "Tolerance": "±1%"},
    ),
    (
        1525,
        MLCC,
        "0402",
        "base",
        0,
        2_000_000,
        _p(0.0043),
        "C100N16",
        {"Capacitance": "100nF", "Voltage Rating": "16V", "Temperature Coefficient": "X7R"},
    ),
    (
        99100,
        MLCC,
        "0402",
        "expand",
        0,
        9_000_000,
        _p(0.001),
        "C100N50",
        {"Capacitance": "100nF", "Voltage Rating": "50V", "Temperature Coefficient": "X7R"},
    ),
    (
        99101,
        MLCC,
        "0402",
        "expand",
        1,
        100_000,
        _p(0.002),
        "C100N25",
        {"Capacitance": "100nF", "Voltage Rating": "25V", "Temperature Coefficient": "X7R"},
    ),
    (
        15850,
        MLCC,
        "0805",
        "base",
        0,
        3_000_000,
        _p(0.05),
        "C10U25",
        {"Capacitance": "10uF", "Voltage Rating": "25V", "Temperature Coefficient": "X5R"},
    ),
    (
        15851,
        MLCC,
        "0805",
        "base",
        0,
        9_000_000,
        _p(0.03),
        "C10U10",
        {"Capacitance": "10uF", "Voltage Rating": "10V", "Temperature Coefficient": "X5R"},
    ),
    (
        1546,
        MLCC,
        "0402",
        "base",
        0,
        100_000,
        _p(0.002),
        "C100P",
        {"Capacitance": "100pF", "Voltage Rating": "50V", "Temperature Coefficient": "C0G"},
    ),
    (
        99102,
        MLCC,
        "0402",
        "base",
        0,
        9_000_000,
        _p(0.001),
        "C100PX",
        {"Capacitance": "100pF", "Voltage Rating": "50V", "Temperature Coefficient": "X7R"},
    ),
    (
        15849,
        MLCC,
        "0603",
        "base",
        0,
        9_000_000,
        _p(0.003),
        "C1U",
        {"Capacitance": "1uF", "Voltage Rating": "16V", "Temperature Coefficient": "X7R"},
    ),
    (
        99103,
        MLCC,
        "0603",
        "expand",
        0,
        10_000,
        _p(0.05),
        "C1UC0G",
        {"Capacitance": "1uF", "Voltage Rating": "25V", "Temperature Coefficient": "C0G"},
    ),
    (
        1002,
        la.FERRITE_SUB,
        "0603",
        "base",
        0,
        700_000,
        _p(0.002),
        "FB600",
        {"Impedance @ Frequency": "600Ω@100MHz", "Current Rating": "200mA"},
    ),
    (
        108301,
        la.FERRITE_SUB,
        "0603",
        "expand",
        0,
        1_000_000,
        _p(0.004),
        "FB600A",
        {"Impedance @ Frequency": "600Ω@100MHz", "Current Rating": "1A"},
    ),
    (
        14709,
        la.FERRITE_SUB,
        "0603",
        "base",
        0,
        1_000_000,
        _p(0.004),
        "FB120",
        {"Impedance @ Frequency": "120Ω@100MHz", "Current Rating": "2A"},
    ),
    (
        2286,
        la.LED_SUB,
        "0603",
        "base",
        0,
        7_000_000,
        _p(0.005),
        "LEDR",
        {"Illumination Color": "Red"},
    ),
    (
        72043,
        la.LED_SUB,
        "0603",
        "base",
        0,
        3_000_000,
        _p(0.005),
        "LEDG",
        {"Illumination Color": "Emerald Green"},
    ),
    (
        72044,
        la.LED_SUB,
        "0603",
        "base",
        0,
        9_000_000,
        _p(0.005),
        "LEDRG",
        {"Illumination Color": "Red/Green"},
    ),
    (
        2480,
        "Schottky Diodes",
        "SMA(DO-214AC)",
        "base",
        0,
        1_000_000,
        _p(0.02),
        "SS14",
        {"Voltage - DC Reverse(Vr)": "40V"},
    ),
    (
        2481,
        "Schottky Diodes",
        "SMA(DO-214AC)",
        "base",
        0,
        9_000_000,
        _p(0.02),
        "SS14F",
        {"Voltage - DC Reverse(Vr)": "40V"},
    ),
    (
        8056,
        "Zener Diodes",
        "SOD-123",
        "expand",
        0,
        400_000,
        _p(0.01),
        "BZT52C5V1",
        {"Zener Voltage(Nom)": "5.1V"},
    ),
]


def make_catalog(path: Path) -> Path:
    conn = sqlite3.connect(path)
    conn.execute(
        "CREATE TABLE jlc_components (lcsc INTEGER PRIMARY KEY, present INTEGER, category TEXT,"
        " subcategory TEXT, mfr TEXT, package TEXT, manufacturer TEXT, library_type TEXT,"
        " preferred INTEGER, description TEXT, datasheet TEXT, stock INTEGER, price TEXT,"
        " attributes TEXT, assembly_process TEXT)"
    )
    for lcsc, sub, pkg, lib, pref, stock, price, mfr, attrs in CATALOG:
        conn.execute(
            "INSERT INTO jlc_components VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (lcsc, 1, "cat", sub, mfr, pkg, "maker", lib, pref, mfr, "", stock, price,
             json.dumps(attrs), "SMT"),
        )  # fmt: skip
    conn.commit()
    conn.close()
    return path


LCSC_FIELD = (
    '\t\t(property "LCSC" "C25804"\n\t\t\t(at 0 0 0)\n\t\t\t(hide yes)\n'
    "\t\t\t(effects\n\t\t\t\t(font\n\t\t\t\t\t(size 1.27 1.27)\n\t\t\t\t)\n\t\t\t)\n\t\t)\n"
)

PARTS = [
    ("Device:R", "R1", "10k", "Resistor_SMD:R_0603_1608Metric", {}),
    ("Device:R", "R2", "4k7", "Resistor_SMD:R_0402_1005Metric", {}),
    ("Device:R", "R3", "10k", "Resistor_SMD:R_0603_1608Metric", {"extra": LCSC_FIELD}),
    ("Device:R", "R4", "10k", "Resistor_SMD:R_0603_1608Metric", {"flags": {"dnp": True}}),
    ("Device:R", "R5", "1k", "Resistor_SMD:R_0402_1005Metric", {}),
    ("Device:C", "C1", "100nF", "Capacitor_SMD:C_0402_1005Metric", {}),
    ("Device:C", "C2", "100n", "Capacitor_SMD:C_0402_1005Metric", {}),
    ("Device:C", "C3", "100p", "Capacitor_SMD:C_0402_1005Metric", {}),
    ("Device:C", "C4", "1u", "Capacitor_SMD:C_0603_1608Metric", {}),
    ("Device:C", "C5", "10uF 25V", "Capacitor_SMD:C_0805_2012Metric", {}),
    ("Device:C_Polarized", "C6", "100u", "Capacitor_SMD:CP_Elec_6.3x5.4", {}),
    ("Device:C", "C7", "1u", "Capacitor_SMD:C_0603_1608Metric", {}),
    ("Device:FerriteBead_Small", "FB1", "600R@100MHz", "Inductor_SMD:L_0603_1608Metric", {}),
    ("Device:LED", "D1", "Red", "LED_SMD:LED_0603_1608Metric", {}),
    ("Device:LED", "D5", "LED_Green", "LED_SMD:LED_0603_1608Metric", {}),
    ("Device:D_Schottky", "D2", "SS14", "Diode_SMD:D_SMA", {}),
    ("Device:D_Zener", "D3", "5V1", "Diode_SMD:D_SOD-123", {}),
    ("Device:LED", "D4", "LED", "LED_SMD:LED_0603_1608Metric", {}),
    ("MCU_ST:STM32F103C8Tx", "U1", "STM32F103C8Tx", "Package_QFP:LQFP-48_7x7mm_P0.5mm", {}),
]

NETS = {
    "R1": {"+3V3", "SIG"},
    "C1": {"+12V", "GND"},
    "C2": {"/power/+3V3", "GND"},
    "C3": {"XTAL_IN", "GND"},
    "C4": {"/audio/AUDIO_L", "/audio/AUDIO_L_C"},
    "C5": {"+5V", "GND"},
    "C7": {"+5VA", "GND"},
}


def make_schematic(tmp_path: Path) -> Path:
    root = tmp_path / "proj.kicad_sch"
    (tmp_path / "proj.kicad_pro").write_text("{}", encoding="utf-8")
    body = "".join(
        symbol(lib, ref, val, fp, 10 + 5 * i, f"u{i}", path=f"/{ROOT_UUID}", **kw)
        for i, (lib, ref, val, fp, kw) in enumerate(PARTS)
    )
    root.write_text(
        '(kicad_sch\n\t(version 20250114)\n\t(generator "eeschema")\n'
        f'\t(uuid "{ROOT_UUID}")\n\t(paper "A4")\n\t(lib_symbols\n\t)\n' + body + ")\n",
        encoding="utf-8",
    )
    return root


@pytest.fixture
def env(tmp_path, monkeypatch):
    db = make_catalog(tmp_path / "cat.sqlite3")
    sch = make_schematic(tmp_path)
    monkeypatch.setattr(la, "load_part_nets", lambda root: (NETS, None))
    return {"db": str(db), "sch": str(sch)}


def run(env, **kw):
    params = {"schematicPath": env["sch"], "dbPath": env["db"], "detail": "full"}
    params.update(kw)
    return la.assign_lcsc(params)


def picks(result):
    return {a["ref"]: a["lcsc"] for a in result["assignments"]}


def reasons(result):
    return {u["ref"]: u["reason"] for u in result["unresolved"]}


# --------------------------------------------------------------------------- #
# net voltages
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    "net,volts",
    [
        ("+3V3", 3.3),
        ("/power/+3V3", 3.3),
        ("+3V3A_MCU", 3.3),
        ("+5V", 5.0),
        ("+5VA_F", 5.0),
        ("VCC_3V3", 3.3),
        ("+12V_IN", 12.0),
        ("+3.3V", 3.3),
        ("-5V", -5.0),
        ("5V0", 5.0),
        ("+1V8", 1.8),
        ("VBUS", 5.0),
        ("VBUS_MAIN", 5.0),
        ("VBAT", 4.2),
        ("GND", 0.0),
        ("AGND", 0.0),
        ("GNDA", 0.0),
        ("/sub/GND", 0.0),
        ("SDA", None),
        ("+VA", None),
        ("LSW9", None),
        ("unconnected-(R1-Pad1)", None),
    ],
)
def test_net_voltage_parsing(net, volts):
    assert nv.net_voltage(net) == volts


def test_net_voltage_overrides_and_span():
    assert nv.net_voltage("VBUS", {"VBUS": 20}) == 20
    assert nv.net_voltage("/p/CHG_SW", {"CHG_*": 14}) == 14
    span = nv.max_voltage_across(["+5V", "-5V"])
    assert span["volts"] == 10
    span = nv.max_voltage_across(["SIG", "GND"], unknown_voltage=5.0)
    assert span["volts"] == 5 and span["unknown"] == ["SIG"]
    assert nv.max_voltage_across(["SIG"])["volts"] is None


# --------------------------------------------------------------------------- #
# assign_lcsc
# --------------------------------------------------------------------------- #


def test_dry_run_picks(env):
    r = run(env, audioNets=["AUDIO*"])
    assert r["success"], r
    assert r["dryRun"] is True and "written" not in r
    got = picks(r)
    assert got["R1"] == "C25804"  # Basic beats the higher-stock extended part
    assert got["R2"] == "C25900"
    assert got["C1"] == "C99101"  # +12V x1.5 = 18 V: the 16 V Basic is too low
    assert got["C2"] == "C1525"  # 3.3 V rail: 10 V floor, Basic 16 V
    assert got["C3"] == "C1546"  # <= 1 nF: C0G forced over the X7R with more stock
    assert got["C4"] == "C99103"  # audio signal net: C0G
    assert got["C5"] == "C15850"  # "25V" in the value is a floor
    assert got["C7"] == "C15849"  # +5VA is a rail, not an audio signal
    assert got["FB1"] == "C108301"  # 600 ohm, >= 0.5 A
    assert got["D1"] == "C2286"
    assert got["D5"] == "C72043"  # "Emerald Green", never the bi-colour part
    assert got["D2"] == "C2480"  # exact MPN over "SS14F"
    assert got["D3"] == "C8056"  # zener by voltage
    why = reasons(r)
    assert set(why) == {"R5", "C6", "D4"}
    assert "polarized" in why["C6"] and "colour" in why["D4"] and "no match" in why["R5"]
    counts = r["counts"]
    assert counts["skipped"]["hasLcsc"] == 1 and counts["skipped"]["dnp"] == 1
    assert counts["skipped"]["notGeneric"] == 1
    assert counts["assigned"] == 13 and counts["unresolved"] == 3
    assert counts["extended"] == 3 and counts["preferred"] == 1
    assert counts["estimatedLoadingFee"] == 9.0
    assert r["byCategory"]["capacitor"]["assigned"] == 6
    notes = {a["ref"]: a.get("notes", []) for a in r["assignments"]}
    assert "C0G (audio net)" in notes["C4"] and "C0G (small cap)" in notes["C3"]


def test_summary_first_reply_is_small(env):
    r = la.assign_lcsc({"schematicPath": env["sch"], "dbPath": env["db"]})
    assert r["assignmentsCount"] == 13 and len(r["assignments"]) == 10
    assert r["assignmentsTruncated"] is True
    assert len(json.dumps(r)) < 6000


def test_unresolved_reports_closest_part(env):
    r = run(env, refs=["C1"], minCapVoltage=100)
    (item,) = r["unresolved"]
    assert "≥100V" in item["reason"] and item["closest"].startswith("C")


def test_strategy_cheapest_and_preferred(env):
    assert picks(run(env, refs=["C2"], strategy="cheapest"))["C2"] == "C99101"
    assert picks(run(env, refs=["C2"], strategy="preferred"))["C2"] == "C1525"
    bad = run(env, strategy="random")
    assert bad["success"] is False


def test_options_change_picks(env):
    # Without the voltage from the nets the 12 V cap takes the Basic 16 V part.
    assert picks(run(env, refs=["C1"], vMinFromNets=False))["C1"] == "C1525"
    # netVoltages overrides the name.
    assert picks(run(env, refs=["C2"], netVoltages={"+3V3": 15}))["C2"] == "C99101"
    # No C0G rule: the X7R part with more stock wins.
    assert picks(run(env, refs=["C3"], c0gBelowPf=10))["C3"] == "C99102"
    # Ferrite current from the parameter.
    assert picks(run(env, refs=["FB1"], ferriteMinCurrentA=0.1))["FB1"] == "C1002"
    # overwrite re-picks parts that have an LCSC number.
    assert picks(run(env, refs=["R3"], overwrite=True))["R3"] == "C25804"
    assert picks(run(env, refs=["R4"], includeDnp=True))["R4"] == "C25804"


def test_write_sets_lcsc_field_and_is_idempotent(env):
    r = run(env, dryRun=False, audioNets=["AUDIO*"])
    assert r["success"], r
    assert r["written"]["changedParts"] == 13
    parts = {p["ref"]: p for p in collect_parts(Path(env["sch"]))}
    assert parts["C1"]["lcsc"] == "C99101" and parts["D2"]["lcsc"] == "C2480"
    assert parts["R3"]["lcsc"] == "C25804"  # untouched
    again = run(env, dryRun=False)
    assert again["counts"]["assigned"] == 0
    assert again["counts"]["skipped"]["hasLcsc"] == 14


def test_write_none_never_writes(env):
    before = Path(env["sch"]).read_text(encoding="utf-8")
    r = run(env, dryRun=False, write="none")
    assert r["success"] and "written" not in r
    assert Path(env["sch"]).read_text(encoding="utf-8") == before


def test_missing_nets_and_catalog(env, monkeypatch, tmp_path):
    monkeypatch.setattr(la, "load_part_nets", lambda root: (None, "kicad-cli not found"))
    r = run(env, refs=["C1"])
    assert r["warnings"] == ["kicad-cli not found"]
    assert picks(r)["C1"] == "C1525"  # default 5 V signal assumption -> 10 V floor
    missing = run(env, dbPath=str(tmp_path / "none.sqlite3"))
    assert missing["success"] is False and "not found" in missing["message"]
    assert la.assign_lcsc({})["success"] is False


@pytest.mark.parametrize(
    "fp,pkg",
    [
        ("Resistor_SMD:R_0402_1005Metric", "0402"),
        ("Resistor_SMD:R_0201_0603Metric", "0201"),
        ("Capacitor_SMD:C_1206_3216Metric_Pad1.33x1.80mm_HandSolder", "1206"),
        ("LED_SMD:LED_0805_2012Metric", "0805"),
        ("Capacitor_SMD:CP_Elec_6.3x5.4", None),
    ],
)
def test_chip_package(fp, pkg):
    assert la.chip_package(fp) == pkg


def test_diode_package_families():
    assert la.diode_package("Diode_SMD:D_SOD-123F")[0] == "SOD-123F"
    assert la.diode_package("Diode_SMD:D_SOD-123")[0] == "SOD-123"
    label, fam = la.diode_package("Diode_SMD:D_SMA")
    assert label == "SMA" and fam.match("DO-214AC(SMA)") and not fam.match("SMAF")
    assert la.diode_package("Package_TO_SOT_SMD:SOT-23")[0] == "SOT-23"
    assert la.diode_package("Package_TO_SOT_SMD:SOT-23-5") is None


# --------------------------------------------------------------------------- #
# suggest_divider
# --------------------------------------------------------------------------- #


def test_divider_from_catalog_feedback(env):
    r = la.suggest_divider(
        {"vout": 3.3, "vref": 0.6, "dbPath": env["db"], "tolerance": "1%", "maxResults": 3}
    )
    assert r["success"], r
    best = r["suggestions"][0]
    assert (best["rTop"], best["rBottom"]) == ("100k", "22k")
    assert best["lcscTop"] == "C25741" and best["lcscBottom"] == "C25768"
    assert best["vout"] == pytest.approx(3.327, abs=1e-3)
    lo, hi = best["voutRange"]
    assert lo < best["vout"] < hi
    assert r["source"]["values"] == 6  # Basic 0402, 0 ohm excluded, 130k extended


def test_divider_exact_and_e_series(env):
    r = la.suggest_divider({"vout": 4.5, "vref": 1.2, "dbPath": env["db"]})
    assert (r["suggestions"][0]["rTop"], r["suggestions"][0]["rBottom"]) == ("33k", "12k")
    assert r["suggestions"][0]["errorPct"] == 0
    r = la.suggest_divider({"ratio": 0.5, "series": "E24", "rTotalRange": ["10k", "100k"]})
    best = r["suggestions"][0]
    assert best["rTop"] == best["rBottom"] and best["errorPct"] == 0
    assert "ratioRange" in best and "lcscTop" not in best
    r = la.suggest_divider({"vin": 12, "vout": 3.0, "series": "E96", "maxResults": 1})
    assert abs(r["suggestions"][0]["errorPct"]) < 0.5
    assert r["suggestions"][0]["currentUa"] > 0


def test_divider_basic_only_off_and_errors(env):
    r = la.suggest_divider({"ratio": 12 / 142, "dbPath": env["db"], "basicOnly": False})
    assert r["suggestions"][0]["rTop"] == "130k"
    assert la.suggest_divider({"vout": 1, "vref": 2})["success"] is False
    assert la.suggest_divider({"ratio": 1.5})["success"] is False
    assert la.suggest_divider({})["success"] is False
    none = la.suggest_divider({"ratio": 0.5, "dbPath": env["db"], "package": "2512"})
    assert none["success"] is False
    narrow = la.suggest_divider({"ratio": 0.5, "series": "E6", "rTotalRange": [1, 1.5]})
    assert narrow["success"] is False
    assert len(la.series_values("E96", 1.0, 9.99)) == 96


def test_bad_numeric_parameter(env):
    r = run(env, minCapVoltage="lots")
    assert r["success"] is False and "bad parameter" in r["message"]
