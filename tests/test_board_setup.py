"""Project-file guard + history, set_board_rules, copy_stackup_from, neck-down, create_netclass."""

import json
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent / "python"))

from commands.board_rules import BoardSetupCommands, apply_rules_to_board  # noqa: E402
from commands.neck_down import apply_neck_down, build_rule, rule_name  # noqa: E402
from utils import mcp_project_settings  # noqa: E402
from utils.project_file_guard import guarded, list_backups, reconcile  # noqa: E402

RULES = {
    "min_clearance": 0.1,
    "min_through_hole_diameter": 0.2,
    "min_via_diameter": 0.45,
    "min_via_annular_width": 0.1,
    "min_track_width": 0.1,
}


def _pro_dict():
    return {
        "board": {"design_settings": {"rules": dict(RULES), "track_widths": [0.0]}},
        "net_settings": {
            "classes": [
                {"name": "Default", "clearance": 0.2, "track_width": 0.2},
                {"name": "PWR", "clearance": 0.15, "track_width": 0.4},
            ],
            "netclass_patterns": [{"netclass": "PWR", "pattern": "VBUS"}],
            "netclass_assignments": {"VBUS": ["PWR"]},
        },
        "text_variables": {"REV": "B"},
        "meta": {"filename": "p.kicad_pro", "version": 3},
    }


def _clobbered():
    """What a save from a fresh in-memory model wrote (MCP_ISSUES Part 4 #14)."""
    d = _pro_dict()
    d["board"]["design_settings"]["rules"] = {**RULES, "min_via_diameter": 0.5, "min_clearance": 0}
    d["net_settings"] = {
        "classes": [{"name": "Default", "clearance": 0.2, "track_width": 0.2}],
        "netclass_patterns": [],
        "netclass_assignments": None,
    }
    d["text_variables"] = {}
    return d


def _project(tmp_path: Path):
    pro = tmp_path / "p.kicad_pro"
    pro.write_text(json.dumps(_pro_dict(), indent=2), encoding="utf-8")
    pcb = tmp_path / "p.kicad_pcb"
    pcb.write_text("(kicad_pcb)", encoding="utf-8")
    board = MagicMock()
    board.GetFileName.return_value = str(pcb)
    return pro, pcb, SimpleNamespace(board=board)


# --------------------------------------------------------------------------- reconcile


@pytest.mark.unit
class TestReconcile:
    def test_non_writer_gets_everything_back(self):
        merged, restored = reconcile(_pro_dict(), _clobbered(), "reload_board")
        assert merged["net_settings"] == _pro_dict()["net_settings"]
        assert merged["board"]["design_settings"]["rules"] == RULES
        assert merged["text_variables"] == {"REV": "B"}
        assert "board.design_settings.rules" in restored
        assert "net_settings.classes" in restored

    def test_writers_keep_their_changes_but_not_losses(self):
        after = _pro_dict()
        after["net_settings"]["classes"].append({"name": "SATA", "clearance": 0.2})
        merged, restored = reconcile(_pro_dict(), after, "create_netclass")
        assert restored == [] and merged == after
        lost = _clobbered()
        merged, restored = reconcile(_pro_dict(), lost, "create_netclass")
        assert [c["name"] for c in merged["net_settings"]["classes"]] == ["Default", "PWR"]
        assert any("PWR" in r for r in restored)
        rules = _pro_dict()
        rules["board"]["design_settings"]["rules"]["min_via_diameter"] = 0.6
        merged, restored = reconcile(_pro_dict(), rules, "set_board_rules")
        assert (
            restored == []
            and merged["board"]["design_settings"]["rules"]["min_via_diameter"] == 0.6
        )

    def test_value_edits_by_others_are_kept(self):
        after = _pro_dict()
        after["net_settings"]["classes"][1]["track_width"] = 0.5  # KiCad's own edit
        after["net_settings"]["netclass_patterns"].append({"netclass": "PWR", "pattern": "X"})
        merged, restored = reconcile(_pro_dict(), after, "route_trace")
        assert restored == [] and merged == after

    def test_unguarded_and_dropped_keys(self):
        merged, restored = reconcile(_pro_dict(), _clobbered(), "project_file_history")
        assert restored == []
        after = _pro_dict()
        del after["meta"]
        merged, restored = reconcile(_pro_dict(), after, "route_trace")
        assert merged["meta"] and restored == ["meta"]


# --------------------------------------------------------------------------- guard


@pytest.mark.unit
class TestGuard:
    def test_clobbering_command_is_undone_and_snapshotted(self, tmp_path):
        pro, _, iface = _project(tmp_path)

        def clobber():
            pro.write_text(json.dumps(_clobbered()), encoding="utf-8")
            return {"success": True}

        r = guarded(iface, "reload_board", {}, clobber)
        data = json.loads(pro.read_text())
        assert [c["name"] for c in data["net_settings"]["classes"]] == ["Default", "PWR"]
        assert data["board"]["design_settings"]["rules"] == RULES
        note = r["projectFileGuard"]
        assert "board.design_settings.rules" in note["restored"]
        assert Path(note["backup"]).is_file()
        assert note.get("inMemory") == ["rules", "net classes"] or note.get("inMemory")
        assert any("restored" in w for w in r["warnings"])
        # the rules went back into the loaded board too
        ds = iface.board.GetDesignSettings.return_value
        assert ds.m_ViasMinSize == 450000

    def test_legit_change_is_kept_with_a_backup(self, tmp_path):
        pro, _, iface = _project(tmp_path)

        def add_class():
            d = _pro_dict()
            d["net_settings"]["classes"].append({"name": "SATA"})
            pro.write_text(json.dumps(d), encoding="utf-8")
            return {"success": True}

        r = guarded(iface, "create_netclass", {}, add_class)
        assert "projectFileGuard" not in r
        assert len(json.loads(pro.read_text())["net_settings"]["classes"]) == 3
        assert len(list_backups(str(pro))) == 1

    def test_unchanged_or_reordered_file_makes_no_backup(self, tmp_path):
        pro, _, iface = _project(tmp_path)

        def reorder():
            pro.write_text(json.dumps(_pro_dict(), sort_keys=True), encoding="utf-8")
            return {"success": True}

        guarded(iface, "save_board", {}, reorder)
        guarded(iface, "get_board_info", {}, lambda: {"success": True})
        assert list_backups(str(pro)) == []

    def test_unreadable_file_is_put_back_and_nesting_guards_once(self, tmp_path):
        pro, _, iface = _project(tmp_path)
        before = pro.read_bytes()

        def inner():
            pro.write_text("{broken", encoding="utf-8")
            return {"success": True}

        r = guarded(iface, "outer", {}, lambda: guarded(iface, "inner", {}, inner))
        assert pro.read_bytes() == before
        assert r["projectFileGuard"]["restored"] == ["whole file (unreadable)"]

    def test_ipc_session_reports_without_restoring(self, tmp_path):
        pro, _, iface = _project(tmp_path)
        iface.session_backend = "ipc"

        def clobber():
            pro.write_text(json.dumps(_clobbered()), encoding="utf-8")
            return {"success": True}

        r = guarded(iface, "save_project", {}, clobber)
        assert r["projectFileGuard"]["lostButNotRestored"]
        assert json.loads(pro.read_text()) == _clobbered()

    def test_params_name_the_project(self, tmp_path):
        pro, pcb, _ = _project(tmp_path)
        iface = SimpleNamespace(board=None)

        def clobber():
            pro.write_text(json.dumps(_clobbered()), encoding="utf-8")
            return {"success": True}

        r = guarded(iface, "open_board", {"boardPath": str(pcb)}, clobber)
        assert "projectFileGuard" in r


# --------------------------------------------------------------------------- history


@pytest.mark.unit
def test_project_file_history_list_diff_restore(tmp_path):
    pro, _, iface = _project(tmp_path)
    guarded(
        iface,
        "create_netclass",
        {},
        lambda: (pro.write_text(json.dumps({**_pro_dict(), "x": 1})), {"success": True})[1],
    )
    cmds = BoardSetupCommands(iface)
    listed = cmds.project_file_history({})
    assert listed["success"] and listed["snapshotCount"] == 1
    snap = listed["snapshots"][0]
    assert snap["command"] == "create_netclass" and snap["netClasses"] == 2
    pro.write_text(json.dumps(_clobbered()))
    diff = cmds.project_file_history({"action": "diff", "snapshot": 0})
    assert diff["differences"]["netClasses"]["removed"] == ["PWR"]
    restored = cmds.project_file_history({"action": "restore", "snapshot": 0})
    assert restored["success"] and Path(restored["backupOfReplaced"]).is_file()
    assert json.loads(pro.read_text())["board"]["design_settings"]["rules"] == RULES
    assert cmds.project_file_history({"action": "list"})["snapshotCount"] == 2
    assert not cmds.project_file_history({"action": "restore", "snapshot": 9})["success"]


# --------------------------------------------------------------------------- set_board_rules


@pytest.mark.unit
class TestSetBoardRules:
    def test_writes_rules_and_the_loaded_board(self, tmp_path):
        pro, _, iface = _project(tmp_path)
        r = BoardSetupCommands(iface).set_board_rules(
            {"minHole": 0.25, "minViaDiameter": 0.5, "copperToEdge": 0.3, "minResolvedSpokes": 1}
        )
        assert r["success"], r
        rules = json.loads(pro.read_text())["board"]["design_settings"]["rules"]
        assert rules["min_through_hole_diameter"] == 0.25
        assert rules["min_via_diameter"] == 0.5 and rules["min_copper_edge_clearance"] == 0.3
        assert r["changed"]["min_through_hole_diameter"] == [0.2, 0.25]
        ds = iface.board.GetDesignSettings.return_value
        assert ds.m_MinThroughDrill == 250000 and ds.m_MinResolvedSpokes == 1
        assert r["appliedToLoadedBoard"] is True
        # key order kept: rules stays where it was in the file
        assert list(json.loads(pro.read_text()))[0] == "board"

    def test_dry_run_unknown_and_warning(self, tmp_path):
        pro, _, _ = _project(tmp_path)
        cmds = BoardSetupCommands(SimpleNamespace(board=None))
        r = cmds.set_board_rules({"projectPath": str(pro), "minVia": 0.35, "dryRun": True})
        assert r["dryRun"] and "warnings" in r  # 0.35 < 0.2 + 2 x 0.1
        assert json.loads(pro.read_text())["board"]["design_settings"]["rules"] == RULES
        bad = cmds.set_board_rules({"projectPath": str(pro), "minHoleSize": 0.2})
        assert bad["success"] is False and "minHoleSize" in bad["message"]
        assert cmds.set_board_rules({"projectPath": str(pro)})["success"] is False

    def test_apply_rules_to_board_ignores_unknown_keys(self):
        board = MagicMock()
        done = apply_rules_to_board(board, {"min_clearance": 0.12, "bogus": 1, "max_error": 0.005})
        assert done == ["min_clearance"]
        assert board.GetDesignSettings.return_value.m_MinClearance == 120000


# --------------------------------------------------------------------------- copy_stackup_from


def _pcb(copper, thickness, cu_thick):
    ids = {"F.Cu": 0, "B.Cu": 2, "In1.Cu": 4, "In2.Cu": 6}
    layers = "".join(f'\t\t({ids[c]} "{c}" signal)\n' for c in copper)
    rows = []
    for i, c in enumerate(copper):
        rows.append(
            f'\t\t\t(layer "{c}"\n\t\t\t\t(type "copper")\n\t\t\t\t(thickness {cu_thick})\n\t\t\t)'
        )
        if i < len(copper) - 1:
            rows.append(
                f'\t\t\t(layer "dielectric {i + 1}"\n\t\t\t\t(type "core")\n'
                "\t\t\t\t(thickness 0.5)\n\t\t\t)"
            )
    stack = "\t\t(stackup\n" + "\n".join(rows) + '\n\t\t\t(copper_finish "ENIG")\n\t\t)\n'
    return (
        f"(kicad_pcb\n\t(version 20250101)\n\t(general\n\t\t(thickness {thickness})\n\t)\n"
        f'\t(layers\n{layers}\t\t(25 "Edge.Cuts" user)\n\t)\n'
        f"\t(setup\n{stack}\t\t(pad_to_mask_clearance 0)\n\t)\n"
        '\t(net 0 "")\n)\n'
    )


@pytest.mark.unit
class TestCopyStackup:
    FOUR = ["F.Cu", "In1.Cu", "In2.Cu", "B.Cu"]

    def test_copies_stackup_and_thickness(self, tmp_path):
        src, dst = tmp_path / "src.kicad_pcb", tmp_path / "dst.kicad_pcb"
        src.write_text(_pcb(self.FOUR, 1.6, 0.035))
        dst.write_text(_pcb(self.FOUR, 1.2, 0.018))
        cmds = BoardSetupCommands(SimpleNamespace(board=None))
        preview = cmds.copy_stackup_from(
            {"board": str(src), "targetBoardPath": str(dst), "dryRun": True}
        )
        assert preview["success"] and "0.018" in dst.read_text()
        r = cmds.copy_stackup_from({"board": str(src), "targetBoardPath": str(dst)})
        assert r["success"], r
        text = dst.read_text()
        assert "(thickness 0.035)" in text and "(thickness 0.018)" not in text
        assert "(thickness 1.6)" in text and r["copperLayers"] == self.FOUR
        assert text.count("(stackup") == 1 and "(pad_to_mask_clearance 0)" in text
        assert list((tmp_path / ".mcp-backups").glob("dst.kicad_pcb.*"))
        again = cmds.copy_stackup_from({"board": str(src), "targetBoardPath": str(dst)})
        assert "already has" in again["message"]

    def test_layer_count_must_match(self, tmp_path):
        src, dst = tmp_path / "src.kicad_pcb", tmp_path / "dst.kicad_pcb"
        src.write_text(_pcb(self.FOUR, 1.6, 0.035))
        dst.write_text(_pcb(["F.Cu", "B.Cu"], 1.6, 0.035))
        r = BoardSetupCommands(SimpleNamespace(board=None)).copy_stackup_from(
            {"board": str(src), "targetBoardPath": str(dst)}
        )
        assert r["success"] is False and "count differs" in r["message"]

    def test_loaded_board_is_reloaded_after_the_write(self, tmp_path):
        src, dst = tmp_path / "src.kicad_pcb", tmp_path / "dst.kicad_pcb"
        src.write_text(_pcb(self.FOUR, 1.6, 0.035))
        dst.write_text(_pcb(self.FOUR, 1.6, 0.018))
        board = MagicMock()
        board.GetFileName.return_value = str(dst)
        iface = SimpleNamespace(
            board=board, session_backend="swig", _dirty_state=lambda p: {"dirty": False}
        )
        r = BoardSetupCommands(iface).copy_stackup_from({"board": str(src)})
        assert r["success"] and r["_boardFileWritten"]["mode"] == "disk"
        dst.write_text(_pcb(self.FOUR, 1.6, 0.018))
        iface._dirty_state = lambda p: {"dirty": True, "dirtyReason": "unsaved edits"}
        refused = BoardSetupCommands(iface).copy_stackup_from({"board": str(src)})
        assert refused["success"] is False


# --------------------------------------------------------------------------- neck-down


@pytest.mark.unit
class TestNeckDown:
    def test_rule_text(self):
        text = build_rule("PWR", 0.15, 0.1)
        assert text.startswith('(rule "mcp_neckdown_PWR"')
        assert "A.hasNetclass('PWR')" in text and "A.intersectsCourtyard('*')" in text
        assert "(constraint track_width (min 0.15mm))" in text
        assert text.endswith("(constraint clearance (min 0.1mm)))")
        scoped = build_rule("SATA", 0.2, None, ["U5", "J3"])
        assert "(A.intersectsCourtyard('U5') || A.intersectsCourtyard('J3'))" in scoped
        assert "clearance" not in scoped

    def test_set_replace_and_remove(self, tmp_path):
        pro, pcb, _ = _project(tmp_path)
        r = apply_neck_down(
            None, {"boardPath": str(pcb), "netClass": "PWR", "width": 0.15, "clearance": 0.1}
        )
        assert r["success"], r
        dru = (tmp_path / "p.kicad_dru").read_text()
        assert dru.count(rule_name("PWR")) == 1
        assert mcp_project_settings.neck_down(str(pcb))["PWR"] == {
            "width": 0.15,
            "clearance": 0.1,
            "withinMm": 1.0,
        }
        again = apply_neck_down(
            None, {"boardPath": str(pcb), "netClass": "PWR", "width": 0.2, "withinMm": 0.5}
        )
        assert again["success"]
        dru = (tmp_path / "p.kicad_dru").read_text()
        assert dru.count(rule_name("PWR")) == 1 and "min 0.2mm" in dru
        wide = apply_neck_down(None, {"boardPath": str(pcb), "netClass": "PWR", "width": 0.5})
        assert any("not narrower" in w for w in wide["warnings"])
        gone = apply_neck_down(None, {"boardPath": str(pcb), "netClass": "PWR", "remove": True})
        assert gone["success"] and gone["ruleRemoved"]
        assert rule_name("PWR") not in (tmp_path / "p.kicad_dru").read_text()
        assert "PWR" not in mcp_project_settings.neck_down(str(pcb))

    def test_requires_width(self, tmp_path):
        _, pcb, _ = _project(tmp_path)
        assert not apply_neck_down(None, {"boardPath": str(pcb), "netClass": "PWR"})["success"]


@pytest.mark.unit
def test_create_netclass_counts_only_default_and_neck_down(tmp_path):
    from commands.routing import RoutingCommands

    pro, pcb, _ = _project(tmp_path)
    nets = {f"N{i}" for i in range(25)}
    board = MagicMock()
    board.GetFileName.return_value = str(pcb)
    nets_map = MagicMock()
    nets_map.has_key.side_effect = lambda n: n in nets
    board.GetNetInfo.return_value.NetsByName.return_value = nets_map
    names = [""] + sorted(nets)
    board.GetNetInfo.return_value.GetNetCount.return_value = len(names)
    board.GetNetInfo.return_value.GetNetItem.side_effect = lambda i: SimpleNamespace(
        GetNetname=lambda: names[i]
    )
    board.GetNetClasses.return_value = {}
    board.GetDesignSettings.return_value.m_TrackMinWidth = 100000
    board.GetDesignSettings.return_value.m_MinClearance = 100000
    r = RoutingCommands(board).create_netclass(
        {
            "name": "PWR",
            "traceWidth": 0.4,
            "nets": sorted(nets),
            "neckDown": {"width": 0.15, "clearance": 0.12, "withinMm": 0.8},
        }
    )
    assert r["success"], r
    assert r["netsAssignedCount"] == 25 and len(r["netsAssigned"]) == 10
    assert r["matchedNetCount"] == 25 and r["assignments"] == []
    assert "nets" not in r["netClass"] and "patterns" not in r
    assert r["neckDown"]["settings"]["withinMm"] == 0.8
    assert len(json.dumps(r)) < 2000
    assert "mcp_neckdown_PWR" in (tmp_path / "p.kicad_dru").read_text()
    d = RoutingCommands(board).create_netclass({"name": "Default", "clearance": 0.12})
    assert d["success"] and d["message"].startswith("Updated net class: Default")
    default = json.loads(pro.read_text())["net_settings"]["classes"][0]
    assert default["name"] == "Default" and default["clearance"] == 0.12
