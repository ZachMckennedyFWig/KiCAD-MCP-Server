"""Planar pin assignment for swappable IC outputs (``plan_pin_swaps``; spec 4.2, lab E3).

Pure Python + numpy on plain data (no pcbnew). For each group of interchangeable pins of
an IC (an LED driver's CS/SW outputs, a GPIO bank, connector pins) the nets currently on
them are re-assigned to the pins so the fan-out is short and planar:

* every pin's start is its escape point: out along the pad's long axis, just outside the
  IC's courtyard;
* the cost of putting net N on pin P is the geodesic distance from P's escape point to the
  nearest pad of N off the IC, on a grid around obstacles (other courtyards, the IC's own
  courtyard, keep-outs, off-board cells), so a pin whose load sits behind the package pays
  for the way round;
* a Hungarian assignment minimises the total. A min-sum assignment is crossing-free in
  the planar sense: if two pin -> load paths crossed, swapping their loads would be
  shorter. The lab measured opens 8.2 -> 4.2 on U901 after such a remap (E3).
"""

import heapq
import math
from typing import Any, Dict, List, Optional, Sequence, Tuple

import numpy as np
from commands import fanout_geom as fg
from commands import placement_geom as pg

Point = Tuple[float, float]
Rect = Tuple[float, float, float, float]

UNREACHABLE = 1e6


def _points_in_poly(xs: np.ndarray, ys: np.ndarray, poly: Sequence[Point]) -> np.ndarray:
    """Even-odd point-in-polygon for arrays of points."""
    inside = np.zeros(xs.shape, dtype=bool)
    n = len(poly)
    for i in range(n):
        x0, y0 = poly[i]
        x1, y1 = poly[(i + 1) % n]
        if y0 == y1:
            continue
        cond = (y0 > ys) != (y1 > ys)
        xint = (x1 - x0) * (ys - y0) / (y1 - y0) + x0
        inside ^= cond & (xs < xint)
    return inside


class Grid:
    """Obstacle grid over a box (cell centres at x0 + (i + 0.5) * step)."""

    def __init__(self, box: Rect, step: float):
        self.step = step
        self.x0, self.y0 = box[0], box[1]
        self.nx = max(2, int(math.ceil((box[2] - box[0]) / step)))
        self.ny = max(2, int(math.ceil((box[3] - box[1]) / step)))
        self.blocked = np.zeros((self.ny, self.nx), dtype=bool)

    def centre(self, i: int, j: int) -> Point:
        return (self.x0 + (j + 0.5) * self.step, self.y0 + (i + 0.5) * self.step)

    def cell(self, p: Point) -> Tuple[int, int]:
        j = int((p[0] - self.x0) / self.step)
        i = int((p[1] - self.y0) / self.step)
        return min(max(i, 0), self.ny - 1), min(max(j, 0), self.nx - 1)

    def _window(self, b: Rect):
        j0 = max(0, int((b[0] - self.x0) / self.step))
        j1 = min(self.nx, int(math.ceil((b[2] - self.x0) / self.step)) + 1)
        i0 = max(0, int((b[1] - self.y0) / self.step))
        i1 = min(self.ny, int(math.ceil((b[3] - self.y0) / self.step)) + 1)
        return i0, i1, j0, j1

    def block_polygon(self, poly: Sequence[Point], value: bool = True) -> None:
        if len(poly) < 3:
            return
        xs_ = [p[0] for p in poly]
        ys_ = [p[1] for p in poly]
        i0, i1, j0, j1 = self._window((min(xs_), min(ys_), max(xs_), max(ys_)))
        if i0 >= i1 or j0 >= j1:
            return
        jj, ii = np.meshgrid(np.arange(j0, j1), np.arange(i0, i1))
        cx = self.x0 + (jj + 0.5) * self.step
        cy = self.y0 + (ii + 0.5) * self.step
        mask = _points_in_poly(cx, cy, poly)
        if value:
            self.blocked[i0:i1, j0:j1] |= mask
        else:
            self.blocked[i0:i1, j0:j1] &= ~mask

    def keep_inside(self, outlines: Sequence[Sequence[Point]]) -> None:
        """Block every cell outside all the outline polygons."""
        if not outlines:
            return
        jj, ii = np.meshgrid(np.arange(self.nx), np.arange(self.ny))
        cx = self.x0 + (jj + 0.5) * self.step
        cy = self.y0 + (ii + 0.5) * self.step
        inside = np.zeros_like(self.blocked)
        for o in outlines:
            inside |= _points_in_poly(cx, cy, o)
        self.blocked |= ~inside

    def dijkstra(self, start: Tuple[int, int]) -> np.ndarray:
        """Distances (mm) from ``start`` over free cells, 8-connected."""
        ny, nx, s = self.ny, self.nx, self.step
        blocked = self.blocked.ravel()
        dist = np.full(ny * nx, np.inf)
        si = start[0] * nx + start[1]
        dist[si] = 0.0
        d = dist  # local alias
        heap = [(0.0, si)]
        diag = s * math.sqrt(2.0)
        steps = ((-1, 0, s), (1, 0, s), (0, -1, s), (0, 1, s),
                 (-1, -1, diag), (-1, 1, diag), (1, -1, diag), (1, 1, diag))  # fmt: skip
        while heap:
            du, u = heapq.heappop(heap)
            if du > d[u]:
                continue
            ui, uj = divmod(u, nx)
            for di, dj, w in steps:
                vi, vj = ui + di, uj + dj
                if vi < 0 or vj < 0 or vi >= ny or vj >= nx:
                    continue
                v = vi * nx + vj
                if blocked[v]:
                    continue
                if di and dj and (blocked[ui * nx + vj] or blocked[vi * nx + uj]):
                    continue  # no corner cutting between two obstacles
                nd = du + w
                if nd < d[v]:
                    d[v] = nd
                    heapq.heappush(heap, (nd, v))
        return dist.reshape(ny, nx)

    def nearest_free(self, cell: Tuple[int, int], max_ring: int = 12) -> Optional[Tuple[int, int]]:
        i, j = cell
        if not self.blocked[i, j]:
            return cell
        for r in range(1, max_ring + 1):
            best = None
            for di in range(-r, r + 1):
                for dj in (-r, r) if abs(di) != r else range(-r, r + 1):
                    a, b = i + di, j + dj
                    if 0 <= a < self.ny and 0 <= b < self.nx and not self.blocked[a, b]:
                        dd = di * di + dj * dj
                        if best is None or dd < best[0]:
                            best = (dd, (a, b))
            if best:
                return best[1]
        return None


def escape_start(pad: Dict[str, Any], esc: Point, ic_box: Rect, step: float) -> Point:
    """Where a pin's path starts: its escape ray just past the IC's courtyard box."""
    x, y = pad["x"], pad["y"]
    if esc[0] > 0:
        t = ic_box[2] - x
    elif esc[0] < 0:
        t = x - ic_box[0]
    elif esc[1] > 0:
        t = ic_box[3] - y
    else:
        t = y - ic_box[1]
    t = max(t, 0.0) + step * 0.75
    return (x + esc[0] * t, y + esc[1] * t)


class TargetSet:
    """The free cells around a target pad from which it is reached, with the last hop."""

    __slots__ = ("pad", "idx", "hop")

    def __init__(self, grid: Grid, pad: Point, radius: float):
        self.pad = pad
        i0, i1, j0, j1 = grid._window(
            (pad[0] - radius, pad[1] - radius, pad[0] + radius, pad[1] + radius)
        )
        jg, ig = np.meshgrid(np.arange(j0, j1), np.arange(i0, i1))
        ii, jj = ig.ravel(), jg.ravel()
        free = ~grid.blocked[ii, jj]
        ii, jj = ii[free], jj[free]
        cx = grid.x0 + (jj + 0.5) * grid.step
        cy = grid.y0 + (ii + 0.5) * grid.step
        hop = np.hypot(cx - pad[0], cy - pad[1])
        keep = hop <= radius
        self.idx = (ii[keep], jj[keep])
        self.hop = hop[keep]

    def cost(self, dist: np.ndarray) -> float:
        if self.hop.size == 0:
            return UNREACHABLE
        v = dist[self.idx] + self.hop
        m = float(np.min(v))
        return m if math.isfinite(m) else UNREACHABLE


def assign(cost: Sequence[Sequence[float]]) -> List[int]:
    """Rows (pins) to columns (nets, padded with free dummies) by min total cost."""
    rows = len(cost)
    cols = len(cost[0]) if rows else 0
    n = max(rows, cols)
    sq = [[(cost[i][j] if i < rows and j < cols else 0.0) for j in range(n)] for i in range(n)]
    sol = fg.hungarian(sq)
    return [sol[i] if sol[i] < cols else -1 for i in range(rows)]


def count_crossings(
    lines: Sequence[Tuple[Point, Point]], others: Sequence[Tuple[Point, Point]]
) -> Tuple[int, int]:
    """(crossings among ``lines``, crossings of ``lines`` with ``others``)."""
    within = sum(
        fg.seg_cross(*lines[i], *lines[j])
        for i in range(len(lines))
        for j in range(i + 1, len(lines))
    )
    against = sum(fg.seg_cross(*a, *b) for a in lines for b in others)
    return within, against


def natural_key(s: str) -> List[Any]:
    return pg._natural_key(s)
