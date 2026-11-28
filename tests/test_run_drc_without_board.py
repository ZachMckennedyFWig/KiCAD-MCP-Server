"""run_drc on a saved file with no board loaded (Part 3 #1), starved-thermal positions
(Part 3 #2) and the duplicate-UUID warning (#18) in run_drc and project_status."""

import json
import os
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

pytestmark = pytest.mark.unit

DUP_BOARD = """(kicad_pcb (version 20250000)
  (footprint "MountingHole" (layer "F.Cu") (uuid "11111111-1111-1111-1111-111111111111")
    (property "Reference" "H1" (at 0 0) (uuid "22222222-2222-2222-2222-222222222222")))
  (footprint "MountingHole" (layer "F.Cu") (uuid "11111111-1111-1111-1111-111111111111")
    (property "Reference" "H2" (at 0 0) (uuid "22222222-2222-2222-2222-222222222222")))
)
"""

STARVED = {
    "violations": [
        {
            "type": "starved_thermal",
            "severity": "error",
            "description": "Thermal relief connection to zone incomplete",
            "items": [
                {
                    "description": "Zone [GND] on F.Cu, priority 0",
                    "uuid": "z",
                    "pos": {"x": 0, "y": 0},
                },
                {
                    "description": "Pad 2 [GND] of R1 on F.Cu",
                    "uuid": "p",
                    "pos": {"x": 10.8, "y": 10},
                },
            ],
        }
    ],
    "unconnected_items": [],
    "schematic_parity": [],
}


@pytest.fixture
def drc(tmp_path, monkeypatch):
    from commands.design_rules import DesignRuleCommands

    DesignRuleCommands._refill_support = {}
    cmds = DesignRuleCommands(None)
    monkeypatch.setattr(cmds, "_find_kicad_cli", lambda: "kicad-cli")
    seen = []

    def fake_run(cmd, **kw):
        if not isinstance(cmd, list) or "drc" not in cmd:
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        if "--help" in cmd:
            return SimpleNamespace(returncode=0, stdout="--refill-zones", stderr="")
        seen.append(cmd[-1])
        Path(cmd[cmd.index("--output") + 1]).write_text(json.dumps(STARVED))
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(subprocess, "run", fake_run)
    cmds.checked = seen
    return cmds


def test_without_a_board_or_path_it_says_what_to_pass(drc):
    res = drc.run_drc({})
    assert res["success"] is False and res["message"] == "No board is loaded"
    assert "boardPath" in res["errorDetails"] and "projectPath" in res["errorDetails"]


def test_board_path_runs_on_the_saved_file(drc, tmp_path):
    board = tmp_path / "b.kicad_pcb"
    board.write_text("(kicad_pcb)")
    res = drc.run_drc({"boardPath": str(board)})
    assert res["success"], res
    assert os.path.normcase(drc.checked[-1]) == os.path.normcase(str(board))
    assert res["checkedFile"] == str(board)
    assert any("No board loaded" in n for n in res["notes"])
    # the starved thermal is placed at the pad, not at the zone's (0, 0) corner
    first = res["byType"]["starved_thermal"]["first"][0]
    assert first["at"] == [10.8, 10]


def test_project_path_names_the_board(drc, tmp_path):
    (tmp_path / "proj.kicad_pro").write_text("{}")
    (tmp_path / "proj.kicad_pcb").write_text("(kicad_pcb)")
    (tmp_path / "proj.pre_route.kicad_pcb").write_text("(kicad_pcb)")
    res = drc.run_drc({"projectPath": str(tmp_path)})
    assert res["success"], res
    assert os.path.basename(drc.checked[-1]) == "proj.kicad_pcb"
    res = drc.run_drc({"projectPath": str(tmp_path / "proj.kicad_pro"), "detail": "full"})
    assert res["success"]
    assert res["violations"][0]["location"]["x"] == 10.8
    bad = drc.run_drc({"projectPath": str(tmp_path / "nope")})
    assert bad["success"] is False and "projectPath" in bad["message"]


def test_duplicate_uuids_are_warned_about(drc, tmp_path):
    board = tmp_path / "dup.kicad_pcb"
    board.write_text(DUP_BOARD)
    res = drc.run_drc({"boardPath": str(board)})
    assert res["success"]
    assert res["duplicateUuids"]["count"] == 2
    assert res["duplicateUuids"]["groups"][0]["refs"] == ["H1", "H2"]
    assert any("fix_duplicate_uuids" in w for w in res["warnings"])


def test_anchor_item_pos_rules():
    from utils.check_summary import anchor_item_pos, normalize_violation

    zone = {"description": "Zone [GND] on F.Cu", "pos": {"x": 5, "y": 5}}
    pad = {"description": "Pad 1 [GND] of U1", "pos": {"x": 1, "y": 2}}
    origin = {"description": "Track [A]", "pos": {"x": 0, "y": 0}}
    assert anchor_item_pos([zone, pad]) == {"x": 1, "y": 2}
    assert anchor_item_pos([origin, zone]) == {"x": 5, "y": 5}
    assert anchor_item_pos([origin]) == {"x": 0, "y": 0}
    assert anchor_item_pos([{"description": "x"}]) is None
    v = normalize_violation({"type": "starved_thermal", "items": [zone, pad]})
    assert v["location"] == {"x": 1, "y": 2}


def test_project_status_reports_shared_uuids(tmp_path):
    from commands.project_status import build_project_status

    (tmp_path / "p.kicad_pro").write_text("{}")
    (tmp_path / "p.kicad_pcb").write_text(DUP_BOARD)
    st = build_project_status(str(tmp_path / "p.kicad_pro"), None)
    assert st["duplicateUuids"]["count"] == 2
    assert any("UUIDs:" in line and "fix_duplicate_uuids" in line for line in st["lines"])
    (tmp_path / "p.kicad_pcb").write_text("(kicad_pcb)")
    st = build_project_status(str(tmp_path / "p.kicad_pro"), None)
    assert "duplicateUuids" not in st
