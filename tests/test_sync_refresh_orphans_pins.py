"""sync_schematic_to_board: refreshFootprints (MCP_ISSUES #79), orphans (#82), pin names (#126).

Unit tests run on doubles; the real-KiCad tests (``KICAD_USE_REAL_PCBNEW=1`` and kicad-cli on
PATH) reuse the two-sheet project of ``test_sync_kicad_netlist``.
"""

import os
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent / "python"))
sys.path.insert(0, str(Path(__file__).parent))

BOARD_ONLY = 1 << 3


# --------------------------------------------------------------------------- #
# Unit: orphan classification and the deleteOrphans switch
# --------------------------------------------------------------------------- #


class _Fp:
    def __init__(self, ref, path="", attrs=0, locked=False):
        self.ref, self.path, self.attrs, self.locked = ref, path, attrs, locked

    def GetReference(self):
        return self.ref

    def GetPath(self):
        return SimpleNamespace(AsString=lambda: self.path)

    def GetAttributes(self):
        return self.attrs

    def IsLocked(self):
        return self.locked

    def GetFPIDAsString(self):
        return "Lib:FP"

    def IsExcludedFromBOM(self):
        return False


class _Board:
    def __init__(self, fps):
        self.fps = list(fps)

    def GetFootprints(self):
        return self.fps

    def Delete(self, fp):
        self.fps.remove(fp)


COMPONENTS = [{"reference": "R1", "path": "/s/r1"}, {"reference": "SW203", "path": "/s/sw203"}]


def _orphans(fps, delete_param=None, ipc=False):
    from commands.schematic_handlers import SchematicHandlersMixin

    board = _Board(fps)
    warnings = []
    with patch("commands.schematic_handlers.pcbnew", SimpleNamespace(FP_BOARD_ONLY=BOARD_ONLY)):
        out = SchematicHandlersMixin._sync_orphans(
            board, COMPONENTS, delete_param, ipc_pinned=ipc, warnings=warnings
        )
    return out, board, warnings


def _fps():
    return [
        _Fp("R1", "/s/r1"),
        _Fp("SW203", "/s/sw203"),
        _Fp("JP201", "/s/jp201"),  # its symbol was deleted: an orphan
        _Fp("JP202", "/s/jp202", locked=True),  # orphan, locked
        _Fp("H1"),  # mounting hole placed on the board: no symbol link
        _Fp("FID1", "/s/old", attrs=BOARD_ONLY),  # board-only attribute
    ]


@pytest.mark.unit
def test_default_deletes_unlocked_orphans_and_never_board_only_items():
    out, board, warnings = _orphans(_fps())
    assert {o["reference"]: o["action"] for o in out} == {"JP201": "deleted", "JP202": "kept"}
    assert "locked" in next(o["reason"] for o in out if o["reference"] == "JP202")
    assert [fp.ref for fp in board.fps] == ["R1", "SW203", "JP202", "H1", "FID1"]
    assert warnings == []


@pytest.mark.unit
def test_delete_orphans_false_only_reports():
    out, board, _w = _orphans(_fps(), delete_param=False)
    assert {o["action"] for o in out} == {"kept"}
    assert len(board.fps) == 6


@pytest.mark.unit
def test_delete_orphans_true_also_deletes_locked_and_a_list_only_those():
    out, board, _w = _orphans(_fps(), delete_param=True)
    assert {o["action"] for o in out} == {"deleted"}
    out, board, _w = _orphans(_fps(), delete_param=["JP202"])
    assert {o["reference"]: o["action"] for o in out} == {"JP201": "kept", "JP202": "deleted"}


@pytest.mark.unit
def test_default_does_not_delete_while_pinned_to_ipc_or_when_most_parts_look_orphaned():
    out, board, warnings = _orphans(_fps(), ipc=True)
    assert {o["action"] for o in out} == {"kept"} and len(board.fps) == 6
    assert "IPC" in warnings[0]
    many = [_Fp(f"R{i}", f"/other/{i}") for i in range(10)] + [_Fp("R1", "/s/r1")]
    out, board, warnings = _orphans(many)
    assert {o["action"] for o in out} == {"kept"} and len(board.fps) == 11
    assert "wrong" in warnings[0] or "schematic" in warnings[0]


@pytest.mark.unit
def test_netlist_carries_pin_names_and_types():
    from utils.kicad_netlist import parse_netlist

    text = """(export (version "E")
  (components (comp (ref "U1") (value "X") (tstamps "u1")))
  (nets
    (net (code "1") (name "GND") (class "Default")
      (node (ref "U1") (pin "2") (pinfunction "GND") (pintype "power_in")))
    (net (code "2") (name "unconnected-(U1-NC-Pad3)") (class "Default")
      (node (ref "U1") (pin "3") (pinfunction "NC") (pintype "passive+no_connect")))))"""
    nl = parse_netlist(text)
    assert nl.pad_pins[("U1", "2")] == ("GND", "power_in")
    assert nl.pad_pins[("U1", "3")] == ("NC", "passive+no_connect")


@pytest.mark.unit
def test_set_pad_pin_reports_a_change_once():
    from commands.schematic_handlers import SchematicHandlersMixin

    pad = SimpleNamespace(fn="", tp="")
    pad.GetPinFunction = lambda: pad.fn
    pad.GetPinType = lambda: pad.tp
    pad.SetPinFunction = lambda v: setattr(pad, "fn", v)
    pad.SetPinType = lambda v: setattr(pad, "tp", v)
    assert SchematicHandlersMixin._set_pad_pin(pad, "CS1", "output") == 1
    assert (pad.fn, pad.tp) == ("CS1", "output")
    assert SchematicHandlersMixin._set_pad_pin(pad, "CS1", "output") == 0


# --------------------------------------------------------------------------- #
# Real KiCad
# --------------------------------------------------------------------------- #


def _require_kicad():
    import shutil

    if os.environ.get("KICAD_USE_REAL_PCBNEW") != "1" or not shutil.which("kicad-cli"):
        pytest.skip("needs KICAD_USE_REAL_PCBNEW=1 and kicad-cli")


def _remove_symbol(sheet: Path, ref: str) -> None:
    from utils.paren_match import match_paren

    text = sheet.read_text()
    pos = text.find('(property "Reference" "%s"' % ref)
    start = text.rfind("(symbol (lib_id", 0, pos)
    end = match_paren(text, start)
    sheet.write_text(text[:start] + text[end + 1 :])


@pytest.mark.integration
@pytest.mark.real_pcbnew
def test_pads_get_pin_types_and_orphans_are_deleted(tmp_path, monkeypatch):
    _require_kicad()
    monkeypatch.setenv("KICAD_SKIP_SYMBOL_WARMUP", "1")
    import pcbnew
    from test_sync_kicad_netlist import _project, _sync

    board_path = _project(tmp_path / "p")
    first = _sync(board_path)
    assert first["success"], first
    assert first["pad_pin_names_set"] == 4
    assert first["summary"]["pad_pin_names_set"] == 4
    assert "0 " not in first["message"]  # only non-zero counters
    board = pcbnew.LoadBoard(str(board_path))
    types = {
        (fp.GetReference(), p.GetNumber()): p.GetPinType()
        for fp in board.GetFootprints()
        for p in fp.Pads()
    }
    assert types[("R1", "2")] == "passive"
    assert set(types.values()) == {"passive"}
    assert "pad_pin_names_set" not in _sync(board_path, dryRun=True)  # nothing left to set

    # A hand-placed mounting hole (no symbol link) must survive; R2's symbol goes away.
    fp_dir = Path(os.environ.get("KICAD10_FOOTPRINT_DIR", "/usr/share/kicad/footprints"))
    hole = pcbnew.FootprintLoad(str(fp_dir / "MountingHole.pretty"), "MountingHole_2.2mm_M2")
    hole.SetReference("H1")
    board.Add(hole)
    pcbnew.SaveBoard(str(board_path), board)
    _remove_symbol(board_path.parent / "sub.kicad_sch", "R2")

    kept = _sync(board_path, deleteOrphans=False)
    assert [(o["reference"], o["action"]) for o in kept["orphans"]] == [("R2", "kept")]
    assert not any(p.startswith("R2/") for p in kept["unmatched_pads"])  # not pad noise

    r = _sync(board_path)  # default: the orphan goes
    assert r["success"], r
    assert [(o["reference"], o["action"]) for o in r["orphans"]] == [("R2", "deleted")]
    assert "R2" in r["footprints_deleted"]
    refs = {fp.GetReference() for fp in pcbnew.LoadBoard(str(board_path)).GetFootprints()}
    assert refs == {"R1", "H1"}


@pytest.mark.integration
@pytest.mark.real_pcbnew
def test_refresh_footprints_picks_up_a_changed_library_footprint(tmp_path, monkeypatch):
    """A pad changed in the library under the same lib id (MCP_ISSUES #79): refreshFootprints
    replaces exactly the footprints that differ, keeping UUID, place, side, nets and lock."""
    _require_kicad()
    monkeypatch.setenv("KICAD_SKIP_SYMBOL_WARMUP", "1")
    import pcbnew
    from test_sync_kicad_netlist import _project, _sync

    board_path = _project(tmp_path / "p")
    assert _sync(board_path)["success"]
    board = pcbnew.LoadBoard(str(board_path))
    r2 = board.FindFootprintByReference("R2")
    r2.Flip(r2.GetPosition(), False)
    r2.SetOrientationDegrees(90)
    r2.SetLocked(True)
    pcbnew.SaveBoard(str(board_path), board)
    board = pcbnew.LoadBoard(str(board_path))
    before = {
        fp.GetReference(): (fp.m_Uuid.AsString(), fp.GetPosition(), fp.IsFlipped())
        for fp in board.GetFootprints()
    }

    unchanged = _sync(board_path, refreshFootprints=True, dryRun=True)
    assert unchanged["footprints_refreshed"] == []
    assert unchanged["footprints_refresh_unchanged_count"] == 2

    # Project library "Resistor_SMD" overriding the stock one, with pad 1 made larger.
    fp_dir = Path(os.environ.get("KICAD10_FOOTPRINT_DIR", "/usr/share/kicad/footprints"))
    lib = board_path.parent / "Resistor_SMD.pretty"
    lib.mkdir()
    src = (fp_dir / "Resistor_SMD.pretty" / "R_0603_1608Metric.kicad_mod").read_text()
    i = src.find('(pad "1"')
    j = src.find("(size", i)
    k = src.find(")", j)
    (lib / "R_0603_1608Metric.kicad_mod").write_text(src[:j] + "(size 1.2 1.2" + src[k:])
    (board_path.parent / "fp-lib-table").write_text(
        '(fp_lib_table (version 7)\n  (lib (name "Resistor_SMD")(type "KiCad")'
        '(uri "${KIPRJMOD}/Resistor_SMD.pretty")(options "")(descr ""))\n)\n'
    )

    r = _sync(board_path, refreshFootprints=["R2"])
    assert r["success"], r
    assert [f["reference"] for f in r["footprints_refreshed"]] == ["R2"]
    assert any("size" in c and "pad" in c for c in r["footprints_refreshed"][0]["changes"])
    board = pcbnew.LoadBoard(str(board_path))
    new = board.FindFootprintByReference("R2")
    assert (new.m_Uuid.AsString(), new.GetPosition(), new.IsFlipped()) == before["R2"]
    assert new.GetOrientationDegrees() == 90 and new.IsLocked()
    pad1 = new.FindPadByNumber("1")
    assert abs(pcbnew.ToMM(pad1.GetSize(pcbnew.F_Cu).x) - 1.2) < 1e-6
    assert pad1.GetNetname() == "/CANH"

    again = _sync(board_path, refreshFootprints=True)
    assert [f["reference"] for f in again["footprints_refreshed"]] == ["R1"]
    assert again["footprints_refresh_unchanged_count"] == 1
