"""Grid A* router for single connections, buses and length reports (MCP_ISSUES R3, R5).

``route_connection`` routes one connection of a net on a grid (default
0.1 mm) with 8 directions (45-degree moves) across the allowed copper layers,
changing layers through vias. Obstacles are every other-net pad / track / via
(inflated by the clearance from the project's net classes plus half the track
width, or the via radius on all copper layers for via sites), rule areas that
forbid tracks or vias, the board edge (copper-to-edge clearance) and caller
``avoidRegions``. Same-net copper is free, so the path may join the existing
copper of either side anywhere: start and goal are the anchor points (pad
centres, via centres, track ends) of the copper already connected to each end.

``from`` alone routes to the nearest copper of the net that is not on the
start's own connectivity island (pads, tracks, vias, or a filled zone).
Tracks keep the hole clearance from other nets' drills and new vias keep
hole-to-hole from every drill; no via is placed in an SMD pad of the net
unless ``allowViaInPad``. ``keepIf`` makes a write transactional: the
affected nets are measured before and after, and the change is reverted when
it is not better.

The search runs in a window around the two ends (``searchMargin``) and falls
back to the whole board. The final path is re-checked with exact geometry
(not the grid) before anything is written; a path that would violate
clearance is refused. Nothing is written with ``dryRun``; on any failure the
board is unchanged.

Ported and generalised from the CD_Mainboard ``route_one_net.py`` prototype.
"""

from __future__ import annotations

import heapq
import logging
import math
import time
from array import array
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

try:
    import numpy as np
except ImportError:  # pragma: no cover - KiCad builds without numpy
    np = None  # type: ignore[assignment]

from commands.astar_support import (
    blocker_summary,
    escape_corridors,
    even_odd_mask,
    frontier_cells,
    items_near,
    layer_aliases,
    mark_shape,
    penalty_cost_fn,
    plane_goal_fn,
    record_item,
    resolve_layer,
    resolve_layers,
    restore_items,
    sanity_check,
    tags_for,
    zone_rings,
)
from commands.bus_corridor import route_corridor_bus
from utils.board_items import delete_board_item

from utils import copper_geometry as cg
from utils import mcp_project_settings

logger = logging.getLogger("kicad_interface")

# Circular order: index difference = number of 45-degree turns.
DIRS = [(1, 0), (1, 1), (0, 1), (-1, 1), (-1, 0), (-1, -1), (0, -1), (1, -1)]
TURN_COST = [0.0, 0.35, 1.2, 8.0, 20.0]
MAX_EXPANSIONS = 4_000_000
# Largest search grid (cells x layers) before a search is refused (memory).
MAX_GRID_CELLS = 40_000_000
# Blocked rim cells sampled for the "what blocked the search" summary.
FRONTIER_SAMPLE = 1500
# route_connection: default and largest maxSeconds (src/command-timeout.ts adds
# 60 s to maxSeconds for the bridge timeout, so a call never outlives it).
DEFAULT_MAX_SECONDS = 60.0
MAX_MAX_SECONDS = 1500.0
# Extra per-step cost (x the base step) inside other pads' escape corridors.
ESCAPE_PENALTY = 3.0
# Search margin around the pad for to: {plane} (mm).
PLANE_SEARCH_MARGIN = 5.0
# keepIf modes (route_connection, route_nets)
KEEP_MODES = ("fewerUnconnected", "shorter")
# from-alone targets: track sample spacing (mm)
TRACK_SAMPLE_MM = 0.5
# Keys kept in the default (lean) route_connection reply.
LEAN_KEYS = (
    "success",
    "message",
    "errorDetails",
    "net",
    "from",
    "to",
    "alreadyConnected",
    "lengthMm",
    "segments",
    "vias",
    "layersUsed",
    "written",
    "dryRun",
    "locked",
    "refused",
    "netTags",
    "warnings",
    "notes",
    "neckDown",
    "planeVia",
    "ripup",
    "keepIf",
    "nearest",
    "diagnostics",
    "clearanceViolations",
    "seconds",
)


def _fail(message: str, details: str = "", **extra: Any) -> Dict[str, Any]:
    out: Dict[str, Any] = {"success": False, "message": message}
    if details:
        out["errorDetails"] = details
    out.update(extra)
    return out


class _Plan:
    """A planned route (not yet on the board)."""

    def __init__(self) -> None:
        self.points: List[Tuple[float, float, str]] = []
        self.tracks: List[Tuple[str, Tuple[float, float], Tuple[float, float], float]] = []
        self.vias: List[Tuple[float, float]] = []
        self.length = 0.0
        # neck-down: indices of narrowed tracks and their clearance (None = rule)
        self.neck_tracks: Set[int] = set()
        self.neck_clearance: Optional[float] = None


class RouterCommands:
    """route_connection / route_bus / length_match."""

    def __init__(self, board: Any = None, board_provider: Any = None) -> None:
        self._board = board
        self._board_provider = board_provider

    @property
    def board(self) -> Any:
        return self._board_provider() if self._board_provider else self._board

    @board.setter
    def board(self, value: Any) -> None:
        self._board = value
        self._board_provider = None

    # ------------------------------------------------------------------ setup
    def _layer_aliases(self) -> Dict[str, str]:
        import pcbnew

        board = self.board
        cu_names = {lid: board.GetLayerName(lid) for lid in board.GetEnabledLayers().CuStack()}
        return layer_aliases(cu_names, pcbnew)

    def _context(self) -> Dict[str, Any]:
        import pcbnew

        if np is None:
            raise ValueError("route_connection/route_bus need numpy in KiCad's Python")

        board = self.board
        board.BuildConnectivity()
        shapes, cu_names = cg.collect_copper(board, pcbnew)
        return {
            "pcbnew": pcbnew,
            "shapes": shapes,
            "keepouts": cg.keepout_shapes(board, pcbnew, cu_names),
            "cu": list(cu_names.values()),
            "cu_ids": {name: lid for lid, name in cu_names.items()},
            "aliases": layer_aliases(cu_names, pcbnew),
            "outlines": cg.board_outlines(board, pcbnew),
            "rules": cg.Rules(board),
        }

    def _endpoint_group(
        self, ctx: Dict[str, Any], ep: Dict[str, Any], net: str, layers: Sequence[str]
    ):
        """Anchor points (x, y, layer) and item ids of the copper connected to an endpoint."""
        pcbnew = ctx["pcbnew"]
        if ep["kind"] == "point":
            lay = [ep["layer"]] if ep.get("layer") else list(layers)
            return [(ep["x"], ep["y"], L) for L in lay if L in layers], set()
        pad = ep["pad"]
        if pad.GetNetname() != net:
            raise ValueError(f"{ep['label']} is on net '{pad.GetNetname()}', not '{net}'")
        items = [pad]
        try:
            items += list(self.board.GetConnectivity().GetConnectedItems(pad))
        except Exception:
            pass
        anchors: List[Tuple[float, float, str]] = []
        ids: Set[str] = set()
        cu_ids = ctx["cu_ids"]
        for it in items:
            try:
                cls = it.GetClass()
                if it.GetNetname() != net or cls == "ZONE":
                    continue
                ids.add(it.m_Uuid.AsString())
                if cls == "PAD":
                    p = it.GetPosition()
                    for L in layers:
                        if it.IsOnLayer(cu_ids[L]):
                            anchors.append((cg.mm(p.x), cg.mm(p.y), L))
                elif cls == "PCB_VIA":
                    p = it.GetPosition()
                    for L in layers:
                        if it.IsOnLayer(cu_ids[L]):
                            anchors.append((cg.mm(p.x), cg.mm(p.y), L))
                elif cls in ("PCB_TRACK", "PCB_ARC"):
                    L = self.board.GetLayerName(it.GetLayer())
                    if L in layers:
                        for q in (it.GetStart(), it.GetEnd()):
                            anchors.append((cg.mm(q.x), cg.mm(q.y), L))
            except Exception:
                continue
        return anchors, ids

    def _pad_reaches_plane(
        self, ctx: Dict[str, Any], pad: Any, net: str, plane_layer: str
    ) -> Optional[bool]:
        """Whether ``pad`` is in the same connectivity island as ``net``'s zone copper on
        ``plane_layer``, judged on freshly filled zones (MCP_ISSUES #46).

        The net's zones are refilled in memory (``ZONE_FILLER``), the islands taken the way
        ``why_unconnected`` does (``board_query.find_islands``), and the fills put back
        afterwards (``finishing_geom.snapshot_fills`` / ``restore_fills``), so the board is
        unchanged. None when it cannot be decided (the caller keeps its own answer).
        """
        from commands.board_query import BoardIndex, LayerNames, connectivity, find_islands
        from commands.finishing_geom import restore_fills, snapshot_fills

        pcbnew = ctx["pcbnew"]
        board = self.board
        zones = [z for z in board.Zones() if not z.GetIsRuleArea() and z.GetNetname() == net]
        if not zones:
            return None
        snap = snapshot_fills(board)
        try:
            pcbnew.ZONE_FILLER(board).Fill(zones)
            conn, error = connectivity(board)
            if error:
                return None
            index = BoardIndex(board)
            islands, _ = find_islands(conn, index, LayerNames(board), pad.GetNetCode())
            uid = pad.m_Uuid.AsString()
            lid = ctx["cu_ids"][plane_layer]
            for isl in islands:
                if any(it.m_Uuid.AsString() == uid for it in isl.items if it.GetClass() == "PAD"):
                    return any(layer == lid for _z, layer, _pts in isl.fragments)
            return None  # the pad is in no island: cannot tell
        except Exception as exc:
            logger.debug(f"plane connectivity check failed: {exc}")
            return None
        finally:
            restore_fills(snap)
            try:
                board.BuildConnectivity()
            except Exception:
                pass

    def _missing_connection(
        self, net: str, prefer: Optional[str] = None, ctx: Optional[Dict[str, Any]] = None
    ) -> Optional[Tuple[Any, Any, float]]:
        """A pair of pads of ``net`` that KiCad does not see as connected.

        ``prefer``: "easiest" (default) = the closest pair; "hardest" = the
        pad with the most other-net copper within 1 mm, paired with its
        closest pad in another cluster; "REF.PAD" = that pad, paired the same
        way.
        """
        pads, clusters = self._pad_clusters(net)
        explicit = prefer not in (None, "", "easiest", "hardest")
        if explicit and not any(_pad_label(q) == prefer for q in pads):
            raise ValueError(
                f'prefer must be "easiest", "hardest" or a pad of net {net} like '
                f'"{_pad_label(pads[0]) if pads else "U1.1"}" (got {prefer!r})'
            )
        if len(clusters) < 2:
            return None

        def closest_to(p: Any, cid: int):
            pp = p.GetPosition()
            best = None
            for c2, members in enumerate(clusters):
                if c2 == cid:
                    continue
                for q in members:
                    qp = q.GetPosition()
                    d = math.hypot(pp.x - qp.x, pp.y - qp.y) / cg.NM
                    if best is None or d < best[2]:
                        best = (p, q, d)
            return best

        if prefer == "hardest":
            if ctx is None:
                ctx = self._context()
            index = ctx.get("_allIndex")
            if index is None:
                index = cg.SpatialIndex(ctx["shapes"])
                ctx["_allIndex"] = index
            scored = []
            for cid, members in enumerate(clusters):
                for p in members:
                    x, y = cg.mm(p.GetPosition().x), cg.mm(p.GetPosition().y)
                    crowd = sum(
                        1
                        for s in index.query(x - 1, y - 1, x + 1, y + 1)
                        if s.net != net and s.distance(x, y) < 1.0
                    )
                    scored.append((crowd, cid, p))
            scored.sort(key=lambda t: (-t[0], _pad_label(t[2])))
            return closest_to(scored[0][2], scored[0][1])
        if explicit:
            for cid, members in enumerate(clusters):
                for p in members:
                    if _pad_label(p) == prefer:
                        return closest_to(p, cid)
        best = None
        for a in range(len(clusters)):
            for b in range(a + 1, len(clusters)):
                for p in clusters[a]:
                    pp = p.GetPosition()
                    for q in clusters[b]:
                        qp = q.GetPosition()
                        d = math.hypot(pp.x - qp.x, pp.y - qp.y) / cg.NM
                        if best is None or d < best[2]:
                            best = (p, q, d)
        return best

    def _pad_clusters(self, net: str) -> Tuple[List[Any], List[List[Any]]]:
        """(pads of ``net``, the pads grouped by what KiCad sees as connected)."""
        conn = self.board.GetConnectivity()
        pads = [p for fp in self.board.GetFootprints() for p in fp.Pads() if p.GetNetname() == net]
        cluster: Dict[str, int] = {}
        clusters: List[List[Any]] = []
        for p in pads:
            uid = p.m_Uuid.AsString()
            if uid in cluster:
                continue
            members = [p]
            try:
                members += [q for q in conn.GetConnectedItems(p) if q.GetClass() == "PAD"]
            except Exception:
                pass
            cid = len(clusters)
            clusters.append([])
            for q in members:
                qid = q.m_Uuid.AsString()
                if qid not in cluster and q.GetNetname() == net:
                    cluster[qid] = cid
                    clusters[cid].append(q)
        return pads, clusters

    def _net_metrics(self, nets: Sequence[str]) -> Dict[str, Dict[str, float]]:
        """Per net: unconnected connections (pad clusters - 1) and routed track length (mm)."""
        board = self.board
        try:
            board.BuildConnectivity()
        except Exception:
            pass
        wanted = set(nets)
        length = {n: 0.0 for n in wanted}
        for t in board.GetTracks():
            try:
                n = t.GetNetname()
                if n in wanted and t.GetClass() != "PCB_VIA":
                    length[n] += t.GetLength() / cg.NM
            except Exception:
                continue
        out: Dict[str, Dict[str, float]] = {}
        for n in wanted:
            _, clusters = self._pad_clusters(n)
            out[n] = {"unconnected": max(0, len(clusters) - 1), "lengthMm": length[n]}
        return out

    # ------------------------------------------------------------------ core
    def _plan(
        self,
        ctx: Dict[str, Any],
        net: str,
        src: List[Tuple[float, float, str]],
        dst: List[Tuple[float, float, str]],
        opts: Dict[str, Any],
        extra: Sequence[cg.Shape] = (),
        window: Optional[Tuple[float, float, float, float]] = None,
        *,
        cost_fn: Any = None,
        goal_fn: Any = None,
        cache: Optional[Dict[Any, Any]] = None,
    ) -> Tuple[Optional[_Plan], Dict[str, Any]]:
        """Grid A* from ``src`` anchors to ``dst`` anchors (or to ``goal_fn`` cells).

        ``opts["deadline"]`` (epoch seconds) stops rasterising/searching with
        reason "time limit reached". ``opts["neck"]`` ({width, withinMm,
        clearance?, points}) lets the track narrow near ``points``.
        ``cost_fn(x0, y0, nx, ny, res)`` returns an extra per-step cost grid
        (layers, nx, ny) or None. ``goal_fn(x0, y0, nx, ny, res)`` returns a
        (nx, ny) mask of goal cells (a via is placed at the end of the path).
        A 2-D goal mask is a plane target (a via is placed at the end of the
        path); a 3-D (layers, nx, ny) mask marks goal cells per layer (copper
        to end on, e.g. a filled zone; no via). ``dst`` anchors and a goal
        mask may be combined.
        ``cache`` (a dict) keeps the obstacle raster per window between calls
        with the same net/options and no ``extra``.

        Holes: tracks keep ``hole_clearance`` from other nets' drills (vias,
        plated pad holes) and a new via keeps ``hole_to_hole`` from every
        drill; unless ``opts["allowViaInPad"]``, no via annulus overlaps an SMD
        pad of the net itself (the path fans out of the pad first).
        """
        res = float(opts["gridStep"])
        layers: List[str] = opts["layers"]
        nl = len(layers)
        hw = opts["width"] / 2
        vr = opts["viaSize"] / 2
        rules: cg.Rules = ctx["rules"]
        margin = 0.15 * res + 0.002
        t0 = time.time()
        deadline = opts.get("deadline")
        neck = opts.get("neck")

        whole_board = window is None
        if window is None:
            xs = [x for poly in ctx["outlines"] for x, _ in poly]
            ys = [y for poly in ctx["outlines"] for _, y in poly]
            window = (min(xs), min(ys), max(xs), max(ys))
        x0, y0, x1, y1 = window
        # align the grid to absolute multiples of the step so pad rows on a
        # 0.05/0.1 mm grid fall on grid lines (fine-pitch pins stay reachable)
        x0, y0 = math.floor(x0 / res) * res, math.floor(y0 / res) * res
        nx = int(math.ceil((x1 - x0) / res)) + 1
        ny = int(math.ceil((y1 - y0) / res)) + 1
        if nl * nx * ny > MAX_GRID_CELLS:
            return None, {
                "reason": (
                    f"search grid too large ({nx} x {ny} x {nl} cells); "
                    "use a larger gridStep or a smaller searchMargin"
                ),
                "grid": [nx, ny, nl],
                "gridStep": res,
            }
        gxs = x0 + np.arange(nx) * res
        gys = y0 + np.arange(ny) * res
        clr_override = opts.get("clearance")
        lindex = {L: k for k, L in enumerate(layers)}
        key = None
        if cache is not None and not extra:
            key = (
                net,
                round(x0, 6),
                round(y0, 6),
                nx,
                ny,
                res,
                tuple(layers),
                hw,
                vr,
                clr_override,
                repr(sorted((neck or {}).items())) if neck else None,
                len(opts.get("avoid") or []),
                opts.get("viaDrill"),
                bool(opts.get("allowViaInPad")),
            )
        cached = cache.get(key) if key is not None else None
        if cached is not None:
            trk, via = cached[0].copy(), cached[1].copy()
        else:
            trk = np.zeros((nl, nx, ny), dtype=bool)
            via = np.zeros((nx, ny), dtype=bool)
            trk_n = np.zeros((nl, nx, ny), dtype=bool) if neck else None
            hwn = neck["width"] / 2 if neck else hw
            neck_clr = neck.get("clearance") if neck else None

            def mark_multi(shape: cg.Shape, targets) -> None:
                rmax = max(r for _, r in targets)
                bx0, by0, bx1, by1 = shape.bbox
                i0 = max(0, int((bx0 - rmax - x0) / res))
                i1 = min(nx - 1, int((bx1 + rmax - x0) / res) + 1)
                j0 = max(0, int((by0 - rmax - y0) / res))
                j1 = min(ny - 1, int((by1 + rmax - y0) / res) + 1)
                if i0 > i1 or j0 > j1:
                    return
                gx, gy = np.meshgrid(gxs[i0 : i1 + 1], gys[j0 : j1 + 1], indexing="ij")
                d = shape.distance_grid(gx, gy)
                for grid, r in targets:
                    grid[i0 : i1 + 1, j0 : j1 + 1] |= d < r

            obstacles = [s for s in ctx["shapes"] if s.net != net or s.role == "hole"]
            obstacles += list(extra)
            h2h = float(getattr(rules, "hole_to_hole", 0.0) or 0.0)
            r_drill = float(opts.get("viaDrill") or 0.0) / 2
            for n_done, s in enumerate(obstacles):
                if deadline and (n_done & 255) == 0 and time.time() > deadline:
                    return None, {
                        "reason": "time limit reached (maxSeconds) while building the grid",
                        "timedOut": True,
                        "grid": [nx, ny, nl],
                        "gridStep": res,
                    }
                bx0, by0, bx1, by1 = s.bbox
                if bx1 < x0 - 2 or bx0 > x1 + 2 or by1 < y0 - 2 or by0 > y1 + 2:
                    continue
                if s.role == "hole":
                    clr = max(rules.hole_clearance, clr_override or 0.0)
                    clr_n = clr
                elif s.extra_clearance:
                    clr = clr_n = s.extra_clearance
                else:
                    clr = clr_override if clr_override is not None else rules.clearance(net, s.net)
                    clr_n = clr
                    if neck_clr is not None and clr_override is None:
                        other = rules.for_net(s.net)["clearance"] if s.net else neck_clr
                        clr_n = min(clr, max(neck_clr, other))
                targets = []
                for L in s.layers:
                    k = lindex.get(L)
                    if k is not None:
                        targets.append((trk[k], clr + hw + margin))
                        if trk_n is not None:
                            targets.append((trk_n[k], clr_n + hwn + margin))
                if s.layers:
                    r_via = clr + vr
                    if s.role == "hole":
                        r_via = max(r_via, h2h + r_drill)
                    targets.append((via, r_via + margin))
                if targets:
                    mark_multi(s, targets)
            # drills of vias and plated pads: hole clearance (other nets), hole to hole (all)
            hole_clr = max(rules.hole_clearance, clr_override or 0.0)
            for dr in _drills(ctx, extra):
                bx0, by0, bx1, by1 = dr.bbox
                if bx1 < x0 - 2 or bx0 > x1 + 2 or by1 < y0 - 2 or by0 > y1 + 2:
                    continue
                targets = []
                if dr.net != net:
                    for k in range(nl):
                        targets.append((trk[k], hole_clr + hw + margin))
                        if trk_n is not None:
                            targets.append((trk_n[k], hole_clr + hwn + margin))
                    targets.append((via, max(hole_clr + vr, h2h + r_drill) + margin))
                elif h2h + r_drill > 0:
                    targets.append((via, h2h + r_drill + margin))
                if targets:
                    mark_multi(dr, targets)
            if not opts.get("allowViaInPad"):
                # no via in (or overlapping) an SMD pad of the net itself
                for s in ctx["shapes"]:
                    if s.net == net and s.role == "pad" and not s.meta.get("pth") and s.layers:
                        bx0, by0, bx1, by1 = s.bbox
                        if bx1 < x0 - 2 or bx0 > x1 + 2 or by1 < y0 - 2 or by0 > y1 + 2:
                            continue
                        mark_multi(s, [(via, vr + margin)])
            for s in ctx["keepouts"]:
                targets = []
                if s.meta.get("noTracks"):
                    for L in s.layers:
                        k = lindex.get(L)
                        if k is not None:
                            targets.append((trk[k], hw + margin))
                            if trk_n is not None:
                                targets.append((trk_n[k], hwn + margin))
                if s.meta.get("noVias") and s.layers:
                    targets.append((via, vr + margin))
                if targets:
                    mark_multi(s, targets)
            for poly, layer_names in opts.get("avoid") or []:
                reg = cg.Shape("poly", (tuple(poly),), layer_names or layers, "", "keepout")
                targets = [(via, vr + margin)]
                for L in reg.layers:
                    k = lindex.get(L)
                    if k is not None:
                        targets.append((trk[k], hw + margin))
                        if trk_n is not None:
                            targets.append((trk_n[k], hwn + margin))
                mark_multi(reg, targets)
            if trk_n is not None:
                # narrow track only within withinMm (less one cell) of the neck points
                gx, gy = np.meshgrid(gxs, gys, indexing="ij")
                near = np.zeros((nx, ny), dtype=bool)
                r_near = max(0.0, float(neck["withinMm"]) - res)
                for px, py in neck.get("points") or []:
                    near |= np.hypot(gx - px, gy - py) <= r_near
                trk = np.where(near[None, :, :], trk_n, trk)
            # board edge: outside the outline, or too close to an edge
            gx, gy = np.meshgrid(gxs, gys, indexing="ij")
            outside = ~even_odd_mask(ctx["outlines"], gx, gy)
            trk |= outside[None, :, :]
            via |= outside
            for e in cg.outline_edges(ctx["outlines"]):
                targets = [(trk[k], rules.edge_clearance + hw + margin) for k in range(nl)]
                targets.append((via, rules.edge_clearance + vr + margin))
                mark_multi(e, targets)
            if key is not None:
                cache[key] = (trk.copy(), via.copy())
        t_raster = time.time() - t0

        def cell(x: float, y: float) -> Optional[Tuple[int, int]]:
            i, j = int(round((x - x0) / res)), int(round((y - y0) / res))
            if 0 <= i < nx and 0 <= j < ny:
                return i, j
            return None

        # the window border is blocked, so moves never need bounds checks
        border = np.zeros((nx, ny), dtype=bool)
        border[0, :] = border[-1, :] = border[:, 0] = border[:, -1] = True
        starts: Dict[Tuple[int, int, int], Tuple[float, float]] = {}
        goals: Dict[Tuple[int, int, int], Tuple[float, float]] = {}
        goal_set: Set[int] = set()
        n_cells = nx * ny
        for x, y, L in src:
            c = cell(x, y)
            if c is None or L not in lindex:
                continue
            k = lindex[L]
            starts[(c[0], c[1], k)] = (x, y)
            trk[k, c[0], c[1]] = False  # the anchor's own cell is always enterable
        goal_cells: List[Tuple[int, int]] = []
        via_goal = False
        for x, y, L in dst:
            c = cell(x, y)
            if c is None or L not in lindex:
                continue
            k = lindex[L]
            goals[(c[0], c[1], k)] = (x, y)
            trk[k, c[0], c[1]] = False
        goal_set = {k * n_cells + i * ny + j for i, j, k in goals}
        goal_cells = list({(i, j) for i, j, _ in goals})
        if goal_fn is not None:
            graw = np.asarray(goal_fn(x0, y0, nx, ny, res), dtype=bool)
            if graw.ndim == 2:
                # plane target: a via at the end of the path, inside the zone
                via_goal = True
                gmask = graw & ~via & ~border
                for k in range(nl):
                    ok = gmask & ~trk[k]
                    for flat in np.flatnonzero(ok):
                        goal_set.add(k * n_cells + int(flat))
            else:
                # per-layer copper to end on (no via)
                gmask = np.zeros((nx, ny), dtype=bool)
                for k in range(nl):
                    ok = graw[k] & ~trk[k] & ~border
                    gmask |= ok
                    for flat in np.flatnonzero(ok):
                        goal_set.add(k * n_cells + int(flat))
            ij = np.argwhere(gmask)
            if len(ij):
                sx = np.mean([i for i, _, _ in starts]) if starts else nx / 2
                sy = np.mean([j for _, j, _ in starts]) if starts else ny / 2
                d2 = (ij[:, 0] - sx) ** 2 + (ij[:, 1] - sy) ** 2
                take = np.argsort(d2)[:64]
                goal_cells += [(int(ij[t, 0]), int(ij[t, 1])) for t in take]
        if not starts or not goal_set:
            reason = "an endpoint lies outside the search window"
            if via_goal and starts:
                reason = "no spot for a via inside the plane zone within the search window"
            elif goal_fn is not None and starts:
                reason = "no target copper of the net within the search window"
            return None, {"reason": reason, "raster": round(t_raster, 3)}

        # heuristic: distance (cells) to the nearest goal anchor, subsampled
        if len(goal_cells) > 64:
            sx = np.mean([i for i, _, _ in starts])
            sy = np.mean([j for _, j, _ in starts])
            goal_cells.sort(key=lambda c: (c[0] - sx) ** 2 + (c[1] - sy) ** 2)
            goal_cells = goal_cells[:64]
        ii, jj = np.meshgrid(np.arange(nx), np.arange(ny), indexing="ij")
        hmap = np.full((nx, ny), np.inf)
        for gi, gj in goal_cells:
            adx, ady = np.abs(ii - gi), np.abs(jj - gj)
            hmap = np.minimum(
                hmap, np.maximum(adx, ady) + (math.sqrt(2.0) - 1.0) * np.minimum(adx, ady)
            )
        min_cost = min(opts["layerCost"].values()) if opts.get("layerCost") else 1.0
        h = (hmap.ravel() * min_cost).tolist()
        for k in range(nl):
            trk[k] |= border
        via |= border
        border_b = border.ravel().tobytes()
        blocked = trk.reshape(-1).tobytes()  # index k * n_cells + idx
        vblocked = via.ravel().tobytes()
        penl = None
        soft_mask = None
        if cost_fn is not None:
            pen = cost_fn(x0, y0, nx, ny, res)
            if pen is not None:
                pen = np.asarray(pen, dtype=np.float64).reshape(-1)
                penl = pen.tolist()
                soft_mask = pen > 0
        lcost = [opts.get("layerCost", {}).get(L, 1.0) for L in layers]
        via_cost = opts["viaCost"] / res
        moves = []
        for d, (di, dj) in enumerate(DIRS):
            diag = bool(di and dj)
            moves.append((d, di * ny + dj, di * ny if diag else 0, dj if diag else 0, diag))
        sq2 = math.sqrt(2.0)
        turn_tab = [
            [TURN_COST[min(abs(a - b), 8 - abs(a - b))] for b in range(8)] for a in range(8)
        ]
        turn_tab.append([0.0] * 8)  # arrival direction 8 = start / after a via

        # State = cell on a layer (s = k * n_cells + idx). The arrival direction
        # of the best path to a state is kept alongside so turns can be charged;
        # not exactly optimal with turn costs, but 8x smaller than a
        # direction-aware search, and complete (every move stays allowed).
        weight = float(opts.get("heuristicWeight", 1.25))
        total = nl * n_cells
        inf = float("inf")
        best = array("d", [inf]) * total
        arrive = bytearray([8]) * total
        closed = bytearray(total)
        came: Dict[int, int] = {}
        pq: List[Tuple[float, float, int]] = []
        for i, j, k in starts:
            st = k * n_cells + i * ny + j
            best[st] = 0.0
            heapq.heappush(pq, (h[i * ny + j] * weight, 0.0, st))
        expanded = 0
        goal_state = None
        touched_edge = False
        timed_out = False
        max_exp = int(opts.get("maxExpansions", MAX_EXPANSIONS))
        t1 = time.time()
        heappush, heappop = heapq.heappush, heapq.heappop
        while pq:
            f, ng_neg, st = heappop(pq)
            if closed[st]:
                continue
            closed[st] = 1
            expanded += 1
            if st in goal_set:
                goal_state = st
                break
            if expanded > max_exp:
                break
            if deadline and (expanded & 4095) == 0 and time.time() > deadline:
                timed_out = True
                break
            k, idx = divmod(st, n_cells)
            lc = lcost[k]
            g = -ng_neg
            tt = turn_tab[arrive[st]]
            for nd, step, ci, cj, diag in moves:
                ns = st + step
                if blocked[ns]:
                    if border_b[idx + step]:
                        touched_edge = True
                    continue
                if diag and (blocked[st + ci] or blocked[st + cj]):
                    continue  # no corner cutting
                stepc = (sq2 if diag else 1.0) * lc
                if penl is not None:
                    stepc *= 1.0 + penl[ns]
                ng = g + stepc + tt[nd]
                if ng < best[ns] and not closed[ns]:
                    best[ns] = ng
                    arrive[ns] = nd
                    came[ns] = st
                    heappush(pq, (ng + h[idx + step] * weight, -ng, ns))
            if nl > 1 and not vblocked[idx]:
                for k2 in range(nl):
                    ns = k2 * n_cells + idx
                    if k2 == k or blocked[ns]:
                        continue
                    ng = g + (via_cost * (1.0 + penl[ns]) if penl is not None else via_cost)
                    if ng < best[ns] and not closed[ns]:
                        best[ns] = ng
                        arrive[ns] = 8
                        came[ns] = st
                        heappush(pq, (ng + h[idx] * weight, -ng, ns))
        t_search = time.time() - t1
        stats: Dict[str, Any] = {
            "raster": round(t_raster, 3),
            "search": round(t_search, 3),
            "expanded": expanded,
            "grid": [nx, ny, nl],
            "gridStep": res,
        }
        if goal_state is None:
            limit_hit = expanded > max_exp
            # on the whole board the window border is never reachable, so
            # "enclosed" (start side boxed in) only means something locally
            stats["enclosed"] = (
                not whole_board and not touched_edge and not limit_hit and not timed_out
            )
            if timed_out:
                stats["timedOut"] = True
                stats["reason"] = "time limit reached (maxSeconds) during the search"
            elif limit_hit:
                stats["reason"] = "search limit reached"
            elif whole_board:
                stats["reason"] = "no free path on the whole board"
            else:
                stats["reason"] = "no free path in the grid" + (
                    " (the start side is boxed in)" if not touched_edge else ""
                )
            # diagnostics: the explored state closest to the goal and the
            # blocked cells along the explored region's rim
            cl = np.frombuffer(bytes(closed), dtype=np.uint8).reshape(nl, nx, ny).astype(bool)
            if cl.any():
                hh = np.where(cl, hmap[None, :, :], np.inf)
                k, i, j = (int(v) for v in np.unravel_index(int(np.argmin(hh)), hh.shape))
                stats["closest"] = {
                    "x": round(float(x0 + i * res), 3),
                    "y": round(float(y0 + j * res), 3),
                    "layer": layers[k],
                    "remainingMm": round(float(hmap[i, j]) * res, 2),
                }
                rim = frontier_cells(cl, trk, border)
                # keep the rim cells closest to each end, then an even sample
                foci = [
                    (np.mean([i for i, _, _ in starts]), np.mean([j for _, j, _ in starts])),
                    (np.mean([c[0] for c in goal_cells]), np.mean([c[1] for c in goal_cells])),
                ]
                if len(rim) > FRONTIER_SAMPLE:
                    keep = set()
                    for fi, fj in foci:
                        d2 = (rim[:, 1] - fi) ** 2 + (rim[:, 2] - fj) ** 2
                        keep.update(np.argsort(d2)[: FRONTIER_SAMPLE // 3].tolist())
                    keep.update(
                        np.linspace(0, len(rim) - 1, FRONTIER_SAMPLE // 3).astype(int).tolist()
                    )
                    rim = rim[sorted(keep)]
                stats["_frontier"] = [
                    (float(x0 + i * res), float(y0 + j * res), layers[k]) for k, i, j in rim
                ]
                stats["_foci"] = [(float(x0 + fi * res), float(y0 + fj * res)) for fi, fj in foci]
            return None, stats

        seq = [goal_state]
        while seq[-1] in came:
            seq.append(came[seq[-1]])
        seq.reverse()
        cells = [divmod(s_, n_cells) for s_ in seq]  # (k, idx)
        if soft_mask is not None and soft_mask.any():
            # straightening must not cut back through soft-cost cells the
            # search avoided: treat them as blocked except where the path is
            sb = np.frombuffer(blocked, dtype=np.uint8).astype(bool) | soft_mask
            sb[np.array(seq, dtype=np.int64)] = False
            cells = _straighten(cells, sb.astype(np.uint8).tobytes(), n_cells, ny)
        else:
            cells = _straighten(cells, blocked, n_cells, ny)
        pts: List[Tuple[float, float, str]] = []
        for k, idx in cells:
            i, j = divmod(idx, ny)
            p = (round(x0 + i * res, 4), round(y0 + j * res, 4), layers[k])
            if not pts or pts[-1] != p:
                pts.append(p)
        k0, idx0 = cells[0]
        k1, idx1 = cells[-1]
        sx, sy = starts[(idx0 // ny, idx0 % ny, k0)]
        end_key = (idx1 // ny, idx1 % ny, k1)
        end_via = False
        if end_key in goals:
            ex, ey = goals[end_key]
        else:
            ex, ey = pts[-1][0], pts[-1][1]
            end_via = via_goal
        pts[0] = (sx, sy, pts[0][2])
        pts[-1] = (ex, ey, pts[-1][2])
        if len(pts) == 1:
            pts.append(pts[0])
        plan = _simplify(pts, opts["width"])
        stats["end"] = [round(ex, 4), round(ey, 4), layers[k1]]
        if end_via:
            plan.vias.append((ex, ey))
            stats["planeVia"] = [round(ex, 4), round(ey, 4)]
        if neck:
            _apply_neck(plan, neck)
        return plan, stats

    def _check(
        self,
        ctx: Dict[str, Any],
        net: str,
        plan: _Plan,
        opts: Dict[str, Any],
        extra: Sequence[cg.Shape] = (),
    ) -> List[Dict[str, Any]]:
        """Exact clearance check of a planned path; returns violations."""
        rules: cg.Rules = ctx["rules"]
        hw, vr = opts["width"] / 2, opts["viaSize"] / 2
        clr_override = opts.get("clearance")
        idx = cg.SpatialIndex(
            [s for s in ctx["shapes"] if s.net != net or s.role == "hole"]
            + list(ctx["keepouts"])
            + list(extra)
        )
        edges = cg.SpatialIndex(cg.outline_edges(ctx["outlines"]))
        drills = cg.SpatialIndex(_drills(ctx, extra))
        own_smd = cg.SpatialIndex(
            [
                s
                for s in ctx["shapes"]
                if s.net == net and s.role == "pad" and not s.meta.get("pth") and s.layers
            ]
        )
        hole_clr = max(rules.hole_clearance, clr_override or 0.0)
        h2h = float(getattr(rules, "hole_to_hole", 0.0) or 0.0)
        r_drill = float(opts.get("viaDrill") or 0.0) / 2
        bad: List[Dict[str, Any]] = []
        tol = 1e-4

        def need(s: cg.Shape) -> float:
            if s.role == "keepout":
                return 0.0
            if s.role == "hole":
                return max(rules.hole_clearance, clr_override or 0.0)
            if s.extra_clearance:
                return s.extra_clearance
            return clr_override if clr_override is not None else rules.clearance(net, s.net)

        neck_idx = getattr(plan, "neck_tracks", None) or set()
        neck_clr = getattr(plan, "neck_clearance", None)

        def need_track(ti: int, s: cg.Shape) -> float:
            req = need(s)
            if (
                ti in neck_idx
                and neck_clr is not None
                and clr_override is None
                and s.role not in ("hole", "keepout")
                and not s.extra_clearance
            ):
                other = rules.for_net(s.net)["clearance"] if s.net else neck_clr
                req = min(req, max(neck_clr, other))
            return req

        for ti, (layer, a, b, w) in enumerate(plan.tracks):
            r = w / 2
            box = (
                min(a[0], b[0]) - 3,
                min(a[1], b[1]) - 3,
                max(a[0], b[0]) + 3,
                max(a[1], b[1]) + 3,
            )
            for s in idx.query(*box):
                if layer not in s.layers or (s.role == "keepout" and not s.meta.get("noTracks")):
                    continue
                gap = s.segment_distance(a, b) - r
                req = need_track(ti, s)
                if gap < req - tol:
                    bad.append(_viol("track", layer, a, b, s, gap, req))
            for e in edges.query(*box):
                gap = e.segment_distance(a, b) - r
                if gap < rules.edge_clearance - tol:
                    bad.append(_viol("track", layer, a, b, e, gap, rules.edge_clearance))
        for x, y in plan.vias:
            box = (x - 3, y - 3, x + 3, y + 3)
            for s in idx.query(*box):
                if not s.layers or (s.role == "keepout" and not s.meta.get("noVias")):
                    continue
                gap = s.distance(x, y) - vr
                if gap < need(s) - tol:
                    bad.append(_viol("via", None, (x, y), (x, y), s, gap, need(s)))
                if s.role == "hole" and h2h > 0:
                    gap = s.distance(x, y) - r_drill
                    if gap < h2h - tol:
                        bad.append(_viol("viaHole", None, (x, y), (x, y), s, gap, h2h))
            for e in edges.query(*box):
                gap = e.distance(x, y) - vr
                if gap < rules.edge_clearance - tol:
                    bad.append(_viol("via", None, (x, y), (x, y), e, gap, rules.edge_clearance))
            if not opts.get("allowViaInPad"):
                for s in own_smd.query(*box):
                    gap = s.distance(x, y) - vr
                    if gap < -tol:
                        bad.append(_viol("viaInPad", None, (x, y), (x, y), s, gap, 0.0))
        # drills (vias, plated pad holes): hole clearance to tracks and vias of other
        # nets, hole to hole for new vias
        for d in drills.query(*_plan_box(plan, 3.0)) if (plan.tracks or plan.vias) else ():
            other = d.net != net
            if other:
                for layer, a, b, w in plan.tracks:
                    gap = d.segment_distance(a, b) - w / 2
                    if gap < hole_clr - tol:
                        bad.append(_viol("track", layer, a, b, d, gap, hole_clr))
            for x, y in plan.vias:
                if other:
                    gap = d.distance(x, y) - vr
                    if gap < hole_clr - tol:
                        bad.append(_viol("via", None, (x, y), (x, y), d, gap, hole_clr))
                gap = d.distance(x, y) - r_drill
                if h2h > 0 and gap < h2h - tol:
                    bad.append(_viol("viaHole", None, (x, y), (x, y), d, gap, h2h))
        return bad

    def _options(self, ctx: Dict[str, Any], net: str, params: Dict[str, Any]) -> Dict[str, Any]:
        rules = ctx["rules"].for_net(net)
        cu = ctx["cu"]
        aliases = ctx.get("aliases") or {L: L for L in cu}
        layers = params.get("layersAllowed")
        if layers:
            layers, unknown = resolve_layers(aliases, layers)
            if unknown:
                raise ValueError(f"unknown copper layers {unknown}; board has {cu}")
        else:
            layers = [cu[0], cu[-1]] if len(cu) > 1 else list(cu)
        via = params.get("via") or {}
        prefer = params.get("preferLayer")
        if prefer:
            resolved = resolve_layer(aliases, prefer)
            if resolved is None or resolved not in layers:
                raise ValueError(f"preferLayer {prefer} is not in layersAllowed {layers}")
            prefer = resolved
        other_cost = float(params.get("otherLayerCost", 1.5))
        layer_cost = {L: (1.0 if (not prefer or L == prefer) else other_cost) for L in layers}
        grid = float(params.get("gridStep", 0.1))
        if not 0.02 <= grid <= 1.0:
            raise ValueError("gridStep must be between 0.02 and 1.0 mm")
        avoid = []
        for reg in params.get("avoidRegions") or []:
            from commands.autoroute_pipeline import normalize_region

            poly = normalize_region(reg)
            lays = reg.get("layers") if isinstance(reg, dict) else None
            if lays:
                lays, unknown = resolve_layers(aliases, lays)
                if unknown:
                    raise ValueError(f"avoidRegions: unknown copper layers {unknown}")
            avoid.append((poly, lays))
        clearance = params.get("clearance")
        opts: Dict[str, Any] = {
            "layers": list(layers),
            "width": float(params.get("width") or rules["track_width"]),
            "viaSize": float(via.get("size") or rules["via_diameter"]),
            "viaDrill": float(via.get("drill") or rules["via_drill"]),
            "clearance": float(clearance) if clearance is not None else None,
            "viaCost": float(params.get("viaCost", 2.0)),
            "gridStep": grid,
            "layerCost": layer_cost,
            "avoid": avoid,
            "searchMargin": float(params.get("searchMargin", 8.0)),
            "refine": bool(params.get("refine", True)),
            "deadline": params.get("_deadline"),
            "allowViaInPad": bool(params.get("allowViaInPad", False)),
        }
        if opts["width"] <= 0 or opts["viaSize"] <= opts["viaDrill"]:
            raise ValueError("width must be > 0 and via size > via drill")
        return opts

    def _neck_spec(
        self, ctx: Dict[str, Any], net: str, params: Dict[str, Any], width: float
    ) -> Optional[Dict[str, Any]]:
        """The neck-down to use: the ``neckDown`` param, else the project's setting for the
        net's class (``<project>.kicad_mcp.json``). None when off or not narrower."""
        spec = params.get("neckDown")
        source = "neckDown"
        if spec is False:
            return None
        if not isinstance(spec, dict):
            path = _board_path(self.board)
            spec = None
            if path:
                cls = ctx["rules"].class_of(net)
                spec = mcp_project_settings.neck_down(path).get(cls)
                source = f"project neckDown for class {cls}"
        if not isinstance(spec, dict) or not spec.get("width"):
            return None
        w = float(spec["width"])
        if w <= 0 or w >= width - 1e-9:
            return None
        out = {
            "width": w,
            "withinMm": float(spec.get("withinMm", 1.0)),
            "mode": str(spec.get("mode", "auto")),
            "source": source,
        }
        if spec.get("clearance") is not None:
            out["clearance"] = float(spec["clearance"])
        return out

    def _parse_endpoint(self, ctx: Dict[str, Any], spec: Any) -> Dict[str, Any]:
        ep = cg.parse_point(spec, self.board)
        if ep["kind"] == "point" and ep.get("layer"):
            L = resolve_layer(ctx["aliases"], ep["layer"])
            if L is None:
                raise ValueError(f"unknown copper layer '{ep['layer']}'; board has {ctx['cu']}")
            ep["layer"] = L
        return ep

    def _route_one(
        self,
        ctx: Dict[str, Any],
        net: str,
        params: Dict[str, Any],
        extra: Sequence[cg.Shape] = (),
    ) -> Dict[str, Any]:
        opts = self._options(ctx, net, params)
        frm, to = params.get("from"), params.get("to")
        plane = to.get("plane") if isinstance(to, dict) else None
        if plane is not None:
            if frm is None:
                raise ValueError("to: {plane} needs a from endpoint")
        elif frm is None and to is not None:
            raise ValueError(
                "to needs a from endpoint (give from alone to route to the nearest copper of "
                "the net, both, or neither to route the closest missing connection)"
            )
        nearest = frm is not None and to is None
        if frm is None:
            pair = self._missing_connection(net, params.get("prefer"), ctx)
            if pair is None:
                return {
                    "success": True,
                    "alreadyConnected": True,
                    "message": f"{net} has no missing connection",
                    "net": net,
                }
            ep_a: Dict[str, Any] = {"kind": "pad", "pad": pair[0], "label": _pad_label(pair[0])}
            ep_b: Optional[Dict[str, Any]]
            ep_b = {"kind": "pad", "pad": pair[1], "label": _pad_label(pair[1])}
        else:
            ep_a = self._parse_endpoint(ctx, frm)
            ep_b = None if (plane is not None or nearest) else self._parse_endpoint(ctx, to)

        goal_fn = None
        notes: List[str] = []
        a0 = _endpoint_xy(ep_a)
        labels: Dict[Tuple[float, float, str], str] = {}
        if nearest:
            src, src_ids = self._endpoint_group(ctx, ep_a, net, opts["layers"])
            if not src:
                raise ValueError(f"from has no copper on the allowed layers {opts['layers']}")
            dst, labels, zone_rings_by_layer, b0, znotes = self._nearest_targets(
                ctx, ep_a, net, opts, src_ids, a0
            )
            notes += znotes
            if b0 is None:
                return {
                    "success": True,
                    "alreadyConnected": True,
                    "message": (
                        f"{ep_a['label']} is already connected to all copper of {net} "
                        f"on {opts['layers']}"
                    ),
                    "net": net,
                    "from": ep_a["label"],
                }
            if zone_rings_by_layer:
                goal_fn = _zone_goal_fn(zone_rings_by_layer, opts["layers"], opts["width"] / 2)
            ep_b = {"kind": "nearest", "label": f"nearest {net} copper"}
            dst_ids: Set[str] = set()
        elif plane is not None:
            plane_layer = resolve_layer(ctx["aliases"], plane)
            if plane_layer is None:
                raise ValueError(f"unknown plane layer '{plane}'; board has {ctx['cu']}")
            if plane_layer in opts["layers"] and len(opts["layers"]) > 1:
                opts["layers"] = [L for L in opts["layers"] if L != plane_layer]
                opts["layerCost"].pop(plane_layer, None)
                notes.append(f"the route itself stays off the plane layer {plane_layer}")
            rings, znotes = zone_rings(self.board, ctx["pcbnew"], net, ctx["cu_ids"][plane_layer])
            notes += znotes
            if not rings:
                raise ValueError(f"net {net} has no copper zone on {plane_layer}")
            all_anchors, _ = self._endpoint_group(ctx, ep_a, net, ctx["cu"])
            looks_connected = any(
                L == plane_layer and cg.inside_board(x, y, rings) for x, y, L in all_anchors
            )
            if looks_connected and ep_a["kind"] == "pad":
                # MCP_ISSUES #46: a stale fill can join the pad to the plane on paper; ask
                # KiCad's connectivity on freshly filled zones of the net before answering
                verdict = self._pad_reaches_plane(ctx, ep_a["pad"], net, plane_layer)
                if verdict is False:
                    looks_connected = False
                    notes.append(
                        f"{ep_a['label']} is not connected to the {net} copper on {plane_layer} "
                        "once the net's zones are refilled (a stale fill joined them)"
                    )
            if looks_connected:
                return {
                    "success": True,
                    "alreadyConnected": True,
                    "message": f"{ep_a['label']} already reaches the {net} plane on {plane_layer}",
                    "net": net,
                    "from": ep_a["label"],
                    "to": f"plane {plane_layer}",
                }
            goal_fn = self._plane_goals(ctx, net, rings, opts)
            ep_b = {"kind": "plane", "label": f"plane {plane_layer}", "layer": plane_layer}
            b0 = a0
        else:
            b0 = _endpoint_xy(ep_b)
        if not nearest:
            src, src_ids = self._endpoint_group(ctx, ep_a, net, opts["layers"])
            if goal_fn is None:
                dst, dst_ids = self._endpoint_group(ctx, ep_b, net, opts["layers"])
            else:
                dst, dst_ids = [], set()
        if not src or (goal_fn is None and not dst):
            raise ValueError("an endpoint has no copper on the allowed layers " f"{opts['layers']}")
        if src_ids & dst_ids:
            return {
                "success": True,
                "alreadyConnected": True,
                "message": f"{ep_a['label']} and {ep_b['label']} are already connected on {net}",
                "net": net,
                "from": ep_a["label"],
                "to": ep_b["label"],
            }
        m = opts["searchMargin"]
        if plane is not None and params.get("searchMargin") is None:
            m = PLANE_SEARCH_MARGIN
        window = (
            min(a0[0], b0[0]) - m,
            min(a0[1], b0[1]) - m,
            max(a0[0], b0[0]) + m,
            max(a0[1], b0[1]) + m,
        )

        def near(pts):
            return [
                p for p in pts if window[0] <= p[0] <= window[2] and window[1] <= p[1] <= window[3]
            ]

        neck = self._neck_spec(ctx, net, params, opts["width"])
        neck_pts = [a0] if plane is not None else [a0, b0]
        if neck is not None:
            neck["points"] = [(round(x, 4), round(y, 4)) for x, y in neck_pts]
        # whole-board fallback only when searchMargin was not given (it is a hard
        # bound when it was), unless boardFallback says otherwise
        board_fallback = params.get("boardFallback")
        if board_fallback is None:
            board_fallback = params.get("searchMargin") is None and plane is None
        escapes = bool(params.get("avoidPinEscapes", True))

        # Strategy: local window at gridStep; if no path, the same window at half
        # the step (narrow pin-escape slots); then with neck-down (if any); then
        # the whole board, unless the local search proved the start side is boxed in.
        local_steps = [opts["gridStep"]]
        if opts["refine"] and opts["gridStep"] / 2 >= 0.025:
            local_steps.append(opts["gridStep"] / 2)
        tries: List[Tuple[float, Any, bool]] = []
        neck_always = neck is not None and neck["mode"] == "always"
        if not neck_always:
            tries += [(st, window, False) for st in local_steps]
        if neck is not None:
            tries += [(st, window, True) for st in local_steps]
        if board_fallback:
            tries.append((opts["gridStep"], None, neck_always))
        attempts: List[Dict[str, Any]] = []
        plan = None
        used_neck = False
        cost_cache: Dict[Any, Any] = {}
        for step, win, with_neck in tries:
            if win is None and attempts and all(a.get("enclosed") for a in attempts):
                break
            if opts["deadline"] and time.time() > opts["deadline"]:
                attempts.append(
                    {"reason": "time limit reached (maxSeconds)", "timedOut": True, "skipped": 1}
                )
                break
            o = dict(opts, gridStep=step)
            if with_neck:
                o["neck"] = neck
            s_pts, d_pts = (near(src), near(dst)) if win is not None else (src, dst)
            cost_fn = None
            if escapes:
                ck = "local" if win is not None else "board"
                if ck not in cost_cache:
                    cost_cache[ck] = self._escape_cost(ctx, net, o, win)
                cost_fn = cost_cache[ck]
            plan, st = self._plan(
                ctx, net, s_pts, d_pts, o, extra, win, cost_fn=cost_fn, goal_fn=goal_fn
            )
            st["window"] = "local" if win is not None else "board"
            if with_neck:
                st["neckDown"] = True
            attempts.append(st)
            if plan is not None:
                used_neck = with_neck
                break
            if st.get("timedOut"):
                break
        stats = {"attempts": attempts}
        straight = math.dist(a0, b0)
        base = {
            "net": net,
            "from": ep_a["label"],
            "to": ep_b["label"],
            "_a0": a0,
            "_b0": b0 if plane is None else None,
            "_ep": (ep_a, ep_b),
        }
        if plan is None:
            last = attempts[-1] if attempts else {}
            diag: Dict[str, Any] = {"attempts": len([a for a in attempts if "expanded" in a])}
            if any(a.get("timedOut") for a in attempts):
                diag["timedOut"] = True
            rim = None
            for a in attempts:
                # prefer a local attempt that proved the start boxed in, else the last one
                if a.get("_frontier") and not (rim is not None and rim.get("enclosed")):
                    rim = a
            if rim is not None:
                if rim.get("closest"):
                    diag["closest"] = rim["closest"]
                    if rim.get("enclosed"):
                        diag["boxedEnd"] = "start"
                    elif rim["closest"]["remainingMm"] <= 3.0 and not rim.get("timedOut"):
                        diag["boxedEnd"] = "goal"
                try:
                    diag["blockers"] = blocker_summary(
                        ctx,
                        net,
                        dict(opts, gridStep=rim["gridStep"]),
                        rim["_frontier"],
                        extra,
                        foci=rim.get("_foci"),
                    )
                except Exception as exc:  # diagnostics must never break the reply
                    diag["blockersError"] = str(exc)
            for a in attempts:
                a.pop("_frontier", None)
                a.pop("_foci", None)
            reason = last.get("reason", "")
            if diag.get("timedOut"):
                reason = "time limit reached (maxSeconds); " + reason
            out = _fail(
                f"No route found for {net} from {ep_a['label']} to {ep_b['label']}",
                reason,
                diagnostics=diag,
                stats=stats,
                options=_public(opts),
            )
            out.update(base)
            if neck is not None and not used_neck:
                notes.append(f"neck-down {neck['width']} mm within {neck['withinMm']} mm tried")
            if notes:
                out["notes"] = notes
            return out
        for a in attempts:
            a.pop("_frontier", None)
            a.pop("_foci", None)
        violations = self._check(ctx, net, plan, opts, extra)
        out = {
            "success": not violations,
            "plan": plan,
            "lengthMm": round(plan.length, 3),
            "segments": len(plan.tracks),
            "vias": len(plan.vias),
            "layersUsed": sorted({t[0] for t in plan.tracks}),
            "path": [{"x": round(x, 4), "y": round(y, 4), "layer": L} for x, y, L in plan.points],
            "stats": stats,
            "options": _public(opts),
            "_opts": opts,
        }
        out.update(base)
        if nearest:
            end = attempts[-1].get("end") or [plan.points[-1][0], plan.points[-1][1], None]
            out["nearest"] = True
            out["to"] = labels.get(
                (round(end[0], 4), round(end[1], 4), end[2]),
                f"{net} zone on {end[2]}",
            )
        if plane is not None and plan.vias:
            out["planeVia"] = {
                "x": round(plan.vias[-1][0], 4),
                "y": round(plan.vias[-1][1], 4),
                "layer": ep_b["layer"],
            }
        if used_neck:
            out["neckDown"] = {
                "width": neck["width"],
                "withinMm": neck["withinMm"],
                "segments": len(plan.neck_tracks),
                "source": neck["source"],
            }
            if neck.get("clearance") is not None:
                out["neckDown"]["clearance"] = neck["clearance"]
        if notes:
            out["notes"] = notes
        if violations:
            out["message"] = (
                "The grid path fails the exact clearance check; nothing was written. "
                "Try a smaller gridStep or a larger clearance margin."
            )
            out["clearanceViolations"] = violations[:10]
            return out
        # length sanity: maxLengthFactor / net tags keepShort, switching
        if plane is None:
            tags = self._net_tags(ctx, net)
            mlf = params.get("maxLengthFactor")
            refusal, warns = sanity_check(
                plan.length, straight, len(plan.vias), float(mlf) if mlf else None, tags
            )
            if warns:
                out["warnings"] = warns
            if refusal:
                out["success"] = False
                out["refused"] = True
                out["message"] = f"Route refused: {refusal}"
                out["errorDetails"] = refusal
                if tags:
                    out["netTags"] = tags
        return out

    def _nearest_targets(self, ctx, ep_a, net: str, opts, src_ids: Set[str], a0):
        """Targets for ``from`` alone: the net's copper that is not on ``ep_a``'s island.

        Returns (anchors [(x, y, layer)], labels {(x, y, layer): label}, filled-zone
        rings per layer, the nearest target point (None = no target), notes).
        """
        board = self.board
        layers = opts["layers"]
        cu_ids = ctx["cu_ids"]
        anchors: List[Tuple[float, float, str]] = []
        labels: Dict[Tuple[float, float, str], str] = {}
        notes: List[str] = []

        def add(x: float, y: float, L: str, label: str) -> None:
            key = (round(x, 4), round(y, 4), L)
            if key not in labels:
                labels[key] = label
                anchors.append((x, y, L))

        for fp in board.GetFootprints():
            for pad in fp.Pads():
                try:
                    if pad.GetNetname() != net or pad.m_Uuid.AsString() in src_ids:
                        continue
                    pos = pad.GetPosition()
                    for L in layers:
                        if pad.IsOnLayer(cu_ids[L]):
                            add(cg.mm(pos.x), cg.mm(pos.y), L, _pad_label(pad))
                except Exception:
                    continue
        for t in board.GetTracks():
            try:
                if t.GetNetname() != net or t.m_Uuid.AsString() in src_ids:
                    continue
                cls = t.GetClass()
                if cls == "PCB_VIA":
                    pos = t.GetPosition()
                    x, y = cg.mm(pos.x), cg.mm(pos.y)
                    for L in layers:
                        if t.IsOnLayer(cu_ids[L]):
                            add(x, y, L, f"via ({x:.3f}, {y:.3f})")
                    continue
                L = board.GetLayerName(t.GetLayer())
                if L not in layers:
                    continue
                a, b = t.GetStart(), t.GetEnd()
                ax, ay, bx, by = cg.mm(a.x), cg.mm(a.y), cg.mm(b.x), cg.mm(b.y)
                n = max(1, int(math.hypot(bx - ax, by - ay) / TRACK_SAMPLE_MM))
                for k in range(n + 1):
                    x = ax + (bx - ax) * k / n
                    y = ay + (by - ay) * k / n
                    add(x, y, L, f"track ({x:.3f}, {y:.3f}) {L}")
            except Exception:
                continue
        # filled zones of the net that are not on the start's island
        own_zones: Set[str] = set()
        if ep_a["kind"] == "pad":
            try:
                for it in board.GetConnectivity().GetConnectedItems(ep_a["pad"]):
                    if it.GetClass() == "ZONE":
                        own_zones.add(it.m_Uuid.AsString())
            except Exception:
                pass
        rings_by_layer: Dict[str, List[List[Tuple[float, float]]]] = {}
        for z in board.Zones():
            try:
                if z.GetIsRuleArea() or z.GetNetname() != net:
                    continue
                if z.m_Uuid.AsString() in own_zones:
                    continue
                if not z.IsFilled():
                    notes.append("an unfilled zone of the net is not a target (refill zones)")
                    continue
                for L in layers:
                    lid = cu_ids[L]
                    if not z.GetLayerSet().Contains(lid):
                        continue
                    ps = z.GetFilledPolysList(lid)
                    for i in range(ps.OutlineCount()):
                        rings_by_layer.setdefault(L, []).append(cg._poly_points(ps.COutline(i)))
                        for j in range(ps.HoleCount(i)):
                            rings_by_layer[L].append(cg._poly_points(ps.CHole(i, j)))
            except Exception:
                continue
        best = None
        for x, y, _L in anchors:
            d = math.hypot(x - a0[0], y - a0[1])
            if best is None or d < best[0]:
                best = (d, (x, y))
        for rings in rings_by_layer.values():
            if cg.inside_board(a0[0], a0[1], rings):
                best = (0.0, a0)
                break
            for ring in rings:
                for i in range(len(ring)):
                    q = _closest_on_segment(a0, ring[i], ring[(i + 1) % len(ring)])
                    d = math.hypot(q[0] - a0[0], q[1] - a0[1])
                    if best is None or d < best[0]:
                        best = (d, q)
        return anchors, labels, rings_by_layer, (best[1] if best else None), sorted(set(notes))

    def _plane_goals(self, ctx, net, rings, opts):
        """Goal cells for a plane via: inside the plane zone, not on an SMD pad."""
        base = plane_goal_fn(rings, opts["viaSize"] / 2)
        clr = opts.get("clearance")
        rules: cg.Rules = ctx["rules"]
        own_smd = [
            s
            for s in ctx["shapes"]
            if s.net == net and s.role == "pad" and not s.meta.get("pth") and s.layers
        ]
        r = opts["viaSize"] / 2 + (clr if clr is not None else rules.for_net(net)["clearance"])

        def fn(x0, y0, nx, ny, res):
            m = base(x0, y0, nx, ny, res)
            for s in own_smd:
                bx0, by0, bx1, by1 = s.bbox
                if (
                    bx1 + r < x0
                    or by1 + r < y0
                    or bx0 - r > x0 + nx * res
                    or by0 - r > y0 + ny * res
                ):
                    continue
                blocked = np.zeros((nx, ny), dtype=bool)
                mark_shape(blocked, s, r, x0, y0, res)
                m &= ~blocked
            return m

        return fn

    def _escape_cost(self, ctx, net, opts, window):
        """Soft cost for the escape corridors of unrouted pads (avoidPinEscapes)."""
        if window is None:
            xs = [x for poly in ctx["outlines"] for x, _ in poly]
            ys = [y for poly in ctx["outlines"] for _, y in poly]
            window = (min(xs), min(ys), max(xs), max(ys))
        try:
            corridors = escape_corridors(self.board, ctx, net, window)
        except Exception:
            logger.debug("escape corridors failed", exc_info=True)
            return None
        r = opts["width"] / 2 + 0.15 * opts["gridStep"]
        return penalty_cost_fn([(s, r, ESCAPE_PENALTY) for s in corridors], opts["layers"])

    def _net_tags(self, ctx: Dict[str, Any], net: str) -> List[str]:
        path = _board_path(self.board)
        if not path:
            return []
        try:
            return tags_for(mcp_project_settings.net_tags(path), net, ctx["rules"].class_of(net))
        except Exception:
            return []

    def _write(self, net: str, plan: _Plan, opts: Dict[str, Any], locked: bool) -> List[Any]:
        import pcbnew

        board = self.board
        netinfo = board.FindNet(net)
        cu_ids = {board.GetLayerName(lid): lid for lid in board.GetEnabledLayers().CuStack()}
        added: List[Any] = []
        try:
            for layer, a, b, w in plan.tracks:
                t = pcbnew.PCB_TRACK(board)
                t.SetStart(pcbnew.VECTOR2I(pcbnew.FromMM(a[0]), pcbnew.FromMM(a[1])))
                t.SetEnd(pcbnew.VECTOR2I(pcbnew.FromMM(b[0]), pcbnew.FromMM(b[1])))
                t.SetWidth(pcbnew.FromMM(w))
                t.SetLayer(cu_ids[layer])
                t.SetNet(netinfo)
                t.SetLocked(locked)
                board.Add(t)
                added.append(t)
            for x, y in plan.vias:
                v = pcbnew.PCB_VIA(board)
                v.SetPosition(pcbnew.VECTOR2I(pcbnew.FromMM(x), pcbnew.FromMM(y)))
                try:
                    v.SetWidth(pcbnew.FromMM(opts["viaSize"]))
                except TypeError:
                    v.SetWidth(pcbnew.F_Cu, pcbnew.FromMM(opts["viaSize"]))
                v.SetDrill(pcbnew.FromMM(opts["viaDrill"]))
                v.SetNet(netinfo)
                v.SetLocked(locked)
                board.Add(v)
                added.append(v)
        except Exception:
            self._delete(added)
            raise
        return added

    def _delete(self, items: Sequence[Any]) -> None:
        for item in items:
            try:
                delete_board_item(self.board, item)
            except Exception:
                pass

    def _add_plan_shapes(self, ctx: Dict[str, Any], net: str, plan: _Plan, opts) -> None:
        """Make a written plan part of ``ctx``'s obstacle model (no full rebuild)."""
        for layer, a, b, w in plan.tracks:
            ctx["shapes"].append(
                cg.Shape("capsule", (a[0], a[1], b[0], b[1], w / 2), [layer], net, "track")
            )
        for x, y in plan.vias:
            ctx["shapes"].append(
                cg.Shape(
                    "circle",
                    (x, y, opts["viaSize"] / 2),
                    ctx["cu"],
                    net,
                    "via",
                    meta={"drill": opts["viaDrill"]},
                )
            )
        ctx.pop("_obstacleIndex", None)
        ctx.pop("_allIndex", None)
        try:
            self.board.BuildConnectivity()
        except Exception:
            pass

    # ------------------------------------------------------------------ tools
    def route_connection(self, params: Dict[str, Any]) -> Dict[str, Any]:
        """Route one connection of a net with the grid A* router (see module docstring)."""
        if not self.board:
            return _fail("No board is loaded", "Load or create a board first")
        net = params.get("net")
        if not net:
            return _fail("net is required")
        if self.board.FindNet(net) is None:
            return _fail(f"Net '{net}' not found on the board")
        t0 = time.time()
        try:
            max_s = _max_seconds(params)
            ripup_r = params.get("ripupRadius")
            if ripup_r is not None and (
                not isinstance(ripup_r, (int, float)) or ripup_r <= 0 or ripup_r > 20
            ):
                raise ValueError("ripupRadius must be a number of mm in (0, 20]")
            prefer = params.get("prefer")
            if prefer is not None and not isinstance(prefer, str):
                raise ValueError('prefer must be "easiest", "hardest" or a pad like "U7.44"')
            keep_if = _keep_mode(params)
        except ValueError as exc:
            return _reply(_fail("Invalid route_connection request", str(exc)), params, t0)
        p = dict(params, _deadline=t0 + max_s)
        dry = bool(params.get("dryRun", False))
        locked = bool(params.get("locked", False))
        try:
            before = self._net_metrics([net]) if keep_if else None
            ctx = self._context()
            out = self._route_one(ctx, net, p)
        except ValueError as exc:
            return _reply(_fail("Invalid route_connection request", str(exc)), params, t0)
        except Exception as exc:
            logger.exception("route_connection failed")
            return _reply(
                _fail("route_connection failed", f"{type(exc).__name__}: {exc}"), params, t0
            )
        if out.get("alreadyConnected"):
            return _reply(out, params, t0)
        affected = [net]
        rollback = None
        if not out.get("success"):
            if not (ripup_r and not out.get("refused") and not out.get("clearanceViolations")):
                return _reply(out, params, t0)
            try:
                out = self._route_with_ripup(ctx, net, p, out)
            except Exception as exc:
                logger.exception("route_connection rip-up failed")
                out["ripup"] = {"error": f"{type(exc).__name__}: {exc}"}
                return _reply(out, params, t0)
            if not out.get("success"):
                return _reply(out, params, t0)
            # the rip-up wrote the route and the re-routes; undo with _rollback
            rollback = out.pop("_rollback")
            affected += list(out["ripup"].get("rippedNets") or [])
            if before is not None:
                before.update(out.pop("_beforeRipped", {}))
        else:
            plan = out["plan"]
            if params.get("islandCheck", True):
                self._island_warnings(ctx, net, plan, out["_opts"], out)
            if not dry or keep_if:
                try:
                    added = self._write(net, plan, out["_opts"], locked)
                except Exception as exc:
                    return _reply(
                        _fail("Writing the route failed; the board is unchanged", str(exc)),
                        params,
                        t0,
                    )

                def rollback() -> None:
                    self._delete(added)
                    try:
                        self.board.BuildConnectivity()
                    except Exception:
                        pass

        written = rollback is not None
        kept = True
        if keep_if and rollback is not None:
            kept, report = keep_decision(keep_if, before, self._net_metrics(affected))
            if dry:
                report["wouldKeep"] = report.pop("kept")
            out["keepIf"] = report
        if rollback is not None and (dry or not kept):
            rollback()
            written = False
            if dry and out.get("ripup"):
                out["ripup"]["dryRunRestored"] = True
        out["written"] = written
        out["dryRun"] = dry
        out["locked"] = locked
        if not kept and not dry:
            rep = out["keepIf"]
            out["success"] = False
            out["message"] = (
                f"Not kept (keepIf {keep_if}): the route of {net} {out['from']} -> {out['to']} "
                "did not improve the affected nets; the board is unchanged"
            )
            out["errorDetails"] = (
                f"unconnected {rep['before']['unconnected']} -> {rep['after']['unconnected']}, "
                f"length {rep['before']['lengthMm']} -> {rep['after']['lengthMm']} mm "
                f"(nets {', '.join(affected[:5])})"
            )
            return _reply(out, params, t0)
        if not out.get("ripup"):
            out["message"] = (
                f"{'Planned' if dry else 'Routed'} {net} {out['from']} -> {out['to']}: "
                f"{out['lengthMm']} mm, {out['segments']} segments, {out['vias']} vias"
            )
        if "keepIf" in out:
            if dry:
                verdict = "would keep" if out["keepIf"]["wouldKeep"] else "would revert"
            else:
                verdict = "kept"
            out["message"] += f" (keepIf {keep_if}: {verdict})"
        return _reply(out, params, t0)

    def _island_warnings(self, ctx, net, plan, opts, out) -> None:
        try:
            from utils.zone_islands import island_warnings

            warns, unchecked = island_warnings(
                self.board, ctx, net, plan, opts, deadline=opts.get("deadline")
            )
        except Exception as exc:
            logger.debug("island check failed", exc_info=True)
            out.setdefault("notes", []).append(f"pour island check failed: {exc}")
            return
        if warns:
            out.setdefault("warnings", []).extend(warns)
        if unchecked:
            out.setdefault("notes", []).append(
                "pour island check skipped for unfilled zones: " + ", ".join(unchecked[:5])
            )

    def _route_with_ripup(
        self, ctx: Dict[str, Any], net: str, p: Dict[str, Any], failed: Dict[str, Any]
    ) -> Dict[str, Any]:
        """ripupRadius: rip up non-locked other-net copper near the ends, route, re-route."""
        import pcbnew

        board = self.board
        radius = float(p["ripupRadius"])
        dry = bool(p.get("dryRun", False))
        locked = bool(p.get("locked", False))
        protect = [str(x) for x in (p.get("ripupProtect") or [])]
        ends = [failed["_a0"]] + ([failed["_b0"]] if failed.get("_b0") else [])
        items = items_near(board, ends, radius, net, protect)
        if not items:
            failed["ripup"] = {
                "radiusMm": radius,
                "ripped": 0,
                "note": "no unlocked other-net copper within the radius",
            }
            return failed
        records = [record_item(board, pcbnew, it) for it in items]
        ripped_nets = sorted({r["net"] for r in records})
        before_ripped = self._net_metrics(ripped_nets) if p.get("keepIf") else {}
        self._delete(items)
        added: List[Any] = []

        def rollback() -> None:
            self._delete(added)
            restore_items(board, pcbnew, records)
            try:
                board.BuildConnectivity()
            except Exception:
                pass

        info: Dict[str, Any] = {
            "radiusMm": radius,
            "ripped": len(records),
            "rippedNets": ripped_nets,
        }
        try:
            ctx2 = self._context()
            out = self._route_one(ctx2, net, p)
            if not out.get("success") or out.get("alreadyConnected"):
                rollback()
                info["restored"] = True
                failed["ripup"] = info
                if out.get("errorDetails"):
                    failed["ripup"]["afterRipup"] = out["errorDetails"]
                return failed
            plan = out["plan"]
            added += self._write(net, plan, out["_opts"], locked)
            self._add_plan_shapes(ctx2, net, plan, out["_opts"])
            reroute_keys = (
                "layersAllowed",
                "gridStep",
                "refine",
                "viaCost",
                "avoidRegions",
                "avoidPinEscapes",
                "_deadline",
            )
            shared = {k: p[k] for k in reroute_keys if k in p}
            per_net = {n: sum(1 for r in records if r["net"] == n) for n in ripped_nets}
            rerouted = []
            for rn in ripped_nets:
                row: Dict[str, Any] = {"net": rn, "connections": 0}
                for _ in range(per_net[rn] + 2):
                    if time.time() > p["_deadline"]:
                        row["success"] = False
                        row["reason"] = "time limit reached (maxSeconds)"
                        break
                    r = self._route_one(ctx2, rn, dict(shared))
                    if r.get("alreadyConnected"):
                        row["success"] = True
                        break
                    if not r.get("success"):
                        row["success"] = False
                        row["reason"] = r.get("errorDetails") or r.get("message")
                        break
                    added += self._write(rn, r["plan"], r["_opts"], False)
                    self._add_plan_shapes(ctx2, rn, r["plan"], r["_opts"])
                    row["connections"] += 1
                else:
                    row["success"] = False
                    row["reason"] = "still unconnected after several connections"
                rerouted.append(row)
            info["rerouted"] = rerouted
            info["reroutedOk"] = sum(1 for r in rerouted if r.get("success"))
            info["reroutedFailed"] = [r["net"] for r in rerouted if not r.get("success")]
        except Exception:
            rollback()
            raise
        out["ripup"] = info
        # the caller (route_connection) measures keepIf and reverts dry runs
        out["_rollback"] = rollback
        out["_beforeRipped"] = before_ripped
        out["locked"] = locked
        failed_n = len(info["reroutedFailed"])
        out["message"] = (
            f"{'Planned' if dry else 'Routed'} {net} {out['from']} -> {out['to']} after ripping "
            f"{len(records)} items of {len(ripped_nets)} nets within {radius} mm: "
            f"{out['lengthMm']} mm, {out['vias']} vias; re-routed {info['reroutedOk']}/"
            f"{len(ripped_nets)} nets"
            + (
                f" ({failed_n} left unrouted: {', '.join(info['reroutedFailed'][:5])})"
                if failed_n
                else ""
            )
        )
        if failed_n:
            out.setdefault("warnings", []).append(
                f"{failed_n} ripped net(s) could not be re-routed: "
                + ", ".join(info["reroutedFailed"][:10])
            )
        return out

    def route_bus(self, params: Dict[str, Any]) -> Dict[str, Any]:
        """Route several connections as a bus.

        ``mode="parallel"`` (default) routes a true parallel bundle: one guide
        corridor wide enough for every member, member trunks offset from it
        at ``pitch`` with miter joins, A* fan-in/fan-out legs to the pads, an
        exact clearance check, then all-or-nothing write (see
        ``commands.bus_router``). If no corridor is found or the geometry
        fails clearance it falls back to ``mode="sequential"`` and says why
        (``modeUsed``, ``fallbackReason``).

        ``mode="sequential"`` routes the connections in order; each later one
        treats earlier ones as obstacles and ``pitch`` (centre-to-centre, mm)
        makes their mutual clearance ``pitch - width`` (never below the rule
        clearance). All connections are written together, or none.
        """
        if not self.board:
            return _fail("No board is loaded", "Load or create a board first")
        conns = params.get("connections") or []
        if not isinstance(conns, list) or not conns:
            return _fail("connections must be a non-empty list of {net, from?, to?}")
        for i, c in enumerate(conns):
            net = c.get("net") if isinstance(c, dict) else None
            if not net or self.board.FindNet(net) is None:
                return _fail(f"connections[{i}]: unknown or missing net {net!r}")
        mode = params.get("mode", "corridor" if params.get("corridor") else "parallel")
        if mode not in ("parallel", "sequential", "corridor"):
            return _fail("mode must be 'parallel', 'sequential' or 'corridor'")
        if mode == "corridor":
            try:
                return route_corridor_bus(self, params)
            except Exception as exc:
                logger.exception("route_bus corridor failed")
                return _fail("route_bus failed", f"{type(exc).__name__}: {exc}")
        if params.get("layer") or params.get("layersAllowed") or params.get("preferLayer"):
            # accept canonical and user layer names (In1.Cu / "In1.Cu.GND")
            try:
                aliases = self._layer_aliases()
            except Exception:
                aliases = {}
            if aliases:
                params = dict(params)
                for key in ("layer", "preferLayer"):
                    if params.get(key):
                        params[key] = resolve_layer(aliases, params[key]) or params[key]
        if mode == "sequential":
            return self._route_bus_sequential(params, mode)
        for key in ("breakoutRadius", "legRoom", "timeBudget", "pitch"):
            val = params.get(key)
            if val is not None and (not isinstance(val, (int, float)) or val <= 0):
                return _fail(f"{key} must be a positive number of mm (seconds for timeBudget)")
        order = params.get("order")
        if order is not None and not (
            isinstance(order, list) and all(isinstance(n, str) for n in order)
        ):
            return _fail("order must be a list of net names")
        from commands.bus_router import BundleFallback, BundlePlanner

        t0 = time.time()
        try:
            ctx = self._context()
            bundle = BundlePlanner(self, ctx, params).plan()
        except BundleFallback as exc:
            out = self._route_bus_sequential(params, mode)
            out.setdefault("mode", mode)
            out.setdefault("modeUsed", "sequential")
            out["fallbackReason"] = str(exc)
            if out.get("success"):
                out["message"] += f" (sequential fallback: {exc})"
            return out
        except ValueError as exc:
            return _fail("Invalid route_bus request", str(exc))
        except Exception as exc:
            logger.exception("route_bus failed")
            return _fail("route_bus failed", f"{type(exc).__name__}: {exc}")
        planned = bundle.pop("planned")
        dry = bool(params.get("dryRun", False))
        locked = bool(params.get("locked", False))
        if not dry:
            written: List[Any] = []
            try:
                for net, plan, opts in planned:
                    written += self._write(net, plan, opts, locked)
            except Exception as exc:
                for item in written:
                    try:
                        delete_board_item(self.board, item)
                    except Exception:
                        pass
                return _fail("Writing the bus failed; the board is unchanged", str(exc))
        members = bundle.pop("members")
        lengths = {m["net"]: m["lengthMm"] for m in members}
        spread = max(lengths.values()) - min(lengths.values())
        out = {
            "success": True,
            "message": (
                f"{'Planned' if dry else 'Routed'} a parallel bundle of {len(members)} nets "
                f"at {bundle['pitch']} mm pitch on {bundle['layer']}; "
                f"length spread {spread:.3f} mm"
            ),
            "mode": mode,
            "modeUsed": "parallel",
            "dryRun": dry,
            "written": not dry,
            "locked": locked,
            "results": members + bundle.pop("skipped"),
            "lengths": lengths,
            "lengthSpreadMm": round(spread, 3),
            "segments": sum(m["segments"] for m in members),
            "vias": sum(m["vias"] for m in members),
            "seconds": round(time.time() - t0, 3),
        }
        out.update(bundle)
        return out

    def _route_bus_sequential(self, params: Dict[str, Any], mode: str) -> Dict[str, Any]:
        """route_bus mode="sequential" (also the parallel-mode fallback)."""
        conns = params.get("connections") or []
        shared = {
            k: v
            for k, v in params.items()
            if k not in ("connections", "dryRun", "pitch", "mode", "order", "layer", "allowVias")
        }
        pitch = params.get("pitch")
        t0 = time.time()
        try:
            ctx = self._context()
        except Exception as exc:
            return _fail("route_bus failed", str(exc))
        extra: List[cg.Shape] = []
        planned = []
        results = []
        for i, c in enumerate(conns):
            net = c.get("net") if isinstance(c, dict) else None
            if not net or self.board.FindNet(net) is None:
                return _fail(f"connections[{i}]: unknown or missing net {net!r}", results=results)
            p = dict(shared)
            p.update({k: v for k, v in c.items() if k != "net"})
            try:
                out = self._route_one(ctx, net, p, extra)
            except ValueError as exc:
                return _fail(f"connections[{i}] ({net}): {exc}", results=results)
            plan = out.pop("plan", None)
            results.append(out)
            if not out.get("success"):
                return _fail(
                    f"connections[{i}] ({net}) could not be routed; nothing was written",
                    out.get("errorDetails", out.get("message", "")),
                    results=results,
                )
            if plan is None:
                continue
            opts = self._options(ctx, net, p)
            mutual = None
            if pitch:
                mutual = max(float(pitch) - opts["width"], 0.0)
            for layer, a, b, w in plan.tracks:
                s = cg.Shape("capsule", (a[0], a[1], b[0], b[1], w / 2), [layer], net, "track")
                if mutual:
                    s.extra_clearance = max(mutual, ctx["rules"].clearance(net, net))
                extra.append(s)
            for x, y in plan.vias:
                extra.append(
                    cg.Shape(
                        "circle",
                        (x, y, opts["viaSize"] / 2),
                        ctx["cu"],
                        net,
                        "via",
                        meta={"drill": opts["viaDrill"]},
                    )
                )
            planned.append((net, plan, opts))
        dry = bool(params.get("dryRun", False))
        locked = bool(params.get("locked", False))
        if not dry:
            written: List[Any] = []
            try:
                for net, plan, opts in planned:
                    written += self._write(net, plan, opts, locked)
            except Exception as exc:
                for item in written:
                    try:
                        delete_board_item(self.board, item)
                    except Exception:
                        pass
                return _fail("Writing the bus failed; the board is unchanged", str(exc))
        lengths = {r["net"]: r["lengthMm"] for r in results if "lengthMm" in r}
        return {
            "success": True,
            "message": f"{'Planned' if dry else 'Routed'} {len(planned)} of {len(conns)} connections",
            "mode": mode,
            "modeUsed": "sequential",
            "dryRun": dry,
            "written": not dry,
            "results": results,
            "lengths": lengths,
            "lengthSpreadMm": (
                round(max(lengths.values()) - min(lengths.values()), 3) if lengths else 0.0
            ),
            "segments": sum(r.get("segments", 0) for r in results),
            "vias": sum(r.get("vias", 0) for r in results),
            "seconds": round(time.time() - t0, 3),
        }

    def length_match(self, params: Dict[str, Any]) -> Dict[str, Any]:
        """Report routed lengths of nets / pairs against a target and tolerance.

        Report only: length_match is a read-only tool (it is allowed in the
        readonly operating mode). ``tune_length`` (commands/length_tuning.py)
        adds the serpentine meanders.
        """
        if not self.board:
            return _fail("No board is loaded", "Load or create a board first")
        nets = list(params.get("nets") or [])
        pairs = [list(p) for p in (params.get("pairs") or [])]
        for p in pairs:
            if len(p) != 2:
                return _fail("each pair must be [positiveNet, negativeNet]")
            nets += [n for n in p if n not in nets]
        if not nets:
            return _fail("give nets and/or pairs")
        missing = [n for n in nets if self.board.FindNet(n) is None]
        if missing:
            return _fail(f"nets not found: {missing}")
        tol = float(params.get("tolerance", 0.5))
        lengths = {n: 0.0 for n in nets}
        counts = {n: 0 for n in nets}
        vias = {n: 0 for n in nets}
        for t in self.board.GetTracks():
            n = t.GetNetname()
            if n not in lengths:
                continue
            if t.GetClass() == "PCB_VIA":
                vias[n] += 1
            else:
                lengths[n] += t.GetLength() / cg.NM
                counts[n] += 1
        target = params.get("target")
        target = float(target) if target is not None else max(lengths.values())
        rows = []
        for n in nets:
            delta = lengths[n] - target
            rows.append(
                {
                    "net": n,
                    "lengthMm": round(lengths[n], 3),
                    "deltaMm": round(delta, 3),
                    "withinTolerance": abs(delta) <= tol,
                    "addMm": round(max(0.0, -delta - tol), 3) if delta < -tol else 0.0,
                    "segments": counts[n],
                    "vias": vias[n],
                    "routed": counts[n] > 0,
                }
            )
        pair_rows = []
        skew_tol = float(params.get("pairTolerance", tol))
        for p, n in pairs:
            skew = lengths[p] - lengths[n]
            pair_rows.append(
                {
                    "positive": p,
                    "negative": n,
                    "skewMm": round(skew, 3),
                    "withinTolerance": abs(skew) <= skew_tol,
                    "shorter": n if skew > 0 else p,
                }
            )
        ok = all(r["withinTolerance"] for r in rows) and all(
            r["withinTolerance"] for r in pair_rows
        )
        return {
            "success": True,
            "allWithinTolerance": ok,
            "targetMm": round(target, 3),
            "toleranceMm": tol,
            "nets": rows,
            "pairs": pair_rows,
            "note": (
                "Lengths are the sum of routed track/arc lengths per net (vias and pad "
                "internals excluded). This report adds no meanders: use tune_length to add "
                "serpentine tuning (it takes the same nets/pairs/tolerance)."
            ),
        }


def _octilinear_cells(i0: int, j0: int, i1: int, j1: int, diag_first: bool):
    """Cells of a two-segment 0/45/90-degree path from (i0, j0) to (i1, j1)."""
    di, dj = i1 - i0, j1 - j0
    m = min(abs(di), abs(dj))
    si = (di > 0) - (di < 0)
    sj = (dj > 0) - (dj < 0)
    rest = (abs(di) - m, abs(dj) - m)
    straight = (si, 0) if rest[0] else (0, sj)
    n_straight = max(rest)
    legs = [((si, sj), m), (straight, n_straight)]
    if not diag_first:
        legs.reverse()
    out = []
    i, j = i0, j0
    for (a, b), n in legs:
        for _ in range(n):
            out.append((i, j, a, b))
            i, j = i + a, j + b
    out.append((i, j, 0, 0))
    return out


def _straighten(cells, blocked, n_cells: int, ny: int, max_span: int = 400, patience: int = 30):
    """Replace grid staircases by two-segment octilinear runs where the grid is free.

    ``cells`` is the A* path as (layer, flat index). Runs never cross a layer
    change, and a diagonal step is only taken where both orthogonal
    neighbours are free (no corner cutting), as in the search.
    """
    if len(cells) < 4:
        return cells

    def free_run(k: int, a: int, b: int, diag_first: bool):
        i0, j0 = divmod(a, ny)
        i1, j1 = divmod(b, ny)
        run = _octilinear_cells(i0, j0, i1, j1, diag_first)
        base = k * n_cells
        for i, j, di, dj in run:
            idx = i * ny + j
            if blocked[base + idx]:
                return None
            if di and dj and (blocked[base + idx + di * ny] or blocked[base + idx + dj]):
                return None
        return [(k, i * ny + j) for i, j, _, _ in run]

    out = [cells[0]]
    i = 0
    n = len(cells)
    while i < n - 1:
        k = cells[i][0]
        best_j, best_run = i + 1, None
        misses = 0
        j = i + 2
        while j < n and j - i <= max_span and cells[j][0] == k and misses < patience:
            run = free_run(k, cells[i][1], cells[j][1], True) or free_run(
                k, cells[i][1], cells[j][1], False
            )
            if run is not None and len(run) <= j - i + 1:
                best_j, best_run = j, run
                misses = 0
            else:
                misses += 1
            j += 1
        if best_run is None:
            out.append(cells[i + 1])
            i += 1
        else:
            out.extend(best_run[1:])
            i = best_j
    return out


def _keep_mode(params: Dict[str, Any]) -> Optional[str]:
    """The validated ``keepIf`` mode (None when not given)."""
    mode = params.get("keepIf")
    if mode is None:
        return None
    if mode not in KEEP_MODES:
        raise ValueError(f'keepIf must be "fewerUnconnected" or "shorter" (got {mode!r})')
    return str(mode)


def keep_decision(
    mode: str,
    before: Optional[Dict[str, Dict[str, float]]],
    after: Dict[str, Dict[str, float]],
) -> Tuple[bool, Dict[str, Any]]:
    """Whether a routing change is better than the board before it (``keepIf``).

    ``before`` / ``after`` are per-net {unconnected, lengthMm} of the affected nets.
    "fewerUnconnected": fewer unconnected connections; on a tie, a shorter total
    length. "shorter": a shorter total length without more unconnected connections.
    "noNewUnconnected" (dedupe_tracks / widen_tracks): no more unconnected connections.
    """
    before = before or {}
    nets = sorted(set(before) | set(after))

    def total(m: Dict[str, Dict[str, float]]) -> Tuple[int, float]:
        u = sum(int(m.get(n, {}).get("unconnected", 0)) for n in nets)
        L = sum(float(m.get(n, {}).get("lengthMm", 0.0)) for n in nets)
        return u, round(L, 3)

    bu, bl = total(before)
    au, al = total(after)
    shorter = al < bl - 1e-3
    if mode == "fewerUnconnected":
        keep = au < bu or (au == bu and shorter)
    elif mode == "noNewUnconnected":
        keep = au <= bu
    else:
        keep = au <= bu and shorter
    report = {
        "mode": mode,
        "before": {"unconnected": bu, "lengthMm": bl},
        "after": {"unconnected": au, "lengthMm": al},
        "kept": keep,
    }
    return keep, report


def _closest_on_segment(p, a, b) -> Tuple[float, float]:
    vx, vy = b[0] - a[0], b[1] - a[1]
    l2 = vx * vx + vy * vy
    t = 0.0 if l2 == 0 else max(0.0, min(1.0, ((p[0] - a[0]) * vx + (p[1] - a[1]) * vy) / l2))
    return (a[0] + t * vx, a[1] + t * vy)


def _zone_goal_fn(rings_by_layer: Dict[str, Any], layers: Sequence[str], half_width: float):
    """Per-layer goal mask: grid points where a track end of ``half_width`` lies inside the
    filled zone rings of that layer."""
    per_layer = {L: plane_goal_fn(r, half_width) for L, r in rings_by_layer.items()}
    order = list(layers)

    def fn(x0: float, y0: float, nx: int, ny: int, res: float):
        out = np.zeros((len(order), nx, ny), dtype=bool)
        for k, L in enumerate(order):
            f = per_layer.get(L)
            if f is not None:
                out[k] = f(x0, y0, nx, ny, res)
        return out

    return fn


def _drills(ctx: Dict[str, Any], extra: Sequence[cg.Shape] = ()) -> List[cg.Shape]:
    """Drill circles of the vias and plated pad holes in ``ctx`` (cached) and ``extra``."""
    key = len(ctx["shapes"])
    cached = ctx.get("_drills")
    if cached is None or cached[0] != key:
        cached = (key, cg.drill_shapes(ctx["shapes"], ctx["cu"]))
        ctx["_drills"] = cached
    if not extra:
        return cached[1]
    return cached[1] + cg.drill_shapes(extra, ctx["cu"])


def _plan_box(plan: Any, pad: float) -> Tuple[float, float, float, float]:
    xs = [p[0] for _, a, b, _ in plan.tracks for p in (a, b)] + [x for x, _ in plan.vias]
    ys = [p[1] for _, a, b, _ in plan.tracks for p in (a, b)] + [y for _, y in plan.vias]
    return (min(xs) - pad, min(ys) - pad, max(xs) + pad, max(ys) + pad)


def _viol(kind, layer, a, b, s: cg.Shape, gap: float, need: float) -> Dict[str, Any]:
    return {
        "item": kind,
        "layer": layer,
        "at": [round(a[0], 3), round(a[1], 3)],
        "to": [round(b[0], 3), round(b[1], 3)],
        "obstacle": s.role + (f" {s.ref}" if s.ref else "") + (f" [{s.net}]" if s.net else ""),
        "gapMm": round(gap, 4),
        "requiredMm": round(need, 4),
    }


def _pad_label(pad: Any) -> str:
    return f"{pad.GetParentFootprint().GetReference()}.{pad.GetNumber()}"


def _endpoint_xy(ep: Dict[str, Any]) -> Tuple[float, float]:
    if ep["kind"] == "point":
        return ep["x"], ep["y"]
    p = ep["pad"].GetPosition()
    return cg.mm(p.x), cg.mm(p.y)


def _public(opts: Dict[str, Any]) -> Dict[str, Any]:
    out = {k: v for k, v in opts.items() if k not in ("avoid",)}
    out["avoidRegions"] = len(opts.get("avoid") or [])
    return out


def _simplify(pts: List[Tuple[float, float, str]], width: float) -> _Plan:
    """Collapse collinear grid steps into segments; layer changes become vias."""
    plan = _Plan()
    keep = [pts[0]]
    for k in range(1, len(pts) - 1):
        a, c, e = keep[-1], pts[k], pts[k + 1]
        if c[2] != a[2] or c[2] != e[2]:
            keep.append(c)
            continue
        d1 = (c[0] - a[0], c[1] - a[1])
        d2 = (e[0] - c[0], e[1] - c[1])
        if abs(d1[0] * d2[1] - d1[1] * d2[0]) > 1e-9 or (d1[0] * d2[0] + d1[1] * d2[1]) < 0:
            keep.append(c)
    keep.append(pts[-1])
    plan.points = keep
    for a, c in zip(keep, keep[1:]):
        if a[2] != c[2]:
            plan.vias.append((a[0], a[1]))
            continue
        if abs(a[0] - c[0]) < 1e-9 and abs(a[1] - c[1]) < 1e-9:
            continue
        plan.tracks.append((a[2], (a[0], a[1]), (c[0], c[1]), width))
        plan.length += math.hypot(c[0] - a[0], c[1] - a[1])
    return plan


def _apply_neck(plan: _Plan, neck: Dict[str, Any]) -> None:
    """Narrow the parts of ``plan``'s tracks within ``withinMm`` of the neck points."""
    pts = neck.get("points") or []
    r = float(neck["withinMm"])
    w_n = float(neck["width"])
    out = []
    narrowed = set()
    for layer, a, b, w in plan.tracks:
        ts = {0.0, 1.0}
        dx, dy = b[0] - a[0], b[1] - a[1]
        qa = dx * dx + dy * dy
        for px, py in pts:
            if qa < 1e-12:
                continue
            fx, fy = a[0] - px, a[1] - py
            qb = 2 * (fx * dx + fy * dy)
            qc = fx * fx + fy * fy - r * r
            disc = qb * qb - 4 * qa * qc
            if disc <= 0:
                continue
            sq = math.sqrt(disc)
            for t in ((-qb - sq) / (2 * qa), (-qb + sq) / (2 * qa)):
                if 1e-6 < t < 1 - 1e-6:
                    ts.add(t)
        cuts = sorted(ts)
        for t0, t1 in zip(cuts, cuts[1:]):
            p0 = (round(a[0] + dx * t0, 4), round(a[1] + dy * t0, 4))
            p1 = (round(a[0] + dx * t1, 4), round(a[1] + dy * t1, 4))
            if math.hypot(p1[0] - p0[0], p1[1] - p0[1]) < 1e-6:
                continue
            tm = (t0 + t1) / 2
            mx, my = a[0] + dx * tm, a[1] + dy * tm
            inside = any(math.hypot(mx - px, my - py) <= r for px, py in pts)
            if inside:
                narrowed.add(len(out))
            out.append((layer, p0, p1, w_n if inside else w))
    plan.tracks = out
    plan.neck_tracks = narrowed
    plan.neck_clearance = neck.get("clearance")


def _board_path(board: Any) -> Optional[str]:
    try:
        path = board.GetFileName()
    except Exception:
        return None
    return str(path) if path else None


def _max_seconds(params: Dict[str, Any]) -> float:
    val = params.get("maxSeconds")
    if val is None:
        return DEFAULT_MAX_SECONDS
    if isinstance(val, bool) or not isinstance(val, (int, float)) or val <= 0:
        raise ValueError("maxSeconds must be a positive number of seconds")
    return min(float(val), MAX_MAX_SECONDS)


def _reply(out: Dict[str, Any], params: Dict[str, Any], t0: float) -> Dict[str, Any]:
    """Summary-first reply: lean keys by default, path/stats/options with detail="full"."""
    full = str(params.get("detail", "")).lower() in ("full", "all")
    out["seconds"] = round(time.time() - t0, 3)
    if full:
        return {k: v for k, v in out.items() if not k.startswith("_") and k != "plan"}
    res = {k: out[k] for k in LEAN_KEYS if k in out}
    if "clearanceViolations" in res:
        res["clearanceViolationCount"] = len(res["clearanceViolations"])
        res["clearanceViolations"] = res["clearanceViolations"][:3]
    rip = res.get("ripup")
    if isinstance(rip, dict) and len(rip.get("rerouted") or []) > 10:
        res["ripup"] = dict(rip, rerouted=rip["rerouted"][:10], reroutedTruncated=True)
    return res
