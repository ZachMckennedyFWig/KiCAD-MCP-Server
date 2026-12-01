"""Pure fan-out geometry shared by the Stage A placement tools (no pcbnew).

* ``escape_dir``      -- which way a pin leaves its package (out along the pad's long axis)
* ``seg_cross``       -- proper crossing of two straight connections
* ``mst_edges``       -- Prim's minimum spanning tree over a few points
* ``hungarian``       -- min-cost assignment (Kuhn-Munkres, no scipy)
* ``hull_area``       -- convex-hull area of a few points (a loop's area)
* ``rect_gap``        -- edge-to-edge distance of two rectangles
* ``wrap_score``      -- wrap travel / crossings / length of an IC's fan-out (lab congestion.py)

Ported from the routability lab (BC_Player_v2_lab/tools/power_stage.py, pin_assign.py and
congestion.py). Coordinates in mm, KiCad's screen frame (Y down).
"""

import math
from typing import Any, Dict, List, Optional, Sequence, Tuple

Point = Tuple[float, float]
Rect = Tuple[float, float, float, float]

# escape stub beyond the pad end before a pin's connection is measured (lab ESC)
ESC_MM = 0.6


def dist(a: Point, b: Point) -> float:
    return math.hypot(a[0] - b[0], a[1] - b[1])


def pad_centre(pads: Sequence[Dict[str, Any]]) -> Point:
    """Centroid of a package's pads (the package centre for the fan-out direction)."""
    if not pads:
        return (0.0, 0.0)
    return (
        sum(p["x"] for p in pads) / len(pads),
        sum(p["y"] for p in pads) / len(pads),
    )


def is_centre_pad(pad: Dict[str, Any], pads: Sequence[Dict[str, Any]], centre: Point) -> bool:
    """An exposed/thermal pad: it covers the package centre."""
    x0, y0, x1, y1 = pad.get("bbox") or (
        pad["x"] - pad.get("w", 0) / 2,
        pad["y"] - pad.get("h", 0) / 2,
        pad["x"] + pad.get("w", 0) / 2,
        pad["y"] + pad.get("h", 0) / 2,
    )
    return len(pads) > 4 and x0 <= centre[0] <= x1 and y0 <= centre[1] <= y1


def escape_dir(
    pad: Dict[str, Any], centre: Point, pads: Sequence[Dict[str, Any]] = ()
) -> Optional[Point]:
    """Unit vector a pin leaves its package along: out along the pad's long axis, away
    from the package centre (QFN/QFP/SOIC rows); for a square pad, the dominant axis of its
    offset from the centre. None for a centre (exposed) pad."""
    if pads and is_centre_pad(pad, pads, centre):
        return None
    dx, dy = pad["x"] - centre[0], pad["y"] - centre[1]
    if math.hypot(dx, dy) < 1e-6:
        return None
    w, h = float(pad.get("w", 0.0)), float(pad.get("h", 0.0))
    if abs(w - h) > 0.05 * max(w, h, 1e-9):
        if w > h:
            return (math.copysign(1.0, dx), 0.0) if abs(dx) > 1e-6 else None
        return (0.0, math.copysign(1.0, dy)) if abs(dy) > 1e-6 else None
    if abs(dx) >= abs(dy):
        return (math.copysign(1.0, dx), 0.0)
    return (0.0, math.copysign(1.0, dy))


def escape_end(pad: Dict[str, Any], esc: Point, extra: float = ESC_MM) -> Point:
    """Where the escape stub ends: the pad end plus ``extra`` along ``esc``."""
    half = (pad.get("w", 0.0) if esc[0] else pad.get("h", 0.0)) / 2.0
    return (pad["x"] + esc[0] * (half + extra), pad["y"] + esc[1] * (half + extra))


def _orient(p: Point, q: Point, r: Point) -> float:
    return (q[0] - p[0]) * (r[1] - p[1]) - (q[1] - p[1]) * (r[0] - p[0])


def seg_cross(a: Point, b: Point, c: Point, d: Point) -> bool:
    """Segments ab and cd cross properly (a shared end point is not a crossing)."""
    if a == c or a == d or b == c or b == d:
        return False
    return (_orient(a, b, c) * _orient(a, b, d) < 0) and (_orient(c, d, a) * _orient(c, d, b) < 0)


def mst_edges(points: Sequence[Point]) -> List[Tuple[Point, Point]]:
    """Prim's minimum spanning tree (Euclidean) over a few points: its edges."""
    n = len(points)
    if n < 2:
        return []
    inside = [False] * n
    inside[0] = True
    best = [dist(points[0], p) for p in points]
    parent = [0] * n
    edges = []
    for _ in range(n - 1):
        k, bd = -1, math.inf
        for i in range(n):
            if not inside[i] and best[i] < bd:
                k, bd = i, best[i]
        inside[k] = True
        edges.append((points[parent[k]], points[k]))
        pk = points[k]
        for i in range(n):
            if not inside[i]:
                d = dist(pk, points[i])
                if d < best[i]:
                    best[i], parent[i] = d, k
    return edges


def hungarian(cost: Sequence[Sequence[float]]) -> List[int]:
    """Min-cost assignment for a square matrix (Kuhn-Munkres with potentials, O(n^3)).
    Returns the column chosen for each row."""
    n = len(cost)
    if n == 0:
        return []
    if any(len(row) != n for row in cost):
        raise ValueError("hungarian needs a square matrix")
    inf = math.inf
    u, v = [0.0] * (n + 1), [0.0] * (n + 1)
    p, way = [0] * (n + 1), [0] * (n + 1)
    for i in range(1, n + 1):
        p[0], j0 = i, 0
        minv, used = [inf] * (n + 1), [False] * (n + 1)
        while True:
            used[j0] = True
            i0, delta, j1 = p[j0], inf, 0
            for j in range(1, n + 1):
                if not used[j]:
                    cur = cost[i0 - 1][j - 1] - u[i0] - v[j]
                    if cur < minv[j]:
                        minv[j], way[j] = cur, j0
                    if minv[j] < delta:
                        delta, j1 = minv[j], j
            for j in range(n + 1):
                if used[j]:
                    u[p[j]] += delta
                    v[j] -= delta
                else:
                    minv[j] -= delta
            j0 = j1
            if p[j0] == 0:
                break
        while True:
            j1 = way[j0]
            p[j0] = p[j1]
            j0 = j1
            if j0 == 0:
                break
    out = [0] * n
    for j in range(1, n + 1):
        if p[j]:
            out[p[j] - 1] = j - 1
    return out


def hull_area(points: Sequence[Point]) -> float:
    """Area of the convex hull of a few points (monotone chain)."""
    pts = sorted(set((round(x, 6), round(y, 6)) for x, y in points))
    if len(pts) < 3:
        return 0.0

    def half(seq: Sequence[Point]) -> List[Point]:
        out: List[Point] = []
        for p in seq:
            while len(out) >= 2 and _orient(out[-2], out[-1], p) <= 0:
                out.pop()
            out.append(p)
        return out

    lower, upper = half(pts), half(list(reversed(pts)))
    hull = lower[:-1] + upper[:-1]
    s = 0.0
    for i in range(len(hull)):
        x0, y0 = hull[i]
        x1, y1 = hull[(i + 1) % len(hull)]
        s += x0 * y1 - x1 * y0
    return abs(s) / 2.0


def rect_gap(a: Rect, b: Rect) -> float:
    """Edge-to-edge distance of two axis-aligned rectangles (0 when they touch/overlap)."""
    dx = max(0.0, max(a[0] - b[2], b[0] - a[2]))
    dy = max(0.0, max(a[1] - b[3], b[1] - a[3]))
    return math.hypot(dx, dy)


def rects_overlap(a: Rect, b: Rect) -> bool:
    return a[0] < b[2] and b[0] < a[2] and a[1] < b[3] and b[1] < a[3]


def pad_rect(pad: Dict[str, Any]) -> Rect:
    b = pad.get("bbox")
    if b:
        return tuple(b)  # type: ignore[return-value]
    hw, hh = pad.get("w", 0.0) / 2.0, pad.get("h", 0.0) / 2.0
    return (pad["x"] - hw, pad["y"] - hh, pad["x"] + hw, pad["y"] + hh)


# --------------------------------------------------------------------------- #
# wrap travel (suggest_orientation; lab congestion.fanout_score)
# --------------------------------------------------------------------------- #


def wrap_score(
    ic_pads: Sequence[Dict[str, Any]],
    targets: Dict[str, List[Point]],
    centre: Point,
    skip_nets: Sequence[str] = (),
) -> Dict[str, Any]:
    """Wrap travel, fan-out crossings and Manhattan length of an IC's used signal pins.

    ``ic_pads`` carry ``esc`` (unit escape vector or None) and ``net``; ``targets`` maps a
    net to the pads it must reach off the IC. Each pin's target is its net's nearest pad
    (Manhattan). Wrap travel counts, per pin, how far beyond 45 degrees the direction from
    the package centre to the target turns away from the pin's escape direction, in
    quarter turns: a pin whose target lies behind the package has to go round it. The lab
    (E2b) found this predicts the routed order of an IC's rotations; the LDS feasibility
    score did not.
    """
    skip = set(skip_nets)
    lines: List[Tuple[Point, Point]] = []
    travel, length = 0.0, 0.0
    wraps: List[Dict[str, Any]] = []
    for p in ic_pads:
        esc, net = p.get("esc"), p.get("net") or ""
        if not esc or not net or net in skip:
            continue
        cands = targets.get(net) or []
        if not cands:
            continue
        q = min(cands, key=lambda t: abs(t[0] - p["x"]) + abs(t[1] - p["y"]))
        a_out = math.atan2(esc[1], esc[0])
        a_tgt = math.atan2(q[1] - centre[1], q[0] - centre[0])
        dang = abs((a_tgt - a_out + math.pi) % (2 * math.pi) - math.pi)
        t = max(0.0, dang - math.pi / 4) / (math.pi / 2)
        travel += t
        if t > 0.5:
            wraps.append({"pin": p["num"], "net": net, "quarterTurns": round(t, 2)})
        length += abs(q[0] - p["x"]) + abs(q[1] - p["y"])
        lines.append((escape_end(p, esc), q))
    cross = sum(
        seg_cross(*lines[i], *lines[j]) for i in range(len(lines)) for j in range(i + 1, len(lines))
    )
    return {
        "wrapTravel": round(travel, 2),
        "crossings": cross,
        "lengthMm": round(length, 1),
        "pins": len(lines),
        "wrapPins": wraps,
    }
