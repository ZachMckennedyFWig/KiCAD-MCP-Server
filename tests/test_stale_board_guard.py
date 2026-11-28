"""Disk-reading jobs are refused while the loaded board has unsaved edits (utils/stale_board.py).

MCP_ISSUES #36 (and #5n): after a ``kicad_execute {save:false}`` rip-up, autoroute ran on the
saved file instead of the program's edits and only warned afterwards. DRC, the kicad-cli
exports, fab_package and autoroute now refuse while the board holds edits that are not on
disk, unless the call passes ``saveFirst`` (save, then run) or ``allowStale`` (run on the
saved file anyway). The guard sits in the dispatcher, so classic tool calls and the calls a
``kicad_execute`` program makes are both covered.
"""

import re
import sys
from pathlib import Path
from typing import Any, Dict, List
from unittest.mock import MagicMock, patch

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent / "python"))

from utils.call_options import run_with_call_options  # noqa: E402

from utils import stale_board  # noqa: E402

REPO = Path(__file__).resolve().parent.parent
UNSAVED = {"saved": False, "memChangesUnsaved": True, "skipped": "kicad_execute save=false"}


class _Board:
    def GetFileName(self) -> str:  # noqa: N802 - pcbnew name
        return str(REPO / "board.kicad_pcb")


class _Iface:
    def __init__(self, status: Any = None, save_ok: bool = True) -> None:
        self.board = _Board()
        self.session_backend = "swig"
        self._last_auto_save_status = status
        self.saves = 0
        self.save_ok = save_ok

    def _auto_save_board(self) -> Dict[str, Any]:
        self.saves += 1
        if self.save_ok:
            return {"saved": True, "boardPath": self.board.GetFileName()}
        return {
            "saved": False,
            "warning": "Auto-save refused: changed externally",
            "memChangesUnsaved": True,
            "diskChangedExternally": True,
        }


def _call(iface: _Iface, command: str, params: Dict[str, Any]):
    ran: List[Dict[str, Any]] = []

    def run(p: Dict[str, Any]) -> Dict[str, Any]:
        ran.append(p)
        return {"success": True}

    return run_with_call_options(iface, command, params, run), ran


@pytest.mark.unit
def test_clean_board_runs_without_options():
    out, ran = _call(_Iface(status={"saved": True}), "autoroute", {"async": True})
    assert out == {"success": True}
    assert ran == [{"async": True}]


@pytest.mark.unit
@pytest.mark.parametrize("command", ["autoroute", "run_drc", "export_gerbers", "fab_package"])
def test_unsaved_edits_refuse_a_disk_reading_job(command):
    iface = _Iface(status=dict(UNSAVED))
    out, ran = _call(iface, command, {"async": True})
    assert ran == []
    assert out["success"] is False
    assert "unsaved edits" in out["message"] and "reads the board file" in out["message"]
    assert "saveFirst:true" in out["errorDetails"] and "allowStale:true" in out["errorDetails"]
    assert "kicad_execute save=false" in out["errorDetails"]
    assert out["staleBoard"]["boardPath"]
    assert iface.saves == 0


@pytest.mark.unit
def test_other_commands_are_not_guarded():
    out, ran = _call(_Iface(status=dict(UNSAVED)), "route_nets", {"async": True})
    assert out == {"success": True} and ran


@pytest.mark.unit
def test_save_first_saves_then_runs():
    iface = _Iface(status=dict(UNSAVED))
    out, ran = _call(iface, "autoroute", {"async": True, "saveFirst": True})
    assert iface.saves == 1
    assert ran == [{"async": True}]  # the option is not passed to the handler
    assert out["success"] is True
    assert any("saveFirst: saved the board" in w for w in out["warnings"])
    assert iface._last_auto_save_status["saved"] is True
    # Now clean: the next call needs no option.
    again, _ = _call(iface, "run_drc", {})
    assert again == {"success": True}


@pytest.mark.unit
def test_save_first_refused_save_is_reported():
    status = {**UNSAVED, "diskChangedExternally": True}
    iface = _Iface(status=status, save_ok=False)
    out, ran = _call(iface, "run_drc", {"saveFirst": True})
    assert ran == []
    assert out["success"] is False
    assert "saveFirst could not save" in out["message"]
    assert "changed externally" in out["errorDetails"]


@pytest.mark.unit
def test_deferred_save_inside_a_program_does_not_count_as_saved():
    iface = _Iface(status=dict(UNSAVED))
    iface._auto_save_board = lambda: {"saved": True, "deferred": True}
    out, ran = _call(iface, "autoroute", {"saveFirst": True})
    assert ran == [] and out["success"] is False


@pytest.mark.unit
def test_allow_stale_runs_with_a_warning():
    out, ran = _call(_Iface(status=dict(UNSAVED)), "export_drill", {"allowStale": True})
    assert ran == [{}]
    assert out["success"] is True
    assert any("allowStale" in w and "without the loaded board" in w for w in out["warnings"])


@pytest.mark.unit
def test_ipc_session_and_no_board_are_not_guarded():
    iface = _Iface(status=dict(UNSAVED))
    iface.session_backend = "ipc"
    assert _call(iface, "run_drc", {})[0] == {"success": True}
    iface = _Iface(status=dict(UNSAVED))
    iface.board = None
    assert _call(iface, "run_drc", {})[0] == {"success": True}


@pytest.mark.unit
def test_a_call_naming_another_board_is_left_to_the_board_switch(tmp_path):
    other = tmp_path / "other.kicad_pcb"
    out, ran = _call(_Iface(status=dict(UNSAVED)), "autoroute", {"boardPath": str(other)})
    assert out == {"success": True} and ran


# --------------------------------------------------------------------------- #
# Through the real dispatcher
# --------------------------------------------------------------------------- #


def _real_iface(status: Any) -> Any:
    with patch("kicad_interface.USE_IPC_BACKEND", False):
        from kicad_interface import KiCADInterface

        iface = KiCADInterface.__new__(KiCADInterface)
    iface.board = MagicMock(name="board")
    iface.board.GetFileName.return_value = str(REPO / "board.kicad_pcb")
    iface.use_ipc = False
    iface.session_backend = "swig"
    iface.session_board_path = None
    iface._board_disk_signature = None
    iface._last_auto_save_status = status
    iface.calls: List[Dict[str, Any]] = []

    def _drc(params):
        iface.calls.append(params)
        return {"success": True}

    iface.command_routes = {"run_drc": _drc}
    iface._refuse_if_schematic_open = lambda command, params: None
    iface._result_backend_for_command = lambda command, result: "swig"
    return iface


@pytest.mark.unit
def test_handle_command_applies_the_guard():
    iface = _real_iface(dict(UNSAVED))
    refused = iface.handle_command("run_drc", {})
    assert refused["success"] is False and "unsaved edits" in refused["message"]
    assert iface.calls == []
    allowed = iface.handle_command("run_drc", {"allowStale": True})
    assert allowed["success"] is True
    assert iface.calls == [{}]


# --------------------------------------------------------------------------- #
# The TypeScript list matches
# --------------------------------------------------------------------------- #


@pytest.mark.unit
def test_typescript_list_matches_and_names_real_commands():
    src = (REPO / "src" / "stale-board.ts").read_text(encoding="utf-8")
    block = re.search(r"STALE_GUARDED_COMMANDS[^=]*=\s*\[(.*?)\]", src, re.S)
    assert block, "STALE_GUARDED_COMMANDS not found in src/stale-board.ts"
    ts_names = set(re.findall(r'"([a-z0-9_]+)"', block.group(1)))
    assert ts_names == set(stale_board.STALE_GUARDED_COMMANDS)
    routes = (REPO / "python" / "kicad_interface.py").read_text(encoding="utf-8")
    for name in stale_board.STALE_GUARDED_COMMANDS:
        assert f'"{name}":' in routes, f"{name} is not a worker command"
