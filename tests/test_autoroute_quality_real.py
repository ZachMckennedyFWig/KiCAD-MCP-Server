"""Real KiCad + Freerouting tests of autoroute's best-of-N, cable-net split and rip-up
(spec 2.5, 2.7, 2.11; MCP_ISSUES #59, #70, #71).

Requires KICAD_USE_REAL_PCBNEW=1, Java and a fast Freerouting build (the 2.6.1-fast.2 JAR in
~/.kicad-mcp when present, else the default JAR)::

    KICAD_USE_REAL_PCBNEW=1 python -m pytest tests/test_autoroute_quality_real.py
"""

import os
import sys
from pathlib import Path

import pytest

PYTHON_DIR = Path(__file__).parent.parent / "python"
sys.path.insert(0, str(PYTHON_DIR))
sys.path.insert(0, str(Path(__file__).parent))

pytestmark = [pytest.mark.integration, pytest.mark.real_pcbnew]


@pytest.fixture(autouse=True)
def require_real_pcbnew() -> None:
    if os.environ.get("KICAD_USE_REAL_PCBNEW") != "1":
        pytest.skip("requires KICAD_USE_REAL_PCBNEW=1")


@pytest.fixture
def pcbnew():
    import pcbnew as real

    return real


def _jar() -> str:
    from commands.freerouting import DEFAULT_FREEROUTING_JAR
    from utils import freerouting_install as fi

    fast2 = Path.home() / ".kicad-mcp" / "freerouting-2.6.1-fast.2.jar"
    jar = str(fast2) if fast2.is_file() else DEFAULT_FREEROUTING_JAR
    if not os.path.isfile(jar) or not fi.is_fast_build(fi.jar_version(jar)):
        pytest.skip("no fast Freerouting build installed")
    from commands.freerouting import FreeroutingCommands

    if FreeroutingCommands(None)._resolve_execution_mode(jar)["mode"] != "direct":
        pytest.skip("no Java for the Freerouting JAR")
    return jar


def _run(board, params, timeout=900):
    from commands.freerouting import FreeroutingCommands
    from utils.jobs import JOBS

    started = FreeroutingCommands(board).autoroute({"async": True, **params})
    assert started["success"] is True, started
    job = JOBS.wait(started["jobId"], timeout=timeout)
    snap = job.snapshot(log_lines=40)
    assert snap["state"] == "succeeded", snap
    return started, snap["result"]


def test_two_attempts_are_two_real_runs_with_two_scores(pcbnew, tmp_path):
    import test_routing_workflows_real as rw

    jar = _jar()
    board, path = rw._build(pcbnew, tmp_path, wall=(2, 24))
    started, result = _run(
        board, {"attempts": 2, "timeout": 150, "freeroutingJar": jar, "importMode": "always"}
    )
    opts = started["options"]
    assert opts["attempts"] == 2 and opts["parallelAttempts"] == 2
    assert opts["threadsPerAttempt"] == max(1, (os.cpu_count() or 1) // 2)
    assert opts["routerDefaults"]["autorouter.start_necked"] is False
    rows = result["attempts"]
    assert [r["attempt"] for r in rows] == [1, 2]
    assert all(r["ok"] and r["realOpens"] is not None for r in rows), rows
    assert sum(1 for r in rows if r.get("best")) == 1
    assert len(result["freerouting"]["attempts"]) == 2
    audit = result["audit"]
    for key in ("underWidth", "viaInPad", "trackPerLayer", "realOpens"):
        assert key in audit, audit
    assert result["dsn"]["quality"]["viaAtSmd"] == "off"
    from utils.jobs import JOBS

    applied = JOBS.apply(started["jobId"], {})
    assert applied["success"] is True and applied["audit"] == audit
    assert len(applied["attempts"]) == 2


def _panel(pcbnew, tmp_path):
    """Two boards (outlines) joined by a cable: net CAB has two pads on each board."""
    from utils.footprint_swap import load_library_footprint
    import test_routing_workflows_real as rw

    lib = str(rw._footprint_dir("Resistor_SMD"))
    board = pcbnew.BOARD()
    for y0, y1 in ((0, 20), (30, 50)):
        for x1, ya, x2, yb in [(0, y0, 40, y0), (40, y0, 40, y1), (40, y1, 0, y1), (0, y1, 0, y0)]:
            seg = pcbnew.PCB_SHAPE(board)
            seg.SetShape(pcbnew.SHAPE_T_SEGMENT)
            seg.SetStart(rw._v(pcbnew, x1, ya))
            seg.SetEnd(rw._v(pcbnew, x2, yb))
            seg.SetLayer(pcbnew.Edge_Cuts)
            seg.SetWidth(pcbnew.FromMM(0.1))
            board.Add(seg)
    nets = {}
    for n in ("CAB", "A2", "B2"):
        item = pcbnew.NETINFO_ITEM(board, n)
        board.Add(item)
        nets[n] = item
    for ref, x, y, padnets in [
        ("R1", 8, 10, {"1": "CAB", "2": "A2"}),
        ("R2", 32, 10, {"1": "CAB", "2": "A2"}),
        ("R3", 8, 40, {"1": "CAB", "2": "B2"}),
        ("R4", 32, 40, {"1": "CAB", "2": "B2"}),
    ]:
        fp = load_library_footprint(lib, "R_0805_2012Metric")
        fp.SetReference(ref)
        fp.SetPosition(rw._v(pcbnew, x, y))
        board.Add(fp)
        for pad in fp.Pads():
            pad.SetNet(nets[padnets[pad.GetNumber()]])
    path = tmp_path / "panel.kicad_pcb"
    pcbnew.SaveBoard(str(path), board)
    return pcbnew.LoadBoard(str(path)), path


def test_cable_net_routed_per_board_and_imported_under_its_own_name(pcbnew, tmp_path):
    jar = _jar()
    board, path = _panel(pcbnew, tmp_path)
    started, result = _run(
        board, {"attempts": 1, "timeout": 150, "freeroutingJar": jar, "importMode": "always"}
    )
    assert result["dsn"]["quality"]["cableNets"]["split"] == ["CAB"]
    after = result["kicad"]["after"]
    assert after["crossesBoards"] == 1 and after["realOpens"] == 0, after
    assert result["import"].get("subNetBlocksRenamed", 0) >= 1
    from utils.jobs import JOBS

    assert JOBS.apply(started["jobId"], {})["success"]
    routed = pcbnew.LoadBoard(str(path))
    names = {n for n in routed.GetNetsByName().keys()}
    assert not any("__mcp_b" in str(n) for n in names)
    cab = [t for t in routed.GetTracks() if t.GetNetname() == "CAB"]
    assert cab, "the board-local pieces of the cable net were routed"
    for t in cab:  # nothing chases the gap between the boards (y 20..30)
        for p in (t.GetStart(), t.GetEnd()):
            assert not 20.5 < p.y / 1e6 < 29.5


def test_rip_up_nets_deletes_on_the_copy_and_reroutes(pcbnew, tmp_path):
    import test_routing_workflows_real as rw

    jar = _jar()
    board, path = rw._build(pcbnew, tmp_path, gnd_zone=False)
    sig = board.FindNet("SIG")
    # a detour the router would never draw: 3 segments up and around
    pts = [(9, 15), (9, 3), (31, 3), (31, 15)]
    for a, b in zip(pts, pts[1:]):
        rw._track(pcbnew, board, sig, a, b, pcbnew.F_Cu)
    pcbnew.SaveBoard(str(path), board)
    board = pcbnew.LoadBoard(str(path))
    before = len([t for t in board.GetTracks() if t.GetNetname() == "SIG"])
    started, result = _run(
        board,
        {
            "nets": ["SIG"],
            "ripUpNets": ["SIG"],
            "attempts": 1,
            "timeout": 150,
            "freeroutingJar": jar,
            "importMode": "always",
        },
    )
    assert result["ripUp"]["removed"]["items"] == before == 3
    # the live board is unchanged until job_apply
    assert len([t for t in board.GetTracks() if t.GetNetname() == "SIG"]) == 3
    from utils.jobs import JOBS

    assert JOBS.apply(started["jobId"], {})["success"]
    routed = pcbnew.LoadBoard(str(path))
    ys = [
        p.y / 1e6
        for t in routed.GetTracks()
        if t.GetNetname() == "SIG"
        for p in (t.GetStart(), t.GetEnd())
    ]
    assert ys and min(ys) > 5.0, "the ripped detour at y = 3 is gone"


def test_repair_drc_rips_the_flagged_copper_on_a_copy_and_keeps_the_better_board(pcbnew, tmp_path):
    """repairDrc (spec 2.9): an other-net track 0.05 mm from a pad is a clearance error; the
    repair step (worker pool: unroute fromDrc, route_nets) removes it and is kept."""
    import test_routing_workflows_real as rw

    jar = _jar()
    board, path = rw._build(pcbnew, tmp_path, wall=(2, 24))
    other = board.GetNetsByName()["OTHER"]
    rw._track(pcbnew, board, other, (33.6, 13), (33.6, 17), pcbnew.F_Cu)
    pcbnew.SaveBoard(str(path), board)
    board = pcbnew.LoadBoard(str(path))
    _, result = _run(
        board,
        {
            "nets": ["SIG"],
            "attempts": 1,
            "timeout": 150,
            "freeroutingJar": jar,
            "importMode": "always",
            "repairDrc": True,
            "repairSeconds": 60,
            "postImport": ["viaInPadNudge"],
        },
    )
    rep = result["postImport"]["repairDrc"]
    assert rep["applied"] is True, rep
    assert rep["drcErrors"] == [1, 0] and rep["nets"] == ["OTHER"]
    assert result["kicad"]["after"]["drcErrors"] == 0
    assert "viaInPadNudge" in result["postImport"]


def test_region_run_reports_removed_and_rerouted_copper(pcbnew, tmp_path):
    """Region mode (#58): the reply says what was in the region before and after, and the
    opens inside it; the rip-up of the window runs on the copy."""
    import test_routing_workflows_real as rw

    jar = _jar()
    board, path = rw._build(pcbnew, tmp_path)
    sig = board.GetNetsByName()["SIG"]
    for a, b in zip([(9, 15), (9, 5), (31, 5), (31, 15)], [(9, 5), (31, 5), (31, 15), None]):
        if b:
            rw._track(pcbnew, board, sig, a, b, pcbnew.F_Cu)
    pcbnew.SaveBoard(str(path), board)
    board = pcbnew.LoadBoard(str(path))
    box = {"x1": 2, "y1": 2, "x2": 38, "y2": 20}
    _, result = _run(
        board,
        {
            "region": box,
            "ripUpRegion": box,
            "attempts": 1,
            "timeout": 150,
            "freeroutingJar": jar,
            "importMode": "if_better",
        },
    )
    region = result["region"]
    assert region["copperBefore"]["mm"] > 40  # the detour
    assert region["ripped"]["items"] == 3
    assert region["opensAfter"] <= region["opensBefore"], region
    assert "SIG" in region["netsWithLessCopper"]  # the detour became a straight track
