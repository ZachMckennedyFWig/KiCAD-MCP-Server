"""Expectation files for assert_connectivity, compact pin lists, and the sync summary helpers."""

import json
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent / "python"))
sys.path.insert(0, str(Path(__file__).parent))

import _connectivity_fixtures as fx  # noqa: E402
from commands import symbol_pins  # noqa: E402
from commands.schematic_connectivity import (  # noqa: E402
    assert_connectivity,
    load_expectations_file,
)
from commands.symbol_pins import SymbolPinCommands, compact_pins  # noqa: E402
from commands.sync_summary import (  # noqa: E402
    board_only_reason,
    pad_change_groups,
    pad_is_unnamed,
    sample,
    summarize_sync_lists,
)
from utils.kicad_cli import resolve_kicad_cli  # noqa: E402

needs_cli = pytest.mark.skipif(resolve_kicad_cli() is None, reason="kicad-cli not installed")


# --------------------------------------------------------------------------- expectationsFile


@pytest.mark.unit
class TestExpectationsFile:
    def test_json_map_list_and_wrapped(self, tmp_path):
        a = tmp_path / "a.json"
        a.write_text(json.dumps({"U1": {"1": "+3V3", "2": None}}))
        assert load_expectations_file(a) == {"U1": {"1": "+3V3", "2": None}}
        b = tmp_path / "b.json"
        b.write_text(json.dumps({"expectations": [{"ref": "R1", "pin": 2, "net": "GND"}]}))
        assert load_expectations_file(b) == {"R1": {"2": "GND"}}

    def test_csv_forms(self, tmp_path):
        c = tmp_path / "pins.csv"
        c.write_text("ref,pin,net\n# comment\nU1,1,+3V3\nU1,2,NC\nR1,1,\n")
        assert load_expectations_file(c) == {"U1": {"1": "+3V3", "2": "NC"}, "R1": {"1": ""}}
        d = tmp_path / "pins2.csv"
        d.write_text("U7.PA0,BTN1\nJ1:S1,GND\n")
        assert load_expectations_file(d) == {"U7": {"PA0": "BTN1"}, "J1": {"S1": "GND"}}
        t = tmp_path / "pins.tsv"
        t.write_text("U1\t5\tVDD\n")
        assert load_expectations_file(t) == {"U1": {"5": "VDD"}}
        bad = tmp_path / "bad.csv"
        bad.write_text("justone\n")
        with pytest.raises(ValueError):
            load_expectations_file(bad)

    def test_missing_file_is_reported(self, tmp_path):
        root = fx.write_project(tmp_path, "proj", fx.symbol("test:IC", "U1", "IC", 50.8, 50.8))
        r = assert_connectivity(
            {"schematicPath": str(root), "expectationsFile": str(tmp_path / "none.csv")}
        )
        assert r["success"] is False and "not found" in r["message"]


@needs_cli
def test_expectations_file_runs_and_lists_are_summarized(tmp_path):
    body = (
        fx.symbol("test:IC", "U1", "IC", 50.8, 50.8)
        + fx.label("NETX", 55.88, 50.8)
        + fx.symbol("test:IC", "U5", "IC", 71.12, 50.8)
        + fx.label("NETX", 66.04, 50.8, angle=180)
    )
    root = fx.write_project(tmp_path, "proj", body)
    f = tmp_path / "exp.csv"
    f.write_text("U1,2,NETX\nU5,1,NETX\nU1,1,WRONG\nU5,2,WRONG2\n")
    r = assert_connectivity({"schematicPath": str(root), "expectationsFile": str(f), "limit": 1})
    assert r["success"] and r["checkedPins"] == 4 and r["passed"] is False
    assert r["mismatchesCount"] == 2 and len(r["mismatches"]) == 1 and r["mismatchesTruncated"]


# --------------------------------------------------------------------------- compact pins

_MCU = """
(symbol "MCU"
  (symbol "MCU_1_1"
    (pin bidirectional line (at -5.08 0 0) (name "PA0") (number "10"))
    (pin bidirectional line (at -5.08 2.54 0) (name "PA1") (number "2"))
    (pin power_in line (at 0 5.08 270) (name "VDD") (number "1"))
    (pin passive line (at 0 -5.08 90) (name "~") (number "A3"))
  )
)
"""


def _loader(block):
    loader = MagicMock()
    loader.extract_symbol_from_library.side_effect = lambda lib, name: (
        block if name != "Nope" else None
    )
    return loader


@pytest.mark.unit
class TestCompactPins:
    def test_natural_order_and_unnamed(self):
        pins = [
            {"number": "10", "name": "PA0", "type": "bidirectional"},
            {"number": "2", "name": "PA1", "type": "bidirectional"},
            {"number": "A3", "name": "~", "type": "passive"},
            {"number": "1", "name": "VDD", "type": "power_in"},
        ]
        assert compact_pins(pins) == "1:VDD 2:PA1 10:PA0 A3"
        assert compact_pins(pins[3:], with_types=True) == "1:VDD/power_in"

    def test_list_symbol_pins_many(self, monkeypatch):
        monkeypatch.setattr(symbol_pins, "DynamicSymbolLoader", lambda **kw: _loader(_MCU))
        r = SymbolPinCommands().list_symbol_pins({"symbols": ["X:MCU", "X:Nope", "bad"]})
        assert r["format"] == "compact"
        assert r["symbols"]["X:MCU"] == {"pin_count": 4, "compact": "1:VDD 2:PA1 10:PA0 A3"}
        assert set(r["errors"]) == {"X:Nope", "bad"}
        full = SymbolPinCommands().list_symbol_pins({"symbols": ["X:MCU"], "format": "full"})
        assert len(full["symbols"]["X:MCU"]["pins"]) == 4

    def test_single_symbol_keeps_pins_unless_compact(self, monkeypatch):
        monkeypatch.setattr(symbol_pins, "DynamicSymbolLoader", lambda **kw: _loader(_MCU))
        one = SymbolPinCommands().list_symbol_pins({"symbol": "X:MCU"})
        assert one["pins"] and one["compact"].startswith("1:VDD")
        small = SymbolPinCommands().list_symbol_pins({"symbol": "X:MCU", "format": "compact"})
        assert "pins" not in small

    def test_batch_compact_format(self, monkeypatch):
        monkeypatch.setattr(symbol_pins, "DynamicSymbolLoader", lambda **kw: _loader(_MCU))
        r = SymbolPinCommands().batch_list_symbol_pins(
            {"symbols": ["X:MCU"], "format": "compact", "withTypes": True}
        )
        entry = r["symbols"]["X:MCU"]
        assert "pins" not in entry and entry["body_bbox"]
        assert entry["compact"].split()[0] == "1:VDD/power_in"


# --------------------------------------------------------------------------- sync summary


class _Pad:
    def __init__(self, number, attr=0, copper=True):
        self.number, self.attr, self.copper = number, attr, copper

    def GetNumber(self):
        return self.number

    def GetAttribute(self):
        return self.attr

    def GetLayerSet(self):
        return SimpleNamespace(CuStack=lambda: [0] if self.copper else [])


@pytest.mark.unit
class TestSyncSummary:
    def test_unnamed_pads(self):
        pcb = SimpleNamespace(PAD_ATTRIB_NPTH=3)
        assert pad_is_unnamed(_Pad(""), pcb)
        assert pad_is_unnamed(_Pad("5", attr=3), pcb)
        assert pad_is_unnamed(_Pad("5", copper=False), pcb)
        assert not pad_is_unnamed(_Pad("MP"), pcb)

    def test_lists_are_cut_with_counts(self):
        result = {}
        summarize_sync_lists(result, {"a": list(range(25)), "b": []}, 10)
        assert result["a"] == list(range(10)) and result["a_count"] == 25
        assert result["b_count"] == 0 and result["truncated"] == ["a"]
        full = {}
        summarize_sync_lists(full, {"a": list(range(25))}, None)
        assert len(full["a"]) == 25 and "truncated" not in full
        assert sample(["x", "y", "z"], 2) == "x, y, ... (1 more)"

    def test_pad_change_groups(self):
        changes = [("R1", "1", "", "GND"), ("R2", "1", "", "GND"), ("R3", "2", "A", "")]
        assert pad_change_groups(changes) == {"GND": 2, "(no net)": 1}

    def test_board_only_reason_needs_a_symbol_link(self):
        pcb = SimpleNamespace(FP_BOARD_ONLY=8, FP_EXCLUDE_FROM_BOM=4)

        def fp(attrs=0, path="/a/b", nets=(1,)):
            return SimpleNamespace(
                GetAttributes=lambda: attrs,
                GetPath=lambda: SimpleNamespace(AsString=lambda: path),
                Pads=lambda: [SimpleNamespace(GetNetCode=lambda n=n: n) for n in nets],
            )

        assert board_only_reason(fp(attrs=8), pcb) == "board-only attribute"
        assert "BOM" in board_only_reason(fp(attrs=4, path=""), pcb)
        assert "no symbol link" in board_only_reason(fp(path=""), pcb)
        # MCP_ISSUES #54: a symbol path whose symbol is gone is not board-only, even when
        # its pads just lost their nets or it is excluded from the BOM.
        assert board_only_reason(fp(nets=(0, 0)), pcb) is None
        assert board_only_reason(fp(attrs=4), pcb) is None
        assert board_only_reason(fp(), pcb) is None
