"""Real-pcbnew tests for MCP_ISSUES #45: deleting board items without corrupting the worker.

In KiCad 10, ``board.Remove(footprint)`` followed by Python dropping the reference leaves
the process handing back bare ``SwigPyObject``s (``fp.Pads()`` -> ``'SwigPyObject' object
is not iterable``). These tests check, against real pcbnew, that

* ``remove_items`` (BOARD.Delete) deletes tracks, vias, zones, drawings and footprints by
  8-character uuid prefix and later SWIG calls in the same process still work;
* ``board.Remove`` inside a ``kicad_execute`` program goes through the guard (ownership
  stays in KiCad) and later SWIG calls still work;
* a process that was damaged the unguarded way is flagged for a restart (run in a
  separate, hidden process so this one stays healthy).

    KICAD_USE_REAL_PCBNEW=1 python -m pytest tests/test_worker_recovery_real.py
"""

import gc
import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict

import pytest

PYTHON_DIR = Path(__file__).parent.parent / "python"
sys.path.insert(0, str(PYTHON_DIR))

pytestmark = [pytest.mark.integration, pytest.mark.real_pcbnew]

FOOTPRINT_DIRS = [
    os.environ.get("KICAD10_FOOTPRINT_DIR") or "",
    r"C:\Program Files\KiCad\10.0\share\kicad\footprints",
    "/usr/share/kicad/footprints",
    "/Applications/KiCad/KiCad.app/Contents/SharedSupport/footprints",
]


@pytest.fixture(autouse=True)
def require_real_pcbnew() -> None:
    if os.environ.get("KICAD_USE_REAL_PCBNEW") != "1":
        pytest.skip("requires KICAD_USE_REAL_PCBNEW=1")


def _resistor_lib() -> str:
    for base in FOOTPRINT_DIRS:
        if base and (Path(base) / "Resistor_SMD.pretty").is_dir():
            return str(Path(base) / "Resistor_SMD.pretty")
    pytest.skip("KiCad footprint library Resistor_SMD not found")


# Builds a 4-footprint board with tracks, vias, a zone and a drawing; shared with the
# subprocess test below, so it is plain source.
BUILD_BOARD = r"""
def build_board(pcbnew, lib, path):
    def v(x, y):
        return pcbnew.VECTOR2I(pcbnew.FromMM(x), pcbnew.FromMM(y))

    b = pcbnew.BOARD()
    nets = {}
    for name in ("A", "GND"):
        nets[name] = pcbnew.NETINFO_ITEM(b, name)
        b.Add(nets[name])
    for i in range(4):
        fp = pcbnew.FootprintLoad(lib, "R_0603_1608Metric")
        fp.SetReference(f"R{i + 1}")
        fp.SetPosition(v(10 + 8 * i, 10))
        b.Add(fp)
        for pad in fp.Pads():
            pad.SetNet(nets["A" if pad.GetNumber() == "1" else "GND"])
    for i in range(3):
        t = pcbnew.PCB_TRACK(b)
        t.SetStart(v(5, 20 + i))
        t.SetEnd(v(40, 20 + i))
        t.SetWidth(pcbnew.FromMM(0.2))
        t.SetLayer(pcbnew.F_Cu)
        t.SetNet(nets["GND"])
        b.Add(t)
        via = pcbnew.PCB_VIA(b)
        via.SetPosition(v(40, 20 + i))
        via.SetNet(nets["GND"])
        b.Add(via)
    zone = pcbnew.ZONE(b)
    zone.SetLayer(pcbnew.B_Cu)
    zone.SetNet(nets["GND"])
    outline = zone.Outline()
    outline.NewOutline()
    for x, y in ((0, 0), (50, 0), (50, 30), (0, 30)):
        outline.Append(pcbnew.FromMM(x), pcbnew.FromMM(y))
    b.Add(zone)
    shape = pcbnew.PCB_SHAPE(b)
    shape.SetShape(pcbnew.SHAPE_T_SEGMENT)
    shape.SetStart(v(0, 35))
    shape.SetEnd(v(50, 35))
    shape.SetLayer(pcbnew.F_SilkS)
    b.Add(shape)
    pcbnew.SaveBoard(path, b)
    return pcbnew.LoadBoard(path)
"""

_namespace: Dict[str, Any] = {}
exec(BUILD_BOARD, _namespace)  # noqa: S102 - shared test helper source
build_board = _namespace["build_board"]


@pytest.fixture
def pcbnew():
    import pcbnew as real

    return real


@pytest.fixture
def board(pcbnew, tmp_path):
    loaded = build_board(pcbnew, _resistor_lib(), str(tmp_path / "t.kicad_pcb"))
    assert isinstance(loaded, pcbnew.BOARD)
    return loaded


def _short(item) -> str:
    return item.m_Uuid.AsString()[:8]


def _assert_swig_still_works(pcbnew, board) -> None:
    """The calls that failed in #45, and a pad walk (the footprint-removal symptom)."""
    from utils.worker_health import probe_board

    gc.collect()
    for fp in board.GetFootprints():
        assert [p.GetNumber() for p in fp.Pads()] == ["1", "2"]
        assert fp.GetPosition() is not None
    netinfo = board.GetNetInfo()
    assert hasattr(netinfo, "NetsByName")
    assert netinfo.NetsByName() is not None
    for t in board.GetTracks():
        assert t.GetStart() is not None
    fresh = pcbnew.FootprintLoad(_resistor_lib(), "R_0603_1608Metric")
    assert hasattr(fresh, "GetPosition")
    assert probe_board(board) is None


def test_remove_items_by_short_uuid_keeps_swig_working(pcbnew, board, tmp_path):
    from commands.board_edit import BoardEditCommands

    fps = {fp.GetReference(): fp for fp in board.GetFootprints()}
    tracks = [t for t in board.GetTracks() if t.GetClass() == "PCB_TRACK"]
    vias = [t for t in board.GetTracks() if t.GetClass() == "PCB_VIA"]
    zone = list(board.Zones())[0]
    drawing = list(board.Drawings())[0]
    doomed = [
        _short(fps["R2"]),
        _short(fps["R3"]),
        _short(tracks[0]),
        _short(vias[0]),
        _short(vias[1]),
        _short(zone),
        _short(drawing),
    ]
    del fps, tracks, vias, zone, drawing

    reply = BoardEditCommands(board).remove_items({"uuids": doomed, "detail": "items"})
    assert reply["success"] is True, reply
    assert reply["removed"]["byKind"] == {
        "footprint": 2,
        "track": 1,
        "via": 2,
        "zone": 1,
        "drawing": 1,
    }
    assert {i["kind"] for i in reply["items"]} == {"footprint", "track", "via", "zone", "drawing"}
    _assert_swig_still_works(pcbnew, board)
    assert sorted(fp.GetReference() for fp in board.GetFootprints()) == ["R1", "R4"]

    path = str(tmp_path / "after.kicad_pcb")
    pcbnew.SaveBoard(path, board)
    again = pcbnew.LoadBoard(path)
    assert len(list(again.GetFootprints())) == 2
    assert len(list(again.Zones())) == 0
    assert len(list(again.Drawings())) == 0
    assert sum(1 for t in again.GetTracks() if t.GetClass() == "PCB_VIA") == 1
    assert sum(1 for t in again.GetTracks() if t.GetClass() == "PCB_TRACK") == 2


class _Iface:
    """The parts of KiCADInterface that kicad_execute uses, over a real board."""

    _BOARD_MUTATING_COMMANDS = {"remove_items"}

    def __init__(self, pcbnew, board) -> None:
        from commands.board_edit import BoardEditCommands

        self.pcbnew = pcbnew
        self.board = board
        self._last_auto_save_status = None
        self.edit = BoardEditCommands(board)
        self.command_routes = {
            "remove_items": self.edit.remove_items,
            "get_footprint_refs": lambda p: {
                "success": True,
                "refs": sorted(fp.GetReference() for fp in self.board.GetFootprints()),
            },
        }

    def _auto_save_board(self) -> Dict[str, Any]:
        self.pcbnew.SaveBoard(self.board.GetFileName(), self.board)
        return {"saved": True}

    def _current_board_path(self) -> str:
        return os.path.normcase(str(Path(self.board.GetFileName()).resolve()))

    def handle_command(self, command, params):
        result = self.command_routes[command](params)
        if result.get("success") and command in self._BOARD_MUTATING_COMMANDS:
            if not result.pop("_skipAutoSave", False):
                self._last_auto_save_status = self._auto_save_board()
        return result


# The smallest board on which KiCad 10 reliably shows the damage of an unguarded
# board.Remove(footprint): four resistors on one net, footprints only.
SIMPLE_BOARD = r"""
def build_simple_board(pcbnew, lib, path):
    b = pcbnew.BOARD()
    gnd = pcbnew.NETINFO_ITEM(b, "GND")
    b.Add(gnd)
    for i in range(4):
        f = pcbnew.FootprintLoad(lib, "R_0603_1608Metric")
        f.SetReference(f"R{i}")
        f.SetPosition(pcbnew.VECTOR2I(pcbnew.FromMM(5 * i), 0))
        b.Add(f)
        for pad in f.Pads():
            pad.SetNet(gnd)
    pcbnew.SaveBoard(path, b)
    return pcbnew.LoadBoard(path)
"""
exec(SIMPLE_BOARD, _namespace)  # noqa: S102 - shared test helper source
build_simple_board = _namespace["build_simple_board"]


@pytest.fixture
def simple_board(pcbnew, tmp_path):
    return build_simple_board(pcbnew, _resistor_lib(), str(tmp_path / "s.kicad_pcb"))


def test_remove_items_on_the_damage_recipe(pcbnew, simple_board):
    """The footprints whose board.Remove() damages the process (see the last test)."""
    from commands.board_edit import BoardEditCommands

    ids = [_short(fp) for fp in simple_board.GetFootprints() if fp.GetReference() in ("R1", "R2")]
    gc.collect()
    reply = BoardEditCommands(simple_board).remove_items({"uuids": ids})
    assert reply["removed"] == {"count": 2, "byKind": {"footprint": 2}}, reply
    _assert_swig_still_works(pcbnew, simple_board)
    assert sorted(fp.GetReference() for fp in simple_board.GetFootprints()) == ["R0", "R3"]


def test_board_remove_in_a_program_is_guarded(pcbnew, simple_board, monkeypatch):
    """The same recipe run through kicad_execute's board.Remove: the guard keeps the
    process healthy (unguarded, the last test shows it damaged)."""
    from commands.code_mode import Catalog, CodeModeCommands

    monkeypatch.delenv("KICAD_MCP_OPERATING_MODE", raising=False)
    iface = _Iface(pcbnew, simple_board)
    r3 = _short(simple_board.FindFootprintByReference("R3"))
    catalog = Catalog(lambda: iface.command_routes, schemas={}, categories=[])
    code = (
        "for fp in board.GetFootprints():\n"
        "    if fp.GetReference() in ('R1', 'R2'):\n"
        "        board.Remove(fp)\n"
        "fp = None\n"
        "import gc\n"
        "gc.collect()\n"
        "nets = type(board.GetNetInfo().NetsByName()).__name__\n"
        "pads = [p.GetNumber() for f in board.GetFootprints() for p in f.Pads()]\n"
        f"kicad.remove_items(uuids=[{r3!r}])\n"
        "result = {'refs': kicad.get_footprint_refs()['refs'], 'pads': pads, 'nets': nets}\n"
    )
    reply = CodeModeCommands(iface, catalog).kicad_execute({"code": code})
    assert reply["success"] is True, reply
    assert reply["result"] == {"refs": ["R0"], "pads": ["1", "2", "1", "2"], "nets": "NETNAMES_MAP"}
    assert any("board.Remove() detached 2 item(s)" in w for w in reply["warnings"])
    # KiCad's own Remove is back after the program, and the process is still healthy.
    assert "thisdown" in (pcbnew.BOARD_ITEM_CONTAINER.Remove.__doc__ or "")
    _assert_swig_still_works(pcbnew, simple_board)
    reloaded = pcbnew.LoadBoard(simple_board.GetFileName())
    assert [fp.GetReference() for fp in reloaded.GetFootprints()] == ["R0"]


_DAMAGE = SIMPLE_BOARD + r"""
import gc, json, sys, traceback
sys.path.insert(0, PYTHON_DIR)
import pcbnew
from utils.worker_health import WorkerHealth

board = build_simple_board(pcbnew, LIB, PATH)


class Iface:
    def __init__(self, board):
        self.board = board
        self._last_auto_save_status = None

    def _authoritative_board_path(self):
        return PATH


iface = Iface(board)
health = WorkerHealth()
health.after_command(iface, "open_project", {"success": True})
for fp in board.GetFootprints():
    if fp.GetReference() in ("R1", "R2"):
        board.Remove(fp)  # KiCad's own Remove: Python owns the item and frees it
fp = None
gc.collect()
# A command that walks the footprints, answered the way the dispatcher answers.
try:
    for f in board.GetFootprints():
        [p.GetNumber() for p in f.Pads()]
    reply = {"success": True}
    damaged = False
except Exception as e:
    reply = {"success": False, "message": "Error handling command",
             "errorDetails": f"{e}\n{traceback.format_exc()}"}
    damaged = True
damaged = damaged or not hasattr(board.GetNetInfo(), "NetsByName")
reply = health.after_command(iface, "walk", reply)
print("RESULT " + json.dumps({"damaged": damaged, "flag": reply.get("workerRestartRequired")}))
"""


def test_damage_from_an_unguarded_remove_is_flagged(tmp_path):
    """Run in a separate, hidden process: the damage lasts for the process's lifetime."""
    lib = _resistor_lib()
    script = (
        f"PYTHON_DIR = {str(PYTHON_DIR)!r}\nLIB = {lib!r}\n"
        f"PATH = {str(tmp_path / 'd.kicad_pcb')!r}\n" + _DAMAGE
    )
    flags = 0x08000000 if sys.platform == "win32" else 0  # CREATE_NO_WINDOW
    proc = subprocess.run(
        [sys.executable, "-c", script],
        capture_output=True,
        text=True,
        timeout=180,
        stdin=subprocess.DEVNULL,
        creationflags=flags,
    )
    lines = [line for line in proc.stdout.splitlines() if line.startswith("RESULT ")]
    if not lines:
        # The damaged process may also die outright (a segfault is one of the documented
        # outcomes); the bridge then restarts it as a crash.
        assert proc.returncode != 0, proc.stderr[-2000:]
        return
    outcome = json.loads(lines[-1][len("RESULT ") :])
    if not outcome["damaged"]:
        pytest.skip("this KiCad build did not show the board.Remove damage")
    assert outcome["flag"], outcome
    assert outcome["flag"]["boardPath"].endswith("d.kicad_pcb")
