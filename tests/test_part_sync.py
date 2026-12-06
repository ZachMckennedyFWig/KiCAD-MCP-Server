"""pin_map (MCP_ISSUES #126), check_variant and swap_part (wishlist #24, MCP_ISSUES #139)."""

import json
import os
import shutil
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent / "python"))
sys.path.insert(0, str(Path(__file__).parent))

from commands import easyeda_import as ee  # noqa: E402
from commands import part_sync as ps  # noqa: E402
from utils.kicad_netlist import Netlist  # noqa: E402

FIXTURES = Path(__file__).parent / "fixtures" / "easyeda"


def _netlist():
    nl = Netlist()
    nl.components = [
        {
            "reference": "U9",
            "value": "IS31FL3733",
            "footprint": "Package_DFN_QFN:QFN-48",
            "path": "/a/u9",
            "fields": {"LCSC": "C506251"},
        }
    ]
    for pin, name, ptype, net in (
        ("1", "CS1", "output", "/LED_CS1"),
        ("2", "SW1", "output", "/LED_SW1"),
        ("3", "GND", "power_in", "GND"),
    ):
        nl.pad_nets[("U9", pin)] = net
        nl.pad_pins[("U9", pin)] = (name, ptype)
    return nl


class _Pad:
    def __init__(self, num, net, fn=""):
        self.num, self.net, self.fn = num, net, fn

    def GetNumber(self):
        return self.num

    def GetNetname(self):
        return self.net

    def GetPinFunction(self):
        return self.fn


class _Board:
    def __init__(self, path, pads):
        self.path, self.pads = path, pads

    def GetFileName(self):
        return self.path

    def FindFootprintByReference(self, ref):
        return SimpleNamespace(Pads=lambda: self.pads) if ref == "U9" else None


@pytest.fixture
def project(tmp_path, monkeypatch):
    sch = tmp_path / "p.kicad_sch"
    sch.write_text("(kicad_sch)")
    monkeypatch.setattr(ps, "project_netlist", lambda s: _netlist())
    return tmp_path


@pytest.mark.unit
def test_pin_map_lists_pins_and_checks_the_board(project):
    pads = [_Pad("1", "/LED_CS1", "CS1"), _Pad("2", "/OTHER"), _Pad("49", "GND")]
    board = _Board(str(project / "p.kicad_pcb"), pads)
    r = ps.pin_map({"reference": "U9"}, lambda: board)
    assert r["success"], r
    assert r["pins"] == {
        "1": ["CS1", "output", "/LED_CS1"],
        "2": ["SW1", "output", "/LED_SW1"],
        "3": ["GND", "power_in", "GND"],
    }
    chk = r["board"]
    assert chk["padsWithoutPin"] == ["49"] and chk["pinsWithoutPad"] == ["3"]
    assert chk["netDiffersCount"] == 1 and chk["padPinNamesStale"] == 1
    only = ps.pin_map({"reference": "U9", "pads": ["2"], "board": False}, lambda: board)
    assert list(only["pins"]) == ["2"] and "board" not in only
    assert ps.pin_map({"reference": "U1"}, lambda: board)["success"] is False


@pytest.mark.unit
def test_compare_pins_reports_missing_and_renamed_pins():
    cur = {"1": ("VDD", "power_in"), "2": ("PA0", "bidirectional"), "3": ("~", "passive")}
    cand = {"1": "VDD", "2": "PA1", "4": "NC"}
    r = ps.compare_pins(cur, cand)
    assert r["same"] is False
    assert r["onlyCurrent"] == ["3"] and r["onlyCandidate"] == ["4"]
    assert r["nameDiffers"] == ["2: PA0 -> PA1"]


@pytest.mark.unit
def test_attribute_differences():
    a = {"Program Memory Size": "2MB", "RAM Size": "1MB", "Package": "LQFP-100"}
    b = {"Program Memory Size": "1MB", "RAM Size": "1MB", "Package": "LQFP-100"}
    assert ps.attribute_differences(a, b) == ["Program Memory Size: 2MB -> 1MB"]


@pytest.mark.unit
def test_derived_boards_follow_kicad_mcp_json_sources(tmp_path):
    design = tmp_path / "main.kicad_pcb"
    design.write_text("(kicad_pcb)")
    split = tmp_path / "build" / "panel" / "main" / "BC_main.kicad_pcb"
    panel = tmp_path / "build" / "panel" / "panel.kicad_pcb"
    other = tmp_path / "other.kicad_pcb"
    for b in (split, panel, other):
        b.parent.mkdir(parents=True, exist_ok=True)
        b.write_text("(kicad_pcb)")
    split.with_name("BC_main.kicad_mcp.json").write_text(
        json.dumps({"splitFrom": {"source": "../../../main.kicad_pcb"}})
    )
    panel.with_name("panel.kicad_mcp.json").write_text(
        json.dumps({"panel": {"sources": [{"path": str(split)}, {"path": str(other)}]}})
    )
    found = ps.derived_boards(design)
    assert [Path(f["board"]).name for f in found] == ["BC_main.kicad_pcb", "panel.kicad_pcb"]


SCH = """(kicad_sch (version 20231120)
  (lib_symbols (symbol "T:R" (property "Reference" "R" (at 0 0 0))))
  (symbol (lib_id "T:R") (at 100 100 0) (unit 1) (uuid "u1")
    (property "Reference" "R2" (at 100 97 0) (effects (font (size 1.27 1.27))))
    (property "Value" "22k" (at 100 103 0) (effects (font (size 1.27 1.27))))
    (property "Footprint" "Resistor_SMD:R_0603_1608Metric" (at 100 100 0) (effects (font (size 1.27 1.27)) hide))
    (instances (project "p" (path "/root" (reference "R2") (unit 1))))
  )
  (symbol (lib_id "T:R") (at 120 100 0) (unit 1) (uuid "u2")
    (property "Reference" "R3" (at 120 97 0) (effects (font (size 1.27 1.27))))
    (property "Value" "22k" (at 120 103 0) (effects (font (size 1.27 1.27))))
    (property "Footprint" "Resistor_SMD:R_0603_1608Metric" (at 120 100 0) (effects (font (size 1.27 1.27)) hide))
    (instances (project "p" (path "/root" (reference "R3") (unit 1))))
  )
)
"""


@pytest.mark.unit
def test_edit_schematic_part_changes_only_that_symbol(tmp_path):
    sheet = tmp_path / "p.kicad_sch"
    sheet.write_text(SCH)
    preview = ps.edit_schematic_part(
        [sheet], "R2", {"value": "47k", "lcsc": "C25819", "footprint": None}, "LCSC", True
    )
    assert preview["files"] == [str(sheet)] and sheet.read_text() == SCH
    ps.edit_schematic_part(
        [sheet], "R2", {"value": "47k", "lcsc": "C25819", "footprint": None}, "LCSC", False
    )
    text = sheet.read_text()
    r2 = next(b for b in text.split("(symbol (lib_id") if '"R2"' in b)
    assert '(property "Value" "47k"' in r2
    assert '(property "LCSC" "C25819"' in r2 and "hide" in r2.split('"LCSC"')[1][:120]
    assert text.count('"22k"') == 1  # R3 untouched
    again = ps.edit_schematic_part(
        [sheet], "R2", {"value": "47k", "lcsc": "C25819", "footprint": None}, "LCSC", False
    )
    assert again["files"] == []  # nothing left to change


@pytest.mark.unit
def test_check_variant_without_catalogue_or_library(project, monkeypatch, tmp_path):
    monkeypatch.setattr(ee, "cache_dir", lambda: tmp_path / "cache")

    def fetch(lcsc, refresh=False):
        data = json.loads((FIXTURES / "C361165.json").read_text(encoding="utf-8"))
        return ee.validate_payload(data, lcsc), "fixture"

    monkeypatch.setattr(
        ps,
        "catalogue_parts",
        lambda lcscs, qty, live=True: {
            "parts": {
                "C361165": {"stock": 1200, "unitPrice": 0.5, "attributes": {"Type": "Encoder"}},
                "C506251": {"stock": 0, "attributes": {"Type": "LED driver"}},
            },
            "stockSource": "cache",
            "cacheDate": "2026-11-08",
        },
    )
    board = _Board(str(project / "p.kicad_pcb"), [])
    r = ps.check_variant({"reference": "U9", "newLcsc": "C361165"}, lambda: board, fetch=fetch)
    assert r["success"], r
    assert r["current"]["lcsc"] == "C506251" and r["candidate"]["stock"] == 1200
    assert r["pins"]["same"] is False  # an encoder is not an LED driver
    assert r["attributeDifferences"] == ["Type: LED driver -> Encoder"]
    assert any("2026-11-08" in w for w in r["warnings"])
    assert "footprint" in r  # imported into a scratch library; QFN-48 not in a library here


# --------------------------------------------------------------------------- #
# Real KiCad: swap_part across schematic, design board and a derived panel
# --------------------------------------------------------------------------- #


@pytest.mark.integration
@pytest.mark.real_pcbnew
def test_swap_part_updates_schematic_design_and_derived_boards(tmp_path, monkeypatch):
    if os.environ.get("KICAD_USE_REAL_PCBNEW") != "1" or not shutil.which("kicad-cli"):
        pytest.skip("needs KICAD_USE_REAL_PCBNEW=1 and kicad-cli")
    monkeypatch.setenv("KICAD_SKIP_SYMBOL_WARMUP", "1")
    import pcbnew
    from test_sync_kicad_netlist import _project, _sync

    board_path = _project(tmp_path / "p")
    assert _sync(board_path)["success"]
    panel_dir = board_path.parent / "build" / "panel"
    panel_dir.mkdir(parents=True)
    panel = panel_dir / "panel.kicad_pcb"
    shutil.copy(board_path, panel)
    (panel_dir / "panel.kicad_mcp.json").write_text(
        json.dumps({"panelSources": [{"board": "../../p.kicad_pcb"}]})
    )
    ps._NETLIST_CACHE.clear()
    loaded = pcbnew.LoadBoard(str(board_path))
    provider = lambda: loaded  # noqa: E731
    params = {
        "reference": "R2",
        "value": "47k",
        "lcsc": "c25819",
        "footprint": "Resistor_SMD:R_0805_2012Metric",
    }
    before = panel.read_bytes()
    preview = ps.swap_part(dict(params, dryRun=True), provider)
    assert preview["success"], preview
    assert panel.read_bytes() == before
    assert loaded.FindFootprintByReference("R2").GetValue() == "22k"
    assert [b["role"] for b in preview["boards"]] == ["design", "derived"]

    r = ps.swap_part(params, provider)
    assert r["success"], r
    assert r["schematic"]["files"] and r["schematic"]["units"] == 1
    sub = (board_path.parent / "sub.kicad_sch").read_text()
    assert '(property "Value" "47k"' in sub and '"C25819"' in sub
    assert "R_0805_2012Metric" in sub
    design_fp = loaded.FindFootprintByReference("R2")
    assert design_fp.GetValue() == "47k" and design_fp.GetFieldText("LCSC") == "C25819"
    assert "R_0805" in design_fp.GetFPIDAsString()
    assert design_fp.FindPadByNumber("1").GetNetname() == "/CANH"
    pfp = pcbnew.LoadBoard(str(panel)).FindFootprintByReference("R2")
    assert pfp.GetValue() == "47k" and "R_0805" in pfp.GetFPIDAsString()
    assert any("fab_package for panel.kicad_pcb" in x for x in r["needsRebuild"])
    # the sync now agrees with the schematic: nothing to change on the design board
    pcbnew.SaveBoard(str(board_path), loaded)
    again = _sync(board_path, dryRun=True)
    assert again["footprint_changes_pending"] == [] and again["footprints_updated"] == []
