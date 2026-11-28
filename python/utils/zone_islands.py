"""Does new copper cut a pour into islands? (route_connection's pour check)

A planned route (tracks + vias of one net) carves a channel of clearance
around itself through every other-net zone fill it crosses. This module
rasterises each affected zone fill around the route, carves the route out,
and counts the connected pieces before and after. Pieces that do not touch
the border of the examined window are islands; new islands larger than
``min_area`` (mm^2) are reported.

Only filled zones can be checked (the fill is what gets cut); unfilled ones
are listed as unchecked. Same-net zones are not cut by the route (it joins
them), so only other-net zones are examined. The window is the route's
bounding box plus ``margin`` mm, so a piece that leaves the window counts as
connected: the check finds local islands (a pocket sealed off by the route),
which is the common failure.
"""

from __future__ import annotations

import math
import time
from collections import deque
from typing import Any, Dict, List, Optional, Sequence, Tuple

try:
    import numpy as np
except ImportError:  # pragma: no cover
    np = None  # type: ignore[assignment]

from utils import copper_geometry as cg

MAX_CELLS = 250_000


def label_pieces(mask) -> List[Tuple[int, bool, Tuple[int, int]]]:
    """Connected pieces (4-neighbour) of a boolean (nx, ny) mask.

    Returns (cells, touches_border, first_cell) per piece.
    """
    nx, ny = mask.shape
    seen = np.zeros_like(mask, dtype=bool)
    flat = mask.ravel()
    seen_f = seen.ravel()
    pieces = []
    for start_index in np.flatnonzero(flat):
        start = int(start_index)
        if seen_f[start]:
            continue
        seen_f[start] = True
        q = deque([start])
        n = 0
        border = False
        while q:
            c = q.popleft()
            n += 1
            i, j = divmod(c, ny)
            if i == 0 or j == 0 or i == nx - 1 or j == ny - 1:
                border = True
            for nb, ok in (
                (c - ny, i > 0),
                (c + ny, i < nx - 1),
                (c - 1, j > 0),
                (c + 1, j < ny - 1),
            ):
                if ok and flat[nb] and not seen_f[nb]:
                    seen_f[nb] = True
                    q.append(nb)
        pieces.append((n, border, divmod(start, ny)))
    return pieces


def _islands(mask, res: float, min_area: float) -> List[Tuple[float, Tuple[int, int]]]:
    return [
        (n * res * res, first)
        for n, border, first in label_pieces(mask)
        if not border and n * res * res >= min_area
    ]


def carve_and_count(
    rings: Sequence[Sequence[Tuple[float, float]]],
    cuts: Sequence[Tuple[cg.Shape, float]],
    window: Tuple[float, float, float, float],
    min_area: float = 0.25,
) -> Dict[str, Any]:
    """Islands of the fill ``rings`` inside ``window`` before/after carving ``cuts``.

    ``cuts`` is a list of (shape, clearance radius). Pure numpy, no pcbnew.
    """
    from commands.astar_support import even_odd_mask, mark_shape

    x0, y0, x1, y1 = window
    area = max((x1 - x0) * (y1 - y0), 1e-6)
    res = max(0.1, math.sqrt(area / MAX_CELLS))
    nx = int(math.ceil((x1 - x0) / res)) + 1
    ny = int(math.ceil((y1 - y0) / res)) + 1
    gx, gy = np.meshgrid(x0 + np.arange(nx) * res, y0 + np.arange(ny) * res, indexing="ij")
    before = even_odd_mask(rings, gx, gy)
    carved = np.zeros((nx, ny), dtype=bool)
    for shape, r in cuts:
        mark_shape(carved, shape, r, x0, y0, res)
    after = before & ~carved
    isl_before = _islands(before, res, min_area)
    isl_after = _islands(after, res, min_area)
    new = len(isl_after) - len(isl_before)
    largest = max(isl_after, key=lambda t: t[0]) if isl_after else None
    out: Dict[str, Any] = {
        "islandsBefore": len(isl_before),
        "islandsAfter": len(isl_after),
        "newIslands": max(0, new),
        "carvedMm2": round(float((before & carved).sum()) * res * res, 2),
    }
    if new > 0 and largest is not None:
        i, j = largest[1]
        out["largestMm2"] = round(largest[0], 2)
        out["near"] = [round(x0 + i * res, 2), round(y0 + j * res, 2)]
    return out


def island_warnings(
    board: Any,
    ctx: Dict[str, Any],
    net: str,
    plan: Any,
    opts: Dict[str, Any],
    deadline: Optional[float] = None,
    margin: float = 3.0,
) -> Tuple[List[str], List[str]]:
    """(warnings, unchecked zone descriptions) for ``plan`` on ``board``."""
    rules: cg.Rules = ctx["rules"]
    cu_ids: Dict[str, int] = ctx["cu_ids"]
    vr = opts["viaSize"] / 2
    clr_override = opts.get("clearance")
    warnings: List[str] = []
    unchecked: List[str] = []
    if not plan.tracks and not plan.vias:
        return warnings, unchecked
    for z in board.Zones():
        try:
            if z.GetIsRuleArea():
                continue
            znet = z.GetNetname() or ""
            if znet == net:
                continue
            zb = z.GetBoundingBox()
            zbox = (
                cg.mm(zb.GetLeft()),
                cg.mm(zb.GetTop()),
                cg.mm(zb.GetRight()),
                cg.mm(zb.GetBottom()),
            )
            for layer, lid in cu_ids.items():
                if not z.GetLayerSet().Contains(lid):
                    continue
                if deadline and time.time() > deadline:
                    unchecked.append(f"{znet or '(no net)'} on {layer} (time limit)")
                    continue
                clr = clr_override if clr_override is not None else rules.clearance(net, znet)
                try:
                    clr = max(clr, cg.mm(z.GetLocalClearance()))
                except Exception:
                    pass
                cuts = []
                for tl, a, b, w in plan.tracks:
                    if tl == layer:
                        cuts.append(
                            (cg.Shape("capsule", (a[0], a[1], b[0], b[1], w / 2), [tl]), clr)
                        )
                for x, y in plan.vias:
                    cuts.append((cg.Shape("circle", (x, y, vr), [layer]), clr))
                cuts = [c for c in cuts if _overlaps(c[0].bbox, zbox, c[1])]
                if not cuts:
                    continue
                if not z.IsFilled():
                    unchecked.append(f"{znet or '(no net)'} on {layer}")
                    continue
                ps = z.GetFilledPolysList(lid)
                rings = []
                for i in range(ps.OutlineCount()):
                    rings.append(cg._poly_points(ps.COutline(i)))
                    for j in range(ps.HoleCount(i)):
                        rings.append(cg._poly_points(ps.CHole(i, j)))
                if not rings:
                    continue
                bx = [c[0].bbox for c in cuts]
                window = (
                    max(min(b[0] for b in bx) - margin, zbox[0] - 0.5),
                    max(min(b[1] for b in bx) - margin, zbox[1] - 0.5),
                    min(max(b[2] for b in bx) + margin, zbox[2] + 0.5),
                    min(max(b[3] for b in bx) + margin, zbox[3] + 0.5),
                )
                try:
                    min_area = max(0.25, cg.mm(cg.mm(z.GetMinIslandArea())))
                except Exception:
                    min_area = 0.25
                res = carve_and_count(rings, cuts, window, min_area)
                if res["newIslands"]:
                    warnings.append(
                        f"the route cuts the {znet or '(no net)'} pour on {layer} into "
                        f"{res['newIslands']} new island(s)"
                        + (
                            f" (largest {res['largestMm2']} mm2 near {res['near']})"
                            if "near" in res
                            else ""
                        )
                        + "; use avoidRegions or another layer"
                    )
        except Exception:
            continue
    return warnings, unchecked


def _overlaps(b, zbox, r: float) -> bool:
    return not (
        b[2] + r < zbox[0] or b[0] - r > zbox[2] or b[3] + r < zbox[1] or b[1] - r > zbox[3]
    )
