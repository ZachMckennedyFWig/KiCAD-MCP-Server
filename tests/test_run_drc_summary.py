"""run_drc summary view: byType, unconnected by net, pour-dependent split, region expressions."""

import json
import os
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

pytestmark = pytest.mark.unit


def _item(desc, x, y):
    return {"description": desc, "pos": {"x": x, "y": y}, "uuid": f"u-{desc}-{x}-{y}"}


def _v(vtype, items, desc="", severity="error"):
    return {"type": vtype, "severity": severity, "description": desc, "items": items}


def _report():
    unconnected = [
        _v(
            "unconnected_items",
            [
                _item("Via [GND] on F.Cu - B.Cu", 57.0, 26.5),
                _item("Pad 10 [GND] of U1 on F.Cu", 58.3, 27.5),
            ],
            "Missing connection between items",
        ),
        _v(
            "unconnected_items",
            [
                _item("Pad 3 [SDA] of U1 on F.Cu", 58.3, 28.0),
                _item("Pad 1 [SDA] of R7 on F.Cu", 70.0, 30.0),
            ],
            "Missing connection between items",
        ),
        _v(
            "unconnected_items",
            [
                _item("Pad 1 [+5V] of C3 on F.Cu", 20.0, 150.0),
                _item("Pad 1 [+5V] of C4 on F.Cu", 25.0, 150.0),
            ],
            "Missing connection between items",
        ),
    ]
    violations = [
        _v(
            "clearance",
            [
                _item("Via [A] on F.Cu - B.Cu", 5.0, 5.0),
                _item("Track [B] on F.Cu, length 1 mm", 5.1, 5.0),
            ],
            "Clearance violation (clearance 0.2000 mm; actual 0.1750 mm)",
        )
    ] + [
        _v("silk_over_copper", [_item(f"Reference field of R{i}", i, 1.0)], "Silk", "warning")
        for i in range(30)
    ]
    return {"violations": violations, "unconnected_items": unconnected, "schematic_parity": []}


def _pad(num, x, y):
    return SimpleNamespace(
        GetNumber=lambda: num, GetPosition=lambda: SimpleNamespace(x=int(x * 1e6), y=int(y * 1e6))
    )


def _board(board_file):
    u1 = SimpleNamespace(Pads=lambda: [_pad("10", 58.3, 27.5), _pad("3", 58.3, 28.0)])
    gnd_plane = SimpleNamespace(
        GetIsRuleArea=lambda: False,
        GetNetname=lambda: "GND",
        IsFilled=lambda: True,
        GetLayerSet=lambda: SimpleNamespace(Seq=lambda: [4]),
    )
    return SimpleNamespace(
        GetFileName=lambda: str(board_file),
        Zones=lambda: [gnd_plane],
        GetLayerName=lambda lid: {0: "F.Cu", 2: "B.Cu", 4: "In1.Cu"}[lid],
        FindFootprintByReference=lambda ref: u1 if ref == "U1" else None,
    )


@pytest.fixture
def drc(tmp_path, monkeypatch):
    from commands.design_rules import DesignRuleCommands

    board = tmp_path / "b.kicad_pcb"
    board.write_text("(kicad_pcb)")
    DesignRuleCommands._refill_support = {}
    cmds = DesignRuleCommands.__new__(DesignRuleCommands)
    cmds.board = _board(board)
    monkeypatch.setattr(cmds, "_find_kicad_cli", lambda: "kicad-cli")
    report = _report()

    def fake_run(cmd, **kw):
        if "--help" in cmd:
            return SimpleNamespace(returncode=0, stdout="--refill-zones", stderr="")
        Path(cmd[cmd.index("--output") + 1]).write_text(json.dumps(report))
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(subprocess, "run", fake_run)
    cmds.test_report = report  # tests mutate it between runs
    return cmds


def test_summary_view_groups_by_type_and_net(drc):
    res = drc.run_drc({})
    assert res["success"], res
    assert "items" not in res  # replaced by byType in the summary view
    assert res["byType"]["clearance"]["count"] == 1
    assert res["byType"]["silk_over_copper"]["count"] == 30
    examples = sum(len(e.get("first", [])) for e in res["byType"].values())
    assert examples == 8  # default example budget, round-robin over types
    assert res["byType"]["clearance"]["first"][0]["items"][0].startswith("Via [A]")
    u = res["unconnected"]
    assert u["total"] == 3 and u["byNet"] == {"+5V": 1, "GND": 1, "SDA": 1}
    # The 0.5 mm-pitch GND pad has no F.Cu GND pour: pour-dependent, not a real leftover.
    assert u["pourDependent"]["count"] == 1 and u["pourDependent"]["byNet"] == {"GND": 1}
    assert u["real"]["count"] == 2
    assert u["pairs"][0].startswith("SDA: Pad 3 [SDA] of U1")  # signal nets listed first
    assert "2 real, 1 pour-dependent" in res["message"]
    assert res["summary"] == {
        "total": 34,
        "by_category": {"violations": 31, "unconnected_items": 3},
    }
    assert res["counts"]["by_type"]["unconnected_items"] == 3
    assert len(json.dumps(res)) < 4000


def test_limit_per_type_and_list_pairs(drc):
    res = drc.run_drc({"limit": 2, "perType": 1, "listPairs": 1})
    assert sum(len(e.get("first", [])) for e in res["byType"].values()) == 2
    assert res["unconnected"]["pairs"] and res["unconnected"]["pairsOmitted"] == 1
    res = drc.run_drc({"groupUnconnectedByNet": False})
    assert "unconnected" not in res


def test_region_expression_selects_one_board(drc):
    res = drc.run_drc({"region": "y<100"})
    assert res["success"], res
    assert res["filters"]["region"] == "y<100"
    assert res["unconnected"]["byNet"] == {"GND": 1, "SDA": 1}
    lower = drc.run_drc({"region": {"x1": 0, "y1": 100, "x2": 300, "y2": 200}})
    assert lower["unconnected"]["byNet"] == {"+5V": 1}
    bad = drc.run_drc({"region": "top board"})
    assert bad["success"] is False and "region" in bad["message"]


def test_pour_options(drc):
    # Explicit pourNets: +5V gaps count as pour-dependent when the pitch condition is off.
    res = drc.run_drc({"pourNets": ["+5V"], "finePitchMm": 0})
    assert res["unconnected"]["pourDependent"]["byNet"] == {"+5V": 1}
    bad = drc.run_drc({"finePitchMm": -1})
    assert bad["success"] is False


def test_items_and_full_keep_lists_and_add_groups_only_on_request(drc):
    items = drc.run_drc({"detail": "items"})
    assert items["itemsShown"] == 34 and "byType" not in items and "unconnected" not in items
    full = drc.run_drc({"detail": "full", "groupUnconnectedByNet": True})
    assert len(full["violations"]) == 34
    assert full["unconnected"]["total"] == 3 and "pairs" not in full["unconnected"]


def test_board_without_zone_api_falls_back(drc, tmp_path):
    drc.board = SimpleNamespace(GetFileName=lambda: str(tmp_path / "b.kicad_pcb"))
    res = drc.run_drc({})
    assert res["unconnected"]["pourDependent"]["count"] == 0
    assert "note" in res["unconnected"]
    assert os.path.isfile(res["violationsFile"])


def test_summary_delta_is_short_and_compact(drc):
    drc.run_drc({})
    drc.test_report["violations"] += [
        _v("hole_to_hole", [_item(f"Via [N{i}] on F.Cu - B.Cu", i, 2.0)], "Drilled holes too close")
        for i in range(6)
    ]
    res = drc.run_drc({})
    delta = res["delta"]
    assert delta["newCountAll"] == 6
    assert len(delta["new"]) == 3 and delta["newTruncated"] is True
    assert set(delta["new"][0]) == {"type", "at", "items"}
    assert delta["new"][0]["items"][0].startswith("Via [N")
    full = drc.run_drc({"detail": "items"})
    assert full["delta"]["newCountAll"] == 0  # third run: nothing new since the second
