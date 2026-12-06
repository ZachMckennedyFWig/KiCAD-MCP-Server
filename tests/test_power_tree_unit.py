"""Stub-level tests of python/commands/power_tree.py (route_power_tree, Workflow speed #8):
the planned tree, per-edge widths, the routing order and the route_connection calls made
through a fake iface (no pcbnew needed)."""

import sys
from pathlib import Path
from typing import Any, Dict, List

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent / "python"))

pytest.importorskip("shapely")

from commands import power_finishing as pf  # noqa: E402
from commands import power_paths as pp  # noqa: E402
from commands import power_tree as pt  # noqa: E402


def _node(label, x, y, amps=0.0, cluster=None):
    return {"label": label, "xy": (x, y), "amps": amps, "cluster": cluster}


def _w(a):
    return max(0.2, min(2.0, round(pp.ipc_width(a), 2)))


def test_plan_tree_downstream_amps_and_trunk():
    # source S at 0; A at 10 (1 A), B at 20 (2 A) beyond A, C at (10, 5) (0.1 A) off A
    nodes = [
        _node("S.1", 0, 0),
        _node("A.1", 10, 0, 1.0),
        _node("B.1", 20, 0, 2.0),
        _node("C.1", 10, 5, 0.1),
    ]
    plan = pt.plan_tree(nodes, 0, _w)
    by = {e["label"]: e for e in plan["edges"]}
    assert plan["totalAmps"] == pytest.approx(3.1)
    # trunk first: S -> B (2 A x 20 mm); A taps that edge (routed to S, its current on S-B)
    assert by["B.1"]["to"] == "S.1" and by["B.1"]["amps"] == pytest.approx(3.1)
    assert by["A.1"]["to"] == "S.1" and by["A.1"]["tap"] == "B.1"
    assert by["A.1"]["amps"] == pytest.approx(1.1) and by["A.1"]["lengthMm"] == 0
    assert by["C.1"]["to"] == "A.1" and by["C.1"]["role"] == "branch"
    assert by["B.1"]["role"] == "trunk" and by["A.1"]["role"] == "branch"  # 1.1 of 3.1 A
    widths = [e["width"] for e in plan["edges"]]
    assert widths == sorted(widths, reverse=True)
    assert by["B.1"]["width"] > by["A.1"]["width"] > by["C.1"]["width"] == 0.2
    # an edge before the edges attached to it
    seen = {"S.1"}
    for e in plan["edges"]:
        assert e["to"] in seen and e.get("tap", "S.1") in seen
        seen.add(e["label"])


def test_plan_tree_trunk_goes_to_the_heavy_load_first():
    # a light pad on the way would otherwise take the heavy load as its child
    nodes = [_node("S.1", 0, 0), _node("L.1", 17, 12, 0.2), _node("H.1", 32, 0, 2.0)]
    by = {e["label"]: e for e in pt.plan_tree(nodes, 0, _w)["edges"]}
    assert by["H.1"]["to"] == "S.1" and by["H.1"]["role"] == "trunk"
    assert by["L.1"]["tap"] == "H.1" and by["L.1"]["lengthMm"] == 12


def test_plan_tree_existing_cluster_costs_nothing():
    nodes = [
        _node("S.1", 0, 0, cluster=0),
        _node("A.1", 30, 0, 1.0, cluster=0),  # already joined to S by copper
        _node("B.1", 32, 0, 1.0, cluster=1),
    ]
    plan = pt.plan_tree(nodes, 0, _w)
    by = {e["label"]: e for e in plan["edges"]}
    assert by["A.1"]["existing"] and by["A.1"]["lengthMm"] == 0
    assert by["B.1"]["to"] == "A.1" and not by["B.1"]["existing"]


def test_pad_amps_splits_spec_current_over_part_pads():
    labels = ["U1.2", "U1.3", "U2.1", "U2.2", "C5.1", "R9.1"]
    specs = [
        {"net": "+5V", "from": ["U1"], "to": ["U2"], "amps": 2.0},
        {"net": "+5V", "from": ["U1.2"], "to": ["C5.1", "X9"], "amps": 0.5},
    ]
    amps, source, unknown = pt.pad_amps(labels, specs, 0.05)
    assert source == "U1.2"
    assert amps["U2.1"] == amps["U2.2"] == pytest.approx(1.0)
    assert amps["C5.1"] == pytest.approx(0.5)
    assert amps["R9.1"] == pytest.approx(0.05)
    assert amps["U1.2"] == amps["U1.3"] == 0.0
    assert unknown == ["X9"]


class _Iface:
    """Records route_connection calls; routes connect the child pad's cluster to its parent."""

    def __init__(self, pads, fail=(), fail_wide=()):
        self.board = object()
        self.pads = pads
        self.calls: List[Dict[str, Any]] = []
        self.fail, self.fail_wide = set(fail), set(fail_wide)

    def handle_command(self, name, params):
        assert name == "route_connection"
        self.calls.append(params)
        src = f"{params['from']['ref']}.{params['from']['pad']}"
        dst = f"{params['to']['ref']}.{params['to']['pad']}"
        cl = {p["label"]: p["cluster"] for p in self.pads}
        if cl[src] == cl[dst]:
            return {"success": True, "alreadyConnected": True, "message": "already connected"}
        if src in self.fail or (src in self.fail_wide and params["width"] > 0.2):
            return {"success": False, "message": "No route found", "errorDetails": "x"}
        old = cl[src]
        for p in self.pads:
            if p["cluster"] == old:
                p["cluster"] = cl[dst]
        return {"success": True, "lengthMm": 10.0, "vias": 0}


@pytest.fixture
def board_pads(monkeypatch):
    pads = [
        {"label": "J1.1", "ref": "J1", "pad": "1", "xy": (0.0, 0.0), "cluster": 0},
        {"label": "U2.1", "ref": "U2", "pad": "1", "xy": (20.0, 0.0), "cluster": 1},
        {"label": "U3.4", "ref": "U3", "pad": "4", "xy": (40.0, 0.0), "cluster": 2},
        {"label": "C1.1", "ref": "C1", "pad": "1", "xy": (20.0, 4.0), "cluster": 3},
    ]
    monkeypatch.setattr(pt, "net_pads", lambda board, net: [dict(p) for p in pads])
    monkeypatch.setattr(pt, "class_width", lambda board, net: 0.2)
    monkeypatch.setattr(pt, "tap_point", lambda *a: None)
    monkeypatch.setattr(
        pf,
        "resolve_paths",
        lambda board, params: {
            "paths": [
                {"net": "VBUS", "from": ["J1.1"], "to": ["U2.1"], "amps": 1.0},
                {"net": "VBUS", "from": ["J1.1"], "to": ["U3"], "amps": 2.0},
            ],
            "source": "params",
        },
    )
    return pads


def _live(iface, monkeypatch):
    monkeypatch.setattr(pt, "net_pads", lambda board, net: [dict(p) for p in iface.pads])


def test_dry_run_returns_the_plan_and_calls_nothing(board_pads):
    iface = _Iface(board_pads)
    res = pt.power_tree_routes(iface)["route_power_tree"]({"net": "VBUS", "dryRun": True})
    assert res["success"] and res["dryRun"] and not iface.calls, res
    assert res["source"] == "J1.1" and res["totalAmps"] == pytest.approx(3.05)
    assert res["opens"] == 3 and res["minWidth"] == 0.2
    assert res["trunkWidth"] == pt._round_up(pp.ipc_width(3.05))
    assert [r["label"] for r in res["plan"]] == ["U3.4", "U2.1", "C1.1"]  # trunk first
    assert res["plan"][1]["tap"] == "U3.4" and res["plan"][2]["to"] == "U2.1"
    assert res["_skipAutoSave"] is True


def test_routes_widest_first_with_keep_if_and_widths(board_pads, monkeypatch):
    iface = _Iface(board_pads)
    _live(iface, monkeypatch)
    res = pt.power_tree_routes(iface)["route_power_tree"](
        {"net": "VBUS", "layers": ["F.Cu"], "trunkWidth": 1.0, "maxSeconds": 120}
    )
    assert res["success"], res
    assert res["counts"]["routed"] == 3 and res["opens"] == {"before": 3, "after": 0}
    froms = [c["from"]["ref"] for c in iface.calls]
    assert froms == ["U3", "U2", "C1"]
    first = iface.calls[0]
    assert first["keepIf"] == "fewerUnconnected" and first["layersAllowed"] == ["F.Cu"]
    assert first["to"] == {"ref": "J1", "pad": "1"}
    assert first["width"] == 1.0  # clamped to trunkWidth
    assert first["neckDown"] == {"width": 0.2, "mode": "auto"}
    assert iface.calls[-1]["width"] == 0.2 and "neckDown" not in iface.calls[-1]
    assert "_skipAutoSave" not in res


def test_a_failed_wide_branch_retries_at_min_width(board_pads, monkeypatch):
    iface = _Iface(board_pads, fail_wide={"U3.4"}, fail={"C1.1"})
    _live(iface, monkeypatch)
    res = pt.power_tree_routes(iface)["route_power_tree"]({"net": "VBUS"})
    rows = {r["label"]: r for r in res["edges"]}
    assert rows["U3.4"]["status"] == "narrowed" and rows["U3.4"]["width"] == 0.2
    assert rows["C1.1"]["status"] == "failed" and "No route" in rows["C1.1"]["reason"]
    assert res["counts"] == {
        "routed": 1,
        "narrowed": 1,
        "alreadyConnected": 0,
        "failed": 1,
        "skipped": 0,
    }
    assert res["opens"]["after"] == 1


def test_budget_skips_the_rest(board_pads, monkeypatch):
    iface = _Iface(board_pads)
    _live(iface, monkeypatch)
    monkeypatch.setattr(pt, "MIN_CALL_SECONDS", 10.0)
    res = pt.power_tree_routes(iface)["route_power_tree"]({"net": "VBUS", "maxSeconds": 5})
    assert res["counts"]["skipped"] == 3 and not iface.calls
    assert res["_skipAutoSave"] is True


@pytest.mark.parametrize(
    "params, text",
    [
        ({}, "net is required"),
        ({"net": "VBUS", "trunkWidth": -1}, "trunkWidth"),
        ({"net": "VBUS", "layers": "F.Cu"}, "layers"),
        ({"net": "VBUS", "pinAmps": -0.1}, "pinAmps"),
    ],
)
def test_bad_params_fail_with_error_details(board_pads, params, text):
    res = pt.power_tree_routes(_Iface(board_pads))["route_power_tree"](params)
    assert res["success"] is False and text in res["message"] and res["errorDetails"]


def test_no_source_is_an_error(board_pads, monkeypatch):
    monkeypatch.setattr(
        pf,
        "resolve_paths",
        lambda board, params: {"paths": [], "source": "inferred", "skipped": {"VBUS": "none"}},
    )
    res = pt.power_tree_routes(_Iface(board_pads))["route_power_tree"]({"net": "VBUS"})
    assert res["success"] is False and "no source pad" in res["message"]
    assert "paths" in res["errorDetails"]


def test_no_board():
    class _NoBoard:
        board = None

    res = pt.power_tree_routes(_NoBoard())["route_power_tree"]({"net": "X"})
    assert res["success"] is False and res["errorDetails"]
