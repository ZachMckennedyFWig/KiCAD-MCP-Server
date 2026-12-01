"""Real-pcbnew tests for KiCad-style netclass resolution (MCP_ISSUES #72), cross-board cable
nets (#70), the post-route audit (spec 2.8), the keep rule and Code Mode checkpoints (spec 1).

    KICAD_USE_REAL_PCBNEW=1 python -m pytest tests/test_netclass_cross_board_real.py

The panel: board A (0,0)-(40,30) holds R1 / R2, board B (0,50)-(40,80) holds R5. +3V3 joins
R1.1 and R2.2 (class PWR through the regex pattern ``\\+3V3``: 0.2 mm, via 0.6/0.3); CAB joins
R1.2, R2.1 (board A) and R5.1 (board B): a cable net. An OTHER-net wall at x = 20 on F.Cu makes
every A-board route change layers.
"""

import importlib.util
import json
import os
import shutil
import sys
from pathlib import Path
from typing import Any, Dict

import pytest

PYTHON_DIR = Path(__file__).parent.parent / "python"
sys.path.insert(0, str(PYTHON_DIR))

pytestmark = [pytest.mark.integration, pytest.mark.real_pcbnew]


@pytest.fixture(autouse=True)
def require_real_pcbnew() -> None:
    if os.environ.get("KICAD_USE_REAL_PCBNEW") != "1":
        pytest.skip("requires KICAD_USE_REAL_PCBNEW=1")


@pytest.fixture
def pcbnew():
    import pcbnew as real

    return real


def _load(name: str):
    spec = importlib.util.spec_from_file_location(f"_f4_{name}", Path(__file__).parent / name)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


PRO = {
    "board": {"design_settings": {"rules": {"min_hole_clearance": 0.25}}},
    "net_settings": {
        "classes": [
            {
                "name": "Default",
                "clearance": 0.15,
                "track_width": 0.15,
                "via_diameter": 0.5,
                "via_drill": 0.25,
                "priority": 2147483647,
            },
            {
                "name": "PWR",
                "clearance": 0.15,
                "track_width": 0.2,
                "via_diameter": 0.6,
                "via_drill": 0.3,
                "priority": 0,
            },
        ],
        "netclass_patterns": [{"netclass": "PWR", "pattern": "\\+3V3"}],
    },
}


def _build_panel(pcbnew, tmp_path, name="panel"):
    from utils.footprint_swap import load_library_footprint

    base = _load("test_routing_workflows_real.py")
    lib = str(base._footprint_dir("Resistor_SMD"))
    v = base._v
    board = pcbnew.BOARD()
    for x0, y0, x1, y1 in [(0, 0, 40, 30), (0, 50, 40, 80)]:
        for a, b in [((x0, y0), (x1, y0)), ((x1, y0), (x1, y1)), ((x1, y1), (x0, y1)), ((x0, y1), (x0, y0))]:  # fmt: skip
            seg = pcbnew.PCB_SHAPE(board)
            seg.SetShape(pcbnew.SHAPE_T_SEGMENT)
            seg.SetStart(v(pcbnew, *a))
            seg.SetEnd(v(pcbnew, *b))
            seg.SetLayer(pcbnew.Edge_Cuts)
            seg.SetWidth(pcbnew.FromMM(0.1))
            board.Add(seg)
    nets = {}
    for n in ("+3V3", "CAB", "OTHER", "LOCAL_B"):
        nets[n] = pcbnew.NETINFO_ITEM(board, n)
        board.Add(nets[n])
    for ref, x, y, padnets in [
        ("R1", 8, 15, {"1": "+3V3", "2": "CAB"}),
        ("R2", 32, 15, {"1": "CAB", "2": "+3V3"}),
        ("R5", 20, 65, {"1": "CAB", "2": "LOCAL_B"}),
    ]:
        fp = load_library_footprint(lib, "R_0805_2012Metric")
        fp.SetReference(ref)
        fp.SetFPID(pcbnew.LIB_ID("Resistor_SMD", "R_0805_2012Metric"))
        fp.SetPosition(v(pcbnew, x, y))
        board.Add(fp)
        for pad in fp.Pads():
            pad.SetNet(nets[padnets[pad.GetNumber()]])
    base._track(pcbnew, board, nets["OTHER"], (20, 0.5), (20, 29.5), pcbnew.F_Cu)
    path = tmp_path / f"{name}.kicad_pcb"
    (tmp_path / f"{name}.kicad_pro").write_text(json.dumps(PRO), encoding="utf-8")
    pcbnew.SaveBoard(str(path), board, True)
    return pcbnew.LoadBoard(str(path)), path


def _rc(board):
    from commands.astar_router import RouterCommands

    return RouterCommands(board)


# --------------------------------------------------------------------------- matching


def test_pattern_semantics_match_kicad(pcbnew):
    """Every emulated (pattern, net) answer agrees with NET_SETTINGS.GetEffectiveNetClass."""
    from utils.netclass_match import kicad_pattern_matches

    cases = _load("test_netclass_cross_board_unit.py").KICAD_CASES
    board = pcbnew.BOARD()
    ns = board.GetDesignSettings().m_NetSettings
    ns.SetNetclass("F4A", pcbnew.NETCLASS("F4A"))
    wrong = []
    try:
        for pattern, net, expected in cases:
            ns.ClearNetclassPatternAssignments()
            ns.ClearAllCaches()
            ns.SetNetclassPatternAssignment(pattern, "F4A")
            kicad = ns.GetEffectiveNetClass(net).GetName() == "F4A"
            if kicad != expected or kicad_pattern_matches(pattern, net) != kicad:
                wrong.append((pattern, net, kicad))
    finally:
        ns.ClearNetclassPatternAssignments()
        ns.ClearAllCaches()
    assert wrong == []


def test_resolver_asks_pcbnew_and_agrees_with_the_project_file(pcbnew, tmp_path):
    from utils.netclass_match import NetclassResolver

    board, path = _build_panel(pcbnew, tmp_path)
    live = NetclassResolver.from_board(board)
    emulated = NetclassResolver(pro_path=str(path.with_suffix(".kicad_pro")))
    assert live.source == "pcbnew"
    for net in ("+3V3", "CAB", "OTHER", "+3V3X"):
        assert live.class_names(net) == emulated.class_names(net), net
    assert live.class_of("+3V3") == "PWR"
    assert live.rules_for("+3V3")["track_width"] == pytest.approx(0.2)


def test_astar_routes_plus3v3_at_class_width_and_via_size(pcbnew, tmp_path):
    """#72 / A11: a `\\+3V3` pattern puts +3V3 in PWR, so the A* route is 0.2 mm wide and its
    vias are 0.6/0.3 (not Default's 0.15 and 0.5/0.25)."""
    board, _ = _build_panel(pcbnew, tmp_path)
    res = _rc(board).route_connection(
        {
            "net": "+3V3",
            "from": {"ref": "R1", "pad": "1"},
            "to": {"ref": "R2", "pad": "2"},
            "layersAllowed": ["F.Cu", "B.Cu"],
        }
    )
    assert res["success"] is True and res["vias"] >= 2, res
    tracks = [t for t in board.GetTracks() if t.GetNetname() == "+3V3"]
    widths = {round(pcbnew.ToMM(t.GetWidth()), 3) for t in tracks if t.GetClass() != "PCB_VIA"}
    vias = [t for t in tracks if t.GetClass() == "PCB_VIA"]
    assert widths == {0.2}
    assert vias and all(round(pcbnew.ToMM(v.GetWidth(pcbnew.F_Cu)), 3) == 0.6 for v in vias)
    assert all(round(pcbnew.ToMM(v.GetDrillValue()), 3) == 0.3 for v in vias)
    assert "audit" not in res  # at class width, no via in a pad: nothing notable
    full = _rc(board).route_connection(
        {"net": "+3V3", "from": {"ref": "R1", "pad": "1"}, "audit": True, "dryRun": True}
    )
    assert full.get("alreadyConnected") or "audit" not in full or full["audit"]


# --------------------------------------------------------------------------- cable nets


def test_outlines_and_cross_board_nets(pcbnew, tmp_path):
    from utils.board_outlines import OutlineIndex, cross_board_nets, pads_by_outline

    board, _ = _build_panel(pcbnew, tmp_path)
    index = OutlineIndex.for_board(board)
    assert len(index) == 2 and index.outline_of(10, 10) == 0 and index.outline_of(10, 60) == 1
    assert cross_board_nets(board, index) == {"CAB": [0, 1]}
    assert pads_by_outline(board, "CAB", index) == {0: ["R1.2", "R2.1"], 1: ["R5.1"]}


def test_route_connection_skips_the_cable_gap(pcbnew, tmp_path):
    """#70 / C2: the board-A piece of CAB is routed; the gap to board B is never picked."""
    board, _ = _build_panel(pcbnew, tmp_path)
    rc = _rc(board)
    req = {"net": "CAB", "layersAllowed": ["F.Cu", "B.Cu"]}
    first = rc.route_connection(req)
    assert first["success"] is True, first
    assert {first["from"], first["to"]} == {"R1.2", "R2.1"}
    assert first["crossesBoards"]["count"] == 1
    again = rc.route_connection(req)
    assert again["success"] is True and again["alreadyConnected"] is True
    assert again["crossesBoards"]["count"] == 1
    assert "no missing connection within a board" in again["message"]
    assert rc._real_unconnected(["CAB"]) == {"realOpens": 0, "crossesBoards": 1, "byNet": {}}


def test_route_nets_routes_each_board_piece(pcbnew, tmp_path):
    from commands.route_nets import NetsRouter

    board, _ = _build_panel(pcbnew, tmp_path)
    res = NetsRouter(_rc(board)).route_nets(
        {"nets": ["CAB", "+3V3"], "layersAllowed": ["F.Cu", "B.Cu"], "maxSeconds": 60}
    )
    assert res["success"] is True, res
    assert res["statusCounts"].get("routed") == 2, res
    rows = {r["net"]: r for r in res["nets"]}
    assert rows["CAB"]["connections"] == 1 and rows["CAB"]["crossesBoards"] == 1
    assert res["crossesBoards"]["nets"] == ["CAB"]
    audit = res["audit"]
    assert audit["realOpens"] == 0 and audit["crossesBoards"] == 1
    assert audit["underWidth"]["mm"] == 0 and "trackPerLayer" in audit
    widths = {
        round(pcbnew.ToMM(t.GetWidth()), 3)
        for t in board.GetTracks()
        if t.GetNetname() == "+3V3" and t.GetClass() != "PCB_VIA"
    }
    assert widths == {0.2}


def test_drc_summaries_audit_and_measure_leave_out_the_cable_gap(pcbnew, tmp_path):
    from commands.design_rules import DesignRuleCommands
    from commands.route_audit_tool import RouteAuditCommands
    from utils import keep_rule
    from utils.kicad_cli import resolve_kicad_cli

    if not resolve_kicad_cli():
        pytest.skip("kicad-cli not found")
    board, path = _build_panel(pcbnew, tmp_path)
    _rc(board).route_connection({"net": "CAB", "layersAllowed": ["F.Cu", "B.Cu"]})
    pcbnew.SaveBoard(str(path), board)
    drc = DesignRuleCommands(board).run_drc({})
    assert drc["success"] is True, drc
    u = drc["unconnected"]
    assert u["crossesBoards"]["count"] == 1 and u["crossesBoards"]["byNet"] == {"CAB": 1}
    assert u["realOpens"] == u["total"] - 1
    assert drc["summary"]["crossesBoards"] == 1
    assert "between board outlines" in drc["message"]
    gv = DesignRuleCommands(board).get_drc_violations({})
    assert gv["unconnected"]["crossesBoards"] == 1
    flagged = [v for v in gv["violations"] if v.get("crossesBoards")]
    assert len(flagged) == 1

    audit = RouteAuditCommands(lambda: board).route_audit({})
    assert audit["success"] is True, audit
    ro = audit["realOpens"]
    assert ro["crossesBoards"] == 1 and ro["realOpens"] == ro["unconnected"] - 1
    assert audit["crossBoardNets"]["nets"] == {"CAB": [0, 1]} and audit["outlines"] == 2
    assert audit["zonesRefilled"] is True

    m = keep_rule.measure(board)
    assert m["crossesBoards"] == 1 and m["realOpens"] == m["unconnected"] - 1
    assert m["realOpens"] == 1  # +3V3 is still open
    assert isinstance(m["drcErrors"], dict) and m["vias"] >= 2


# --------------------------------------------------------------------------- checkpoints


class _Iface:
    """The parts of KiCADInterface that kicad_execute and the checkpoints use."""

    _BOARD_MUTATING_COMMANDS = {"route_connection"}

    def __init__(self, pcbnew, board) -> None:
        from commands.astar_router import RouterCommands

        self.pcbnew = pcbnew
        self.board = board
        self.session_backend = "swig"
        self._last_auto_save_status = None
        self.reloads = 0
        rc = RouterCommands(board_provider=lambda: self.board)
        self.command_routes = {"route_connection": rc.route_connection}

    def _auto_save_board(self) -> Dict[str, Any]:
        self.pcbnew.SaveBoard(self.board.GetFileName(), self.board)
        return {"saved": True}

    def _current_board_path(self) -> str:
        return str(Path(self.board.GetFileName()).resolve())

    def _adopt_board_file_write(self, written: Any) -> bool:
        self.board = self.pcbnew.LoadBoard(written["path"])
        self.reloads += 1
        return True

    def handle_command(self, command, params):
        result = self.command_routes[command](params)
        if result.get("success") and command in self._BOARD_MUTATING_COMMANDS:
            if not result.pop("_skipAutoSave", False):
                self._last_auto_save_status = {"saved": True, "deferred": True}
        return result


def _execute(iface, code, save=True):
    from commands.code_mode import Catalog, CodeModeCommands

    catalog = Catalog(lambda: iface.command_routes, schemas={}, categories=[])
    return CodeModeCommands(iface, catalog).kicad_execute(
        {"code": code, "save": save, "timeoutSec": 600}
    )


ROUTE_3V3 = (
    "{'net': '+3V3', 'from': {'ref': 'R1', 'pad': '1'}, 'to': {'ref': 'R2', 'pad': '2'}, "
    "'layersAllowed': ['F.Cu', 'B.Cu']}"
)


def test_checkpoint_and_revert_restore_the_board_in_memory(pcbnew, tmp_path, monkeypatch):
    monkeypatch.delenv("KICAD_MCP_OPERATING_MODE", raising=False)
    board, path = _build_panel(pcbnew, tmp_path)
    iface = _Iface(pcbnew, board)
    code = (
        "n0 = len(list(board.GetTracks()))\n"
        "cp = kicad.checkpoint('before-3v3')\n"
        f"kicad.call('route_connection', {ROUTE_3V3})\n"
        "n1 = len(list(board.GetTracks()))\n"
        "r = kicad.revert()\n"
        "n2 = len(list(board.GetTracks()))\n"
        "result = {'n': [n0, n1, n2], 'cp': cp['id'], 'reverted': r['id'], 'files': cp['files']}\n"
    )
    reply = _execute(iface, code)
    assert reply["success"] is True, reply
    out = reply["result"]
    assert out["n"][0] == out["n"][2] < out["n"][1]
    assert out["cp"] == out["reverted"] and out["cp"].startswith("checkpoint_")
    assert out["files"] == ["panel.kicad_pcb", "panel.kicad_pro"]
    assert iface.reloads == 1
    snaps = tmp_path / "snapshots"
    manifest = json.loads((snaps / out["cp"] / "snapshot.json").read_text(encoding="utf-8"))
    assert manifest["kind"] == "checkpoint" and manifest["label"] == "before-3v3"
    # the reverted board is the live one, and the file on disk matches it
    on_disk = pcbnew.LoadBoard(str(path))
    assert len(list(on_disk.GetTracks())) == out["n"][0]
    shutil.rmtree(snaps, ignore_errors=True)


def test_keep_if_better_keeps_a_completion_and_reverts_a_no_op(pcbnew, tmp_path, monkeypatch):
    from utils.kicad_cli import resolve_kicad_cli

    if not resolve_kicad_cli():
        pytest.skip("kicad-cli not found")
    monkeypatch.delenv("KICAD_MCP_OPERATING_MODE", raising=False)
    board, _ = _build_panel(pcbnew, tmp_path)
    iface = _Iface(pcbnew, board)
    code = (
        f"good = kicad.keep_if_better(lambda: kicad.call('route_connection', {ROUTE_3V3}))\n"
        "n_after_good = len(list(board.GetTracks()))\n"
        "noop = kicad.keep_if_better(lambda: None, before=good['after'])\n"
        "result = {'good': [good['kept'], good['before']['realOpens'], good['after']['realOpens'],"
        " good['after']['crossesBoards']], 'noop': [noop['kept'], noop['reason']],"
        " 'tracks': [n_after_good, len(list(board.GetTracks()))]}\n"
    )
    reply = _execute(iface, code)
    assert reply["success"] is True, reply
    out = reply["result"]
    assert out["good"] == [True, 2, 1, 1]  # +3V3 and the board-A piece of CAB, then CAB
    assert out["noop"][0] is False and "not fewer" in out["noop"][1]
    assert out["tracks"][0] == out["tracks"][1] > 0
