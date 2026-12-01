"""Stub-level tests for the astar4 workstream: the core grid search (plain buffers), escape
splicing, the Code Mode time-budget clamp (MCP_ISSUES #57 timeout) and the command timeout
of a long route_nets / rerouteWith: 'freerouting' call."""

import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent / "python"))

np = pytest.importorskip("numpy")


def _grid(nx, ny, nl=1, walls=()):
    blocked = np.zeros((nl, nx, ny), dtype=bool)
    border = np.zeros((nx, ny), dtype=bool)
    border[0, :] = border[-1, :] = border[:, 0] = border[:, -1] = True
    for k, i, j in walls:
        blocked[k, i, j] = True
    blocked |= border[None]
    return blocked, border


def test_grid_search_finds_a_path_around_a_wall():
    from commands.astar_router import grid_search

    nx = ny = 12
    walls = [(0, 6, j) for j in range(1, 10)]
    blocked, border = _grid(nx, ny, walls=walls)
    start = 0 * nx * ny + 2 * ny + 5
    goal = 0 * nx * ny + 9 * ny + 5
    out = grid_search(
        blocked.reshape(-1).tobytes(),
        border.reshape(-1).tobytes(),
        border.reshape(-1).tobytes(),
        None,
        None,
        [(start, 0.0)],
        {goal},
        1,
        nx,
        ny,
        [1.0],
        10.0,
    )
    assert out["goal"] == goal
    seq = [goal]
    while seq[-1] in out["came"]:
        seq.append(out["came"][seq[-1]])
    assert seq[-1] == start
    assert all((s // ny, s % ny) not in {(6, j) for j in range(1, 10)} for s in seq)


def test_grid_search_ignores_starts_on_the_border():
    """MCP_ISSUES #25: a start state on the blocked border ring (or off the grid) must not
    be expanded; expanding it stepped off the buffer (IndexError)."""
    from commands.astar_router import grid_search

    nx = ny = 6
    blocked, border = _grid(nx, ny)
    on_border = (nx - 1) * ny + 3
    out = grid_search(
        blocked.reshape(-1).tobytes(),
        border.reshape(-1).tobytes(),
        border.reshape(-1).tobytes(),
        None,
        None,
        [(on_border, 0.0), (10_000, 0.0)],
        {2 * ny + 2},
        1,
        nx,
        ny,
        [1.0],
        10.0,
    )
    assert out["goal"] is None and out["expanded"] == 0


def test_grid_search_flood_costs_every_reachable_cell():
    from commands.astar_router import grid_search

    nx = ny = 8
    blocked, border = _grid(nx, ny, nl=2)
    out = grid_search(
        blocked.reshape(-1).tobytes(),
        border.reshape(-1).tobytes(),
        border.reshape(-1).tobytes(),
        None,
        None,
        [(3 * ny + 3, 0.0)],
        set(),
        2,
        nx,
        ny,
        [1.0, 1.0],
        4.0,
    )
    best = out["best"]
    assert best[3 * ny + 3] == 0.0
    assert best[nx * ny + 3 * ny + 3] == pytest.approx(4.0)  # a via on the other layer
    assert best[4 * ny + 3] == pytest.approx(1.0)


def test_splice_escapes_adds_the_stub_at_both_ends():
    from commands.astar_router import _splice_escapes

    a = (1.0, 1.0, "F.Cu")
    b = (5.0, 1.0, "F.Cu")
    pts = [a, (3.0, 1.0, "F.Cu"), b]
    esc = {
        a: [(0.5, 0.9, "F.Cu"), (0.9, 0.9, "F.Cu"), a],
        b: [(5.5, 1.2, "F.Cu"), (5.1, 1.2, "F.Cu"), b],
    }
    stats = {}
    out = _splice_escapes(pts, esc, stats)
    assert out[0] == (0.5, 0.9, "F.Cu") and out[-1] == (5.5, 1.2, "F.Cu")
    assert out[2] == a and out[-3] == b
    assert stats["channelEscape"] == ["start", "end"]


class _Run:
    """Just what clamp_budget reads from a Code Mode run."""

    def __init__(self, left):
        self.deadline = time.monotonic() + left


def test_code_mode_cuts_a_long_route_budget_to_the_program_time():
    from commands.code_mode import BUDGET_RESERVE_SEC, _Run as Run

    run = _Run(300.0)
    args = {"nets": ["A"], "maxSeconds": 600}
    clamped = Run.clamp_budget(run, "route_nets", args)
    assert clamped["asked"] == 600 and clamped["param"] == "maxSeconds"
    assert args["maxSeconds"] <= 300 - BUDGET_RESERVE_SEC + 0.5
    # within the budget, async, or not a budgeted command: untouched
    args2 = {"maxSeconds": 60}
    assert Run.clamp_budget(_Run(600.0), "route_connection", args2) is None
    assert args2["maxSeconds"] == 60
    assert Run.clamp_budget(_Run(10.0), "route_nets", {"async": True}) is None
    assert Run.clamp_budget(_Run(10.0), "autoroute", {"timeout": 900}) is None
