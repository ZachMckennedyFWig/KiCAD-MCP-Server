"""Real-pcbnew tests for the A* router features: lean replies, layer aliases,
time limits and diagnostics, rip-up, prefer, neck-down, plane targets, length
sanity, route_nets (sync and async job), route_diff_pair and the corridor bus.

Requires KICAD_USE_REAL_PCBNEW=1 and KiCad's stock Resistor_SMD library.
"""

import importlib.util
import json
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


def _base():
    spec = importlib.util.spec_from_file_location(
        "_routing_real_base", Path(__file__).parent / "test_routing_workflows_real.py"
    )
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture
def base():
    return _base()


def _rc(board):
    from commands.astar_router import RouterCommands

    return RouterCommands(board)


SIG = {"net": "SIG", "from": {"ref": "R1", "pad": "2"}, "to": {"ref": "R2", "pad": "1"}}


def test_lean_reply_and_full_detail(pcbnew, tmp_path, base):
    board, _ = base._build(pcbnew, tmp_path, wall=(2, 24))
    rc = _rc(board)
    lean = rc.route_connection({**SIG, "layersAllowed": ["F.Cu"], "dryRun": True})
    assert lean["success"] is True
    for key in ("path", "stats", "options"):
        assert key not in lean
    assert len(json.dumps(lean)) < 700
    full = rc.route_connection({**SIG, "layersAllowed": ["F.Cu"], "dryRun": True, "detail": "full"})
    assert full["path"] and full["stats"]["attempts"] and full["options"]["width"] > 0


def test_canonical_and_user_layer_names(pcbnew, tmp_path, base):
    board, path = base._build(pcbnew, tmp_path, wall=(0.5, 29.5), gnd_zone=False)
    board.SetCopperLayerCount(4)
    board.SetLayerName(pcbnew.In1_Cu, "In1.Cu.GND")
    pcbnew.SaveBoard(str(path), board)
    board = pcbnew.LoadBoard(str(path))
    assert board.GetLayerName(pcbnew.In1_Cu) == "In1.Cu.GND"
    rc = _rc(board)
    for name in ("In1.Cu", "In1.Cu.GND", "in1.cu"):
        res = rc.route_connection({**SIG, "layersAllowed": ["F.Cu", name], "dryRun": True})
        assert res["success"] is True, (name, res)
        assert "In1.Cu.GND" in res["layersUsed"]
    res = rc.route_connection(
        {**SIG, "layersAllowed": ["F.Cu", "In1.Cu"], "preferLayer": "In1.Cu", "dryRun": True}
    )
    assert res["success"] is True
    bad = rc.route_connection({**SIG, "layersAllowed": ["In7.Cu"]})
    assert "unknown copper layers" in bad["errorDetails"]


def test_time_limit_and_boxed_in_diagnostics(pcbnew, tmp_path, base):
    board, _ = base._build(pcbnew, tmp_path, wall=(0.5, 29.5))
    rc = _rc(board)
    res = rc.route_connection({**SIG, "layersAllowed": ["F.Cu"], "searchMargin": 3})
    assert res["success"] is False
    diag = res["diagnostics"]
    assert diag["closest"]["remainingMm"] > 0
    assert "OTHER" in diag["blockers"]["byNet"]
    assert "path" not in res and len(json.dumps(res)) < 2000
    # searchMargin is a hard bound: no whole-board attempt
    full = rc.route_connection(
        {**SIG, "layersAllowed": ["F.Cu"], "searchMargin": 3, "detail": "full"}
    )
    assert all(a.get("window") == "local" for a in full["stats"]["attempts"])
    slow = rc.route_connection({**SIG, "layersAllowed": ["F.Cu"], "maxSeconds": 1e-6})
    assert slow["success"] is False and slow["diagnostics"].get("timedOut") is True
    assert "time limit" in slow["errorDetails"]
    assert rc.route_connection({**SIG, "maxSeconds": -1})["success"] is False


def test_ripup_radius_routes_through_unlocked_copper(pcbnew, tmp_path, base):
    board, _ = base._build(pcbnew, tmp_path, wall=(0.5, 29.5))
    rc = _rc(board)
    req = {**SIG, "layersAllowed": ["F.Cu"], "searchMargin": 3}
    assert rc.route_connection(req)["success"] is False
    # the wall is 11 mm from the pads: a 5 mm radius rips nothing
    near = rc.route_connection({**req, "ripupRadius": 5})
    assert near["success"] is False and near["ripup"]["ripped"] == 0
    dry = rc.route_connection({**req, "ripupRadius": 13, "dryRun": True})
    assert dry["success"] is True, dry
    assert dry["ripup"]["rippedNets"] == ["OTHER"] and dry["ripup"]["dryRunRestored"]
    assert len(base._items(board, "OTHER")) == 1 and base._items(board, "SIG") == []
    res = rc.route_connection({**req, "ripupRadius": 13})
    assert res["success"] is True and res["written"] is True
    assert base._items(board, "SIG")
    # OTHER has no pads: nothing to re-route, reported as done
    row = res["ripup"]["rerouted"][0]
    assert {k: row[k] for k in ("net", "connections", "success")} == {
        "net": "OTHER",
        "connections": 0,
        "success": True,
    }
    assert row["widths"] == [0.25]  # re-routed at the width it had (MCP_ISSUES #98)
    (tmp_path / "l").mkdir()
    locked_board, _ = base._build(pcbnew, tmp_path / "l", wall=(0.5, 29.5))
    for t in base._items(locked_board, "OTHER"):
        t.SetLocked(True)
    res = _rc(locked_board).route_connection({**req, "ripupRadius": 13})
    assert res["success"] is False and res["ripup"]["ripped"] == 0


def test_prefer_pad_and_errors(pcbnew, tmp_path, base):
    board, _ = base._build(pcbnew, tmp_path, gnd_zone=False)
    rc = _rc(board)
    res = rc.route_connection({"net": "SIG", "prefer": "R2.1", "dryRun": True})
    assert res["success"] is True and res["from"] == "R2.1" and res["to"] == "R1.2"
    hard = rc.route_connection({"net": "SIG", "prefer": "hardest", "dryRun": True})
    assert hard["success"] is True
    bad = rc.route_connection({"net": "SIG", "prefer": "R9.1"})
    assert bad["success"] is False and "prefer" in bad["errorDetails"]


def test_neck_down_param_and_project_default(pcbnew, tmp_path, base):
    board, path = base._build(pcbnew, tmp_path, gnd_zone=False)
    nets = {n: board.FindNet(n) for n in ("OTHER",)}
    # two OTHER walls at x = 20 leaving a 0.75 mm slot at y = 15
    base._track(pcbnew, board, nets["OTHER"], (20, 0.5), (20, 14.5), pcbnew.F_Cu)
    base._track(pcbnew, board, nets["OTHER"], (20, 15.5), (20, 29.5), pcbnew.F_Cu)
    rc = _rc(board)
    req = {
        **SIG,
        "layersAllowed": ["F.Cu"],
        "width": 0.5,
        "searchMargin": 4,
        "gridStep": 0.05,
        "neckDown": False,
    }
    assert rc.route_connection({**req, "dryRun": True})["success"] is False
    req.pop("neckDown")
    res = rc.route_connection({**req, "neckDown": {"width": 0.2, "withinMm": 12}})
    assert res["success"] is True, res
    assert res["neckDown"]["width"] == 0.2 and res["neckDown"]["segments"] > 0
    widths = {round(pcbnew.ToMM(t.GetWidth()), 3) for t in base._items(board, "SIG")}
    assert 0.2 in widths
    # project default: <project>.kicad_mcp.json neckDown for the net class
    from utils import mcp_project_settings

    (tmp_path / "p").mkdir()
    board2, path2 = base._build(pcbnew, tmp_path / "p", gnd_zone=False, name="p.kicad_pcb")
    base._track(pcbnew, board2, board2.FindNet("OTHER"), (20, 0.5), (20, 14.5), pcbnew.F_Cu)
    base._track(pcbnew, board2, board2.FindNet("OTHER"), (20, 15.5), (20, 29.5), pcbnew.F_Cu)
    mcp_project_settings.update(str(path2), "neckDown", {"Default": {"width": 0.2, "withinMm": 12}})
    res = _rc(board2).route_connection({**req, "dryRun": True})
    assert res["success"] is True and "project neckDown" in res["neckDown"]["source"]


def test_plane_target_places_a_via_in_the_zone(pcbnew, tmp_path, base):
    board, _ = base._build(pcbnew, tmp_path)  # GND zone on B.Cu (1..39, 1..29)
    rc = _rc(board)
    res = rc.route_connection(
        {"net": "GND", "from": {"ref": "R1", "pad": "1"}, "to": {"plane": "B.Cu"}}
    )
    assert res["success"] is True, res
    assert res["to"] == "plane B.Cu" and res["vias"] == 1
    v = res["planeVia"]
    assert 1 < v["x"] < 39 and 1 < v["y"] < 29
    vias = [t for t in base._items(board, "GND") if t.GetClass() == "PCB_VIA"]
    assert len(vias) == 1
    again = rc.route_connection(
        {"net": "GND", "from": {"ref": "R1", "pad": "1"}, "to": {"plane": "B.Cu"}}
    )
    assert again["alreadyConnected"] is True
    nozone = rc.route_connection(
        {"net": "SIG", "from": {"ref": "R1", "pad": "2"}, "to": {"plane": "B.Cu"}}
    )
    assert nozone["success"] is False and "no copper zone" in nozone["errorDetails"]


def _zone(pcbnew, board, net, layer, pts):
    z = pcbnew.ZONE(board)
    z.SetLayer(layer)
    z.SetNet(board.FindNet(net))
    poly = z.Outline()
    poly.NewOutline()
    for x, y in pts:
        poly.Append(pcbnew.FromMM(x), pcbnew.FromMM(y))
    board.Add(z)
    return z


def test_plane_target_checks_real_connectivity_not_a_stale_fill(pcbnew, tmp_path, base):
    """MCP_ISSUES #46: R1.1 sits in a small F.Cu GND pour island with no via. A stale fill
    (made when the island still reached a stitching via) must not make route_connection
    answer "already reaches the plane"; with a real connection it still short-circuits."""
    board, _ = base._build(pcbnew, tmp_path, gnd_zone=False)
    gnd = board.FindNet("GND")
    plane = _zone(pcbnew, board, "GND", pcbnew.B_Cu, [(1, 1), (39, 1), (39, 29), (1, 29)])
    top = _zone(pcbnew, board, "GND", pcbnew.F_Cu, [(2, 2), (7.6, 2), (7.6, 18), (2, 18)])
    via = pcbnew.PCB_VIA(board)
    via.SetPosition(pcbnew.VECTOR2I(pcbnew.FromMM(4), pcbnew.FromMM(5)))
    via.SetWidth(pcbnew.FromMM(0.6))
    via.SetDrill(pcbnew.FromMM(0.3))
    via.SetNet(gnd)
    board.Add(via)
    pcbnew.ZONE_FILLER(board).Fill(board.Zones())
    board.BuildConnectivity()
    req = {"net": "GND", "from": {"ref": "R1", "pad": "1"}, "to": {"plane": "B.Cu"}}
    rc = _rc(board)
    # positive case: the F.Cu island reaches the stitching via, which reaches the plane
    ok = rc.route_connection(req)
    assert ok["alreadyConnected"] is True, ok
    assert plane.IsFilled() and len(base._items(board, "GND")) == 1  # nothing written

    # shrink the island so it no longer reaches the via, without refilling: the old
    # fill still joins R1.1 to the via
    outline = top.Outline()
    outline.RemoveAllContours()
    outline.NewOutline()
    for x, y in [(5.5, 13.5), (7.6, 13.5), (7.6, 16.5), (5.5, 16.5)]:
        outline.Append(pcbnew.FromMM(x), pcbnew.FromMM(y))
    fill_before = top.GetFilledPolysList(pcbnew.F_Cu).Area()
    dry = rc.route_connection({**req, "dryRun": True})
    assert dry.get("alreadyConnected") is not True, dry
    assert dry["success"] is True and dry["vias"] == 1, dry
    assert any("stale fill" in n for n in dry.get("notes", [])), dry
    # the check put the fills back
    assert top.GetFilledPolysList(pcbnew.F_Cu).Area() == pytest.approx(fill_before)
    res = rc.route_connection(req)
    assert res["success"] is True and res["vias"] == 1 and not res.get("alreadyConnected"), res
    again = rc.route_connection(req)
    assert again["alreadyConnected"] is True, again


def test_length_sanity_refuses_detours(pcbnew, tmp_path, base):
    # the wall leaves only a slot along the bottom edge: a long detour (> 1.5 x straight)
    board, path = base._build(pcbnew, tmp_path, wall=(0.5, 28), gnd_zone=False)
    rc = _rc(board)
    req = {**SIG, "layersAllowed": ["F.Cu"]}
    probe = rc.route_connection({**req, "dryRun": True})
    assert probe["success"] is True and probe["lengthMm"] > 1.5 * 22.0, probe
    res = rc.route_connection({**req, "maxLengthFactor": 1.1})
    assert res["success"] is False and res["refused"] is True
    assert base._items(board, "SIG") == []
    from utils import mcp_project_settings

    mcp_project_settings.update(str(path), "netTags", {"SIG": ["switching"]})
    tagged = rc.route_connection(req)
    assert tagged["success"] is False and tagged["refused"] and tagged["netTags"] == ["switching"]
    ok = rc.route_connection({**req, "maxLengthFactor": 5})
    assert ok["success"] is True


def test_route_nets_sync_and_async(pcbnew, tmp_path, base):
    from commands.route_nets import NetsRouter
    from utils.jobs import JOBS

    board, _ = base._build(pcbnew, tmp_path, gnd_zone=False)
    rc = _rc(board)
    nr = NetsRouter(rc)
    dry = nr.route_nets({"nets": ["BUS1", "BUS2", "SIG"], "dryRun": True})
    assert dry["success"] is True, dry
    assert dry["statusCounts"] == {"routed": 3}
    assert base._items(board, "BUS1") == []
    started = nr.route_nets({"nets": ["BUS1", "BUS2"], "async": True, "maxSeconds": 60})
    assert started["async"] is True
    job = JOBS.wait(started["jobId"], 60)
    assert job.state == "succeeded", job.snapshot()
    applied = JOBS.apply(job.id, {})
    assert applied["success"] is True and applied["written"] is True
    assert base._items(board, "BUS1") and base._items(board, "BUS2")
    assert nr.route_nets({"nets": ["NOPE"]})["success"] is False
    done = nr.route_nets({"nets": ["BUS1"]})
    assert done["success"] is True and "already connected" in done["message"]


def test_route_diff_pair_coupled(pcbnew, tmp_path, base):
    from commands.diff_pair_router import DiffPairRouter

    board, _ = base._build(pcbnew, tmp_path, gnd_zone=False)
    dp = DiffPairRouter(_rc(board))
    res = dp.route_diff_pair(
        {
            "positiveNet": "BUS1",
            "negativeNet": "BUS2",
            "from": {"positive": {"ref": "R3", "pad": "1"}, "negative": {"ref": "R3", "pad": "2"}},
            "to": {"positive": {"ref": "R4", "pad": "1"}, "negative": {"ref": "R4", "pad": "2"}},
            "width": 0.2,
            "gap": 0.2,
            "layer": "F.Cu",
        }
    )
    assert res["success"] is True, res
    assert res["gapMm"] == 0.2 and abs(res["skewMm"]) < 2.0
    assert res["positive"]["lengthMm"] > 20 and res["written"] is True
    assert base._items(board, "BUS1") and base._items(board, "BUS2")
    bad = dp.route_diff_pair({"positiveNet": "BUS1", "negativeNet": "BUS1"})
    assert bad["success"] is False


def test_route_bus_corridor(pcbnew, tmp_path, base):
    board, _ = base._build(pcbnew, tmp_path, gnd_zone=False)
    rc = _rc(board)
    res = rc.route_bus(
        {
            "connections": [{"net": "BUS1"}, {"net": "BUS2"}],
            "corridor": {"x1": 5, "y1": 26.5, "x2": 35, "y2": 28.5},
            "layer": "B.Cu",
            "stubLayer": "F.Cu",
            "width": 0.2,
            "pitch": 0.8,
        }
    )
    assert res["success"] is True, res
    assert res["modeUsed"] == "corridor" and res["vias"] == 4
    assert {r["net"] for r in res["results"]} == {"BUS1", "BUS2"}
    assert len(base._items(board, "BUS1")) == 2 + 1 + 2  # 2 stubs, trunk, 2 vias
    narrow = rc.route_bus(
        {
            "connections": [{"net": "BUS1"}, {"net": "BUS2"}],
            "corridor": {"x1": 5, "y1": 26.5, "x2": 35, "y2": 26.8},
            "pitch": 0.8,
        }
    )
    assert narrow["success"] is False and "corridor" in narrow["errorDetails"]
