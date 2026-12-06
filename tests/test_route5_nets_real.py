"""Real-pcbnew tests for route_nets round 5: restore (MCP_ISSUES #102), maxLengthFactor (#102),
the sequential fallback (#128), group negotiation (#118), ripRegion (wishlist #18) and the
pre-existing local patches writePartial (#116) and escapeReachMm (#101).

Requires KICAD_USE_REAL_PCBNEW=1 and KiCad's stock Resistor_SMD library.
"""

import importlib.util
import os
import sys
from pathlib import Path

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


@pytest.fixture
def base():
    spec = importlib.util.spec_from_file_location(
        "_routing_real_base_r5n", Path(__file__).parent / "test_routing_workflows_real.py"
    )
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _nr(board):
    from commands.astar_router import RouterCommands
    from commands.route_nets import NetsRouter

    rc = RouterCommands(board)
    return rc, NetsRouter(rc)


def test_restore_reverts_a_write_that_breaks_a_restore_net(pcbnew, tmp_path, base, monkeypatch):
    board, _ = base._build(pcbnew, tmp_path, gnd_zone=False)
    rc, nr = _nr(board)
    real = rc._net_metrics
    calls = {"n": 0}

    def fake(nets):
        out = real(nets)
        if "SIG" in out:
            calls["n"] += 1
            if calls["n"] > 1:  # after the write: pretend SIG lost a connection
                out["SIG"] = dict(out["SIG"], unconnected=out["SIG"]["unconnected"] + 1)
        return out

    monkeypatch.setattr(rc, "_net_metrics", fake)
    res = nr.route_nets({"nets": ["BUS1"], "restore": ["SIG"], "maxSeconds": 30})
    assert res["success"] is False
    assert res["restore"]["worse"] == ["SIG"]
    assert "Reverted (restore)" in res["message"]
    assert base._items(board, "BUS1") == []


def test_restore_keeps_a_write_that_breaks_nothing(pcbnew, tmp_path, base):
    board, _ = base._build(pcbnew, tmp_path, gnd_zone=False)
    _rc, nr = _nr(board)
    res = nr.route_nets({"nets": ["BUS1"], "restore": ["SIG"], "maxSeconds": 30})
    assert res["success"] is True, res
    assert res["restore"] == {"nets": ["SIG"], "worse": []}
    assert base._items(board, "BUS1")
    bad = nr.route_nets({"nets": ["BUS1"], "restore": ["NOPE"]})
    assert bad["success"] is False and "restore" in bad["errorDetails"]


def test_max_length_factor_rejects_detours(pcbnew, tmp_path, base):
    board, _ = base._build(pcbnew, tmp_path, wall=(2, 29.5), gnd_zone=False)
    _rc, nr = _nr(board)
    res = nr.route_nets(
        {"nets": ["SIG"], "layersAllowed": ["F.Cu"], "maxLengthFactor": 1.2, "maxSeconds": 40}
    )
    row = [r for r in res["nets"] if r["net"] == "SIG"][0]
    assert row["status"] == "rejected", row
    assert "factor" in row["reason"]
    assert base._items(board, "SIG") == []
    ok = nr.route_nets({"nets": ["SIG"], "layersAllowed": ["F.Cu"], "maxSeconds": 40})
    assert ok["statusCounts"].get("routed") == 1


def test_sequential_fallback_reroutes_a_net_rejected_jointly(pcbnew, tmp_path, base):
    """BUS1 and BUS2 planned independently run on top of each other along y = 25; the exact
    check rejects BUS2 against BUS1, and the fallback re-routes it with BUS1 as an obstacle."""
    board, _ = base._build(pcbnew, tmp_path, gnd_zone=False)
    rc, nr = _nr(board)
    ctx = rc._context()
    tasks, _skipped = nr._tasks(ctx, ["BUS1", "BUS2"], {"layersAllowed": ["F.Cu", "B.Cu"]}, {})
    plans = {}
    for net in ("BUS1", "BUS2"):
        out = rc._route_one(ctx, net, {"layersAllowed": ["F.Cu"]})
        assert out["success"], out
        plans[net] = [out["plan"]]
    assert rc._check(ctx, "BUS2", plans["BUS2"][0], tasks[1].opts, _shapes(plans, ctx))
    outcome = {
        "best": {"iteration": 1, "plans": plans, "failed": {}, "colliding": {}},
        "history": [],
        "stopReason": "test",
    }
    res = nr._apply(tasks, outcome, {"_nets": ["BUS1", "BUS2"]}, [], 0.0)
    rows = {r["net"]: r for r in res["nets"]}
    assert rows["BUS1"]["status"] == "routed"
    assert rows["BUS2"]["status"] == "routed" and rows["BUS2"]["sequential"] is True
    assert res["sequentialFallback"] == ["BUS2"]
    # without the fallback BUS2 is rejected
    (tmp_path / "x").mkdir()
    board2, _ = base._build(pcbnew, tmp_path / "x", gnd_zone=False)
    rc2, nr2 = _nr(board2)
    ctx2 = rc2._context()
    tasks2, _ = nr2._tasks(ctx2, ["BUS1", "BUS2"], {"layersAllowed": ["F.Cu", "B.Cu"]}, {})
    plans2 = {n: [rc2._route_one(ctx2, n, {"layersAllowed": ["F.Cu"]})["plan"]] for n in plans}
    outcome2 = dict(outcome, best=dict(outcome["best"], plans=plans2))
    res2 = nr2._apply(
        tasks2, outcome2, {"_nets": ["BUS1", "BUS2"], "sequentialFallback": False}, [], 0.0
    )
    assert {r["net"]: r["status"] for r in res2["nets"]}["BUS2"] == "rejected"


def _shapes(plans, ctx):
    from commands.route_nets import _plan_shapes

    return [
        s
        for p in plans["BUS1"]
        for s in _plan_shapes("BUS1", p, {"viaSize": 0.6, "viaDrill": 0.3}, ctx["cu"])
    ]


def test_group_negotiation_routes_every_group(pcbnew, tmp_path, base):
    board, _ = base._build(pcbnew, tmp_path, gnd_zone=False)
    _rc, nr = _nr(board)
    res = nr.route_nets(
        {"nets": ["SIG", "BUS1", "BUS2"], "groupSize": 2, "maxSeconds": 60, "detail": "full"}
    )
    assert res["statusCounts"].get("routed") == 3, res
    groups = {h.get("group") for h in res["iterations"]}
    assert groups == {1, 2}
    bad = nr.route_nets({"nets": ["SIG"], "groupSize": 1})
    assert bad["success"] is False and "groupSize" in bad["errorDetails"]


def test_rip_region_keeps_only_when_opens_fall(pcbnew, tmp_path, base):
    board, _ = base._build(pcbnew, tmp_path, gnd_zone=False)
    rc, nr = _nr(board)
    assert rc.route_connection({"net": "SIG", "layersAllowed": ["F.Cu"]})["success"]
    n_sig = len(base._items(board, "SIG"))
    box = {"x1": 12, "y1": 10, "x2": 28, "y2": 20}
    # SIG alone: nothing to gain, reverted and restored
    same = nr.route_nets({"nets": ["SIG"], "ripRegion": box, "maxSeconds": 40})
    assert same["success"] is False and same["ripRegion"]["kept"] is False
    assert same["ripRegion"]["ripped"] >= 1
    assert len(base._items(board, "SIG")) == n_sig
    board.BuildConnectivity()
    assert rc.route_connection({"net": "SIG"})["alreadyConnected"] is True
    # SIG + the open BUS1: opens fall 1 -> 0, kept
    res = nr.route_nets({"nets": ["BUS1", "SIG"], "ripRegion": box, "maxSeconds": 60})
    assert res["ripRegion"]["openBefore"] == 1 and res["ripRegion"]["openAfter"] == 0, res
    assert res["success"] is True and res["ripRegion"]["kept"] is True
    # dry run: would keep, nothing changes
    assert nr.route_nets({"nets": ["SIG"], "ripRegion": {"x1": 0}})["success"] is False


def test_write_partial_keeps_the_clean_connections(pcbnew, tmp_path, base):
    """Pre-existing local patch #116: with writePartial a net whose one connection collides
    writes the others and is reported partial."""
    board, _ = base._build(pcbnew, tmp_path, gnd_zone=False)
    rc, nr = _nr(board)
    ctx = rc._context()
    tasks, _ = nr._tasks(ctx, ["BUS1"], {"layersAllowed": ["F.Cu", "B.Cu"]}, {})
    good = rc._route_one(ctx, "BUS1", {"layersAllowed": ["F.Cu"]})["plan"]
    from commands.astar_router import _Plan

    bad = _Plan()  # a bogus extra connection straight through R1's pads
    bad.points = [(5.0, 15.0, "F.Cu"), (11.0, 15.0, "F.Cu")]
    bad.tracks = [("F.Cu", (5.0, 15.0), (11.0, 15.0), 0.25)]
    bad.length = 6.0
    outcome = {
        "best": {"iteration": 1, "plans": {"BUS1": [good, bad]}, "failed": {}, "colliding": {}},
        "history": [],
        "stopReason": "test",
    }
    off = nr._apply(tasks, outcome, {"_nets": ["BUS1"], "sequentialFallback": False}, [], 0.0)
    assert off["nets"][0]["status"] == "rejected"
    on = nr._apply(
        tasks,
        outcome,
        {"_nets": ["BUS1"], "sequentialFallback": False, "writePartial": True},
        [],
        0.0,
    )
    row = on["nets"][0]
    assert row["status"] == "partial" and row["rejectedConnections"] == 1
    assert base._items(board, "BUS1")


def test_escape_reach_extends_the_corridor():
    """Pre-existing local patch #101: escapeReachMm lengthens the corridor past the pad end."""
    from commands.astar_support import escape_capsule

    short = escape_capsule((10.0, 10.0), (10.0, 5.0), 0.3, 1.2, 0.5)
    long_ = escape_capsule((10.0, 10.0), (10.0, 5.0), 0.3, 1.2, 0.5, reach=1.5)
    assert short[1][1] == pytest.approx(10.0 + 0.6 + 0.5)
    assert long_[1][1] == pytest.approx(10.0 + 0.6 + 1.5)
