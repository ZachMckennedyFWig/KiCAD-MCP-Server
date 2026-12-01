"""Pure geometry for the completion tools (``complete_opens``, ``resolve_boxed_pins``,
``resolve_hotspot``; MCP_UPGRADE_SPEC 3.4 / 3.5, lab ``tools/e14_escround.py`` and ``e6.py``).

No pcbnew here, so everything is unit-testable:

* :func:`seg_hits_box` -- Liang-Barsky: does a segment (or a point) meet an axis-aligned box?
  A window rip uses it so tracks that only *cross* the box go too (spec 3.4 step 1).
* :func:`open_items` -- the real opens of a kicad-cli DRC report as ``{net, points}`` (the
  cable gaps of a panel already taken out by the caller).
* :func:`cluster_opens` -- single-linkage clusters of the open endpoints (lab ``clusters``):
  ``clusterMm`` apart at most; with ``long_mm`` an open whose two ends are farther apart than
  that is returned on its own as a *long* open (a corridor window, spec 3.4 "long opens").
* :func:`corridor_paths` -- the fallback "relaxed path" of a long open when the A* router
  has no relaxed mode: the straight line and the two L-shaped paths between the ends.
* :func:`path_hits` -- does a segment come within ``buffer`` of a polyline?

Boxes are ``(x0, y0, x1, y1)`` in mm, y down (board coordinates).
"""

from __future__ import annotations

import math
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

Box = Tuple[float, float, float, float]
Point = Tuple[float, float]


def seg_hits_box(box: Box, x0: float, y0: float, x1: float, y1: float) -> bool:
    """Liang-Barsky clipping: True when the segment (x0, y0)-(x1, y1) meets ``box``
    (a zero-length segment is a point test; touching the border counts)."""
    bx0, by0, bx1, by1 = box
    dx, dy = x1 - x0, y1 - y0
    t0, t1 = 0.0, 1.0
    for p, q in ((-dx, x0 - bx0), (dx, bx1 - x0), (-dy, y0 - by0), (dy, by1 - y0)):
        if p == 0:
            if q < 0:
                return False
            continue
        t = q / p
        if p < 0:
            t0 = max(t0, t)
        else:
            t1 = min(t1, t)
        if t0 > t1:
            return False
    return True


def expand(box: Box, margin: float) -> Box:
    return (box[0] - margin, box[1] - margin, box[2] + margin, box[3] + margin)


def box_of(points: Iterable[Point]) -> Box:
    pts = list(points)
    xs = [p[0] for p in pts]
    ys = [p[1] for p in pts]
    return (min(xs), min(ys), max(xs), max(ys))


def rounded_box(box: Sequence[float], nd: int = 2) -> List[float]:
    return [round(float(v), nd) for v in box]


def point_in_box(box: Box, x: float, y: float) -> bool:
    return box[0] <= x <= box[2] and box[1] <= y <= box[3]


def outside_regions(box: Box, far: float = 10000.0) -> List[Dict[str, float]]:
    """Four rectangles covering everything outside ``box`` (an ``exclude.regions`` list that
    confines ``fanout_to_planes`` to the box, as the lab did)."""
    x0, y0, x1, y1 = box
    return [
        {"x1": -far, "y1": -far, "x2": x0, "y2": far},
        {"x1": x1, "y1": -far, "x2": far, "y2": far},
        {"x1": x0, "y1": -far, "x2": x1, "y2": y0},
        {"x1": x0, "y1": y1, "x2": x1, "y2": far},
    ]


# --------------------------------------------------------------------------- DRC opens


def _item_xy(item: Dict[str, Any]) -> Optional[Point]:
    pos = item.get("pos")
    if isinstance(pos, dict):
        try:
            return (float(pos["x"]), float(pos["y"]))
        except (KeyError, TypeError, ValueError):
            return None
    return None


def open_items(
    violations: Sequence[Dict[str, Any]], net_of: Optional[Any] = None
) -> List[Dict[str, Any]]:
    """``[{net, points: [(x, y), (x, y)], items: [descriptions]}]`` for every unconnected-items
    violation (pass only the real ones). ``net_of(violation) -> [nets]`` names the net
    (default: the ``[NET]`` in the item descriptions)."""
    import re

    rx = re.compile(r"\[([^\]]+)\]")
    out: List[Dict[str, Any]] = []
    for v in violations:
        if not (v.get("type") == "unconnected_items" or v.get("category") == "unconnected_items"):
            continue
        items = v.get("items") or []
        pts = [p for p in (_item_xy(it) for it in items) if p is not None]
        if not pts:
            continue
        nets: List[str] = list(net_of(v)) if net_of is not None else []
        if not nets:
            for it in items:
                m = rx.search(str(it.get("description", "")))
                if m and m.group(1) not in nets:
                    nets.append(m.group(1))
        out.append(
            {
                "net": nets[0] if nets else "?",
                "points": pts[:2],
                "items": [str(it.get("description", ""))[:80] for it in items[:2]],
            }
        )
    return out


def open_length(op: Dict[str, Any]) -> float:
    pts = op.get("points") or []
    if len(pts) < 2:
        return 0.0
    return math.dist(pts[0], pts[1])


def cluster_opens(
    opens: Sequence[Dict[str, Any]],
    link: float = 6.0,
    long_mm: Optional[float] = None,
    max_span: float = 40.0,
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """Single-linkage clusters of the opens' endpoints (lab ``e6.clusters``).

    Returns ``(clusters, long_opens)``. A cluster is ``{box, nets, points, opens}`` (``box`` is
    the bounding box of its points, no margin). With ``long_mm``, an open whose ends are more
    than ``long_mm`` apart is not clustered but returned in ``long_opens`` (a corridor window);
    without it, its two ends join the clustering as separate points. A cluster wider or taller
    than ``max_span`` is split back into one window per endpoint (as the lab did: a window that
    big rips half the board)."""
    long_opens: List[Dict[str, Any]] = []
    items: List[Tuple[str, Point, int]] = []
    for k, op in enumerate(opens):
        pts = op.get("points") or []
        if long_mm is not None and len(pts) >= 2 and open_length(op) > long_mm:
            long_opens.append(op)
            continue
        for p in pts:
            items.append((op.get("net", "?"), (float(p[0]), float(p[1])), k))
    parent = list(range(len(items)))

    def find(i: int) -> int:
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    for i in range(len(items)):
        for j in range(i + 1, len(items)):
            if math.dist(items[i][1], items[j][1]) < link:
                ri, rj = find(i), find(j)
                if ri != rj:
                    parent[ri] = rj
    groups: Dict[int, List[Tuple[str, Point, int]]] = {}
    for i, it in enumerate(items):
        groups.setdefault(find(i), []).append(it)
    clusters: List[Dict[str, Any]] = []
    for g in groups.values():
        bx = box_of(p for _, p, _ in g)
        if bx[2] - bx[0] > max_span or bx[3] - bx[1] > max_span:
            for n, p, k in g:
                clusters.append(
                    {"box": (p[0], p[1], p[0], p[1]), "nets": [n], "points": [p], "opens": [k]}
                )
            continue
        clusters.append(
            {
                "box": bx,
                "nets": sorted({n for n, _, _ in g}),
                "points": [p for _, p, _ in g],
                "opens": sorted({k for _, _, k in g}),
            }
        )
    # biggest clusters (most open endpoints) first: they hold the most to gain
    clusters.sort(key=lambda c: (-len(c["points"]), c["box"][0], c["box"][1]))
    return clusters, long_opens


# --------------------------------------------------------------------------- corridors


def corridor_paths(a: Point, b: Point) -> List[List[Point]]:
    """Fallback relaxed paths between two points: straight, then the two L shapes."""
    out = [[a, b]]
    if abs(a[0] - b[0]) > 1e-6 and abs(a[1] - b[1]) > 1e-6:
        out.append([a, (b[0], a[1]), b])
        out.append([a, (a[0], b[1]), b])
    return out


def path_length(path: Sequence[Point]) -> float:
    return sum(math.dist(p, q) for p, q in zip(path, path[1:]))


def _seg_seg_dist(a: Point, b: Point, c: Point, d: Point) -> float:
    from utils.copper_geometry import seg_seg_dist

    return seg_seg_dist(a, b, c, d)


def path_hits(path: Sequence[Point], a: Point, b: Point, buffer: float) -> bool:
    """True when the segment a-b comes within ``buffer`` of the polyline ``path``."""
    if len(path) == 1:
        path = [path[0], path[0]]
    for p, q in zip(path, path[1:]):
        if _seg_seg_dist(p, q, a, b) <= buffer:
            return True
    return False


def path_box(path: Sequence[Point], buffer: float = 0.0) -> Box:
    return expand(box_of(path), buffer)
