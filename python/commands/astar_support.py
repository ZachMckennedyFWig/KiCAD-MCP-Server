"""Helpers for the grid A* router (``commands/astar_router.py``).

Pure-ish building blocks kept out of the router class so they can be unit
tested without pcbnew:

- copper layer aliases (canonical ``In1.Cu`` and user names like ``In1.Cu.GND``),
- even-odd polygon rasterisation on the routing grid,
- soft-cost grids (pin-escape corridors, congestion) as ``cost_fn`` callbacks,
- plane targets (``to: {plane: "In1.Cu"}``) as ``goal_fn`` callbacks,
- the length sanity check (``maxLengthFactor``, net tags ``keepShort``/``switching``),
- the "what blocked the search" summary,
- rip-up records (delete and restore tracks/vias).

All coordinates are board millimetres (y down).
"""

from __future__ import annotations

import math
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Set, Tuple

try:
    import numpy as np
except ImportError:  # pragma: no cover
    np = None  # type: ignore[assignment]

from utils import copper_geometry as cg
from utils.summarize import group_counts

CostFn = Callable[..., Any]

# ---------------------------------------------------------------------------
# Layer names
# ---------------------------------------------------------------------------


def layer_aliases(cu_names: Dict[int, str], pcbnew: Any = None) -> Dict[str, str]:
    """``{alias: board layer name}`` for every copper layer.

    The board name (``GetLayerName``) is what the router uses internally; the
    canonical name (``In1.Cu``) and lower-case spellings resolve to it, so a
    layer the user renamed to "In1.Cu.GND" is found by either name.
    """
    out: Dict[str, str] = {}
    for lid, name in cu_names.items():
        names = [name]
        std = None
        if pcbnew is not None:
            try:
                std = pcbnew.BOARD.GetStandardLayerName(lid)
            except Exception:
                try:
                    std = pcbnew.LayerName(lid)
                except Exception:
                    std = None
        if isinstance(std, str) and std:
            names.append(std)
        for n in names:
            out.setdefault(n, name)
            out.setdefault(n.lower(), name)
    return out


def resolve_layer(aliases: Dict[str, str], name: Any) -> Optional[str]:
    """The board layer name for ``name`` (user or canonical), or None if unknown."""
    if name is None:
        return None
    s = str(name).strip()
    return aliases.get(s) or aliases.get(s.lower())


def resolve_layers(
    aliases: Dict[str, str], names: Optional[Iterable[Any]]
) -> Tuple[List[str], List[str]]:
    """(resolved, unknown) for a list of layer names."""
    ok: List[str] = []
    bad: List[str] = []
    for n in names or []:
        r = resolve_layer(aliases, n)
        if r is None:
            bad.append(str(n))
        elif r not in ok:
            ok.append(r)
    return ok, bad


# ---------------------------------------------------------------------------
# Rasterisation helpers
# ---------------------------------------------------------------------------


def even_odd_mask(rings: Sequence[Sequence[Tuple[float, float]]], gx, gy):
    """Boolean mask of grid points inside ``rings`` (even-odd: outlines and holes).

    Only edges that can cross a ray from a grid point to +x matter: a ring whose bounding
    box misses the grid, an edge whose y span misses it or that lies wholly left of it
    cannot change any point's parity. A plane's fill has a hole ring around every pad and
    via of the board, so this keeps a plane-via goal mask in milliseconds instead of seconds
    (MCP_ISSUES #105)."""
    inside = np.zeros(gx.shape, dtype=bool)
    if gx.size == 0:
        return inside
    wx0, wx1 = float(gx.min()), float(gx.max())
    wy0, wy1 = float(gy.min()), float(gy.max())
    for poly in rings:
        n = len(poly)
        if n < 3:
            continue
        pts = np.asarray(poly, dtype=np.float64)
        if (
            pts[:, 0].max() < wx0
            or pts[:, 1].max() < wy0
            or pts[:, 1].min() > wy1
            or pts[:, 0].min() > wx1
        ):
            # wholly left, above or below: no crossing; wholly right: an even number
            continue
        a = pts
        b = np.roll(pts, -1, axis=0)
        ymin = np.minimum(a[:, 1], b[:, 1])
        ymax = np.maximum(a[:, 1], b[:, 1])
        keep = (a[:, 1] != b[:, 1]) & (ymax >= wy0) & (ymin <= wy1)
        keep &= np.maximum(a[:, 0], b[:, 0]) >= wx0
        if not keep.any():
            continue
        ring = np.zeros(gx.shape, dtype=bool)
        for (ax, ay), (bx, by) in zip(a[keep].tolist(), b[keep].tolist()):
            ring ^= ((ay > gy) != (by > gy)) & (gx < ax + (gy - ay) * (bx - ax) / (by - ay))
        inside ^= ring
    return inside


def mark_shape(grid, shape: cg.Shape, r: float, x0: float, y0: float, res: float, value=True):
    """Set ``grid[i, j] = value`` where the grid point is closer than ``r`` to ``shape``.

    ``grid`` is (nx, ny); for a float grid ``value`` is max-combined.
    """
    nx, ny = grid.shape
    bx0, by0, bx1, by1 = shape.bbox
    i0 = max(0, int((bx0 - r - x0) / res))
    i1 = min(nx - 1, int((bx1 + r - x0) / res) + 1)
    j0 = max(0, int((by0 - r - y0) / res))
    j1 = min(ny - 1, int((by1 + r - y0) / res) + 1)
    if i0 > i1 or j0 > j1:
        return
    xs = x0 + np.arange(i0, i1 + 1) * res
    ys = y0 + np.arange(j0, j1 + 1) * res
    gx, gy = np.meshgrid(xs, ys, indexing="ij")
    hit = shape.distance_grid(gx, gy) < r
    sub = grid[i0 : i1 + 1, j0 : j1 + 1]
    if grid.dtype == bool:
        sub |= hit
    else:
        np.maximum(sub, np.where(hit, value, 0.0).astype(grid.dtype), out=sub)


def penalty_cost_fn(
    items: Sequence[Tuple[cg.Shape, float, float]], layers: Sequence[str]
) -> Optional[CostFn]:
    """A ``cost_fn`` adding ``penalty`` per cell step inside each (shape, radius, penalty)."""
    if not items:
        return None
    lindex = {L: k for k, L in enumerate(layers)}

    def fn(x0: float, y0: float, nx: int, ny: int, res: float):
        pen = np.zeros((len(layers), nx, ny), dtype=np.float32)
        any_hit = False
        for shape, r, penalty in items:
            bx0, by0, bx1, by1 = shape.bbox
            if bx1 + r < x0 or by1 + r < y0 or bx0 - r > x0 + nx * res or by0 - r > y0 + ny * res:
                continue
            for L in shape.layers:
                k = lindex.get(L)
                if k is not None:
                    mark_shape(pen[k], shape, r, x0, y0, res, penalty)
                    any_hit = True
        return pen if any_hit else None

    return fn


def combine_cost_fns(fns: Sequence[Optional[CostFn]]) -> Optional[CostFn]:
    fns = [f for f in fns if f is not None]
    if not fns:
        return None
    if len(fns) == 1:
        return fns[0]

    def fn(x0, y0, nx, ny, res):
        out = None
        for f in fns:
            g = f(x0, y0, nx, ny, res)
            if g is None:
                continue
            out = g if out is None else out + g
        return out

    return fn


# ---------------------------------------------------------------------------
# Pin-escape corridors (avoidPinEscapes)
# ---------------------------------------------------------------------------


def escape_corridors(
    board: Any,
    ctx: Dict[str, Any],
    net: str,
    window: Tuple[float, float, float, float],
    min_pads: int = 4,
    reach: float = 0.0,
) -> List[cg.Shape]:
    """Capsules in front of every unrouted other-net pad of multi-pin footprints in ``window``.

    The corridor starts at the pad centre and runs outward (away from the
    footprint's pad centroid, along the pad's long axis when it has one) for
    half the pad length plus one pin pitch; its radius is half the pad's
    short side. A pad is "unrouted" when no track or via touches it and its
    net has at least one other pad.
    """
    cu_ids = ctx["cu_ids"]
    counts = ctx.get("_netPadCounts")
    if counts is None:
        counts = {}
        for fp in board.GetFootprints():
            for p in fp.Pads():
                n = p.GetNetname()
                if n:
                    counts[n] = counts.get(n, 0) + 1
        ctx["_netPadCounts"] = counts
    try:
        conn = board.GetConnectivity()
    except Exception:
        conn = None
    wx0, wy0, wx1, wy1 = window
    out: List[cg.Shape] = []
    for fp in board.GetFootprints():
        pads = list(fp.Pads())
        if len(pads) < min_pads:
            continue
        pos = [(cg.mm(p.GetPosition().x), cg.mm(p.GetPosition().y)) for p in pads]
        if not any(wx0 - 2 <= x <= wx1 + 2 and wy0 - 2 <= y <= wy1 + 2 for x, y in pos):
            continue
        cx = sum(x for x, _ in pos) / len(pos)
        cy = sum(y for _, y in pos) / len(pos)
        for idx, pad in enumerate(pads):
            pnet = pad.GetNetname() or ""
            if not pnet or pnet == net or pnet.startswith("unconnected-"):
                continue
            if counts.get(pnet, 0) < 2:
                continue
            px, py = pos[idx]
            if not (wx0 - 2 <= px <= wx1 + 2 and wy0 - 2 <= py <= wy1 + 2):
                continue
            if conn is not None and _pad_is_routed(conn, pad):
                continue
            pitch = min(
                (math.hypot(px - qx, py - qy) for k, (qx, qy) in enumerate(pos) if k != idx),
                default=1.0,
            )
            bb = pad.GetBoundingBox()
            w, h = cg.mm(bb.GetWidth()), cg.mm(bb.GetHeight())
            corridor = escape_capsule((px, py), (cx, cy), w, h, pitch, reach)
            if corridor is None:
                continue
            layers = [name for name, lid in cu_ids.items() if pad.IsOnLayer(lid)]
            (ax, ay), (bx, by), r = corridor
            out.append(
                cg.Shape(
                    "capsule",
                    (ax, ay, bx, by, r),
                    layers,
                    pnet,
                    "escape",
                    f"{fp.GetReference()}.{pad.GetNumber()}",
                )
            )
    return out


def escape_capsule(
    pad: Tuple[float, float],
    centroid: Tuple[float, float],
    w: float,
    h: float,
    pitch: float,
    reach: float = 0.0,
):
    """((start), (end), radius) of the escape corridor of one pad, or None (centre pad).
    The corridor runs half the pad length plus one pitch (0.3-2 mm) past the pad centre, or
    ``reach`` mm past the pad end when that is longer (escapeReachMm)."""
    vx, vy = pad[0] - centroid[0], pad[1] - centroid[1]
    if math.hypot(vx, vy) < 1e-3:
        return None
    if w > 1.2 * h:
        d = (1.0 if vx >= 0 else -1.0, 0.0)
    elif h > 1.2 * w:
        d = (0.0, 1.0 if vy >= 0 else -1.0)
    elif abs(vx) >= abs(vy):
        d = (1.0 if vx >= 0 else -1.0, 0.0)
    else:
        d = (0.0, 1.0 if vy >= 0 else -1.0)
    half_len = (w if d[0] else h) / 2.0
    short = min(w, h)
    length = half_len + max(0.3, min(pitch, 2.0), reach)
    end = (pad[0] + d[0] * length, pad[1] + d[1] * length)
    return (pad, end, short / 2.0)


def _pad_is_routed(conn: Any, pad: Any) -> bool:
    try:
        for it in conn.GetConnectedItems(pad):
            if it.GetClass() in ("PCB_TRACK", "PCB_ARC", "PCB_VIA"):
                return True
    except Exception:
        return False
    return False


# ---------------------------------------------------------------------------
# Plane targets (to: {plane: layer})
# ---------------------------------------------------------------------------


def zone_rings(board: Any, pcbnew: Any, net: str, lid: int) -> Tuple[List[List[Tuple]], List[str]]:
    """Rings (outlines + holes) of ``net``'s copper on layer ``lid``; notes on what was used."""
    rings: List[List[Tuple[float, float]]] = []
    notes: List[str] = []
    for z in board.Zones():
        try:
            if z.GetIsRuleArea() or z.GetNetname() != net or not z.GetLayerSet().Contains(lid):
                continue
            ps = None
            if z.IsFilled():
                try:
                    ps = z.GetFilledPolysList(lid)
                except Exception:
                    ps = None
            if ps is None or ps.OutlineCount() == 0:
                ps = z.Outline()
                notes.append(
                    "a zone of the net is not filled: its outline was used "
                    "(refill zones and run DRC after)"
                )
            for i in range(ps.OutlineCount()):
                rings.append(cg._poly_points(ps.COutline(i)))
                for j in range(ps.HoleCount(i)):
                    rings.append(cg._poly_points(ps.CHole(i, j)))
        except Exception:
            continue
    return rings, sorted(set(notes))


def plane_goal_fn(rings: Sequence[Sequence[Tuple[float, float]]], via_radius: float) -> CostFn:
    """``goal_fn`` marking grid points where a via of ``via_radius`` lies inside ``rings``."""

    def fn(x0: float, y0: float, nx: int, ny: int, res: float):
        gx, gy = np.meshgrid(x0 + np.arange(nx) * res, y0 + np.arange(ny) * res, indexing="ij")
        m = even_odd_mask(rings, gx, gy)
        for dx, dy in ((via_radius, 0), (-via_radius, 0), (0, via_radius), (0, -via_radius)):
            m &= even_odd_mask(rings, gx + dx, gy + dy)
        return m

    return fn


# ---------------------------------------------------------------------------
# Length sanity (maxLengthFactor, net tags)
# ---------------------------------------------------------------------------

TAG_LIMITS = {"switching": 1.5, "keepshort": 2.0}
DEFAULT_WARN_FACTOR = 3.0
DEFAULT_WARN_EXCESS_MM = 10.0
DEFAULT_WARN_VIAS = 4


def sanity_check(
    length: float,
    straight: float,
    vias: int,
    max_factor: Optional[float],
    tags: Sequence[str],
) -> Tuple[Optional[str], List[str]]:
    """(refusal reason or None, warnings) for a planned route.

    ``max_factor`` (route length / straight-line distance) refuses the route
    when exceeded. Net tags ``keepShort`` (limit 2.0) and ``switching`` (1.5,
    and any via is a warning) set a limit when no ``max_factor`` is given.
    Without either, absurd routes (> 3x and > 10 mm longer than straight, or
    more than 4 vias) only produce warnings.
    """
    warnings: List[str] = []
    low = {str(t).lower() for t in tags}
    factor = length / straight if straight > 0.5 else 1.0
    limit = max_factor
    source = "maxLengthFactor"
    if limit is None:
        for tag, lim in TAG_LIMITS.items():
            if tag in low:
                limit = lim if limit is None else min(limit, lim)
                source = f"net tag '{tag}'"
    if "switching" in low and vias:
        warnings.append(f"switching net routed through {vias} via(s)")
    if limit is not None and factor > limit + 1e-9:
        return (
            f"route is {length:.1f} mm for a {straight:.1f} mm straight distance "
            f"(factor {factor:.2f} > {limit:g} from {source}); nothing was written",
            warnings,
        )
    if limit is None:
        if factor > DEFAULT_WARN_FACTOR and length - straight > DEFAULT_WARN_EXCESS_MM:
            warnings.append(
                f"long detour: {length:.1f} mm for {straight:.1f} mm straight "
                f"(factor {factor:.1f}); pass maxLengthFactor to refuse such routes"
            )
        if vias > DEFAULT_WARN_VIAS:
            warnings.append(f"{vias} vias for one connection")
    return None, warnings


def tags_for(net_tags: Dict[str, Any], net: str, net_class: Optional[str]) -> List[str]:
    out: List[str] = []
    for key in (net, net_class):
        if key and isinstance(net_tags.get(key), list):
            out += [str(t) for t in net_tags[key]]
    return out


# ---------------------------------------------------------------------------
# Diagnostics: what blocked the search
# ---------------------------------------------------------------------------


def blocker_summary(
    ctx: Dict[str, Any],
    net: str,
    opts: Dict[str, Any],
    cells: Sequence[Tuple[float, float, str]],
    extra: Sequence[cg.Shape] = (),
    top: int = 5,
    foci: Optional[Sequence[Tuple[float, float]]] = None,
    focus_radius: float = 3.0,
) -> Dict[str, Any]:
    """Group the obstacles that cover the blocked frontier ``cells`` by net and by footprint.

    With ``foci`` = (start xy, goal xy), the cells within ``focus_radius`` mm of
    each end are also grouped on their own (``nearStart`` / ``nearGoal``): the
    end whose rim is walled off is the one that is boxed in.
    """
    rules: cg.Rules = ctx["rules"]
    hw = opts["width"] / 2
    clr_override = opts.get("clearance")
    index = ctx.get("_obstacleIndex")
    if index is None or index[0] != net:
        shapes = [s for s in ctx["shapes"] if s.net != net or s.role == "hole"]
        index = (net, cg.SpatialIndex(shapes + list(ctx["keepouts"])))
        ctx["_obstacleIndex"] = index
    idx = index[1]
    extra_idx = cg.SpatialIndex(list(extra)) if extra else None
    edges = ctx.get("_edgeIndex")
    if edges is None:
        edges = cg.SpatialIndex(cg.outline_edges(ctx["outlines"]))
        ctx["_edgeIndex"] = edges
    # (net or kind, ref, x, y, blocker kind, uuid of a locked item or "")
    hits: List[Tuple[str, str, float, float, str, str]] = []
    for x, y, L in cells:
        found = False
        cands = idx.query(x - 1.5, y - 1.5, x + 1.5, y + 1.5)
        if extra_idx is not None:
            cands += extra_idx.query(x - 1.5, y - 1.5, x + 1.5, y + 1.5)
        for s in cands:
            if L not in s.layers:
                continue
            if s.role == "keepout":
                need = 0.0
                if not s.meta.get("noTracks"):
                    continue
            elif s.role == "hole":
                need = max(rules.hole_clearance, clr_override or 0.0)
            elif s.extra_clearance:
                need = s.extra_clearance
            else:
                need = clr_override if clr_override is not None else rules.clearance(net, s.net)
            if s.distance(x, y) < need + hw + 0.05:
                found = True
                ref = s.ref.split(".")[0] if s.ref else ""
                key = s.net or {"keepout": "(rule area)", "hole": "(hole)"}.get(s.role, "(no net)")
                kind, uid = _blocker_kind(s)
                hits.append((key, ref or s.role, x, y, kind, uid))
        if not found:
            near_edge = any(
                e.distance(x, y) < rules.edge_clearance + hw + 0.05
                for e in edges.query(x - 1, y - 1, x + 1, y + 1)
            )
            hits.append(
                (
                    "(board edge)" if near_edge else "(avoid region / outside)",
                    "",
                    x,
                    y,
                    "edge" if near_edge else "outside",
                    "",
                )
            )

    def group(hs) -> Dict[str, Any]:
        return {
            "byNet": group_counts(hs, lambda h: h[0], top),
            "byRef": group_counts([h for h in hs if h[1]], lambda h: h[1], top),
        }

    out: Dict[str, Any] = {"frontierCells": len(cells)}
    out.update(group(hits))
    out["byKind"] = group_counts(hits, lambda h: h[4])
    locked = locked_blockers(hits)
    if locked:
        out["blockedByLocked"] = locked
    if foci:
        for name, (fx, fy) in zip(("nearStart", "nearGoal"), foci):
            near = [h for h in hits if math.hypot(h[2] - fx, h[3] - fy) <= focus_radius]
            if near:
                out[name] = group(near)
                near_locked = locked_blockers(near)
                if near_locked:
                    out[name]["blockedByLocked"] = near_locked
    return out


def _blocker_kind(s: cg.Shape) -> Tuple[str, str]:
    """(kind, uuid of a locked track/via or "") of an obstacle for the blocker summary:
    pad / lockedCopper / copper / keepout / hole / other."""
    if s.role == "pad":
        return "pad", ""
    if s.role in ("track", "via"):
        if s.meta.get("locked"):
            return "lockedCopper", str(s.meta.get("uuid") or "")
        return "copper", ""
    if s.role in ("keepout", "hole"):
        return s.role, ""
    return "other", ""


def locked_blockers(hits: Sequence[Tuple], limit: int = 20) -> Dict[str, Any]:
    """``{nets, items, uuids}`` of the LOCKED tracks/vias among blocker hits (MCP_ISSUES #83:
    pins boxed in by an earlier, locked routing tier; ``unlockRadius`` rips them); {} when
    none."""
    by_net: Dict[str, Set[str]] = {}
    for h in hits:
        if h[4] == "lockedCopper":
            by_net.setdefault(h[0], set()).add(h[5] or f"{h[2]:.2f},{h[3]:.2f}")
    if not by_net:
        return {}
    uuids = sorted({u for v in by_net.values() for u in v if "," not in u})
    return {
        "nets": sorted(by_net, key=lambda n: (-len(by_net[n]), n)),
        "items": sum(len(v) for v in by_net.values()),
        "uuids": uuids[:limit],
    }


# ---------------------------------------------------------------------------
# Rip-up records
# ---------------------------------------------------------------------------


def _xy(v) -> Tuple[int, int]:
    return (int(v.x), int(v.y))


def record_item(board: Any, pcbnew: Any, it: Any) -> Dict[str, Any]:
    """Enough of a track/arc/via to re-create it (board units, nm)."""
    cls = it.GetClass()
    rec: Dict[str, Any] = {
        "cls": cls,
        "net": it.GetNetname(),
        "locked": bool(it.IsLocked()),
    }
    if cls == "PCB_VIA":
        rec["pos"] = _xy(it.GetPosition())
        try:
            rec["size"] = int(it.GetWidth(pcbnew.F_Cu))
        except TypeError:
            rec["size"] = int(it.GetWidth())
        rec["drill"] = int(it.GetDrillValue())
        try:
            rec["top"], rec["bottom"] = int(it.TopLayer()), int(it.BottomLayer())
            rec["viaType"] = it.GetViaType()
        except Exception:
            pass
    else:
        rec["layer"] = int(it.GetLayer())
        rec["width"] = int(it.GetWidth())
        rec["start"] = _xy(it.GetStart())
        rec["end"] = _xy(it.GetEnd())
        if cls == "PCB_ARC":
            rec["mid"] = _xy(it.GetMid())
    return rec


def restore_items(board: Any, pcbnew: Any, records: Sequence[Dict[str, Any]]) -> int:
    """Re-create ripped tracks/arcs/vias; returns how many were restored."""
    n = 0
    for rec in records:
        net = board.FindNet(rec["net"])
        try:
            if rec["cls"] == "PCB_VIA":
                v = pcbnew.PCB_VIA(board)
                v.SetPosition(pcbnew.VECTOR2I(*rec["pos"]))
                if "viaType" in rec:
                    try:
                        v.SetViaType(rec["viaType"])
                        v.SetLayerPair(rec["top"], rec["bottom"])
                    except Exception:
                        pass
                try:
                    v.SetWidth(rec["size"])
                except TypeError:
                    v.SetWidth(pcbnew.F_Cu, rec["size"])
                v.SetDrill(rec["drill"])
                item = v
            else:
                item = pcbnew.PCB_ARC(board) if rec["cls"] == "PCB_ARC" else pcbnew.PCB_TRACK(board)
                item.SetStart(pcbnew.VECTOR2I(*rec["start"]))
                if rec["cls"] == "PCB_ARC":
                    item.SetMid(pcbnew.VECTOR2I(*rec["mid"]))
                item.SetEnd(pcbnew.VECTOR2I(*rec["end"]))
                item.SetWidth(rec["width"])
                item.SetLayer(rec["layer"])
            if net is not None:
                item.SetNet(net)
            item.SetLocked(rec["locked"])
            board.Add(item)
            n += 1
        except Exception:
            continue
    return n


def items_near(
    board: Any,
    points: Sequence[Tuple[float, float]],
    radius: float,
    skip_net: str,
    protect: Sequence[str] = (),
    include_locked: bool = False,
    skip_nets: Sequence[str] = (),
) -> List[Any]:
    """Tracks/arcs/vias of other nets within ``radius`` mm of any of ``points``: non-locked ones,
    or locked ones too with ``include_locked`` (``skip_nets`` are never taken, e.g. plane nets)."""
    out = []
    skip = set(skip_nets)
    for t in board.GetTracks():
        try:
            n = t.GetNetname()
            if n == skip_net or n in skip or any(n.startswith(p) for p in protect if p):
                continue
            if t.IsLocked() and not include_locked:
                continue
            if t.GetClass() == "PCB_VIA":
                p = t.GetPosition()
                segs = [((cg.mm(p.x), cg.mm(p.y)), (cg.mm(p.x), cg.mm(p.y)))]
            else:
                a, b = t.GetStart(), t.GetEnd()
                segs = [((cg.mm(a.x), cg.mm(a.y)), (cg.mm(b.x), cg.mm(b.y)))]
            for (ax, ay), (bx, by) in segs:
                if any(cg.seg_point_dist(px, py, ax, ay, bx, by) < radius for px, py in points):
                    out.append(t)
                    break
        except Exception:
            continue
    return out


def frontier_cells(closed, blocked_arr, border):
    """(k, i, j) of blocked cells next to the closed (explored) set, excluding the border."""
    grow = np.zeros_like(closed)
    grow[:, 1:, :] |= closed[:, :-1, :]
    grow[:, :-1, :] |= closed[:, 1:, :]
    grow[:, :, 1:] |= closed[:, :, :-1]
    grow[:, :, :-1] |= closed[:, :, 1:]
    hit = grow & blocked_arr & ~border[None, :, :]
    return np.argwhere(hit)
