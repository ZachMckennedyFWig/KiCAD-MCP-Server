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
import re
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
from commands.astar_extras import (
    PROBE_RADIUS,
    clear_stuck,
    direct_plan,
    gap_endpoints,
    inner_plane_layer,
    items_matching,
    plane_net_names,
    point_seed_items,
    record_failure,
    start_probe,
)
from commands.astar_reroute import (
    rebuild_window_corridors,
    restore_window_corridors,
    suspend_window_corridors,
    window_box,
)
from commands.bus_corridor import route_corridor_bus
from utils.board_items import delete_board_item

from utils import copper_geometry as cg
from utils import mcp_project_settings, native_astar

logger = logging.getLogger("kicad_interface")

# Circular order: index difference = number of 45-degree turns.
DIRS = [(1, 0), (1, 1), (0, 1), (-1, 1), (-1, 0), (-1, -1), (0, -1), (1, -1)]
TURN_COST = [0.0, 0.35, 1.2, 8.0, 20.0]
MAX_EXPANSIONS = 4_000_000
# Largest search grid (cells x layers) before a search is refused (memory).
MAX_GRID_CELLS = 40_000_000
# Multi-resolution grid (MCP_ISSUES #60): a single fine grid larger than this (cells x
# layers) is searched as fine patches around the ends joined by a coarse grid, whose
# step is the smallest multiple of the fine step that keeps it under MULTIRES_COARSE_CELLS.
MULTIRES_AUTO_CELLS = 4_000_000
MULTIRES_COARSE_CELLS = 2_000_000
# half size of the fine patch around each end (mm)
MULTIRES_PATCH_MM = 2.0
# Off-grid escape channels (MCP_ISSUES #60): straight stubs out of a boxed pad, sampled
# every CHANNEL_DO mm across the pad and CHANNEL_DT mm along, up to CHANNEL_LEN mm long.
CHANNEL_DO = 0.002
CHANNEL_DT = 0.01
CHANNEL_LEN = 2.5
CHANNEL_HALF_WIDTH = 0.35
# a stub may also start up to this far beside the pad (a sideways jog off its edge)
CHANNEL_SIDE = 0.1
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
# "noNewUnconnected": keep unless an affected net loses a connection (a route to a point or a
# plane via cannot lower the open count; ripCrossed / unlockRadius must still not break one)
KEEP_MODES = ("fewerUnconnected", "shorter", "noNewUnconnected")
# from-alone targets: track sample spacing (mm)
TRACK_SAMPLE_MM = 0.5
# relaxed path (route_connection relaxed:true / relaxed_path): step cost multiplier added
# per cell inside another net's unlocked track/via (x the base step, on top of 1)
RELAXED_DEFAULT_COST = 20.0
# The exact check demands this much more than each rule (mm), so written copper is DRC-legal
# with margin after KiCad's nm rounding (MCP_ISSUES #57). 20 nm covers the rounding of
# written coordinates (<= 1 nm per end); 1 um rejected negotiated routes that sat exactly
# on the rule, which KiCad's own DRC accepts (MCP_ISSUES #110).
EXACT_MARGIN = 0.00002
# Designed spacings (a pair's P-to-N gap, a bus pitch: shapes with extra_clearance) are
# exact by construction and only need the rounding tolerance.
DESIGNED_TOL = 1e-4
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
    "ripCrossed",
    "stuck",
    "keep",
    "keepIf",
    "nearest",
    "diagnostics",
    "clearanceViolations",
    "drcCheck",
    "crossesBoards",
    "relaxed",
    "path",
    "audit",
    "engine",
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

    def __init__(self, board: Any = None, board_provider: Any = None, iface: Any = None) -> None:
        self._board = board
        self._board_provider = board_provider
        # the dispatcher (kicad_interface), for rerouteWith: 'freerouting' (checkpoints,
        # fanout_to_planes, autoroute); None outside the MCP session
        self._iface = iface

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
        """Anchor points (x, y, layer) and item ids of the copper connected to an endpoint.

        A point endpoint that lies on copper of the net gets the ids of that copper's island
        (so ``from`` alone never targets its own island, MCP_ISSUES #85/#119); its anchors
        are the point alone, or the point plus the island's anchors when ``ep["island"]``
        (``gap`` mode, nearest mode)."""
        if ep["kind"] == "point":
            lay = [ep["layer"]] if ep.get("layer") else list(layers)
            pts = [(ep["x"], ep["y"], L) for L in lay if L in layers]
            if "_seeds" not in ep:
                try:
                    ep["_seeds"] = point_seed_items(self.board, ctx, ep, net)
                except Exception:
                    logger.debug("point island lookup failed", exc_info=True)
                    ep["_seeds"] = []
            if not ep["_seeds"]:
                return pts, set()
            anchors, ids = self._items_group(ctx, ep["_seeds"], net, layers)
            for it in ep["_seeds"]:
                try:
                    ids.add(it.m_Uuid.AsString())
                except Exception:
                    pass
            return (pts + anchors if ep.get("island") else pts), ids
        pad = ep["pad"]
        if pad.GetNetname() != net:
            raise ValueError(f"{ep['label']} is on net '{pad.GetNetname()}', not '{net}'")
        return self._items_group(ctx, [pad], net, layers)

    def _items_group(
        self, ctx: Dict[str, Any], seeds: Sequence[Any], net: str, layers: Sequence[str]
    ) -> Tuple[List[Tuple[float, float, str]], Set[str]]:
        """Anchors and ids of ``seeds`` and every item KiCad sees connected to them (zones
        give ids only)."""
        items = list(seeds)
        for seed in seeds:
            try:
                items += list(self.board.GetConnectivity().GetConnectedItems(seed))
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

    def _outline_index(self, ctx: Optional[Dict[str, Any]] = None):
        """Board outlines for cross-board checks (cached in ``ctx``; utils.board_outlines)."""
        from utils.board_outlines import OutlineIndex

        if ctx is not None and ctx.get("_outlineIndex") is not None:
            return ctx["_outlineIndex"]
        try:
            import pcbnew

            index = OutlineIndex.for_board(self.board, pcbnew)
        except Exception:
            index = OutlineIndex([])
        if ctx is not None:
            ctx["_outlineIndex"] = index
        return index

    def _cluster_outlines(self, clusters: Sequence[Sequence[Any]], index) -> List[Optional[int]]:
        """The board outline of each pad cluster (None when no pad of it lies in one)."""
        from utils.board_outlines import pad_outline

        out: List[Optional[int]] = []
        for members in clusters:
            oid = None
            for q in members:
                oid = pad_outline(q, index)
                if oid is not None:
                    break
            out.append(oid)
        return out

    def _missing_connection(
        self,
        net: str,
        prefer: Optional[str] = None,
        ctx: Optional[Dict[str, Any]] = None,
        info: Optional[Dict[str, Any]] = None,
    ) -> Optional[Tuple[Any, Any, float]]:
        """A pair of pads of ``net`` that KiCad does not see as connected.

        ``prefer``: "easiest" (default) = the closest pair; "hardest" = the
        pad with the most other-net copper within 1 mm, paired with its
        closest pad in another cluster; "REF.PAD" = that pad, paired the same
        way.

        Pairs whose pads lie in different board outlines (a cable net on a panel,
        MCP_ISSUES #70) are never chosen: a cable joins them, not copper. ``info`` gets
        ``crossesBoards`` ({count, outlines, example}) when such gaps remain.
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
        index = self._outline_index(ctx)
        oids: List[Optional[int]] = (
            self._cluster_outlines(clusters, index) if index.multi else [None] * len(clusters)
        )

        def same_board(c1: int, c2: int) -> bool:
            return oids[c1] is None or oids[c2] is None or oids[c1] == oids[c2]

        known = sorted({o for o in oids if o is not None})
        if len(known) >= 2 and info is not None:
            example = None
            for a in range(len(clusters)):
                for b in range(a + 1, len(clusters)):
                    if same_board(a, b):
                        continue
                    for p in clusters[a]:
                        pp = p.GetPosition()
                        for q in clusters[b]:
                            qp = q.GetPosition()
                            d = math.hypot(pp.x - qp.x, pp.y - qp.y) / cg.NM
                            if example is None or d < example[2]:
                                example = (p, q, d)
            info["crossesBoards"] = {
                "count": len(known) - 1,
                "outlines": {str(o): sum(1 for x in oids if x == o) for o in known},
                "example": (
                    f"{_pad_label(example[0])} - {_pad_label(example[1])}" if example else None
                ),
                "note": "pads in different board outlines: open by design (a cable joins them)",
            }

        def closest_to(p: Any, cid: int):
            pp = p.GetPosition()
            best = None
            for c2, members in enumerate(clusters):
                if c2 == cid or not same_board(cid, c2):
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
            index_all = ctx.get("_allIndex")
            if index_all is None:
                index_all = cg.SpatialIndex(ctx["shapes"])
                ctx["_allIndex"] = index_all
            scored = []
            for cid, members in enumerate(clusters):
                for p in members:
                    x, y = cg.mm(p.GetPosition().x), cg.mm(p.GetPosition().y)
                    crowd = sum(
                        1
                        for s in index_all.query(x - 1, y - 1, x + 1, y + 1)
                        if s.net != net and s.distance(x, y) < 1.0
                    )
                    scored.append((crowd, cid, p))
            scored.sort(key=lambda t: (-t[0], _pad_label(t[2])))
            for _crowd, cid, p in scored:
                pick = closest_to(p, cid)
                if pick is not None:
                    return pick
            return None
        if explicit:
            for cid, members in enumerate(clusters):
                for p in members:
                    if _pad_label(p) == prefer:
                        return closest_to(p, cid)
        best = None
        for a in range(len(clusters)):
            for b in range(a + 1, len(clusters)):
                if not same_board(a, b):
                    continue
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

    def _real_unconnected(
        self, nets: Sequence[str], ctx: Optional[Dict[str, Any]] = None
    ) -> Dict[str, Any]:
        """Missing connections of ``nets`` within each board outline (cluster count - 1 per
        outline), and the gaps between outlines left open by design (MCP_ISSUES #70)."""
        index = self._outline_index(ctx)
        by_net: Dict[str, int] = {}
        cross = 0
        for n in nets:
            _, clusters = self._pad_clusters(n)
            if len(clusters) < 2:
                continue
            oids = self._cluster_outlines(clusters, index) if index.multi else [None]
            known = {o for o in oids if o is not None}
            gaps = max(0, len(known) - 1)
            cross += gaps
            left = len(clusters) - 1 - gaps
            if left > 0:
                by_net[n] = left
        return {
            "realOpens": sum(by_net.values()),
            "crossesBoards": cross,
            "byNet": dict(sorted(by_net.items(), key=lambda kv: (-kv[1], kv[0]))[:10]),
        }

    def _post_route_audit(self, nets: Sequence[str], full: bool = False) -> Dict[str, Any]:
        """Compact quality audit of ``nets`` after routing (spec 2.8; utils.route_audit):
        underWidth (power copper below class width), viaInPad, trackPerLayer. With ``full``
        False only the notable parts are kept ({} when nothing is notable)."""
        from utils import route_audit

        try:
            a = route_audit.audit(self.board, nets=list(nets), detail="summary", limit=3)
        except Exception as exc:
            logger.debug("post-route audit failed", exc_info=True)
            return {"error": f"{type(exc).__name__}: {exc}"} if full else {}
        vip = a.get("viaInPad") or {}
        out: Dict[str, Any] = {}
        if full or (a["underWidth"] or {}).get("mm"):
            out["underWidth"] = a["underWidth"]
        if full or vip.get("count"):
            keys = ("count", "drillInside", "first") if full else ("count", "drillInside")
            out["viaInPad"] = {k: vip[k] for k in keys if k in vip}
        if full:
            out["trackPerLayer"] = a["trackPerLayer"]
        return out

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
        lindex = {L: k for k, L in enumerate(layers)}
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
        # multi-resolution (MCP_ISSUES #60): fine patches at the ends, a coarse grid between,
        # when the single fine grid would be too large (or multiRes: true)
        mr = opts.get("multiRes", "auto")
        big = nl * nx * ny > MULTIRES_AUTO_CELLS
        if goal_fn is None and (mr is True or (mr == "auto" and big)):
            mplan, mstats = self._plan_multires(
                ctx, net, src, dst, opts, extra, (x0, y0, nx, ny), whole_board, cost_fn
            )
            if (
                mplan is not None
                or mr is True
                or mstats.get("timedOut")
                or nl * nx * ny > MAX_GRID_CELLS
            ):
                return mplan, mstats
        if nl * nx * ny > MAX_GRID_CELLS:
            return None, {
                "reason": (
                    f"search grid too large ({nx} x {ny} x {nl} cells); "
                    "use a larger gridStep or a smaller searchMargin"
                ),
                "grid": [nx, ny, nl],
                "gridStep": res,
            }
        raster = self._raster(ctx, net, opts, extra, (x0, y0, nx, ny), cache)
        if raster[0] is None:
            return None, raster[3]
        trk, via, soft = raster[0], raster[1], raster[2]
        relaxed = opts.get("relaxed")
        escapes: Dict[Tuple[float, float, str], List[Tuple[float, float, str]]] = {}
        if opts.get("_channel"):
            # off-grid escape channels at boxed pad ends (MCP_ISSUES #60)
            src, dst, escapes = self._inject_channels(
                ctx, net, opts, extra, trk, (x0, y0, res), src, dst
            )
        t_raster = time.time() - t0

        def cell(x: float, y: float) -> Optional[Tuple[int, int]]:
            # the outer ring is the blocked window border: an anchor rounded onto it (copper
            # right at the window edge, MCP_ISSUES #25) would let the search step off the
            # grid (IndexError on the last row), so it is treated as outside the window
            i, j = int(round((x - x0) / res)), int(round((y - y0) / res))
            if 0 < i < nx - 1 and 0 < j < ny - 1:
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
        hmap = octile_map(nx, ny, goal_cells)
        min_cost = min(opts["layerCost"].values()) if opts.get("layerCost") else 1.0
        h = hmap.ravel() * min_cost
        for k in range(nl):
            trk[k] |= border
        via |= border
        border_b = border.ravel().tobytes()
        blocked = trk.reshape(-1).tobytes()  # index k * n_cells + idx
        vblocked = via.ravel().tobytes()
        soft_mask = None
        pen = None
        if cost_fn is not None:
            pen = cost_fn(x0, y0, nx, ny, res)
            if pen is not None:
                pen = np.asarray(pen, dtype=np.float64).reshape(-1)
        if soft is not None and soft.any():
            extra_pen = float(relaxed) * soft.reshape(-1).astype(np.float64)
            pen = extra_pen if pen is None else pen + extra_pen
        if pen is not None:
            soft_mask = pen > 0
        lcost = [opts.get("layerCost", {}).get(L, 1.0) for L in layers]
        max_exp = int(opts.get("maxExpansions", MAX_EXPANSIONS))
        t1 = time.time()
        found = grid_search(
            blocked,
            vblocked,
            border_b,
            h,
            pen,
            [(k * n_cells + i * ny + j, 0.0) for i, j, k in starts],
            goal_set,
            nl,
            nx,
            ny,
            lcost,
            opts["viaCost"] / res,
            float(opts.get("heuristicWeight", 1.25)),
            max_exp,
            deadline,
        )
        goal_state, came, closed = found["goal"], found["came"], found["closed"]
        expanded, touched_edge = found["expanded"], found["touchedEdge"]
        timed_out = found["timedOut"]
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
        pts = _splice_escapes(pts, escapes, stats)
        plan = _simplify(pts, opts["width"])
        stats["end"] = [round(ex, 4), round(ey, 4), layers[k1]]
        if end_via:
            plan.vias.append((ex, ey))
            stats["planeVia"] = [round(ex, 4), round(ey, 4)]
        if neck:
            _apply_neck(plan, neck)
        return plan, stats

    # ------------------------------------------------------ off-grid escape channels
    def _inject_channels(
        self,
        ctx: Dict[str, Any],
        net: str,
        opts: Dict[str, Any],
        extra: Sequence[cg.Shape],
        trk: Any,
        grid: Tuple[float, float, float],
        src: List[Tuple[float, float, str]],
        dst: List[Tuple[float, float, str]],
    ):
        """Add off-grid escape stubs of the boxed pad ends in ``opts["_channel"]`` as extra
        start/goal anchors (MCP_ISSUES #60).

        A fine-pitch pad whose only exit is a DRC-legal channel narrower than the grid (or
        off its lines) has no free grid cell next to it. For each direction out of the pad
        the stub is snapped to the exact centreline of the free channel (exact geometry,
        not the grid: ``_channel_stubs``), run straight until the nearest grid point is free
        in ``trk`` and the jog to it is legal, and that grid point becomes an anchor.
        Returns (src, dst, {anchor: [pad point, stub end, anchor]}); ``_splice_escapes``
        puts the stub into the found path.
        """
        x0, y0, res = grid
        out_src, out_dst = list(src), list(dst)
        escapes: Dict[Tuple[float, float, str], List[Tuple[float, float, str]]] = {}
        lindex = {L: k for k, L in enumerate(opts["layers"])}
        nx, ny = trk.shape[1], trk.shape[2]
        for side, shapes in opts.get("_channel") or []:
            for pad_shape in shapes:
                for L in sorted(pad_shape.layers):
                    k = lindex.get(L)
                    if k is None:
                        continue
                    for starts, walk, jog_ok in _channel_stubs(ctx, net, opts, extra, pad_shape, L):
                        # walk out along the stub through the blocked (narrow) stretch to the
                        # first free grid point beyond it with a legal jog
                        seen_block = False
                        for px, py in walk:
                            i, j = int(round((px - x0) / res)), int(round((py - y0) / res))
                            if not (0 < i < nx - 1 and 0 < j < ny - 1):
                                break
                            if trk[k, i, j]:
                                seen_block = True
                                continue
                            if not seen_block:
                                continue
                            gx, gy = round(x0 + i * res, 4), round(y0 + j * res, 4)
                            if not jog_ok((px, py), (gx, gy)):
                                continue
                            key = (gx, gy, L)
                            if key not in escapes:
                                escapes[key] = [
                                    (round(q[0], 4), round(q[1], 4), L) for q in starts
                                ] + [(round(px, 4), round(py, 4), L), key]
                                (out_src if side == "src" else out_dst).append(key)
                            break
        return out_src, out_dst, escapes

    # ------------------------------------------------------------- multi-resolution
    def _plan_multires(
        self,
        ctx: Dict[str, Any],
        net: str,
        src: List[Tuple[float, float, str]],
        dst: List[Tuple[float, float, str]],
        opts: Dict[str, Any],
        extra: Sequence[cg.Shape],
        grid: Tuple[float, float, int, int],
        whole_board: bool,
        cost_fn: Any = None,
    ) -> Tuple[Optional[_Plan], Dict[str, Any]]:
        """Multi-resolution A* (MCP_ISSUES #60): fine near the ends, coarse in between.

        Each end gets a fine patch (``gridStep``, MULTIRES_PATCH_MM around its anchors) that
        is flooded from its anchors. The patch cells that are also points of the coarse grid
        (a whole multiple of the fine step, absolutely aligned, so they coincide) are its
        portals. A coarse A* runs from the start portals (seeded with their fine cost) to the
        goal portals; the path is fine escape + coarse middle + fine escape, simplified and
        exactly checked by the caller like any plan. Memory and time are bounded by the
        coarse grid and the patches instead of the full fine grid (6721 x 9433 cells at
        0.025 mm over a 168 x 236 mm board).
        """
        t0 = time.time()
        f = float(opts["gridStep"])
        layers: List[str] = opts["layers"]
        nl = len(layers)
        x0, y0, nx, ny = grid
        if not src or not dst:
            return None, {"reason": "an endpoint lies outside the search window"}
        kf = 2
        while nl * math.ceil(nx / kf) * math.ceil(ny / kf) > MULTIRES_COARSE_CELLS:
            kf += 1
        c = f * kf
        base: Dict[str, Any] = {
            "multiRes": {"fineStep": f, "coarseStep": round(c, 6)},
            "gridStep": f,
        }
        patches = []
        for side, pts, other in (("src", src, dst), ("dst", dst, src)):
            patch = self._multires_patch(ctx, net, opts, extra, side, pts, other, f, kf, cost_fn)
            if patch.get("timedOut"):
                return None, dict(base, reason=patch["reason"], timedOut=True)
            if not patch.get("portals"):
                st = dict(base, reason=patch.get("reason") or "no exit from the end patch")
                st["enclosed"] = side == "src" and not whole_board
                return None, st
            patches.append(patch)
        pa, pb = patches
        # coarse grid aligned to absolute multiples of c (so its points are fine points)
        cx0 = math.floor(round(x0 / c, 9)) * c
        cy0 = math.floor(round(y0 / c, 9)) * c
        cnx = int(math.ceil((x0 + (nx - 1) * f - cx0) / c)) + 1
        cny = int(math.ceil((y0 + (ny - 1) * f - cy0) / c)) + 1
        co = dict(opts, gridStep=c)
        co.pop("_channel", None)
        raster = self._raster(ctx, net, co, extra, (cx0, cy0, cnx, cny), None)
        if raster[0] is None:
            return None, dict(base, **raster[3])
        trk, via, soft = raster[0], raster[1], raster[2]
        border = np.zeros((cnx, cny), dtype=bool)
        border[0, :] = border[-1, :] = border[:, 0] = border[:, -1] = True
        n_cells = cnx * cny

        def coarse_state(x: float, y: float, k: int) -> Optional[int]:
            i, j = int(round((x - cx0) / c)), int(round((y - cy0) / c))
            if 0 < i < cnx - 1 and 0 < j < cny - 1:
                return k * n_cells + i * cny + j
            return None

        # a portal was reached at fine resolution: its coarse cell is enterable
        starts: Dict[int, Tuple[float, int]] = {}
        for (x, y, k), (g, fs) in pa["portals"].items():
            cs = coarse_state(x, y, k)
            if cs is not None and (cs not in starts or g < starts[cs][0]):
                starts[cs] = (g, fs)
        goals: Dict[int, int] = {}
        for (x, y, k), (_g, fs) in pb["portals"].items():
            cs = coarse_state(x, y, k)
            if cs is not None:
                goals[cs] = fs
        if not starts or not goals:
            return None, dict(base, reason="the end patches have no exit on the coarse grid")
        flat = trk.reshape(-1)
        for cs in list(starts) + list(goals):
            flat[cs] = False
        for k in range(nl):
            trk[k] |= border
        via |= border
        # heuristic: octile distance (coarse cells) to the nearest goal portals (subsampled)
        gl = sorted({((s_ % n_cells) // cny, (s_ % n_cells) % cny) for s_ in goals})
        if len(gl) > 64:
            ax = float(np.mean([(s_ % n_cells) // cny for s_ in starts]))
            ay = float(np.mean([(s_ % n_cells) % cny for s_ in starts]))
            gl.sort(key=lambda q: (q[0] - ax) ** 2 + (q[1] - ay) ** 2)
            gl = gl[:64]
        hmap = octile_map(cnx, cny, gl)
        min_cost = min(opts["layerCost"].values()) if opts.get("layerCost") else 1.0
        pen = _pen_grid(cost_fn, soft, opts, (cx0, cy0, cnx, cny, c))
        blocked = trk.reshape(-1).tobytes()
        t1 = time.time()
        found = grid_search(
            blocked,
            via.ravel().tobytes(),
            border.ravel().tobytes(),
            hmap.ravel() * min_cost,
            pen,
            [(cs, g * f / c) for cs, (g, _fs) in starts.items()],
            set(goals),
            nl,
            cnx,
            cny,
            [opts.get("layerCost", {}).get(L, 1.0) for L in layers],
            opts["viaCost"] / c,
            float(opts.get("heuristicWeight", 1.25)),
            int(opts.get("maxExpansions", MAX_EXPANSIONS)),
            opts.get("deadline"),
        )
        stats: Dict[str, Any] = dict(base)
        stats["multiRes"] = dict(
            base["multiRes"],
            coarseGrid=[cnx, cny, nl],
            patches=[pa["grid"], pb["grid"]],
            portals=[len(pa["portals"]), len(pb["portals"])],
            cells=nl * n_cells + sum(g[0] * g[1] * g[2] for g in (pa["grid"], pb["grid"])),
            fineCells=nl * nx * ny,
        )
        stats["grid"] = [cnx, cny, nl]
        stats["expanded"] = found["expanded"] + pa["expanded"] + pb["expanded"]
        stats["search"] = round(time.time() - t1, 3)
        stats["raster"] = round(t1 - t0, 3)
        if found["goal"] is None:
            if found["timedOut"]:
                stats["timedOut"] = True
                stats["reason"] = "time limit reached (maxSeconds) during the coarse search"
            elif found["limitHit"]:
                stats["reason"] = "search limit reached"
            else:
                stats["reason"] = "no free path in the coarse grid between the end patches"
            stats["enclosed"] = False
            return None, stats
        came = found["came"]
        seq = [found["goal"]]
        while seq[-1] in came:
            seq.append(came[seq[-1]])
        seq.reverse()
        mid = _cells_to_points(seq, n_cells, cny, cx0, cy0, c, layers, blocked, pen)
        first = _patch_path(pa, starts[seq[0]][1])
        last = _patch_path(pb, goals[seq[-1]])
        last.reverse()
        path: List[Tuple[float, float, str]] = []
        for p_ in first + mid[1:] + last[1:]:
            if not path or path[-1] != p_:
                path.append(p_)
        if len(path) == 1:
            path.append(path[0])
        escapes = dict(pa["escapes"])
        escapes.update(pb["escapes"])
        path = _splice_escapes(path, escapes, stats)
        plan = _simplify(path, opts["width"])
        stats["end"] = [round(path[-1][0], 4), round(path[-1][1], 4), path[-1][2]]
        if opts.get("neck"):
            _apply_neck(plan, opts["neck"])
        return plan, stats

    def _multires_patch(
        self,
        ctx: Dict[str, Any],
        net: str,
        opts: Dict[str, Any],
        extra: Sequence[cg.Shape],
        side: str,
        pts: List[Tuple[float, float, str]],
        other: List[Tuple[float, float, str]],
        f: float,
        kf: int,
        cost_fn: Any,
    ) -> Dict[str, Any]:
        """Flood one end's fine patch from its anchors. The reachable coarse-lattice cells are
        its portals ``{(x, y, layer index): (cost in fine cells, fine state)}``."""
        layers: List[str] = opts["layers"]
        nl = len(layers)
        lindex = {L: k for k, L in enumerate(layers)}
        r = max(MULTIRES_PATCH_MM, 3 * f * kf)
        ox = float(np.mean([p[0] for p in other]))
        oy = float(np.mean([p[1] for p in other]))
        near = min(pts, key=lambda p: (p[0] - ox) ** 2 + (p[1] - oy) ** 2)
        # around the end's anchor nearest the other end (a long connected copper tree would
        # make a patch as large as the fine grid); the anchors inside it start the flood
        box = (near[0] - r, near[1] - r, near[0] + r, near[1] + r)
        px0 = math.floor(round(box[0] / f, 9)) * f
        py0 = math.floor(round(box[1] / f, 9)) * f
        pnx = int(math.ceil((box[2] - px0) / f)) + 1
        pny = int(math.ceil((box[3] - py0) / f)) + 1
        raster = self._raster(ctx, net, opts, extra, (px0, py0, pnx, pny), None)
        if raster[0] is None:
            return dict(raster[3])
        trk, via, soft = raster[0], raster[1], raster[2]
        anchors = [p for p in pts if box[0] <= p[0] <= box[2] and box[1] <= p[1] <= box[3]]
        escapes: Dict[Tuple[float, float, str], List[Tuple[float, float, str]]] = {}
        chan = [("src", shp) for sd, shp in opts.get("_channel") or [] if sd == side]
        if chan:
            anchors, _none, escapes = self._inject_channels(
                ctx, net, dict(opts, _channel=chan), extra, trk, (px0, py0, f), anchors, []
            )
        n_cells = pnx * pny
        border = np.zeros((pnx, pny), dtype=bool)
        border[0, :] = border[-1, :] = border[:, 0] = border[:, -1] = True
        starts: Dict[int, Tuple[float, float]] = {}
        for x, y, L in anchors:
            k = lindex.get(L)
            i, j = int(round((x - px0) / f)), int(round((y - py0) / f))
            if k is None or not (0 < i < pnx - 1 and 0 < j < pny - 1):
                continue
            trk[k, i, j] = False
            starts[k * n_cells + i * pny + j] = (x, y)
        for k in range(nl):
            trk[k] |= border
        via |= border
        if not starts:
            return {"reason": "no anchor of the end inside its patch", "portals": {}}
        pen = _pen_grid(cost_fn, soft, opts, (px0, py0, pnx, pny, f))
        blocked = trk.reshape(-1).tobytes()
        found = grid_search(
            blocked,
            via.ravel().tobytes(),
            border.ravel().tobytes(),
            None,
            pen,
            [(st, 0.0) for st in starts],
            set(),
            nl,
            pnx,
            pny,
            [opts.get("layerCost", {}).get(L, 1.0) for L in layers],
            opts["viaCost"] / f,
            1.0,
            nl * n_cells + 1,
            opts.get("deadline"),
        )
        if found["timedOut"]:
            return {"reason": "time limit reached (maxSeconds) in an end patch", "timedOut": True}
        best = found["best"]
        # coarse lattice points inside the patch: absolute multiples of kf fine steps
        bi = (-int(round(px0 / f))) % kf
        bj = (-int(round(py0 / f))) % kf
        inf = float("inf")
        portals: Dict[Tuple[float, float, int], Tuple[float, int]] = {}
        for k in range(nl):
            for i in range(bi or kf, pnx - 1, kf):
                for j in range(bj or kf, pny - 1, kf):
                    st = k * n_cells + i * pny + j
                    g = best[st]
                    if g < inf:
                        portals[(px0 + i * f, py0 + j * f, k)] = (g, st)
        return {
            "portals": portals,
            "came": found["came"],
            "starts": starts,
            "grid": [pnx, pny, nl],
            "origin": (px0, py0, f, n_cells, pny),
            "layers": layers,
            "blocked": blocked,
            "pen": pen,
            "expanded": found["expanded"],
            "escapes": escapes,
        }

    def _raster(
        self,
        ctx: Dict[str, Any],
        net: str,
        opts: Dict[str, Any],
        extra: Sequence[cg.Shape],
        grid: Tuple[float, float, int, int],
        cache: Optional[Dict[Any, Any]] = None,
    ) -> Tuple[Any, Any, Any, Dict[str, Any]]:
        """Obstacle rasters of ``_plan`` on the grid ``(x0, y0, nx, ny)`` at ``opts["gridStep"]``:
        ``(trk (layers, nx, ny) bool, via (nx, ny) bool, soft (layers, nx, ny) bool or None,
        stats)``; ``(None, None, None, stats)`` when ``opts["deadline"]`` passed. ``trk`` marks
        the cells where a track centre may not go, ``via`` where a via centre may not go,
        ``soft`` (relaxed paths only) the cells inside other nets' unlocked copper."""
        x0, y0, nx, ny = grid
        res = float(opts["gridStep"])
        layers: List[str] = opts["layers"]
        nl = len(layers)
        hw = opts["width"] / 2
        vr = opts["viaSize"] / 2
        rules: cg.Rules = ctx["rules"]
        margin = 0.15 * res + 0.002
        deadline = opts.get("deadline")
        neck = opts.get("neck")
        x1, y1 = x0 + (nx - 1) * res, y0 + (ny - 1) * res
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
                opts.get("relaxed"),
            )
        relaxed = opts.get("relaxed")
        # relaxed path: other nets' unlocked tracks/vias cost instead of blocking (soft)
        soft = np.zeros((nl, nx, ny), dtype=bool) if relaxed else None
        cached = cache.get(key) if key is not None else None
        if cached is not None:
            trk, via = cached[0].copy(), cached[1].copy()
            if soft is not None and len(cached) > 2 and cached[2] is not None:
                soft = cached[2].copy()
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
            hole_clr = max(rules.hole_clearance, clr_override or 0.0)
            for n_done, s in enumerate(obstacles):
                if deadline and (n_done & 255) == 0 and time.time() > deadline:
                    return (
                        None,
                        None,
                        None,
                        {
                            "reason": "time limit reached (maxSeconds) while building the grid",
                            "timedOut": True,
                            "grid": [nx, ny, nl],
                            "gridStep": res,
                        },
                    )
                bx0, by0, bx1, by1 = s.bbox
                if bx1 < x0 - 2 or bx0 > x1 + 2 or by1 < y0 - 2 or by0 > y1 + 2:
                    continue
                if soft is not None and _is_soft(s, net):
                    clr = clr_override if clr_override is not None else rules.clearance(net, s.net)
                    r_soft = clr + max(hw, vr) + margin
                    mark_multi(s, [(soft[k], r_soft) for k in range(nl) if layers[k] in s.layers])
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
                    else:
                        # the new via's own drill keeps the hole clearance from other-net
                        # copper too (MCP_ISSUES #57: a 0.5/0.25 via with a 0.12 mm class
                        # clearance sat 0.245 mm from a track against a 0.25 mm rule)
                        r_via = max(r_via, hole_clr + r_drill)
                    targets.append((via, r_via + margin))
                if targets:
                    mark_multi(s, targets)
            # drills of vias and plated pads: hole clearance (other nets), hole to hole (all)
            for dr in _drills(ctx, extra):
                bx0, by0, bx1, by1 = dr.bbox
                if bx1 < x0 - 2 or bx0 > x1 + 2 or by1 < y0 - 2 or by0 > y1 + 2:
                    continue
                if soft is not None and _is_soft(dr, net):
                    r_soft = max(hole_clr + max(hw, vr), h2h + r_drill) + margin
                    mark_multi(dr, [(soft[k], r_soft) for k in range(nl)])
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
                cache[key] = (trk.copy(), via.copy(), None if soft is None else soft.copy())
        return trk, via, soft, {}

    def _own_clearances(self, ctx: Dict[str, Any]):
        """``own(shape, layer) -> mm``: a pad's own clearance from KiCad's rule engine (local
        pad/footprint overrides), looked up lazily by the shape's ``REF.PAD`` (cached)."""
        from utils.clearance_model import own_clearance_mm

        cache = ctx.setdefault("_ownClearance", {})
        cu_ids = ctx.get("cu_ids") or {}
        board = self.board

        def own(s: cg.Shape, layer: Optional[str]) -> float:
            if s.role != "pad" or not s.ref:
                return 0.0
            key = (s.ref, layer)
            if key not in cache:
                val = 0.0
                try:
                    ref, _, num = s.ref.rpartition(".")
                    fp = board.FindFootprintByReference(ref)
                    lids = [cu_ids[layer]] if layer in cu_ids else [cu_ids[L] for L in s.layers]
                    for pad in fp.Pads() if fp is not None else []:
                        if pad.GetNumber() == num:
                            val = max([val] + [own_clearance_mm(pad, lid) for lid in lids])
                except Exception:
                    val = 0.0
                cache[key] = val
            return cache[key]

        return own

    def _final_check(
        self,
        ctx: Dict[str, Any],
        net: str,
        items: Sequence[Any],
        opts: Dict[str, Any],
        extra: Sequence[cg.Shape] = (),
        neck_clearance: Optional[float] = None,
    ) -> List[Dict[str, Any]]:
        """The exact check of copper as written (nm coordinates read back from the board
        items of ``net``) with the project's ``.kicad_dru`` clearance rules and the pads'
        own clearances (MCP_ISSUES #57), against the other-net copper of ``ctx``/``extra``.
        Returns violations (empty = DRC-legal)."""
        from utils.clearance_model import ClearanceModel

        model = ctx.get("_clearanceModel")
        if model is None:
            try:
                model = ClearanceModel.for_board(self.board, ctx["rules"])
            except Exception:
                model = None
            ctx["_clearanceModel"] = model
        plan = _Plan()
        via_size, via_drill = opts["viaSize"], opts["viaDrill"]
        widths = []
        for it in items:
            try:
                if it.GetNetname() != net:
                    continue
                if it.GetClass() == "PCB_VIA":
                    p = it.GetPosition()
                    plan.vias.append((cg.mm(p.x), cg.mm(p.y)))
                    try:
                        via_size = cg.mm(it.GetWidth(ctx["pcbnew"].F_Cu))
                    except TypeError:
                        via_size = cg.mm(it.GetWidth())
                    via_drill = cg.mm(it.GetDrillValue())
                else:
                    a, b = it.GetStart(), it.GetEnd()
                    w = cg.mm(it.GetWidth())
                    widths.append(w)
                    plan.tracks.append(
                        (
                            self.board.GetLayerName(it.GetLayer()),
                            (cg.mm(a.x), cg.mm(a.y)),
                            (cg.mm(b.x), cg.mm(b.y)),
                            w,
                        )
                    )
            except Exception:
                continue
        if not plan.tracks and not plan.vias:
            return []
        full = max(widths) if widths else opts["width"]
        if neck_clearance is not None:
            plan.neck_tracks = {i for i, t in enumerate(plan.tracks) if t[3] < full - 1e-6}
            plan.neck_clearance = neck_clearance
        o = dict(opts, viaSize=via_size, viaDrill=via_drill, width=full)
        o.pop("relaxed", None)
        return self._check(ctx, net, plan, o, extra, model=model, tol=DESIGNED_TOL)

    def _check(
        self,
        ctx: Dict[str, Any],
        net: str,
        plan: _Plan,
        opts: Dict[str, Any],
        extra: Sequence[cg.Shape] = (),
        model: Any = None,
        tol: float = DESIGNED_TOL,
    ) -> List[Dict[str, Any]]:
        """Exact clearance check of a planned path; returns violations.

        ``model`` (``utils.clearance_model.ClearanceModel``) raises each copper pair's
        clearance to what the project's ``.kicad_dru`` rules and the pads' own (local)
        clearances require: the final check of written copper (MCP_ISSUES #57). ``tol``:
        how far a gap may fall short of its rule (negative = it must clear it by that much;
        by default DESIGNED_TOL: a gap exactly on the rule passes, as in KiCad's DRC, whose
        epsilon is 0.5 um; MCP_ISSUES #110)."""
        rules: cg.Rules = ctx["rules"]
        hw, vr = opts["width"] / 2, opts["viaSize"] / 2
        clr_override = opts.get("clearance")
        relaxed = bool(opts.get("relaxed"))
        idx = cg.SpatialIndex(
            [
                s
                for s in ctx["shapes"]
                if (s.net != net or s.role == "hole") and not (relaxed and _is_soft(s, net))
            ]
            + list(ctx["keepouts"])
            + list(extra)
        )
        edges = cg.SpatialIndex(cg.outline_edges(ctx["outlines"]))
        drills = cg.SpatialIndex(
            [d for d in _drills(ctx, extra) if not (relaxed and _is_soft(d, net))]
        )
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
        own_of = self._own_clearances(ctx) if model is not None else None

        def need(s: cg.Shape, kind: str = "track", layer: Optional[str] = None) -> float:
            if s.role == "keepout":
                return 0.0
            if s.role == "hole":
                return max(rules.hole_clearance, clr_override or 0.0)
            if s.extra_clearance:
                return s.extra_clearance
            req = clr_override if clr_override is not None else rules.clearance(net, s.net)
            # an explicit clearance param is the caller's decision: taken as given
            if model is not None and clr_override is None and s.role in ("pad", "track", "via"):
                own = own_of(s, layer) if own_of is not None else 0.0
                req = max(req, model.pair(net, kind, s.net, s.role, layer, 0.0, own))
            return req

        neck_idx = getattr(plan, "neck_tracks", None) or set()
        neck_clr = getattr(plan, "neck_clearance", None)

        def need_track(ti: int, s: cg.Shape, layer: str) -> float:
            req = need(s, "track", layer)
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
                req = need_track(ti, s, layer)
                if gap < req - (DESIGNED_TOL if s.extra_clearance else tol):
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
                req = need(s, "via", None)
                if gap < req - (DESIGNED_TOL if s.extra_clearance else tol):
                    bad.append(_viol("via", None, (x, y), (x, y), s, gap, req))
                if s.role not in ("hole", "keepout") and r_drill > 0:
                    # the via's own drill to other-net copper: hole clearance
                    gap = s.distance(x, y) - r_drill
                    if gap < hole_clr - tol:
                        bad.append(_viol("viaHole", None, (x, y), (x, y), s, gap, hole_clr))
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
                if not other and math.hypot(d.geom[0] - x, d.geom[1] - y) < 1e-4:
                    continue  # the via's own drill (the copper is already on the board)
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
            "channelEscapes": bool(params.get("channelEscapes", True)),
            "escapeReachMm": float(params.get("escapeReachMm") or 0.0),
        }
        multi = params.get("multiRes", "auto")
        if multi not in (True, False, "auto"):
            raise ValueError("multiRes must be true, false or 'auto'")
        opts["multiRes"] = multi
        if opts["width"] <= 0 or opts["viaSize"] <= opts["viaDrill"]:
            raise ValueError("width must be > 0 and via size > via drill")
        # MCP_ISSUES #90: never plan a via below the board's minimum drill / via / annular
        size, drill, note = cg.clamp_via(ctx["rules"], opts["viaSize"], opts["viaDrill"])
        if note:
            opts["viaSize"], opts["viaDrill"] = size, drill
            opts["_viaNote"] = note
        if params.get("relaxed"):
            cost = params.get("otherNetCost")
            cost = RELAXED_DEFAULT_COST if cost is None else cost
            if isinstance(cost, bool) or not isinstance(cost, (int, float)) or cost <= 0:
                raise ValueError("otherNetCost must be a positive number")
            opts["relaxed"] = float(cost)
        return opts

    def _neck_spec(
        self, ctx: Dict[str, Any], net: str, params: Dict[str, Any], width: float
    ) -> Optional[Dict[str, Any]]:
        """The neck-down to use: the ``neckDown`` param, else the project's setting for the
        net's own class (``<project>.kicad_mcp.json``; with a composite of several classes
        the first one in KiCad's priority order that has a setting). Never another class's
        setting: a net of a class without one (e.g. USB90 while only Default has a neckDown)
        is not necked (MCP_ISSUES #57). None when off or not narrower."""
        spec = params.get("neckDown")
        source = "neckDown"
        if spec is False:
            return None
        if not isinstance(spec, dict):
            path = _board_path(self.board)
            spec = None
            if path:
                table = mcp_project_settings.neck_down(path)
                for cls in ctx["rules"].classes_of(net):
                    if isinstance(table.get(cls), dict):
                        spec = table[cls]
                        source = f"project neckDown for class {cls}"
                        break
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
        notes: List[str] = []
        if opts.get("_viaNote"):
            notes.append(opts.pop("_viaNote"))
        frm, to = params.get("from"), params.get("to")
        gap = params.get("gap")
        if gap is not None:
            # MCP_ISSUES #85: a why_unconnected gap routes island to island
            if frm is not None or to is not None:
                raise ValueError("gap replaces from/to: give one or the other")
            frm, to = gap_endpoints(gap)
        direct = bool(params.get("direct", False))
        plane = to.get("plane") if isinstance(to, dict) else None
        if direct and (frm is None or to is None or plane is not None):
            raise ValueError("direct needs both ends (from and to, or gap), not a plane")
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
            info: Dict[str, Any] = {}
            pair = self._missing_connection(net, params.get("prefer"), ctx, info)
            if info.get("crossesBoards"):
                ctx["_crossesBoards"] = info["crossesBoards"]
            if pair is None:
                out_none: Dict[str, Any] = {
                    "success": True,
                    "alreadyConnected": True,
                    "message": f"{net} has no missing connection",
                    "net": net,
                }
                if info.get("crossesBoards"):
                    cb = info["crossesBoards"]
                    out_none["crossesBoards"] = cb
                    out_none["message"] = (
                        f"{net} has no missing connection within a board; {cb['count']} gap(s) "
                        "between board outlines are open by design (a cable joins them)"
                    )
                return out_none
            ep_a: Dict[str, Any] = {"kind": "pad", "pad": pair[0], "label": _pad_label(pair[0])}
            ep_b: Optional[Dict[str, Any]]
            ep_b = {"kind": "pad", "pad": pair[1], "label": _pad_label(pair[1])}
        else:
            ep_a = self._parse_endpoint(ctx, frm)
            ep_b = None if (plane is not None or nearest) else self._parse_endpoint(ctx, to)
            if gap is not None and ep_b is not None:
                ep_a["island"] = ep_b["island"] = True
                ep_a["label"] = f"gap {ep_a['label']}"
                ep_b["label"] = f"gap {ep_b['label']}"

        goal_fn = None
        a0 = _endpoint_xy(ep_a)
        labels: Dict[Tuple[float, float, str], str] = {}
        if nearest:
            ep_a["island"] = True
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
        if neck is not None:
            # only within withinMm of a pad of the net (MCP_ISSUES #57): the end pads, or
            # the net's pads near a point end (a track end far from any pad is not necked)
            eps = [ep_a] if (plane is not None or nearest) else [ep_a, ep_b]
            neck["points"] = _neck_points(ctx, net, eps, float(neck["withinMm"]))
            if not neck["points"]:
                neck = None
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
        tries: List[Tuple[float, Any, bool, bool]] = []
        neck_always = neck is not None and neck["mode"] == "always"
        if not neck_always:
            tries += [(st, window, False, False) for st in local_steps]
        if neck is not None:
            tries += [(st, window, True, False) for st in local_steps]
        # then off-grid escape channels out of the pad ends (MCP_ISSUES #60)
        channel_ends: List[Tuple[str, List[cg.Shape]]] = []
        if opts.get("channelEscapes", True):
            for side, ep in (("src", ep_a), ("dst", ep_b if goal_fn is None else None)):
                if ep and ep.get("kind") == "pad":
                    shapes = [
                        s
                        for s in ctx["shapes"]
                        if s.role == "pad" and s.net == net and s.ref == ep["label"]
                    ]
                    if shapes:
                        channel_ends.append((side, shapes))
        if channel_ends:
            tries.append((opts["gridStep"], window, neck_always, True))
            if neck is not None and not neck_always:
                tries.append((opts["gridStep"], window, True, True))
        if board_fallback:
            tries.append((opts["gridStep"], None, neck_always, bool(channel_ends)))
        attempts: List[Dict[str, Any]] = []
        plan = None
        used_neck = False
        cost_cache: Dict[Any, Any] = {}
        if direct:
            # MCP_ISSUES #89: a straight pad-to-pad link at any angle, exact check, no grid
            plan, st = direct_plan(self, ctx, net, src, dst, opts, extra)
            st["window"] = "direct"
            attempts.append(st)
            tries = []
        elif plane is not None and params.get("probe", True) is not False:
            # MCP_ISSUES #105: prove the start is not boxed in before the plane search spends
            # the time limit (the same check a pad-to-pad search gets from its local window)
            pr = start_probe(self, ctx, net, src, a0, opts, extra, channel_ends, alt_goal=goal_fn)
            if pr["boxed"]:
                st = dict(pr["stats"])
                st.update(window="probe", probe=pr["seconds"])
                st["reason"] = (
                    f"the start side is boxed in: no way {PROBE_RADIUS} mm out of "
                    f"{ep_a['label']} on {opts['layers']} (vias allowed)"
                )
                attempts.append(st)
                tries = []
        for step, win, with_neck, channel in tries:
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
            if channel:
                o["_channel"] = channel_ends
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
            if channel:
                st["channel"] = True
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
                b = diag.get("blockers") or {}
                locked = (b.get("nearStart") or {}).get("blockedByLocked") or b.get(
                    "blockedByLocked"
                )
                if locked:
                    # MCP_ISSUES #83: copper locked by an earlier tier walls the end; say so
                    diag["blockedByLocked"] = locked
                    notes.append(
                        f"{locked['items']} LOCKED item(s) of {', '.join(locked['nets'][:4])} "
                        "block the route: retry with unlockRadius (rips them within that many "
                        "mm, re-routes and re-locks them)"
                    )
            for a in attempts:
                a.pop("_frontier", None)
                a.pop("_foci", None)
            if direct:
                diag["direct"] = {k: last[k] for k in ("pairs", "tried", "violation") if k in last}
            if last.get("probe") is not None:
                diag["probeSeconds"] = last["probe"]
                diag["boxedEnd"] = "start"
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
        if opts.get("relaxed"):
            crossed = _crossings(ctx, net, plan, opts)
            out["relaxed"] = {
                "otherNetCost": opts["relaxed"],
                "crossedNets": crossed,
                "crossedItems": sum(len(v) for v in crossed.values()),
            }
        if violations:
            out["message"] = (
                "The grid path fails the exact clearance check; nothing was written. "
                "Try a smaller gridStep or a larger clearance margin."
            )
            out["clearanceViolations"] = violations[:10]
            return out
        if opts.get("relaxed"):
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
        seeds = [ep_a["pad"]] if ep_a["kind"] == "pad" else list(ep_a.get("_seeds") or [])
        for seed in seeds:
            try:
                if seed.GetClass() == "ZONE":
                    own_zones.add(seed.m_Uuid.AsString())
                    continue
                for it in board.GetConnectivity().GetConnectedItems(seed):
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
            corridors = escape_corridors(
                self.board, ctx, net, window, reach=float(opts.get("escapeReachMm") or 0.0)
            )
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
        """Route one connection of a net with the grid A* router (see module docstring).

        Wraps the routing with the stuck detector (failures per pin and session, wishlist
        "Workflow speed" #7) and the save hints of the dispatcher: ``_skipAutoSave`` when the
        board is unchanged, ``_noBackup`` for a kept keepIf write (MCP_ISSUES #99: the in-memory
        rollback is the checkpoint, no rotating file backup per attempt)."""
        res = self._route_connection(params)
        try:
            self._after_route(params, res)
        except Exception:  # bookkeeping must never break a reply
            logger.debug("route_connection bookkeeping failed", exc_info=True)
        return res

    def _after_route(self, params: Dict[str, Any], res: Dict[str, Any]) -> None:
        if not isinstance(res, dict):
            return
        if not res.get("written"):
            res["_skipAutoSave"] = True
        elif params.get("keepIf") or params.get("ripCrossed") or params.get("unlockRadius"):
            res["_noBackup"] = True
        if params.get("relaxed") or not self.board:
            return
        pins = [
            str(res.get(k))
            for k in ("from", "to")
            if isinstance(res.get(k), str) and _PIN_LABEL.match(str(res.get(k)))
        ]
        if not pins:
            return
        if res.get("success") or res.get("alreadyConnected"):
            clear_stuck(self.board, pins)
            return
        if str(res.get("message", "")).startswith("Invalid route_connection request"):
            return
        after = params.get("stuckAfter", 3)
        after = int(after) if isinstance(after, int) and not isinstance(after, bool) else 3
        stuck = record_failure(self.board, pins, res.get("diagnostics"), max(1, after))
        if stuck:
            res["stuck"] = stuck

    def _route_connection(self, params: Dict[str, Any]) -> Dict[str, Any]:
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
            ripup_r = _radius(params, "ripupRadius")
            unlock_r = _radius(params, "unlockRadius")
            rip_crossed = params.get("ripCrossed", False)
            if not isinstance(rip_crossed, bool):
                raise ValueError("ripCrossed must be true or false")
            prefer = params.get("prefer")
            if prefer is not None and not isinstance(prefer, str):
                raise ValueError('prefer must be "easiest", "hardest" or a pad like "U7.44"')
            keep_if = _keep_mode(params)
            if keep_if is None and (rip_crossed or unlock_r):
                # one transaction: the ripped nets and this one are measured before and after
                keep_if = "fewerUnconnected"
            reroute_with = params.get("rerouteWith", "astar")
            if reroute_with not in ("astar", "freerouting"):
                raise ValueError("rerouteWith must be 'astar' or 'freerouting'")
            if reroute_with == "freerouting" and not ripup_r:
                raise ValueError("rerouteWith: 'freerouting' needs ripupRadius")
            hints = params.get("rerouteLayers")
            if hints is not None and not (
                isinstance(hints, dict)
                and all(
                    isinstance(v, list) and v and all(isinstance(x, str) for x in v)
                    for v in hints.values()
                )
            ):
                raise ValueError(
                    'rerouteLayers must map net names to layer lists: {"VIN": ["B.Cu"]}'
                )
            unets = params.get("unlockNets")
            if unets is not None and not (
                isinstance(unets, list) and all(isinstance(x, str) for x in unets)
            ):
                raise ValueError("unlockNets must be a list of net names")
            to_plane = params.get("toPlane", "auto")
            if not (to_plane in ("auto", False, True) or isinstance(to_plane, str)):
                raise ValueError("toPlane must be 'auto', false or a layer name")
            if not isinstance(params.get("probe", True), bool):
                raise ValueError("probe must be true or false")
        except ValueError as exc:
            return _reply(_fail("Invalid route_connection request", str(exc)), params, t0)
        p = dict(params, _deadline=t0 + max_s)
        if unlock_r and not ripup_r:
            # unlockRadius alone also rips the unlocked copper within the same radius
            p["ripupRadius"] = unlock_r
            ripup_r = unlock_r
        dry = bool(params.get("dryRun", False))
        locked = bool(params.get("locked", False))
        plane_note = None
        try:
            before = self._net_metrics([net]) if keep_if else None
            ctx = self._context()
            p_plane = self._plane_default(ctx, net, params, to_plane)
            if p_plane is not None:
                # MCP_ISSUES #125: a pad of a plane net drops a via into its plane first
                out = self._route_one(ctx, net, dict(p, to=p_plane))
                diag = out.get("diagnostics") or {}
                if out.get("success") or out.get("alreadyConnected"):
                    p = dict(p, to=p_plane)
                    plane_note = f"{net} is a plane net: routed to its plane on {p_plane['plane']}"
                elif diag.get("boxedEnd") == "start" or time.time() > p["_deadline"]:
                    p = dict(p, to=p_plane)
                else:
                    plane_note = (
                        f"no via into the {net} plane on {p_plane['plane']} "
                        f"({out.get('errorDetails') or out.get('message')}); routed to the "
                        "nearest copper instead"
                    )
                    out = self._route_one(ctx, net, p)
            else:
                out = self._route_one(ctx, net, p)
        except ValueError as exc:
            return _reply(_fail("Invalid route_connection request", str(exc)), params, t0)
        except Exception as exc:
            logger.exception("route_connection failed")
            return _reply(
                _fail("route_connection failed", f"{type(exc).__name__}: {exc}"), params, t0
            )
        if plane_note:
            out.setdefault("notes", []).append(plane_note)
        if ctx.get("_crossesBoards") and "crossesBoards" not in out:
            out["crossesBoards"] = ctx["_crossesBoards"]
        if out.get("alreadyConnected"):
            return _reply(out, params, t0)
        if params.get("relaxed"):
            return _reply(_relaxed_reply(out), params, t0)
        affected = [net]
        rollback = None
        if not out.get("success"):
            wants_rip = bool(ripup_r or rip_crossed)
            if not (wants_rip and not out.get("refused") and not out.get("clearanceViolations")):
                return _reply(out, params, t0)
            if time.time() > p["_deadline"]:
                out["ripup"] = {"note": "no time left for the rip-up (maxSeconds)"}
                return _reply(out, params, t0)
            if reroute_with == "freerouting":
                from commands.astar_reroute import ripup_with_freerouting

                try:
                    out = ripup_with_freerouting(self, self._iface, net, p, out)
                except ValueError as exc:
                    return _reply(_fail("Invalid route_connection request", str(exc)), params, t0)
                except Exception as exc:
                    logger.exception("route_connection rerouteWith freerouting failed")
                    out["ripup"] = {"error": f"{type(exc).__name__}: {exc}"}
                return _reply(out, params, t0)
            try:
                if rip_crossed:
                    out = self._route_rip_crossed(ctx, net, p, out)
                else:
                    out = self._route_with_ripup(ctx, net, p, out)
            except Exception as exc:
                logger.exception("route_connection rip-up failed")
                out["ripup"] = {"error": f"{type(exc).__name__}: {exc}"}
                return _reply(out, params, t0)
            if not out.get("success"):
                return _reply(out, params, t0)
            # the rip-up wrote the route and the re-routes; undo with _rollback
            rollback = out.pop("_rollback")
            check_ctx, added = out.pop("_ctx", ctx), out.pop("_added", [])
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

                check_ctx = ctx
        if rollback is not None:
            # MCP_ISSUES #57: the copper as written, checked with the .kicad_dru rules and
            # the pads' own clearances; any violation reverts the whole write
            failed_check = self._verify_written(check_ctx, net, added, out)
            if failed_check:
                rollback()
                out["success"] = False
                out["written"] = False
                out["drcCheck"] = failed_check
                out["message"] = (
                    f"The route of {net} fails the exact check of the written copper with the "
                    "project's .kicad_dru rules; reverted, the board is unchanged"
                )
                v = failed_check["violations"][0]
                out["errorDetails"] = (
                    f"{v['item']} at {v['at']} vs {v['obstacle']}: gap {v['gapMm']} < "
                    f"{v['requiredMm']} mm"
                )
                return _reply(out, params, t0)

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
        corridors = out.pop("_corridors", None)
        if written and corridors and out.get("ripup"):
            out["ripup"]["corridors"] = rebuild_window_corridors(self.board, corridors)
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
        if written:
            # spec 2.8: power copper below class width / vias in pads of this net, reported
            # when there is any (audit: true always reports, with track per layer)
            audit = self._post_route_audit(affected, full=bool(params.get("audit")))
            if audit:
                out["audit"] = audit
        return _reply(out, params, t0)

    def _plane_default(
        self, ctx: Dict[str, Any], net: str, params: Dict[str, Any], to_plane: Any
    ) -> Optional[Dict[str, Any]]:
        """``{plane: layer}`` when ``from`` is a pad of a plane net (a zone on an inner layer)
        and nothing else was asked: such a pad gets a via into its plane, not a long track to
        the nearest copper (MCP_ISSUES #125). ``toPlane``: 'auto' (default), false, or a
        layer."""
        if to_plane is False or params.get("to") is not None or params.get("gap") is not None:
            return None
        frm = params.get("from")
        if not isinstance(frm, dict) or not (frm.get("ref") or frm.get("reference")):
            return None
        if params.get("relaxed") or params.get("direct"):
            return None
        if isinstance(to_plane, str) and to_plane != "auto":
            return {"plane": to_plane}
        layer = inner_plane_layer(self.board, ctx["pcbnew"], net)
        return {"plane": layer} if layer else None

    def _route_rip_crossed(
        self, ctx: Dict[str, Any], net: str, p: Dict[str, Any], failed: Dict[str, Any]
    ) -> Dict[str, Any]:
        """ripCrossed (wishlist "From BC Player v3"): a relaxed path, then rip exactly the
        unlocked other-net items it crosses, route this net, re-route the ripped nets; one
        transaction (the caller verifies, measures keepIf and rolls back)."""
        rel_p = dict(p, relaxed=True)
        rel_p.pop("ripupRadius", None)
        rel = self._route_one(ctx, net, rel_p)
        if not rel.get("success"):
            failed["ripCrossed"] = {
                "ripped": 0,
                "note": "no relaxed path either: "
                + str(rel.get("errorDetails") or rel.get("message") or "")[:200],
            }
            return failed
        crossed = (rel.get("relaxed") or {}).get("crossedNets") or {}
        protect = [str(x) for x in (p.get("ripupProtect") or [])]
        planes = set(plane_net_names(self.board, ctx["pcbnew"]))
        wanted: Set[str] = set()
        skipped: List[str] = []
        for n, uuids in crossed.items():
            if n in planes or any(n.startswith(x) for x in protect if x):
                skipped.append(n)
                continue
            wanted.update(uuids)
        items = [t for t in self.board.GetTracks() if t.m_Uuid.AsString() in wanted]
        if not items:
            failed["ripCrossed"] = {
                "ripped": 0,
                "crossedNets": sorted(crossed),
                "note": "the relaxed path crosses nothing that may be ripped"
                + (f" (protected / plane nets: {', '.join(skipped[:5])})" if skipped else ""),
            }
            return failed
        out = self._route_with_ripup(ctx, net, p, failed, items=items)
        info = out.get("ripup") or {}
        info["mode"] = "ripCrossed"
        if skipped:
            info["notRipped"] = skipped[:10]
        return out

    def _verify_written(
        self, ctx: Dict[str, Any], net: str, added: Sequence[Any], out: Dict[str, Any]
    ) -> Optional[Dict[str, Any]]:
        """``_final_check`` of every net among ``added`` (the routed net with its neck-down
        clearance); None when all are legal, else ``{violations (first 5), count, nets}``."""
        by_net: Dict[str, List[Any]] = {}
        for it in added:
            try:
                by_net.setdefault(it.GetNetname(), []).append(it)
            except Exception:
                continue
        plan = out.get("plan")
        bad: List[Dict[str, Any]] = []
        nets: List[str] = []
        for n, items in by_net.items():
            neck_clr = getattr(plan, "neck_clearance", None) if n == net else None
            try:
                v = self._final_check(ctx, n, items, out["_opts"], neck_clearance=neck_clr)
            except Exception:
                logger.debug("final check failed", exc_info=True)
                continue
            if v:
                nets.append(n)
                bad += v
        if not bad:
            return None
        return {"violations": bad[:5], "count": len(bad), "nets": nets}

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
        self,
        ctx: Dict[str, Any],
        net: str,
        p: Dict[str, Any],
        failed: Dict[str, Any],
        items: Optional[Sequence[Any]] = None,
    ) -> Dict[str, Any]:
        """Rip other-net copper, route, re-route the ripped nets.

        ``items`` given (ripCrossed): exactly those. Else ripupRadius: unlocked other-net
        copper within that many mm of the ends, plus LOCKED copper within ``unlockRadius``
        (or ripupRadius with ``ripupLocked``; MCP_ISSUES #83/#98) of the nets in
        ``unlockNets`` (default every net), never plane-net copper. Ripped nets are re-routed
        at their original width (then their narrowest), on ``rerouteLayers[net]`` when given
        (wishlist "Router speed plan" #9), and re-locked when they were locked."""
        import pcbnew

        board = self.board
        radius = float(p.get("ripupRadius") or 0.0)
        dry = bool(p.get("dryRun", False))
        locked = bool(p.get("locked", False))
        protect = [str(x) for x in (p.get("ripupProtect") or [])]
        ends = [failed["_a0"]] + ([failed["_b0"]] if failed.get("_b0") else [])
        unlock_r = float(p.get("unlockRadius") or 0.0)
        if p.get("ripupLocked") and not unlock_r:
            unlock_r = radius
        rip_locked = unlock_r > 0
        unlock_nets = set(p.get("unlockNets") or [])
        if items is None:
            items = items_near(board, ends, radius, net, protect)
            if rip_locked:
                # plane-net copper (GND drops) is never taken: those vias are the return path
                plane_nets = plane_net_names(board, pcbnew)
                have = {it.m_Uuid.AsString() for it in items}
                for it in items_near(
                    board, ends, unlock_r, net, protect, include_locked=True, skip_nets=plane_nets
                ):
                    try:
                        if not it.IsLocked() or it.m_Uuid.AsString() in have:
                            continue
                        if unlock_nets and it.GetNetname() not in unlock_nets:
                            continue
                    except Exception:
                        continue
                    items.append(it)
            box = window_box(ends, max(radius, unlock_r))
        else:
            items = list(items)
            box = None
        if not items:
            failed["ripup"] = {
                "radiusMm": radius,
                "ripped": 0,
                "note": "no "
                + ("" if rip_locked else "unlocked ")
                + "other-net copper within the radius",
            }
            if unlock_r:
                failed["ripup"]["unlockRadiusMm"] = unlock_r
            return failed
        records = [record_item(board, pcbnew, it) for it in items]
        ripped_nets = sorted({r["net"] for r in records})
        # re-route each ripped net at the widths it had (not the class default, which would
        # silently thin a power trace) and re-lock what was locked
        widths_by_net: Dict[str, List[float]] = {}
        relock = {r["net"] for r in records if r.get("locked")}
        for r in records:
            if "width" in r:
                widths_by_net.setdefault(r["net"], []).append(cg.mm(r["width"]))
        before_ripped = (
            self._net_metrics(ripped_nets)
            if (p.get("keepIf") or p.get("ripCrossed") or p.get("unlockRadius"))
            else {}
        )
        if box is None:
            from commands.astar_reroute import records_box

            box = records_box(records)
        hints: Dict[str, List[str]] = dict(p.get("rerouteLayers") or {})
        # power corridors touching the rip window are suspended (spec A9), rebuilt once kept
        corridors = suspend_window_corridors(board, box)
        self._delete(items)
        added: List[Any] = []

        def rollback() -> None:
            self._delete(added)
            restore_items(board, pcbnew, records)
            restore_window_corridors(board, corridors)
            try:
                board.BuildConnectivity()
            except Exception:
                pass

        info: Dict[str, Any] = {
            "radiusMm": radius,
            "ripped": len(records),
            "rippedNets": ripped_nets,
        }
        if unlock_r:
            info["unlockRadiusMm"] = unlock_r
        n_locked = sum(1 for r in records if r.get("locked"))
        if n_locked:
            info["lockedRipped"] = n_locked
        reroute_keys = (
            "layersAllowed",
            "gridStep",
            "refine",
            "viaCost",
            "avoidRegions",
            "avoidPinEscapes",
            "escapeReachMm",
            "_deadline",
        )
        shared = {k: p[k] for k in reroute_keys if k in p}
        per_net = {n: sum(1 for r in records if r["net"] == n) for n in ripped_nets}

        def reroute_ripped(ctx2: Dict[str, Any]) -> List[Dict[str, Any]]:
            rerouted: List[Dict[str, Any]] = []
            for rn in ripped_nets:
                row: Dict[str, Any] = {"net": rn, "connections": 0}
                ws = widths_by_net.get(rn) or []
                tries_w: List[Optional[float]] = [None]
                if ws:
                    # the widths it had, never the class default first (#98: a re-routed
                    # power trace must not come back thin)
                    tries_w = sorted({round(max(ws), 3), round(min(ws), 3)}, reverse=True)
                    if rn not in relock:
                        tries_w.append(None)
                    row["widths"] = [w for w in tries_w if w is not None]
                if rn in hints:
                    row["layers"] = hints[rn]
                for _ in range(per_net[rn] + 2):
                    if time.time() > p["_deadline"]:
                        row["success"] = False
                        row["reason"] = "time limit reached (maxSeconds)"
                        break
                    r = {}
                    for w_ in tries_w:
                        opts_ = dict(shared)
                        if w_ is not None:
                            opts_["width"] = w_
                        if rn in hints:
                            opts_["layersAllowed"] = hints[rn]
                        r = self._route_one(ctx2, rn, opts_)
                        if r.get("success") or r.get("alreadyConnected"):
                            break
                    if r.get("alreadyConnected"):
                        row["success"] = True
                        break
                    if not r.get("success"):
                        row["success"] = False
                        row["reason"] = r.get("errorDetails") or r.get("message")
                        break
                    added.extend(self._write(rn, r["plan"], r["_opts"], rn in relock))
                    self._add_plan_shapes(ctx2, rn, r["plan"], r["_opts"])
                    row["connections"] += 1
                else:
                    row["success"] = False
                    row["reason"] = "still unconnected after several connections"
                rerouted.append(row)
            return rerouted

        def route_target(ctx2: Dict[str, Any]) -> Dict[str, Any]:
            o = self._route_one(ctx2, net, p)
            if o.get("success") and not o.get("alreadyConnected"):
                added.extend(self._write(net, o["plan"], o["_opts"], locked))
                self._add_plan_shapes(ctx2, net, o["plan"], o["_opts"])
            return o

        state = {"ripped": True}  # whether the ripped items are currently off the board

        def undo() -> None:
            rollback()
            del added[:]
            state["ripped"] = False

        try:
            ctx2 = self._context()
            out = route_target(ctx2)
            if not out.get("success") or out.get("alreadyConnected"):
                undo()
                info["restored"] = True
                failed["ripup"] = info
                if out.get("errorDetails"):
                    failed["ripup"]["afterRipup"] = out["errorDetails"]
                return failed
            rerouted = reroute_ripped(ctx2)
            bad = [r["net"] for r in rerouted if not r.get("success")]
            if rip_locked and bad:
                # MCP_ISSUES #98, all-or-nothing for locked copper: an earlier tier (a power rail,
                # an analog route) is never traded for this connection, even when keepIf's count
                # ties (seen: VA_FBP routed, +5VA_F left open, keepIf 2 -> 2 kept it on length).
                # Second order: re-route the ripped nets FIRST, while this net's pin is still
                # unrouted (avoidPinEscapes keeps its escape free), then this net.
                undo()
                info["orderA"] = {"failed": bad[:5]}
                again = items_matching(board, records)
                corridors = suspend_window_corridors(board, box)
                self._delete(again)
                state["ripped"] = True
                ctx2 = self._context()
                rerouted = reroute_ripped(ctx2)
                bad = [r["net"] for r in rerouted if not r.get("success")]
                out = route_target(self._context()) if not bad else {"success": False}
                if bad or not out.get("success") or out.get("alreadyConnected"):
                    undo()
                    info["restored"] = True
                    info["rerouted"] = rerouted
                    info["note"] = (
                        "ripupLocked: rolled back; neither order re-routed everything"
                        + (f" (left open: {', '.join(bad[:5])})" if bad else f" ({net} itself)")
                    )
                    failed["ripup"] = info
                    return failed
                info["order"] = "ripped nets first"
                ctx2 = self._context()
            info["rerouted"] = rerouted
            info["reroutedOk"] = sum(1 for r in rerouted if r.get("success"))
            info["reroutedFailed"] = [r["net"] for r in rerouted if not r.get("success")]
        except Exception:
            if state["ripped"]:
                rollback()
            raise
        out["ripup"] = info
        # the caller (route_connection) checks the written copper, measures keepIf and
        # reverts dry runs
        out["_rollback"] = rollback
        out["_ctx"] = ctx2
        out["_added"] = added
        out["_corridors"] = corridors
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


# ---------------------------------------------------------------------------
# Core search (plain inputs; the unit a compiled accelerator would replace)
# ---------------------------------------------------------------------------

_TURN_TAB = [[TURN_COST[min(abs(a - b), 8 - abs(a - b))] for b in range(8)] for a in range(8)]
_TURN_TAB.append([0.0] * 8)  # arrival direction 8 = start / after a via


def grid_search(
    blocked: bytes,
    vblocked: bytes,
    border: bytes,
    h: Optional[Sequence[float]],
    pen: Optional[Sequence[float]],
    starts: Sequence[Tuple[int, float]],
    goals: Set[int],
    nl: int,
    nx: int,
    ny: int,
    lcost: Sequence[float],
    via_cost: float,
    weight: float = 1.25,
    max_expansions: int = MAX_EXPANSIONS,
    deadline: Optional[float] = None,
) -> Dict[str, Any]:
    """A* over a layered 8-connected grid; the inner loop of every A* tool.

    Runs in the compiled ``kicad_astar`` extension when it is built (``npm run
    build:native``; ``utils.native_astar``, ``KICAD_MCP_NATIVE_ASTAR=0`` disables it), else in
    ``grid_search_py``; both give identical results (the result's ``engine`` says which ran,
    and ``came`` is a dict or an equivalent read-only ``ParentMap``). ``h`` and ``pen`` may be
    lists or float64 numpy arrays. See ``grid_search_py`` for the semantics.
    """
    mod = native_astar.module()
    if mod is not None:
        try:
            return native_astar.grid_search(
                mod, blocked, vblocked, border, h, pen, starts, goals, nl, nx, ny, lcost,
                via_cost, weight, max_expansions, deadline, _TURN_TAB, DIRS,
            )  # fmt: skip
        except (ValueError, TypeError, OverflowError) as exc:
            logger.warning("native A* rejected the grid (%s); using the Python search", exc)
    if np is not None:
        h = h.tolist() if isinstance(h, np.ndarray) else h  # list indexing is faster
        pen = pen.tolist() if isinstance(pen, np.ndarray) else pen
    found = grid_search_py(
        blocked, vblocked, border, h, pen, starts, goals, nl, nx, ny, lcost, via_cost, weight,
        max_expansions, deadline,
    )  # fmt: skip
    found["engine"] = "python"
    return found


def grid_search_py(
    blocked: bytes,
    vblocked: bytes,
    border: bytes,
    h: Optional[Sequence[float]],
    pen: Optional[Sequence[float]],
    starts: Sequence[Tuple[int, float]],
    goals: Set[int],
    nl: int,
    nx: int,
    ny: int,
    lcost: Sequence[float],
    via_cost: float,
    weight: float = 1.25,
    max_expansions: int = MAX_EXPANSIONS,
    deadline: Optional[float] = None,
) -> Dict[str, Any]:
    """A* over a layered 8-connected grid in pure Python (the reference implementation;
    ``native/kicad_astar`` mirrors it operation for operation).

    State ``s = k * nx * ny + i * ny + j`` (layer k, cell i, j). Inputs are plain buffers:
    ``blocked`` (nl * nx * ny bytes, nonzero = no track centre; the grid's outer ring must be
    blocked so moves need no bounds checks), ``vblocked`` (nx * ny, no via), ``border``
    (nx * ny, the window's outer ring, to tell "touched the window edge"), ``h`` (nx * ny
    heuristic in cells, None = 0: a Dijkstra flood), ``pen`` (nl * nx * ny extra step cost
    factor, None = none: a step into s costs base x (1 + pen[s])), ``starts`` [(state,
    initial cost)], ``goals`` (states; empty = flood until exhausted), ``lcost`` per-layer
    step factor, ``via_cost`` (cells) for a layer change at one cell (all layers).
    Moves: 8 directions without corner cutting, turns charged by ``TURN_COST``.

    Returns ``{goal (state or None), came {state: parent}, closed (bytearray), best (array
    of costs), expanded, touchedEdge, timedOut, limitHit}``.
    """
    n_cells = nx * ny
    total = nl * n_cells
    inf = float("inf")
    best = array("d", [inf]) * total
    arrive = bytearray([8]) * total
    closed = bytearray(total)
    came: Dict[int, int] = {}
    hh = h if h is not None else [0.0] * n_cells
    moves = []
    for d, (di, dj) in enumerate(DIRS):
        diag = bool(di and dj)
        moves.append((d, di * ny + dj, di * ny if diag else 0, dj if diag else 0, diag))
    sq2 = math.sqrt(2.0)
    turn_tab = _TURN_TAB
    pq: List[Tuple[float, float, int]] = []
    heappush, heappop = heapq.heappush, heapq.heappop
    for st, g0 in starts:
        if not 0 <= st < total or border[st % n_cells]:
            continue  # a start on (or off) the blocked border would step off the grid
        if g0 < best[st]:
            best[st] = g0
            heappush(pq, (g0 + hh[st % n_cells] * weight, -g0, st))
    expanded = 0
    goal_state = None
    touched_edge = False
    timed_out = False
    # State = cell on a layer. The arrival direction of the best path to a state is kept
    # alongside so turns can be charged; not exactly optimal with turn costs, but 8x
    # smaller than a direction-aware search, and complete (every move stays allowed).
    while pq:
        f, ng_neg, st = heappop(pq)
        if closed[st]:
            continue
        closed[st] = 1
        expanded += 1
        if st in goals:
            goal_state = st
            break
        if expanded > max_expansions:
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
                if border[idx + step]:
                    touched_edge = True
                continue
            if diag and (blocked[st + ci] or blocked[st + cj]):
                continue  # no corner cutting
            stepc = (sq2 if diag else 1.0) * lc
            if pen is not None:
                stepc *= 1.0 + pen[ns]
            ng = g + stepc + tt[nd]
            if ng < best[ns] and not closed[ns]:
                best[ns] = ng
                arrive[ns] = nd
                came[ns] = st
                heappush(pq, (ng + hh[idx + step] * weight, -ng, ns))
        if nl > 1 and not vblocked[idx]:
            for k2 in range(nl):
                ns = k2 * n_cells + idx
                if k2 == k or blocked[ns]:
                    continue
                ng = g + (via_cost * (1.0 + pen[ns]) if pen is not None else via_cost)
                if ng < best[ns] and not closed[ns]:
                    best[ns] = ng
                    arrive[ns] = 8
                    came[ns] = st
                    heappush(pq, (ng + hh[idx] * weight, -ng, ns))
    return {
        "goal": goal_state,
        "came": came,
        "closed": closed,
        "best": best,
        "expanded": expanded,
        "touchedEdge": touched_edge,
        "timedOut": timed_out,
        "limitHit": expanded > max_expansions,
    }


def octile_map(nx: int, ny: int, cells: Sequence[Tuple[int, int]]) -> Any:
    """(nx, ny) float64 map of the octile distance (cells) to the nearest of ``cells``: the
    A* heuristic. Compiled when the extension is built (equal values)."""
    mod = native_astar.module()
    if mod is not None:
        try:
            return native_astar.octile_map(mod, nx, ny, cells)
        except (ValueError, TypeError, OverflowError) as exc:
            logger.warning("native octile_map failed (%s); using numpy", exc)
    ii, jj = np.meshgrid(np.arange(nx), np.arange(ny), indexing="ij")
    hmap = np.full((nx, ny), np.inf)
    for gi, gj in cells:
        adx, ady = np.abs(ii - gi), np.abs(jj - gj)
        hmap = np.minimum(
            hmap, np.maximum(adx, ady) + (math.sqrt(2.0) - 1.0) * np.minimum(adx, ady)
        )
    return hmap


def _pen_grid(cost_fn: Any, soft: Any, opts: Dict[str, Any], grid) -> Any:
    """The per-state step cost factor of a grid: ``cost_fn`` plus the relaxed soft cost."""
    x0, y0, nx, ny, res = grid
    pen = None
    if cost_fn is not None:
        p0 = cost_fn(x0, y0, nx, ny, res)
        if p0 is not None:
            pen = np.asarray(p0, dtype=np.float64).reshape(-1)
    if soft is not None and soft.any():
        sp = float(opts["relaxed"]) * soft.reshape(-1).astype(np.float64)
        pen = sp if pen is None else pen + sp
    return pen


def _cells_to_points(seq, n_cells, ny, x0, y0, res, layers, blocked, pen):
    """Grid states of a found path -> straightened (x, y, layer) points."""
    cells = [divmod(s_, n_cells) for s_ in seq]
    if pen is not None and (pen > 0).any():
        sb = np.frombuffer(blocked, dtype=np.uint8).astype(bool) | (pen > 0)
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
    return pts


def _patch_path(patch: Dict[str, Any], fs: int) -> List[Tuple[float, float, str]]:
    """Points from a patch anchor to the patch state ``fs`` (exact anchor coordinates first)."""
    came = patch["came"]
    seq = [fs]
    while seq[-1] in came:
        seq.append(came[seq[-1]])
    seq.reverse()
    px0, py0, f, n_cells, pny = patch["origin"]
    pts = _cells_to_points(
        seq, n_cells, pny, px0, py0, f, patch["layers"], patch["blocked"], patch["pen"]
    )
    ax, ay = patch["starts"][seq[0]]
    pts[0] = (round(ax, 4), round(ay, 4), pts[0][2])
    return pts


def _splice_escapes(
    pts: List[Tuple[float, float, str]],
    escapes: Dict[Tuple[float, float, str], List[Tuple[float, float, str]]],
    stats: Dict[str, Any],
) -> List[Tuple[float, float, str]]:
    """Put the escape stub of an off-grid channel anchor in front of / after the path."""
    if not escapes or not pts:
        return pts
    used = []
    a = (round(pts[0][0], 4), round(pts[0][1], 4), pts[0][2])
    if a in escapes:
        pts = escapes[a][:-1] + [a] + pts[1:]
        used.append("start")
    b = (round(pts[-1][0], 4), round(pts[-1][1], 4), pts[-1][2])
    if b in escapes:
        pts = pts[:-1] + [b] + list(reversed(escapes[b][:-1]))
        used.append("end")
    if used:
        stats["channelEscape"] = used
    return pts


def _channel_obstacles(ctx, net, opts, extra, box, layer):
    """(shape, required gap) of everything a track on ``layer`` must clear inside ``box``."""
    rules: cg.Rules = ctx["rules"]
    clr_o = opts.get("clearance")
    hole_clr = max(rules.hole_clearance, clr_o or 0.0)
    relaxed = bool(opts.get("relaxed"))

    def hits(s: cg.Shape) -> bool:
        b = s.bbox
        return not (b[2] < box[0] or b[0] > box[2] or b[3] < box[1] or b[1] > box[3])

    out: List[Tuple[cg.Shape, float]] = []
    for s in list(ctx["shapes"]) + list(extra):
        if not hits(s):
            continue
        if s.role == "hole":
            out.append((s, hole_clr))
            continue
        if s.net == net or layer not in s.layers or (relaxed and _is_soft(s, net)):
            continue
        need = s.extra_clearance or (clr_o if clr_o is not None else rules.clearance(net, s.net))
        out.append((s, need))
    for d in _drills(ctx, extra):
        if d.net != net and hits(d) and not (relaxed and _is_soft(d, net)):
            out.append((d, hole_clr))
    for s in ctx["keepouts"]:
        if s.meta.get("noTracks") and layer in s.layers and hits(s):
            out.append((s, 0.0))
    for e in cg.outline_edges(ctx["outlines"]):
        if hits(e):
            out.append((e, rules.edge_clearance))
    for poly, lays in opts.get("avoid") or []:
        reg = cg.Shape("poly", (tuple(poly),), lays or opts["layers"], "", "keepout")
        if layer in reg.layers and hits(reg):
            out.append((reg, 0.0))
    return out


def _channel_stubs(ctx, net, opts, extra, pad_shape: cg.Shape, layer: str):
    """Straight escape stubs out of ``pad_shape`` on ``layer`` along each of the 8 directions,
    on the exact centreline of the free channel (MCP_ISSUES #60).

    For each direction the stub's start slides across the pad (every CHANNEL_DO mm); a
    stub offset is legal as far as every sampled point (every CHANNEL_DT mm) keeps the
    track's half width plus the required gap (+ EXACT_MARGIN) from every obstacle. Of the
    legal offsets the one with the largest smallest gap over the stub is taken (the channel
    centreline), plus the one that runs straight the furthest. A start up to CHANNEL_SIDE
    beside the pad is joined to the pad edge by a sideways jog (a channel just off the pad,
    e.g. U901.28 of BC_Player v2: pad edge 95.6, legal centreline 95.606-95.621). Yields
    ``(start points [pad edge?, stub start], walk [(x, y) along the stub],
    jog_ok((x, y), (gx, gy)) -> bool)``.
    """
    hw = opts["width"] / 2
    b = pad_shape.bbox
    cx, cy = pad_shape.meta.get("at") or ((b[0] + b[2]) / 2, (b[1] + b[3]) / 2)
    reach = CHANNEL_LEN + CHANNEL_HALF_WIDTH + 1.0
    obs = _channel_obstacles(
        ctx, net, opts, extra, (cx - reach, cy - reach, cx + reach, cy + reach), layer
    )
    need_min = EXACT_MARGIN + 0.001

    def margin_at(x: float, y: float) -> float:
        m = float("inf")
        for s, need in obs:
            m = min(m, s.distance(x, y) - need - hw)
        return m

    def jog_ok(p, g) -> bool:
        for t in (0.25, 0.5, 0.75, 1.0):
            if margin_at(p[0] + (g[0] - p[0]) * t, p[1] + (g[1] - p[1]) * t) < need_min:
                return False
        return True

    out = []
    if not obs:
        return out
    ts = np.arange(0.0, CHANNEL_LEN + 1e-9, CHANNEL_DT)
    for dx, dy in DIRS:
        norm = math.hypot(dx, dy)
        ux, uy = dx / norm, dy / norm
        vx, vy = -uy, ux
        across = abs(vx) * (b[2] - b[0]) + abs(vy) * (b[3] - b[1])
        edge = across / 2
        half = min(CHANNEL_HALF_WIDTH, edge)
        # across the pad's middle, plus a band at each edge reaching CHANNEL_SIDE beyond it
        offs = np.unique(
            np.round(
                np.concatenate(
                    [
                        np.arange(-half, half + 1e-9, CHANNEL_DO),
                        np.arange(edge - 0.05, edge + CHANNEL_SIDE + 1e-9, CHANNEL_DO),
                        -np.arange(edge - 0.05, edge + CHANNEL_SIDE + 1e-9, CHANNEL_DO),
                    ]
                ),
                6,
            )
        )
        if not len(offs):
            continue
        gx = cx + offs[:, None] * vx + ts[None, :] * ux
        gy = cy + offs[:, None] * vy + ts[None, :] * uy
        inside = pad_shape.distance_grid(gx[:, :1], gy[:, :1])[:, 0] <= 1e-9
        if not inside.any():
            continue
        sx0, sx1 = float(gx.min()) - 0.5, float(gx.max()) + 0.5
        sy0, sy1 = float(gy.min()) - 0.5, float(gy.max()) + 0.5
        marg = np.full(gx.shape, np.inf)
        for s, need in obs:
            sb = s.bbox
            if sb[2] < sx0 - need or sb[0] > sx1 + need or sb[3] < sy0 - need or sb[1] > sy1 + need:
                continue
            marg = np.minimum(marg, s.distance_grid(gx, gy) - need - hw)
        good = marg >= need_min
        # a start beside the pad (a channel just off its edge) is reached by a short sideways
        # jog from the pad edge, legal all the way (the t = 0 column)
        lo, hi = int(np.argmax(inside)), len(inside) - 1 - int(np.argmax(inside[::-1]))
        start_ok = inside.copy()
        start_ok[hi + 1 :] = np.logical_and.accumulate(good[hi + 1 :, 0])
        if lo > 0:
            start_ok[:lo] = np.logical_and.accumulate(good[:lo, 0][::-1])[::-1]
        ok = np.logical_and.accumulate(good, axis=1)
        ok[~start_ok] = False
        run = ok.sum(axis=1)  # samples of straight legal stub per offset
        if run.max() < 2:
            continue
        # gap profile over the stub's first stretch (the narrow channel at the pad)
        reach_n = int(min(run.max(), max(2, round(0.5 / CHANNEL_DT))))
        legal = run >= reach_n
        picks = set()
        if legal.any():
            worst = np.where(legal, np.min(marg[:, :reach_n], axis=1), -np.inf)
            picks.add(int(np.argmax(worst)))
        floor = np.min(np.where(ok, marg, np.inf), axis=1)
        floor = np.where(run > 0, np.minimum(floor, 1.0), -1.0)
        picks.add(int(np.argmax(run + 1e-3 * floor)))
        for o in sorted(picks):
            n = int(run[o])
            if n < 2:
                continue
            start = [(float(gx[o, 0]), float(gy[o, 0]))]
            if not inside[o]:  # from the pad edge sideways to the channel
                e = lo if o < lo else hi
                start.insert(0, (float(gx[e, 0]), float(gy[e, 0])))
            walk = [(float(gx[o, t]), float(gy[o, t])) for t in range(1, n)]
            out.append((start, walk, jog_ok))
    return out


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
        raise ValueError(
            f'keepIf must be "fewerUnconnected", "shorter" or "noNewUnconnected" (got {mode!r})'
        )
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


def _is_soft(s: cg.Shape, net: str) -> bool:
    """Copper a relaxed path may cross: another net's unlocked track or via (or its drill).
    Pads, locked copper, holes, keepouts and the board edge stay hard obstacles."""
    if not s.net or s.net == net or s.meta.get("locked"):
        return False
    if s.role in ("track", "via"):
        return True
    return s.role == "drill" and s.meta.get("of") == "via"


def _crossings(
    ctx: Dict[str, Any], net: str, plan: "_Plan", opts: Dict[str, Any]
) -> Dict[str, List[str]]:
    """Other-net items (uuids, by net) a relaxed plan violates: every unlocked track/via of
    another net closer to the plan's copper than the clearance (or hole clearance) needs."""
    rules: cg.Rules = ctx["rules"]
    clr_override = opts.get("clearance")
    soft = [s for s in ctx["shapes"] if _is_soft(s, net)]
    soft += [d for d in _drills(ctx) if _is_soft(d, net)]
    if not soft or not (plan.tracks or plan.vias):
        return {}
    index = cg.SpatialIndex(soft)
    hole_clr = max(rules.hole_clearance, clr_override or 0.0)
    vr = opts["viaSize"] / 2
    out: Dict[str, Set[str]] = {}

    def need(s: cg.Shape) -> float:
        if s.role == "drill":
            return hole_clr
        return clr_override if clr_override is not None else rules.clearance(net, s.net)

    def hit(s: cg.Shape) -> None:
        out.setdefault(s.net, set()).add(str(s.meta.get("uuid") or f"{s.role}@{s.bbox[:2]}"))

    for layer, a, b, w in plan.tracks:
        box = (min(a[0], b[0]) - 2, min(a[1], b[1]) - 2, max(a[0], b[0]) + 2, max(a[1], b[1]) + 2)
        for s in index.query(*box):
            if layer not in s.layers:
                continue
            if s.segment_distance(a, b) - w / 2 < need(s) - 1e-4:
                hit(s)
    for x, y in plan.vias:
        for s in index.query(x - 2, y - 2, x + 2, y + 2):
            if s.distance(x, y) - vr < need(s) - 1e-4:
                hit(s)
    return {n: sorted(u) for n, u in sorted(out.items())}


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
        "gapMm": round(gap, 5),
        "requiredMm": round(need, 5),
    }


def _pad_label(pad: Any) -> str:
    return f"{pad.GetParentFootprint().GetReference()}.{pad.GetNumber()}"


def _endpoint_xy(ep: Dict[str, Any]) -> Tuple[float, float]:
    if ep["kind"] == "point":
        return ep["x"], ep["y"]
    p = ep["pad"].GetPosition()
    return cg.mm(p.x), cg.mm(p.y)


def _public(opts: Dict[str, Any]) -> Dict[str, Any]:
    out = {k: v for k, v in opts.items() if k not in ("avoid",) and not k.startswith("_")}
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


def _neck_points(
    ctx: Dict[str, Any], net: str, eps: Sequence[Optional[Dict[str, Any]]], within: float
) -> List[Tuple[float, float]]:
    """Centres of the pads a neck-down may narrow next to: each pad endpoint, and for a point
    endpoint the net's pads whose copper is within ``within`` mm of the point."""
    out: List[Tuple[float, float]] = []
    pads = None
    for ep in eps:
        if not ep:
            continue
        if ep.get("kind") == "pad":
            x, y = _endpoint_xy(ep)
            out.append((round(x, 4), round(y, 4)))
        elif ep.get("kind") == "point":
            if pads is None:
                pads = [s for s in ctx["shapes"] if s.role == "pad" and s.net == net]
            for s in pads:
                if s.distance(ep["x"], ep["y"]) <= within:
                    b = s.bbox
                    c = s.meta.get("at") or ((b[0] + b[2]) / 2, (b[1] + b[3]) / 2)
                    out.append((round(c[0], 4), round(c[1], 4)))
    return sorted(set(out))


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


_PIN_LABEL = re.compile(r"^[^\s().]+\.[^\s()]+$")


def _radius(params: Dict[str, Any], key: str) -> Optional[float]:
    """A validated radius param in (0, 20] mm (None when not given)."""
    val = params.get(key)
    if val is None:
        return None
    if isinstance(val, bool) or not isinstance(val, (int, float)) or val <= 0 or val > 20:
        raise ValueError(f"{key} must be a number of mm in (0, 20]")
    return float(val)


def _max_seconds(params: Dict[str, Any]) -> float:
    val = params.get("maxSeconds")
    if val is None:
        return DEFAULT_MAX_SECONDS
    if isinstance(val, bool) or not isinstance(val, (int, float)) or val <= 0:
        raise ValueError("maxSeconds must be a positive number of seconds")
    return min(float(val), MAX_MAX_SECONDS)


def _relaxed_reply(out: Dict[str, Any]) -> Dict[str, Any]:
    """route_connection relaxed:true: the path and what it crosses; never written."""
    out["written"] = False
    out["dryRun"] = True
    rel = out.get("relaxed")
    if out.get("success") and rel is not None:
        crossed = rel["crossedNets"]
        out["message"] = (
            f"Relaxed path for {out['net']} {out['from']} -> {out['to']}: {out['lengthMm']} mm, "
            f"{out['vias']} vias, crossing {rel['crossedItems']} item(s) of {len(crossed)} "
            "other net(s) (not written: other-net copper was a cost, not an obstacle)"
        )
    return out


def relaxed_path(
    board: Any,
    net: str,
    frm: Optional[Dict[str, Any]] = None,
    to: Optional[Dict[str, Any]] = None,
    other_net_cost: float = RELAXED_DEFAULT_COST,
    layers: Optional[Sequence[str]] = None,
    grid_step: float = 0.1,
    search_margin: Optional[float] = None,
    max_seconds: float = DEFAULT_MAX_SECONDS,
    **params: Any,
) -> Dict[str, Any]:
    """A* where other nets' unlocked tracks and vias are a high cost instead of an obstacle.

    The primitive behind corridor windows (spec 3.4 "Long opens", ``complete_opens``): find
    where a connection *would* go, and which copper is in its way, without writing anything.

    ``frm`` / ``to``: endpoints as in route_connection (``{ref, pad}`` or ``{x, y, layer?}``);
    both None = the net's closest missing connection (``prefer`` in ``params``). Pads, locked
    copper, NPTH holes, rule areas and the board edge stay hard obstacles; another net's
    unlocked track or via (and its drill) costs ``other_net_cost`` x the step per grid cell
    inside its clearance zone. ``layers``: copper layers (default the outer two);
    ``params`` takes any other route_connection option (``via``, ``width``, ``viaCost``,
    ``boardFallback``, ``avoidRegions`` ...).

    Returns ``{success, message, net, from, to, path: [{x, y, layer}], lengthMm, segments,
    vias, crossedNets: {net: [uuid, ...]}, crossedItems, errorDetails?}``. ``path`` is the
    centreline (the layer changes are the vias); ``crossedNets`` lists, per other net, the
    uuids of the tracks/vias the path's copper would violate (rip those to make room). On
    failure ``success`` is False and ``errorDetails`` says why. The board is never changed.
    """
    req: Dict[str, Any] = dict(params)
    req.update(
        {
            "net": net,
            "relaxed": True,
            "otherNetCost": float(other_net_cost),
            "gridStep": float(grid_step),
            "maxSeconds": float(max_seconds),
            "dryRun": True,
            "detail": "full",
        }
    )
    if frm is not None:
        req["from"] = frm
    if to is not None:
        req["to"] = to
    if layers:
        req["layersAllowed"] = list(layers)
    if search_margin is not None:
        req["searchMargin"] = float(search_margin)
    res = RouterCommands(board).route_connection(req)
    rel = res.get("relaxed") or {}
    out: Dict[str, Any] = {
        k: res[k]
        for k in ("success", "message", "errorDetails", "net", "from", "to", "lengthMm")
        if k in res
    }
    out["path"] = res.get("path") or []
    out["segments"] = res.get("segments", 0)
    out["vias"] = res.get("vias", 0)
    out["crossedNets"] = rel.get("crossedNets", {})
    out["crossedItems"] = rel.get("crossedItems", 0)
    if res.get("alreadyConnected"):
        out["alreadyConnected"] = True
    if not res.get("success") and res.get("clearanceViolations"):
        out["clearanceViolations"] = res["clearanceViolations"][:3]
    return out


def _reply(out: Dict[str, Any], params: Dict[str, Any], t0: float) -> Dict[str, Any]:
    """Summary-first reply: lean keys by default, path/stats/options with detail="full"."""
    full = str(params.get("detail", "")).lower() in ("full", "all")
    out["engine"] = native_astar.engine()  # grid search backend: "native" | "python"
    out["seconds"] = round(time.time() - t0, 3)
    if full:
        return {k: v for k, v in out.items() if not k.startswith("_") and k != "plan"}
    res = {k: out[k] for k in LEAN_KEYS if k in out and (k != "path" or "relaxed" in out)}
    if "clearanceViolations" in res:
        res["clearanceViolationCount"] = len(res["clearanceViolations"])
        res["clearanceViolations"] = res["clearanceViolations"][:3]
    rip = res.get("ripup")
    if isinstance(rip, dict) and len(rip.get("rerouted") or []) > 10:
        res["ripup"] = dict(rip, rerouted=rip["rerouted"][:10], reroutedTruncated=True)
    return res
