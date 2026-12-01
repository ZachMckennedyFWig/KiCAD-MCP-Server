"""Real-pcbnew equivalence of the compiled A* (``native/kicad_astar``) and the Python search:
route_connection / route_nets with the engine forced each way (``KICAD_MCP_NATIVE_ASTAR``)
plan the same paths, and every grid the router built gives bit-for-bit the same search result.

Requires KICAD_USE_REAL_PCBNEW=1, the extension built into the Python running the tests
(``npm run build:native``; run with the venv's python, which sees pcbnew) and KiCad's stock
Resistor_SMD library. The lab-board case also needs the BC_Player v2 lab board
(``KICAD_MCP_LAB_BOARD`` or D:/KiCadMCPTests/...; skipped when absent).
"""

import importlib.util
import os
import shutil
import sys
from pathlib import Path

import pytest

PYTHON_DIR = Path(__file__).parent.parent / "python"
sys.path.insert(0, str(PYTHON_DIR))

pytestmark = [pytest.mark.integration, pytest.mark.real_pcbnew]

LAB = Path(
    os.environ.get(
        "KICAD_MCP_LAB_BOARD",
        "D:/KiCadMCPTests/BC_Player_v2_lab/build/states/W5_RIPPED.kicad_pcb",
    )
)


@pytest.fixture(autouse=True)
def require_real_pcbnew_and_native():
    if os.environ.get("KICAD_USE_REAL_PCBNEW") != "1":
        pytest.skip("requires KICAD_USE_REAL_PCBNEW=1")
    from utils import native_astar

    if native_astar._load() is None:
        pytest.skip(f"kicad_astar not built ({native_astar._load_error}): npm run build:native")


@pytest.fixture
def pcbnew():
    import pcbnew as real

    return real


@pytest.fixture
def base():
    spec = importlib.util.spec_from_file_location(
        "_routing_real_base_native", Path(__file__).parent / "test_routing_workflows_real.py"
    )
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture
def grids(monkeypatch):
    """Record every grid_search call (inputs + result) the router makes."""
    from commands import astar_router as ar

    seen = []
    orig = ar.grid_search

    def spy(*a, **k):
        res = orig(*a, **k)
        seen.append((a, k, res))
        return res

    monkeypatch.setattr(ar, "grid_search", spy)
    return seen


def _both(monkeypatch, fn):
    """Run ``fn`` with the engine forced to native, then to Python."""
    monkeypatch.setenv("KICAD_MCP_NATIVE_ASTAR", "1")
    nat = fn()
    monkeypatch.setenv("KICAD_MCP_NATIVE_ASTAR", "0")
    py = fn()
    monkeypatch.delenv("KICAD_MCP_NATIVE_ASTAR")
    return nat, py


def _replay(grids):
    """Run every recorded grid through both backends directly and compare everything."""
    from test_native_astar import _assert_same

    from commands import astar_router as ar
    from utils import native_astar

    mod = native_astar._load()
    assert grids
    for a, k, _res in grids:
        args = list(a) + [None] * (15 - len(a))
        names = ("weight", "max_expansions", "deadline")
        for i, name in enumerate(names, start=12):
            if name in k:
                args[i] = k[name]
        weight = 1.25 if args[12] is None else args[12]
        max_exp = ar.MAX_EXPANSIONS if args[13] is None else args[13]
        h, pen = args[3], args[4]
        py = ar.grid_search_py(
            *args[:3], None if h is None else list(h), None if pen is None else list(pen),
            *args[5:12], weight, max_exp, None,
        )  # fmt: skip
        nat = native_astar.grid_search(
            mod, *args[:12], weight, max_exp, None, ar._TURN_TAB, ar.DIRS
        )
        _assert_same(py, nat, f"grid {args[8]}x{args[9]}x{args[7]}")


def test_route_connection_same_path_both_engines(pcbnew, tmp_path, base, monkeypatch, grids):
    sys.path.insert(0, str(Path(__file__).parent))
    from commands.astar_router import RouterCommands

    board, _ = base._build(pcbnew, tmp_path, wall=(2, 24))
    req = {
        "net": "SIG",
        "from": {"ref": "R1", "pad": "2"},
        "to": {"ref": "R2", "pad": "1"},
        "dryRun": True,
        "detail": "full",
        "gridStep": 0.05,
    }

    def route():
        return RouterCommands(board).route_connection(req)

    nat, py = _both(monkeypatch, route)
    assert nat["success"] and py["success"], (nat, py)
    assert nat["engine"] == "native" and py["engine"] == "python"
    assert nat["path"] == py["path"] and nat["lengthMm"] == py["lengthMm"]
    assert [g[2]["engine"] for g in grids] == ["native"] * (len(grids) // 2) + ["python"] * (
        len(grids) // 2
    )
    _replay(grids)


def test_route_nets_same_result_both_engines(pcbnew, tmp_path, base, monkeypatch):
    from commands.astar_router import RouterCommands
    from commands.route_nets import NetsRouter

    board, _ = base._build(pcbnew, tmp_path, wall=(2, 24), gnd_zone=False)

    def route():
        return NetsRouter(RouterCommands(board)).route_nets(
            {"nets": ["BUS1", "BUS2", "SIG"], "dryRun": True, "detail": "items"}
        )

    nat, py = _both(monkeypatch, route)
    assert nat["engine"] == "native" and py["engine"] == "python"
    for key in ("statusCounts", "netsByStatus", "bestIteration", "stopReason"):
        assert nat[key] == py[key], key
    assert nat.get("nets") == py.get("nets")


@pytest.mark.skipif(not LAB.exists(), reason="BC_Player v2 lab board not available")
def test_lab_board_u901_route_same_path(pcbnew, tmp_path, monkeypatch, grids):
    """UI_SDA R801.1 -> U901.41 on the lab board (fine patches + coarse multi-res grid)."""
    sys.path.insert(0, str(Path(__file__).parent))
    from commands.astar_router import RouterCommands

    dst = tmp_path / "lab.kicad_pcb"
    shutil.copy(LAB, dst)
    for ext in (".kicad_pro", ".kicad_dru"):
        side = LAB.parents[2] / f"BC_Player_v2{ext}"
        if side.exists():
            shutil.copy(side, tmp_path / f"lab{ext}")
    board = pcbnew.LoadBoard(str(dst))
    req = {
        "net": "UI_SDA",
        "from": {"ref": "R801", "pad": "1"},
        "to": {"ref": "U901", "pad": "41"},
        "gridStep": 0.025,
        "searchMargin": 60,
        "maxSeconds": 600,
        "dryRun": True,
        "detail": "full",
    }

    def route():
        return RouterCommands(board).route_connection(req)

    nat, py = _both(monkeypatch, route)
    assert nat["success"] and py["success"], (nat.get("errorDetails"), py.get("errorDetails"))
    assert nat["path"] == py["path"]
    assert nat["stats"]["attempts"][-1]["expanded"] == py["stats"]["attempts"][-1]["expanded"]
    _replay(grids)
