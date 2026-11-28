"""Read-only routing quality reports.

``detour_report``
    Per net: routed copper length (tracks and arcs, every layer) against the minimum
    spanning tree of its pad centres (straight-line, the shortest a tree joining the pads
    can be up to the Steiner factor of about 0.87), worst ratio first. A 2-pin net routed
    72 mm for a 10 mm pad distance shows up as ratio 7.2. Nets that own a copper zone
    (planes) are left out unless ``includeZoneNets``: their copper length says nothing
    about detours. Summary-first: counts, the ratio histogram and the first ``limit``
    nets.
"""

from __future__ import annotations

import math
from typing import Any, Dict, List, Sequence, Tuple

from utils.summarize import resolve_limit

Point = Tuple[float, float]


def mst_length(points: Sequence[Point]) -> float:
    """Euclidean minimum spanning tree length of ``points`` (Prim, O(n^2))."""
    pts = list(dict.fromkeys((round(x, 6), round(y, 6)) for x, y in points))
    n = len(pts)
    if n < 2:
        return 0.0
    in_tree = [False] * n
    best = [math.inf] * n
    best[0] = 0.0
    total = 0.0
    for _ in range(n):
        i = min((k for k in range(n) if not in_tree[k]), key=lambda k: best[k])
        in_tree[i] = True
        total += best[i]
        xi, yi = pts[i]
        for k in range(n):
            if not in_tree[k]:
                d = math.hypot(pts[k][0] - xi, pts[k][1] - yi)
                if d < best[k]:
                    best[k] = d
    return total


def _bucket(ratio: float) -> str:
    for edge, label in ((1.25, "<1.25"), (1.5, "1.25-1.5"), (2.0, "1.5-2"), (3.0, "2-3")):
        if ratio < edge:
            return label
    return ">=3"


def detour_report(board: Any, params: Dict[str, Any]) -> Dict[str, Any]:
    from commands.board_query import BoardIndex, LayerNames, connectivity, find_islands

    nets_param = params.get("nets")
    wanted = None
    if nets_param:
        from commands.board_repair import expand_nets

        names, err = expand_nets(board, nets_param)
        if err:
            raise ValueError(err)
        wanted = set(names)
    include_zone_nets = bool(params.get("includeZoneNets", False))
    min_mst = float(params.get("minMstMm", 1.0))
    threshold = float(params.get("ratioThreshold", 2.0))
    if threshold < 1:
        raise ValueError("ratioThreshold must be >= 1")
    limit = resolve_limit(params, 20)

    index = BoardIndex(board)
    rows: List[Dict[str, Any]] = []
    unrouted = 0
    skipped_zone = 0
    for code, name in index.net_names.items():
        if code <= 0 or not name or (wanted is not None and name not in wanted):
            continue
        pads = index.pads.get(code, [])
        if len(pads) < 2:
            continue
        if index.zones.get(code) and not include_zone_nets:
            skipped_zone += 1
            continue
        pts = []
        for pad, _fp in pads:
            p = pad.GetPosition()
            pts.append((p.x / 1e6, p.y / 1e6))
        mst = mst_length(pts)
        if mst < min_mst:
            continue
        tracks = index.tracks.get(code, [])
        length = sum(t.GetLength() for t in tracks) / 1e6
        if length <= 0:
            unrouted += 1
            continue
        ratio = length / mst if mst > 0 else math.inf
        rows.append(
            {
                "net": name,
                "lengthMm": round(length, 2),
                "mstMm": round(mst, 2),
                "ratio": round(ratio, 2),
                "extraMm": round(length - mst, 2),
                "pads": len(pads),
                "vias": len(index.vias.get(code, [])),
                "_code": code,
            }
        )
    rows.sort(key=lambda r: (-r["ratio"], -r["extraMm"]))
    shown = rows if limit is None else rows[:limit]
    # Partial routing inflates nothing but can hide a detour: say which shown nets are open.
    if shown:
        conn, err = connectivity(board)
        if not err:
            ln = LayerNames(board)
            for r in shown:
                try:
                    islands, _ = find_islands(conn, index, ln, r["_code"], with_fragments=False)
                    if len(islands) > 1:
                        r["unroutedConnections"] = len(islands) - 1
                except Exception:
                    pass
    for r in rows:
        r.pop("_code", None)
    over = [r for r in rows if r["ratio"] >= threshold]
    histogram: Dict[str, int] = {}
    for r in rows:
        b = _bucket(r["ratio"])
        histogram[b] = histogram.get(b, 0) + 1
    msg = f"{len(rows)} routed net(s): {len(over)} at or over {threshold:g}x their pad MST"
    if over:
        top = over[0]
        msg += f" (worst {top['net']}: {top['lengthMm']} mm vs {top['mstMm']} mm, x{top['ratio']})"
    result: Dict[str, Any] = {
        "success": True,
        "message": msg,
        "counts": {
            "nets": len(rows),
            "overThreshold": len(over),
            "unroutedNets": unrouted,
            "zoneNetsSkipped": skipped_zone,
        },
        "ratioThreshold": threshold,
        "histogram": histogram,
        "extraMmOverThreshold": round(sum(r["extraMm"] for r in over), 1),
        "nets": shown,
        "netsTruncated": len(shown) < len(rows),
        "note": (
            "ratio = routed copper length / minimum spanning tree of the pad centres; a "
            "multi-pin net's best tree can be up to ~13% shorter than its MST"
        ),
    }
    return result
