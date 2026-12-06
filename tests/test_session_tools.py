"""commands/session_tools.py: net_class (#108), restore_state (#86) and project_brief (T6).

net_class and restore_state run on project files in tmp_path with a fake board; the
real-pcbnew test at the end checks net_class and the via-width guard on a pcbnew BOARD.
"""

import json
import os
import sys
from pathlib import Path
from typing import Any, Dict, List

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent / "python"))

from commands.session_tools import SessionTools, session_routes  # noqa: E402

PRO = {
    "board": {"design_settings": {"rules": {"min_track_width": 0.1, "min_clearance": 0.1}}},
    "net_settings": {
        "classes": [
            {
                "name": "Default",
                "track_width": 0.2,
                "clearance": 0.2,
                "via_diameter": 0.6,
                "via_drill": 0.3,
                "priority": 2147483647,
            },
            {
                "name": "PWR",
                "track_width": 0.5,
                "clearance": 0.25,
                "via_diameter": 0.8,
                "via_drill": 0.4,
                "priority": 0,
            },
        ],
        "netclass_patterns": [{"netclass": "PWR", "pattern": "VBUS"}],
    },
}

DRU = """(version 1)
(rule "mcp_neckdown_PWR"
  (condition "A.hasNetclass('PWR') && (A.Type == 'Track' || A.Type == 'Arc')")
  (constraint track_width (min 0.15mm))
  (constraint clearance (min 0.12mm)))
"""


class Board:
    def __init__(self, path: Path) -> None:
        self.path = path

    def GetFileName(self) -> str:  # noqa: N802
        return str(self.path)


class Iface:
    def __init__(self, board_path: Path) -> None:
        self.board = Board(board_path)
        self.opened: List[Dict[str, Any]] = []
        self.dirty = False

    def _current_board_path(self) -> str:
        return str(Path(self.board.GetFileName()).resolve())

    def _dirty_state(self, path: str) -> Dict[str, Any]:
        return {"dirty": self.dirty}

    def _handle_open_board(self, params: Dict[str, Any]) -> Dict[str, Any]:
        self.opened.append(params)
        self.board = Board(Path(params["boardPath"]))
        return {"success": True}


def _project(folder: Path, name: str = "demo") -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    board = folder / f"{name}.kicad_pcb"
    board.write_text("(kicad_pcb project)", encoding="utf-8")
    (folder / f"{name}.kicad_pro").write_text(json.dumps(PRO), encoding="utf-8")
    (folder / f"{name}.kicad_dru").write_text(DRU, encoding="utf-8")
    return board


def test_routes():
    assert set(session_routes(object())) == {"project_brief", "net_class", "restore_state"}


def test_net_class_from_project_files_with_neck_down(tmp_path):
    tools = SessionTools(Iface(_project(tmp_path)))
    one = tools.net_class({"net": "VBUS"})
    assert one["success"] is True and one["netClass"] == "PWR"
    assert (one["trackWidth"], one["clearance"], one["viaDiameter"], one["viaDrill"]) == (
        0.5,
        0.25,
        0.8,
        0.4,
    )
    assert one["neckDown"] == {"netClass": "PWR", "trackWidth": 0.15, "clearance": 0.12}
    assert one["source"] == "demo.kicad_pro"
    many = tools.net_class({"nets": ["VBUS", "SDA"]})
    assert many["nets"]["SDA"]["netClass"] == "Default"
    assert many["nets"]["SDA"]["trackWidth"] == 0.2 and "neckDown" not in many["nets"]["SDA"]
    assert tools.net_class({})["success"] is False


def test_restore_state_writes_the_state_over_the_project_board(tmp_path):
    project = tmp_path / "proj"
    board = _project(project)
    states = project / "build" / "states"
    states.mkdir(parents=True)
    (states / "baseline.kicad_pcb").write_text("(kicad_pcb baseline)", encoding="utf-8")
    iface = Iface(board)
    tools = SessionTools(iface)

    dry = tools.restore_state({"name": "baseline", "dryRun": True})
    assert dry["success"] is True and dry["dryRun"] is True
    assert board.read_text("utf-8") == "(kicad_pcb project)"

    iface.dirty = True
    refused = tools.restore_state({"name": "baseline"})
    assert refused["success"] is False and "unsaved" in refused["message"]

    done = tools.restore_state({"name": "baseline", "force": True})
    assert done["success"] is True, done
    assert board.read_text("utf-8") == "(kicad_pcb baseline)"
    assert done["restoredFrom"].endswith("baseline.kicad_pcb") and done["foundAs"] == "file"
    assert done["_boardFileWritten"]["path"] == str(board.resolve())
    assert done["rules"].startswith("board demo.kicad_pcb | rules:")
    assert done["safetySnapshot"]


def test_restore_state_from_a_copy_session_opens_the_project_board(tmp_path):
    project = tmp_path / "proj"
    board = _project(project)
    copy_dir = tmp_path / "copies"
    copy_dir.mkdir()
    copy = copy_dir / "demo.kicad_pcb"
    copy.write_text("(kicad_pcb copy)", encoding="utf-8")
    iface = Iface(copy)  # the session is on a copy without its project files
    tools = SessionTools(iface)
    refused = tools.restore_state({"name": "x"})
    assert refused["success"] is False and "no .kicad_pro" in refused["message"]
    done = tools.restore_state({"name": str(copy), "boardPath": str(board)})
    assert done["success"] is True, done
    assert board.read_text("utf-8") == "(kicad_pcb copy)"
    assert iface.opened == [{"boardPath": str(board.resolve())}]
    assert done["boardReloaded"] is True


def test_restore_state_unknown_name_lists_states(tmp_path):
    project = tmp_path / "proj"
    board = _project(project)
    (project / "states").mkdir()
    (project / "states" / "routed.kicad_pcb").write_text("(kicad_pcb)", encoding="utf-8")
    out = SessionTools(Iface(board)).restore_state({"name": "nothing"})
    assert out["success"] is False and "routed" in out["message"]
    itself = SessionTools(Iface(board)).restore_state({"name": str(board)})
    assert itself["success"] is False and "itself" in itself["message"]


# --------------------------------------------------------------------------- #
# Real pcbnew
# --------------------------------------------------------------------------- #


@pytest.mark.real_pcbnew
@pytest.mark.skipif(
    os.environ.get("KICAD_USE_REAL_PCBNEW") != "1", reason="requires KICAD_USE_REAL_PCBNEW=1"
)
def test_real_board_net_class_brief_and_via_guard(tmp_path):
    import pcbnew

    from utils import rules_cache, wx_guard
    from utils.clearance_model import own_clearance_mm

    path = _project(tmp_path / "real")
    board = pcbnew.NewBoard(str(path))
    net = pcbnew.NETINFO_ITEM(board, "VBUS")
    board.Add(net)
    via = pcbnew.PCB_VIA(board)
    via.SetPosition(pcbnew.VECTOR2I(pcbnew.FromMM(5), pcbnew.FromMM(5)))
    via.SetWidth(pcbnew.F_Cu, pcbnew.FromMM(0.6))
    via.SetDrill(pcbnew.FromMM(0.3))
    via.SetNet(net)
    board.Add(via)
    pcbnew.SaveBoard(str(path), board)
    board = pcbnew.LoadBoard(str(path))

    iface = Iface(path)
    iface.board = board
    out = SessionTools(iface).net_class({"net": "VBUS"})
    assert out["success"] is True and out["netClass"] == "PWR", out
    assert out["trackWidth"] == 0.5

    installed = wx_guard.install()
    if not installed["viaWidth"]:
        pytest.skip("via-width guard not installed: never call the layer-less GetWidth()")
    via = next(v for v in board.GetTracks() if v.GetClass() == "PCB_VIA")
    before = wx_guard.via_width_calls()
    assert via.GetWidth() == pcbnew.FromMM(0.6)
    assert wx_guard.via_width_calls() == before + 1

    rules_cache.invalidate(board, "test")
    try:
        assert rules_cache.engine_stale(board)
        assert own_clearance_mm(via, pcbnew.F_Cu) == 0.0  # no local override on a via
    finally:
        rules_cache.forget()
