"""MCP_ISSUES #45: a corrupted worker is noticed and restarted; board items are deleted safely.

* ``utils/worker_health.py``: after each command the stdin loop probes the board and the
  reply, flags ``workerRestartRequired`` (the TypeScript bridge then restarts the worker
  and re-opens the board), and reports the board the session holds (``_workerBoard``).
* ``kicad_execute``: ``board.Remove`` inside a program detaches without handing the item
  to Python; a nested command showing a bare SWIG proxy stops the program;
  ``kicad.restart_worker`` explains that it is a server tool.
* ``remove_items``: delete by uuid or unique prefix, all-or-nothing unless allowMissing,
  through ``delete_board_item`` (never ``BOARD.Remove``).

Real-pcbnew counterparts: tests/test_worker_recovery_real.py.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import types
from pathlib import Path
from typing import Any, Dict, List, Optional
from unittest.mock import patch

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent / "python"))

from commands import code_mode  # noqa: E402
from commands.board_edit import BoardEditCommands  # noqa: E402
from commands.code_mode import Catalog, CodeModeCommands  # noqa: E402
from utils import worker_health  # noqa: E402
from utils.worker_health import WorkerHealth, probe_board, request_restart  # noqa: E402

pytestmark = pytest.mark.unit

PYTHON_DIR = Path(__file__).resolve().parent.parent / "python"


# --------------------------------------------------------------------------- #
# Fakes
# --------------------------------------------------------------------------- #


class Pad:
    def GetNumber(self) -> str:  # noqa: N802 - pcbnew names
        return "1"


class Footprint:
    def GetPosition(self):  # noqa: N802
        return (0, 0)

    def Pads(self):  # noqa: N802
        return [Pad()]


class Track:
    def GetStart(self):  # noqa: N802
        return (0, 0)


class NetInfo:
    def NetsByName(self):  # noqa: N802
        return {}


class Bare:
    """What a dehydrated SWIG proxy looks like from Python: no methods."""


class Board:
    def __init__(self, path: str = "/tmp/b.kicad_pcb") -> None:
        self.path = path
        self.footprints: List[Any] = [Footprint()]
        self.tracks: List[Any] = [Track()]
        self.netinfo: Any = NetInfo()

    def GetDesignSettings(self):  # noqa: N802
        return object()

    def GetFileName(self):  # noqa: N802
        return self.path

    def GetNetInfo(self):  # noqa: N802
        return self.netinfo

    def GetFootprints(self):  # noqa: N802
        return list(self.footprints)

    def GetTracks(self):  # noqa: N802
        return list(self.tracks)


class Iface:
    def __init__(self, board: Any = None) -> None:
        self.board = board
        self._last_auto_save_status: Optional[Dict[str, Any]] = None
        self.session_backend = "swig"

    def _authoritative_board_path(self) -> Optional[str]:
        if self.board is None:
            return None
        return self.board.GetFileName() if probe_board(self.board) is None else None


# --------------------------------------------------------------------------- #
# probe_board / WorkerHealth
# --------------------------------------------------------------------------- #


def test_probe_accepts_healthy_board_and_doubles_without_getters():
    assert probe_board(Board()) is None
    assert probe_board(None) is None

    class Minimal:
        def GetDesignSettings(self):  # noqa: N802
            return None

        def GetFileName(self):  # noqa: N802
            return ""

    assert probe_board(Minimal()) is None


@pytest.mark.parametrize(
    "damage, words",
    [
        (lambda b: setattr(b, "netinfo", Bare()), "net list"),
        (lambda b: b.footprints.insert(0, Bare()), "footprint"),
        (lambda b: setattr(b.footprints[0], "Pads", lambda: [Bare()]), "pad"),
        (lambda b: b.tracks.insert(0, Bare()), "track"),
    ],
)
def test_probe_finds_bare_swig_objects(damage, words):
    board = Board()
    damage(board)
    assert words in probe_board(board)


def test_probe_reports_iteration_blowing_up():
    board = Board()

    def boom():
        raise TypeError("'SwigPyObject' object is not iterable")

    board.GetFootprints = boom
    assert "not iterable" in probe_board(board)


def test_healthy_reply_reports_the_board_once():
    health = WorkerHealth()
    iface = Iface(None)
    first = health.after_command(iface, "get_board_info", {"success": True})
    assert "_workerBoard" not in first  # the bridge starts out knowing no board
    iface.board = Board("/p/a.kicad_pcb")
    opened = health.after_command(iface, "open_project", {"success": True})
    assert opened["_workerBoard"] == {"boardPath": "/p/a.kicad_pcb"}
    again = health.after_command(iface, "get_board_info", {"success": True})
    assert "_workerBoard" not in again
    assert "workerRestartRequired" not in again
    iface.board = None
    closed = health.after_command(iface, "close_project", {"success": True})
    assert closed["_workerBoard"] == {"boardPath": None}


def test_broken_board_flags_restart_and_keeps_the_known_path():
    health = WorkerHealth()
    board = Board("/p/a.kicad_pcb")
    iface = Iface(board)
    health.after_command(iface, "open_project", {"success": True})
    board.netinfo = Bare()  # the #45 symptom: NetsByName missing
    reply = health.after_command(
        iface,
        "widen_tracks",
        {"success": False, "message": "boom", "warnings": ["earlier"]},
    )
    flag = reply["workerRestartRequired"]
    assert flag["boardPath"] == "/p/a.kicad_pcb"
    assert flag["unsavedChanges"] is False
    assert "net list" in flag["reason"]
    assert reply["warnings"][0] == "earlier"
    assert "re-opens /p/a.kicad_pcb from disk" in reply["warnings"][1]
    assert "Retry the call after the restart" in reply["warnings"][1]
    assert "being restarted" in reply["message"]
    assert "_workerBoard" not in reply  # the path did not change
    # Sticky: the next reply is flagged too, even if the probe happened to pass.
    board.netinfo = NetInfo()
    assert "workerRestartRequired" in health.after_command(iface, "x", {"success": True})


def test_unsaved_changes_are_reported():
    health = WorkerHealth()
    iface = Iface(Board())
    iface._last_auto_save_status = {"saved": False, "memChangesUnsaved": True}
    request_restart(iface, "test")
    reply = health.after_command(iface, "x", {"success": True})
    assert reply["workerRestartRequired"]["unsavedChanges"] is True
    assert "they are lost" in reply["warnings"][0]
    assert reply["success"] is True  # a successful call stays successful
    iface._last_auto_save_status = {"saved": False, "error": "disk full"}
    assert worker_health.unsaved_changes(iface) is None


def test_swig_symptom_in_a_reply_flags_restart_even_with_a_healthy_board():
    health = WorkerHealth()
    iface = Iface(Board())
    reply = health.after_command(
        iface,
        "widen_tracks",
        {
            "success": False,
            "message": "Error handling command: widen_tracks",
            "errorDetails": "'SwigPyObject' object has no attribute 'NetsByName'",
        },
    )
    assert "SwigPyObject" in reply["workerRestartRequired"]["reason"]


def test_kicad_execute_error_text_is_searched():
    health = WorkerHealth()
    reply = health.after_command(
        Iface(None),
        "kicad_execute",
        {
            "success": False,
            "error": {"type": "TypeError", "message": "'SwigPyObject' object is not iterable"},
        },
    )
    assert "workerRestartRequired" in reply


def test_ordinary_failures_do_not_flag():
    health = WorkerHealth()
    reply = health.after_command(
        Iface(Board()), "route_trace", {"success": False, "message": "No path found"}
    )
    assert "workerRestartRequired" not in reply


def test_health_check_never_costs_the_reply():
    class Exploding(Iface):
        def _authoritative_board_path(self):
            raise RuntimeError("nope")

    health = WorkerHealth()
    reply = health.after_command(Exploding(Board()), "x", {"success": True, "n": 1})
    assert reply["n"] == 1
    assert health.after_command(Iface(), "x", ["not", "a", "dict"]) == ["not", "a", "dict"]


def test_session_state_lists_jobs_board_and_health():
    health = WorkerHealth()
    iface = Iface(Board("/p/a.kicad_pcb"))
    jobs = [{"jobId": "autoroute-1", "kind": "autoroute", "state": "running"}]
    with patch.object(worker_health, "_job_summaries", return_value=jobs):
        state = health.session_state(iface)
    assert state["boardPath"] == "/p/a.kicad_pcb"
    assert state["healthy"] is True
    assert state["jobs"] == jobs
    assert state["unsavedChanges"] is False
    request_restart(iface, "broken")
    assert health.session_state(iface)["healthy"] is False
    assert health.session_state(iface)["boardPath"] == "/p/a.kicad_pcb"


def test_job_summaries_include_unapplied_results():
    from utils.jobs import JOBS

    class FakeJob:
        def __init__(self, state, applied):
            self.state, self.applied = state, applied

        def snapshot(self, log_lines=0, include_result=False):
            return {
                "jobId": f"autoroute-{self.state}",
                "kind": "autoroute",
                "state": self.state,
                "elapsedSeconds": 1.0,
                "applyStep": {"required": True, "applied": self.applied},
            }

    fakes = [FakeJob("running", False), FakeJob("succeeded", False), FakeJob("succeeded", True)]
    with patch.object(JOBS, "list", return_value=fakes):
        out = worker_health._job_summaries()
    assert [j["jobId"] for j in out] == ["autoroute-running", "autoroute-succeeded"]
    assert out[1]["notApplied"] is True


# --------------------------------------------------------------------------- #
# The stdin loop (real main() in a subprocess, stubbed pcbnew)
# --------------------------------------------------------------------------- #

_WORKER = f"""
import sys
from unittest.mock import MagicMock

sys.path.insert(0, {str(PYTHON_DIR)!r})

pcbnew = MagicMock(name="pcbnew")
pcbnew.__file__ = "/fake/pcbnew.py"
pcbnew.__spec__ = None
pcbnew.GetBuildVersion.return_value = "9.0.0-stub"
sys.modules["pcbnew"] = pcbnew

import kicad_interface


class Bare:
    pass


class Board:
    def GetDesignSettings(self):
        return None

    def GetFileName(self):
        return "/p/loop.kicad_pcb"

    def GetFootprints(self):
        return []


_real = kicad_interface.KiCADInterface.handle_command


def _handle_command(self, command, params):
    if command == "fake_open":
        self.board = Board()
        self._authoritative_board_path = lambda: "/p/loop.kicad_pcb"
        return {{"success": True}}
    if command == "fake_break":
        self.board.GetNetInfo = lambda: Bare()
        return {{"success": True, "did": "break"}}
    return _real(self, command, params)


kicad_interface.KiCADInterface.handle_command = _handle_command
kicad_interface.main()
"""


def _run_worker(lines, tmp_path):
    env = dict(os.environ)
    env["HOME"] = str(tmp_path)
    env["USERPROFILE"] = str(tmp_path)
    env["KICAD_SKIP_SYMBOL_WARMUP"] = "1"
    result = subprocess.run(
        [sys.executable, "-c", _WORKER],
        input="".join(line + "\n" for line in lines),
        capture_output=True,
        text=True,
        timeout=120,
        env=env,
    )
    frames = [json.loads(line) for line in result.stdout.splitlines() if line.strip()]
    return result, {f.get("_requestId"): f for f in frames[1:]}


def test_stdin_loop_reports_board_and_flags_a_broken_worker(tmp_path):
    lines = [
        json.dumps({"command": "fake_open", "params": {}, "requestId": 1}),
        json.dumps({"command": "_session_state", "params": {}, "requestId": 2}),
        json.dumps({"command": "fake_break", "params": {}, "requestId": 3}),
        json.dumps({"command": "_session_state", "params": {}, "requestId": 4}),
    ]
    result, by_id = _run_worker(lines, tmp_path)
    assert result.returncode == 0, result.stderr[-3000:]
    assert by_id[1]["_workerBoard"] == {"boardPath": "/p/loop.kicad_pcb"}
    assert by_id[2]["boardPath"] == "/p/loop.kicad_pcb"
    assert by_id[2]["healthy"] is True
    assert by_id[2]["jobs"] == []
    broken = by_id[3]
    assert broken["did"] == "break"
    assert broken["workerRestartRequired"]["boardPath"] == "/p/loop.kicad_pcb"
    assert "net list" in broken["workerRestartRequired"]["reason"]
    assert by_id[4]["healthy"] is False


# --------------------------------------------------------------------------- #
# kicad_execute: the board.Remove guard and stopping on a broken worker
# --------------------------------------------------------------------------- #


def _fake_pcbnew():
    """A module with KiCad's Python-level Remove wrapper (pcbnew.py) on a real class."""
    module = types.ModuleType("pcbnew")

    class BOARD_ITEM_CONTAINER:  # noqa: N801 - pcbnew name
        def __init__(self) -> None:
            self.native: List[Any] = []

        def RemoveNative(self, item, *args):  # noqa: N802
            self.native.append(item)

        def Remove(self, item):  # noqa: N802 - KiCad's own: hands ownership to Python
            self.RemoveNative(item)
            item.thisown = 1

    class BOARD(BOARD_ITEM_CONTAINER):  # noqa: N801
        version = 0

        def GetFileName(self):  # noqa: N802
            return "/tmp/board.kicad_pcb"

    module.BOARD_ITEM_CONTAINER = BOARD_ITEM_CONTAINER
    module.BOARD = BOARD
    return module


class Item:
    def __init__(self) -> None:
        self.thisown = 0


class ExecIface:
    _BOARD_MUTATING_COMMANDS: set = set()

    def __init__(self, board: Any) -> None:
        self.board = board
        self._last_auto_save_status = None
        self.saves = 0
        self.nested_remove: List[Any] = []
        self.command_routes = {
            "nested_remove": self._nested_remove,
            "swig_broken": lambda p: {
                "success": False,
                "message": "Error handling command",
                "errorDetails": "'SwigPyObject' object has no attribute 'NetsByName'",
            },
            "ok": lambda p: {"success": True},
        }

    def _nested_remove(self, params):
        item = Item()
        self.board.Remove(item)  # a command's own transaction: KiCad's behaviour
        self.nested_remove.append(item)
        return {"success": True}

    def _auto_save_board(self):
        self.saves += 1
        return {"saved": True}

    def _current_board_path(self):
        return "/tmp/board.kicad_pcb"

    def handle_command(self, command, params):
        return self.command_routes[command](params)


@pytest.fixture()
def fake_pcbnew(monkeypatch):
    module = _fake_pcbnew()
    monkeypatch.setitem(sys.modules, "pcbnew", module)
    return module


def _cm(iface):
    catalog = Catalog(lambda: iface.command_routes, schemas={}, categories=[])
    commands = CodeModeCommands(iface, catalog)
    commands.fingerprint = lambda board: f"v{len(board.native)}"
    return commands


def test_board_remove_in_a_program_keeps_ownership_in_kicad(fake_pcbnew):
    board = fake_pcbnew.BOARD()
    iface = ExecIface(board)
    original = vars(fake_pcbnew.BOARD_ITEM_CONTAINER)["Remove"]
    code = (
        "class It:\n"
        "    thisown = 0\n"
        "items = [It() for _ in range(3)]\n"
        "for it in items:\n"
        "    board.Remove(it)\n"
        "kicad.nested_remove()\n"
        "result = [it.thisown for it in items]\n"
    )
    reply = _cm(iface).kicad_execute({"code": code})
    assert reply["success"] is True, reply
    assert reply["result"] == [0, 0, 0]  # never handed to Python
    assert len(board.native) == 4  # three from the program, one from the command
    assert iface.nested_remove[0].thisown == 1  # the command got KiCad's own Remove
    assert any("board.Remove() detached 3 item(s)" in w for w in reply["warnings"])
    assert any("kicad.remove_items" in w for w in reply["warnings"])
    assert vars(fake_pcbnew.BOARD_ITEM_CONTAINER)["Remove"] is original  # restored
    assert reply["saved"] is True  # the detach counted as a board change


def test_remove_guard_is_restored_when_the_program_fails(fake_pcbnew):
    original = vars(fake_pcbnew.BOARD_ITEM_CONTAINER)["Remove"]
    iface = ExecIface(fake_pcbnew.BOARD())
    reply = _cm(iface).kicad_execute({"code": "board.Remove(object())\nraise ValueError('x')"})
    assert reply["success"] is False
    assert vars(fake_pcbnew.BOARD_ITEM_CONTAINER)["Remove"] is original


def test_remove_guard_ignores_the_stub_module(monkeypatch):
    guard = code_mode._RemoveGuard()
    monkeypatch.setitem(sys.modules, "pcbnew", types.SimpleNamespace(BOARD_ITEM_CONTAINER=None))
    guard.install()
    assert guard.cls is None
    guard.uninstall()


def test_nested_swig_symptom_stops_the_program(fake_pcbnew):
    iface = ExecIface(fake_pcbnew.BOARD())
    code = (
        "try:\n"
        "    kicad.call('swig_broken', {}, check=False)\n"
        "except Exception:\n"
        "    pass\n"
        "kicad.ok()\n"
        "result = 'kept going'\n"
    )
    reply = _cm(iface).kicad_execute({"code": code})
    assert reply["success"] is False
    assert reply["error"]["type"] == "WorkerBroken"
    assert "result" not in reply
    assert reply["operations"] == {"swig_broken": 1}


def test_restart_worker_is_explained_inside_a_program(fake_pcbnew):
    iface = ExecIface(fake_pcbnew.BOARD())
    reply = _cm(iface).kicad_execute({"code": "kicad.restart_worker()"})
    assert reply["success"] is False
    assert "restart_worker tool" in reply["error"]["message"]


def test_usage_guide_points_at_remove_items():
    assert "kicad.remove_items" in code_mode.USAGE_GUIDE
    assert "board.Remove" in code_mode.USAGE_GUIDE
    assert "restart_worker" in code_mode.USAGE_GUIDE


# --------------------------------------------------------------------------- #
# remove_items
# --------------------------------------------------------------------------- #


class Uuid:
    def __init__(self, text: str) -> None:
        self.text = text

    def AsString(self) -> str:  # noqa: N802
        return self.text


class Vec:
    def __init__(self, x: float, y: float) -> None:
        self.x, self.y = x, y


class BoardItem:
    def __init__(self, uuid: str, cls: str, locked: bool = False) -> None:
        self.m_Uuid = Uuid(uuid)
        self.cls = cls
        self.locked = locked

    def GetClass(self):  # noqa: N802
        return self.cls

    def IsLocked(self):  # noqa: N802
        return self.locked

    def GetNetname(self):  # noqa: N802
        return "GND"

    def GetPosition(self):  # noqa: N802
        return Vec(1_000_000, 2_000_000)

    GetStart = GetPosition
    GetEnd = GetPosition

    def TopLayer(self):  # noqa: N802
        return 0

    BottomLayer = TopLayer
    GetLayer = TopLayer

    def GetWidth(self):  # noqa: N802
        return 200_000

    def GetReference(self):  # noqa: N802
        return "R1"

    def GetZoneName(self):  # noqa: N802
        return ""

    def GetLayerSet(self):  # noqa: N802
        raise RuntimeError("no layer set in the fake")

    def GetAssignedPriority(self):  # noqa: N802
        return 0

    def GetIsRuleArea(self):  # noqa: N802
        return False


class EditBoard:
    def __init__(self) -> None:
        self.tracks = [
            BoardItem("aaaa1111-0000-0000-0000-000000000001", "PCB_TRACK"),
            BoardItem("aaaa2222-0000-0000-0000-000000000002", "PCB_VIA"),
            BoardItem("bbbb1111-0000-0000-0000-000000000003", "PCB_ARC", locked=True),
        ]
        self.zones = [BoardItem("cccc1111-0000-0000-0000-000000000004", "ZONE")]
        self.drawings = [BoardItem("dddd1111-0000-0000-0000-000000000005", "PCB_SHAPE")]
        self.footprints = [BoardItem("eeee1111-0000-0000-0000-000000000006", "FOOTPRINT")]
        self.deleted: List[Any] = []
        self.removed: List[Any] = []
        self.modified = 0

    def Tracks(self):  # noqa: N802
        return [t for t in self.tracks if t not in self.deleted]

    def Zones(self):  # noqa: N802
        return [t for t in self.zones if t not in self.deleted]

    def Drawings(self):  # noqa: N802
        return [t for t in self.drawings if t not in self.deleted]

    def Footprints(self):  # noqa: N802
        return [t for t in self.footprints if t not in self.deleted]

    def Delete(self, item):  # noqa: N802
        self.deleted.append(item)

    def Remove(self, item):  # noqa: N802 - must never be used (#45)
        self.removed.append(item)

    def SetModified(self):  # noqa: N802
        self.modified += 1

    def GetStandardLayerName(self, layer_id):  # noqa: N802
        return "F.Cu"


@pytest.fixture()
def edit():
    board = EditBoard()
    return BoardEditCommands(board), board


def test_remove_items_by_prefix_and_full_uuid(edit):
    commands, board = edit
    reply = commands.remove_items(
        {
            "uuids": [
                "aaaa1111",
                "AAAA2222-0000-0000-0000-000000000002",
                "cccc1111",
                "dddd1111",
                "eeee1111",
                "eeee1111-0000-0000-0000-000000000006",  # the same item again
            ]
        }
    )
    assert reply["success"] is True, reply
    assert reply["removed"] == {
        "count": 5,
        "byKind": {"track": 1, "via": 1, "zone": 1, "drawing": 1, "footprint": 1},
    }
    assert reply["requested"] == 6
    assert len(board.deleted) == 5
    assert board.removed == []  # never BOARD.Remove
    assert board.modified == 1
    assert "items" not in reply  # summary by default


def test_remove_items_is_all_or_nothing_on_unknown_or_ambiguous(edit):
    commands, board = edit
    reply = commands.remove_items({"uuids": ["aaaa1111", "aaaa", "ffff9999", "ab"]})
    assert reply["success"] is False
    assert board.deleted == []
    assert reply["notFound"] == ["ffff9999"]
    assert reply["ambiguous"][0]["uuid"] == "aaaa"
    assert reply["ambiguous"][0]["matchCount"] == 2
    assert reply["tooShort"] == ["ab"]
    assert "allowMissing" in reply["errorDetails"]


def test_remove_items_allow_missing_deletes_the_rest(edit):
    commands, board = edit
    reply = commands.remove_items({"uuids": ["aaaa1111", "ffff9999"], "allowMissing": True})
    assert reply["success"] is True
    assert reply["removed"]["count"] == 1
    assert reply["notFoundCount"] == 1
    assert len(board.deleted) == 1


def test_remove_items_keeps_locked_and_filters_kinds(edit):
    commands, board = edit
    reply = commands.remove_items(
        {"uuids": ["bbbb1111", "aaaa1111", "cccc1111"], "kinds": ["arc", "track"]}
    )
    assert reply["success"] is True
    assert reply["removed"]["count"] == 1
    assert reply["skippedLockedCount"] == 1
    assert reply["wrongKind"] == [{"uuid": "cccc1111-0000-0000-0000-000000000004", "kind": "zone"}]
    reply = commands.remove_items({"uuids": ["bbbb1111"], "includeLocked": True})
    assert reply["removed"]["byKind"] == {"arc": 1}


def test_remove_items_reports_skipped_items_loudly(edit):
    """MCP_ISSUES #87 / #111 / #129: skipped items are counted, named in the message and the
    warnings, and a remove that removed nothing fails."""
    commands, board = edit
    reply = commands.remove_items({"uuids": ["bbbb1111"]})  # the locked arc only
    assert reply["success"] is False
    assert reply["skipped"] == {"locked": 1}
    assert "1 locked: pass includeLocked" in reply["message"]
    assert "includeLocked" in reply["errorDetails"]
    assert not board.deleted
    reply = commands.remove_items({"uuids": ["bbbb1111", "aaaa1111"]})
    assert reply["success"] is True and reply["removed"]["count"] == 1
    assert reply["skipped"] == {"locked": 1}
    assert any("1 locked" in w for w in reply["warnings"])
    reply = commands.remove_items({"uuids": ["aaaa1111"], "dryRun": True})
    assert "skipped" not in reply


def test_remove_items_dry_run_and_detail(edit):
    commands, board = edit
    reply = commands.remove_items(
        {"uuids": ["aaaa1111", "eeee1111"], "dryRun": True, "detail": "items", "limit": 1}
    )
    assert reply["dryRun"] is True
    assert reply["_skipAutoSave"] is True
    assert board.deleted == []
    assert len(reply["items"]) == 1
    assert reply["itemsTruncated"] is True
    assert reply["message"].startswith("Would remove 2")


def test_remove_items_validates_input(edit):
    commands, _ = edit
    assert commands.remove_items({"uuids": []})["success"] is False
    assert commands.remove_items({"uuids": ["aaaa1111"], "kinds": ["pad"]})["success"] is False
    assert commands.remove_items({"uuids": ["aaaa1111"], "detail": "x"})["success"] is False
    assert BoardEditCommands(None).remove_items({"uuids": ["a"]})["success"] is False


def test_remove_items_is_routed_and_auto_saved():
    with patch("kicad_interface.USE_IPC_BACKEND", False):
        from kicad_interface import KiCADInterface

    assert "remove_items" in KiCADInterface._BOARD_MUTATING_COMMANDS
    source = (PYTHON_DIR / "kicad_interface.py").read_text(encoding="utf-8")
    assert '"remove_items": self.board_edit_commands.remove_items' in source
    assert '"_session_state": self._handle_session_state' in source
