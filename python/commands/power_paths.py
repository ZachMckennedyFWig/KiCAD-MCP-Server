"""Current paths of power nets: the analysis behind ``check_current``, ``add_parallel_vias``,
``power_corridors`` and ``power_finish`` (MCP_UPGRADE_SPEC 3.3, MCP_ISSUES #75).

Pure Python + shapely, no pcbnew: the board side (``commands/power_finishing.py``) extracts a
:class:`NetCopper` per net (filled zones, tracks, pads and vias of the net on every copper
layer) and this module answers, per path ``{net, from pads, to pads, amps}``:

**Bottleneck** (the BC_Player_v2 ``tools/current_check.py`` "bottleneck" mode): the narrowest
copper the current must pass between a source pad and a sink pad, through tracks, pours and
parallel paths, with the layers joined at vias, plated holes and plane islands.

1. Binary search on ``r``.
2. Erode each layer's copper by ``r``, then add back the pads and vias plus a ``spreadMm``
   (0.6 mm) zone around them: current spreads there, and a fine-pitch pin is narrower than
   any track by design, so it is never the bottleneck.
3. Union-find across vias and plated pad holes; test source <-> sink.
4. Bottleneck width = ``2 r``. Where it is: on the last ``r`` that still connects, the gap
   that opened between the source side and the rest at the next ``r``.

The copper is a union, so a track that crosses a same-net pad without ending on it joins
that pad (MCP_ISSUES #75: the lab's graph joined tracks to pads only at track ends).

**Layer changes.** On the un-eroded copper every copper island is a node and every group of
vias joining the same two islands an edge whose capacity is the sum of its vias' currents
(``via_amps``: a plated 0.4 mm drill ~1.5 A, 0.3 mm ~1 A, 0.25 mm ~0.8 A, 0.2 mm ~0.6 A at
10 C rise). The via capacity of a path is the max flow from the source islands to the sink
islands (parallel via groups add up); the reply lists the groups on the widest path ("2x =
3.0 A").

Widths needed: IPC-2221 (k = 0.048 outer, 0.024 inner), ``deltaT`` 10 C, ``copperOz``
outer 1 / inner 0.5.
"""

from __future__ import annotations

import heapq
import json
import math
import os
import re
from collections import defaultdict, deque
from dataclasses import dataclass, field
from typing import Any, Dict, Iterable, List, Optional, Sequence, Set, Tuple

from shapely import STRtree
from shapely.geometry import LineString, Point, Polygon, box
from shapely.geometry.base import BaseGeometry
from shapely.ops import nearest_points, unary_union

# ----------------------------------------------------------------------------- IPC-2221

IPC_K_OUTER = 0.048
IPC_K_INNER = 0.024
MIL = 0.0254
OUTER_LAYERS = ("F.Cu", "B.Cu")
DEFAULT_DELTA_T = 10.0
DEFAULT_OZ = {"outer": 1.0, "inner": 0.5}
DEFAULT_SPREAD_MM = 0.6
DEFAULT_TOLERANCE = 0.95
# Copper narrower than needed for at most this length (a neck at a fine-pitch pin, between two
# pads) is reported but not flagged: the heat spreads into the wide copper on both sides.
DEFAULT_MAX_NECK_MM = 1.0
# Plated via drill (mm) -> current (A) at 10 C rise (25 um plating, conservative), largest first.
VIA_AMPS: Tuple[Tuple[float, float], ...] = ((0.4, 1.5), (0.3, 1.0), (0.25, 0.8), (0.2, 0.6))
VIA_AMPS_SMALLEST = 0.4
INF = float("inf")


def ipc_width(amps: float, delta_t: float = DEFAULT_DELTA_T, oz: float = 1.0, inner=False) -> float:
    """Track width (mm) that carries ``amps`` at ``delta_t`` rise (IPC-2221)."""
    if amps <= 0:
        return 0.0
    k = IPC_K_INNER if inner else IPC_K_OUTER
    area_mil2 = (amps / (k * delta_t**0.44)) ** (1 / 0.725)
    return area_mil2 / (1.378 * oz) * MIL


def ipc_amps(
    width_mm: float, delta_t: float = DEFAULT_DELTA_T, oz: float = 1.0, inner=False
) -> float:
    """Current (A) a ``width_mm`` track carries at ``delta_t`` rise (IPC-2221)."""
    if width_mm <= 0:
        return 0.0
    k = IPC_K_INNER if inner else IPC_K_OUTER
    return k * delta_t**0.44 * ((width_mm / MIL) * 1.378 * oz) ** 0.725


def via_amps(drill_mm: float) -> float:
    for d, a in VIA_AMPS:
        if drill_mm >= d - 1e-6:
            return a
    return VIA_AMPS_SMALLEST


def is_outer(layer: Optional[str]) -> bool:
    return layer is None or layer in OUTER_LAYERS


# ----------------------------------------------------------------------------- data model


@dataclass
class PadInfo:
    ref: str
    num: str
    geoms: Dict[str, BaseGeometry]  # copper layer -> pad copper
    pth: bool = False
    drill: float = 0.0
    center: Tuple[float, float] = (0.0, 0.0)
    pin_type: str = ""

    @property
    def label(self) -> str:
        return f"{self.ref}.{self.num}"


@dataclass
class ViaInfo:
    x: float
    y: float
    d: float
    drill: float
    layers: List[str]
    uuid: str = ""


@dataclass
class TrackInfo:
    layer: str
    a: Tuple[float, float]
    b: Tuple[float, float]
    width: float
    uuid: str = ""


@dataclass
class NetCopper:
    """Everything of one net on the copper layers (mm, board coordinates)."""

    net: str
    layers: List[str]  # board copper layers, front to back
    zones: Dict[str, List[BaseGeometry]] = field(default_factory=dict)  # filled polygons
    tracks: List[TrackInfo] = field(default_factory=list)
    pads: List[PadInfo] = field(default_factory=list)
    vias: List[ViaInfo] = field(default_factory=list)

    def zone_fill(self, layer: str) -> Optional[BaseGeometry]:
        parts = self.zones.get(layer) or []
        return unary_union(parts) if parts else None

    def copper(self, layer: str) -> Optional[BaseGeometry]:
        parts: List[BaseGeometry] = list(self.zones.get(layer) or [])
        for t in self.tracks:
            if t.layer == layer:
                parts.append(capsule(t.a, t.b, t.width / 2))
        for p in self.pads:
            if layer in p.geoms:
                parts.append(p.geoms[layer])
        for v in self.vias:
            if layer in v.layers:
                parts.append(Point(v.x, v.y).buffer(v.d / 2, 12))
        parts = [g for g in parts if g is not None and not g.is_empty]
        return unary_union(parts) if parts else None

    def pads_by_label(self) -> Dict[str, List[PadInfo]]:
        out: Dict[str, List[PadInfo]] = defaultdict(list)
        for p in self.pads:
            out[p.label].append(p)
        return out


def capsule(a: Tuple[float, float], b: Tuple[float, float], r: float) -> BaseGeometry:
    if math.dist(a, b) < 1e-9:
        return Point(a).buffer(r, 8)
    return LineString([a, b]).buffer(r, 8)


def polygons_of(geom: Optional[BaseGeometry]) -> List[Polygon]:
    if geom is None or geom.is_empty:
        return []
    if geom.geom_type == "Polygon":
        return [geom]  # type: ignore[list-item]
    return [g for g in getattr(geom, "geoms", []) if g.geom_type == "Polygon" and not g.is_empty]


# ----------------------------------------------------------------------------- path specs


class PathSpecError(ValueError):
    pass


def _labels(value: Any, what: str) -> List[str]:
    if isinstance(value, str):
        out = [s.strip() for s in re.split(r"[,\s]+", value) if s.strip()]
    elif isinstance(value, (list, tuple)):
        out = [str(v).strip() for v in value if str(v).strip()]
    else:
        out = []
    if not out:
        raise PathSpecError(f"{what} must be a pad 'REF.PAD', a part 'REF' or a list of them")
    return out


def normalize_path(raw: Any, default_amps: Optional[float] = None) -> Dict[str, Any]:
    """``{net?, from, to, amps?}`` -> ``{net, from: [labels], to: [labels], amps}``."""
    if not isinstance(raw, dict):
        raise PathSpecError(f"a path must be an object {{net, from, to, amps}}, got {raw!r}")
    src = _labels(raw.get("from", raw.get("source")), "from")
    dst = _labels(raw.get("to", raw.get("sink")), "to")
    amps = raw.get("amps", default_amps)
    if amps is None:
        raise PathSpecError(f"path {src[0]} -> {dst[0]} has no amps (give amps or defaultAmps)")
    try:
        amps = float(amps)
    except (TypeError, ValueError):
        raise PathSpecError(f"amps must be a number, got {amps!r}")
    if not amps > 0 or not math.isfinite(amps):
        raise PathSpecError("amps must be a positive number")
    net = raw.get("net")
    return {
        "net": str(net) if net not in (None, "") else None,
        "from": src,
        "to": dst,
        "amps": amps,
    }


POWER_PATH_FILES = ("power_paths.yaml", "power_paths.yml", "power_paths.json")


def find_power_paths_file(project_dir: Optional[str]) -> Optional[str]:
    if not project_dir or not os.path.isdir(project_dir):
        return None
    for name in POWER_PATH_FILES:
        path = os.path.join(project_dir, name)
        if os.path.isfile(path):
            return path
    return None


def load_power_paths(path: str) -> Dict[str, Any]:
    """Read a ``power_paths.yaml`` / ``.json``.

    Format (YAML or the same structure in JSON)::

        defaults: {amps: 1.0, deltaT: 10, copperOz: {outer: 1, inner: 0.5}}   # optional
        paths:
          - net: VBUS_MAIN                       # optional: else the from-pads' net
            from: [J101.A4, J101.B4]             # 'REF.PAD', 'REF' (all its pads on the net)
            to: U101.1
            amps: 3.25

    A bare top-level list is read as ``paths``. PyYAML is used when installed, else the small
    YAML subset of ``utils.standards_profile`` (block mappings/lists, flow ``[..]``/``{..}``).
    """
    with open(path, "r", encoding="utf-8") as fh:
        text = fh.read()
    if path.lower().endswith(".json"):
        data = json.loads(text)
    else:
        try:
            import yaml  # type: ignore

            data = yaml.safe_load(text)
        except ImportError:
            from utils.standards_profile import parse_yaml_subset

            data = parse_yaml_subset(text, os.path.basename(path))
    if isinstance(data, list):
        data = {"paths": data}
    if not isinstance(data, dict) or not isinstance(data.get("paths"), list):
        raise PathSpecError(f"{os.path.basename(path)}: expected a 'paths' list")
    return data


# ----------------------------------------------------------------------------- union-find


class _UF:
    def __init__(self) -> None:
        self.parent: Dict[Any, Any] = {}

    def find(self, a: Any) -> Any:
        parent = self.parent
        parent.setdefault(a, a)
        root = a
        while parent[root] != root:
            root = parent[root]
        while parent[a] != root:
            parent[a], a = root, parent[a]
        return root

    def union(self, a: Any, b: Any) -> None:
        ra, rb = self.find(a), self.find(b)
        if ra != rb:
            self.parent[ra] = rb


@dataclass
class _Joint:
    """A via or plated pad hole: joins the islands it touches on its layers."""

    x: float
    y: float
    layers: List[str]
    drill: float
    kind: str  # via | pth
    label: str = ""


@dataclass
class _Snapshot:
    comps: Dict[str, List[BaseGeometry]]
    trees: Dict[str, Any]
    uf: _UF
    touched: List[List[Tuple[str, int]]]  # per joint: the islands it touches


class PathAnalyzer:
    """Bottleneck and via-capacity analysis of one net's copper (see the module docstring)."""

    def __init__(self, nc: NetCopper, spread: float = DEFAULT_SPREAD_MM) -> None:
        self.nc = nc
        self.spread = spread
        self.base: Dict[str, BaseGeometry] = {}
        self.keep_always: Dict[str, BaseGeometry] = {}
        own_copper = (
            {t.layer for t in nc.tracks} | set(nc.zones) | {L for p in nc.pads for L in p.geoms}
        )
        self.layers = [L for L in nc.layers if L in own_copper]
        for L in self.layers:
            cu = nc.copper(L)
            if cu is None or cu.is_empty:
                continue
            self.base[L] = cu
            anchors: List[BaseGeometry] = []
            spread_parts: List[BaseGeometry] = []
            for p in nc.pads:
                g = p.geoms.get(L)
                if g is not None:
                    anchors.append(g)
                    spread_parts.append(g.buffer(spread, 8))
            for v in nc.vias:
                if L in v.layers:
                    anchors.append(Point(v.x, v.y).buffer(v.d / 2, 12))
                    spread_parts.append(Point(v.x, v.y).buffer(v.d / 2 + spread, 12))
            keep = []
            if spread_parts:
                keep.append(unary_union(spread_parts).intersection(cu))
            keep += anchors
            self.keep_always[L] = unary_union(keep) if keep else Polygon()
        self.layers = [L for L in self.layers if L in self.base]
        self.joints: List[_Joint] = [
            _Joint(v.x, v.y, [L for L in v.layers if L in self.base], v.drill, "via", v.uuid[:8])
            for v in nc.vias
        ]
        for p in nc.pads:
            if p.pth and len(p.geoms) > 1:
                self.joints.append(
                    _Joint(
                        p.center[0],
                        p.center[1],
                        [L for L in p.geoms if L in self.base],
                        p.drill,
                        "pth",
                        p.label,
                    )
                )
        self._cache: Dict[float, _Snapshot] = {}

    # ------------------------------------------------------------------ islands

    def snapshot(self, r: float) -> _Snapshot:
        key = round(r, 6)
        if key in self._cache:
            return self._cache[key]
        comps: Dict[str, List[BaseGeometry]] = {}
        trees: Dict[str, Any] = {}
        for L in self.layers:
            cu = self.base[L]
            if r > 0:
                g = unary_union([cu.buffer(-r, 8), self.keep_always[L]])
            else:
                g = cu
            comps[L] = polygons_of(g)
            trees[L] = STRtree(comps[L]) if comps[L] else None
        uf = _UF()
        touched: List[List[Tuple[str, int]]] = []
        for j in self.joints:
            pt = Point(j.x, j.y)
            ids = self._containing(comps, trees, pt, j.layers)
            touched.append(ids)
            for a, b in zip(ids, ids[1:]):
                uf.union(a, b)
        snap = _Snapshot(comps, trees, uf, touched)
        if len(self._cache) > 64:
            self._cache.clear()
        self._cache[key] = snap
        return snap

    @staticmethod
    def _containing(
        comps: Dict[str, List[BaseGeometry]], trees: Dict[str, Any], geom: BaseGeometry, layers
    ) -> List[Tuple[str, int]]:
        out = []
        for L in layers:
            tree = trees.get(L)
            if tree is None:
                continue
            for i in tree.query(geom, predicate="intersects"):
                out.append((L, int(i)))
        return out

    def pad_islands(self, snap: _Snapshot, pads: Sequence[PadInfo]) -> Set[Any]:
        out: Set[Any] = set()
        for p in pads:
            for L, g in p.geoms.items():
                if L not in snap.comps:
                    continue
                for ident in self._containing(
                    snap.comps, snap.trees, g.representative_point(), [L]
                ):
                    out.add(snap.uf.find(ident))
        return out

    def connected(self, r: float, srcs: Sequence[PadInfo], sinks: Sequence[PadInfo]) -> bool:
        snap = self.snapshot(r)
        return bool(self.pad_islands(snap, srcs) & self.pad_islands(snap, sinks))

    # ------------------------------------------------------------------ bottleneck

    def bottleneck(
        self, srcs: Sequence[PadInfo], sinks: Sequence[PadInfo], rmax: float, iterations: int = 10
    ) -> Dict[str, Any]:
        if not self.connected(0.0, srcs, sinks):
            return {"connected": False}
        if self.connected(rmax, srcs, sinks):
            return {"connected": True, "width": 2 * rmax, "atLeast": True}
        lo, hi = 0.0, rmax
        for _ in range(iterations):
            mid = (lo + hi) / 2
            if self.connected(mid, srcs, sinks):
                lo = mid
            else:
                hi = mid
        return {"connected": True, "width": 2 * lo, "at": self._where(lo, hi, srcs)}

    def _where(self, lo: float, hi: float, srcs: Sequence[PadInfo]) -> Optional[Dict[str, Any]]:
        """The gap that opens between the source side and the rest going from ``lo`` to ``hi``."""
        s_lo, s_hi = self.snapshot(lo), self.snapshot(hi)
        src_lo = self.pad_islands(s_lo, srcs)
        src_hi = self.pad_islands(s_hi, srcs)
        best: Optional[Tuple[float, float, float, str]] = None
        for L in self.layers:
            lo_side = [g for i, g in enumerate(s_lo.comps[L]) if s_lo.uf.find((L, i)) in src_lo]
            if not lo_side:
                continue
            reach = unary_union(lo_side)
            a_parts, b_parts = [], []
            for i, g in enumerate(s_hi.comps[L]):
                if not g.intersects(reach):
                    continue
                (a_parts if s_hi.uf.find((L, i)) in src_hi else b_parts).append(g)
            if not a_parts or not b_parts:
                continue
            pa, pb = nearest_points(unary_union(a_parts), unary_union(b_parts))
            d = pa.distance(pb)
            if best is None or d < best[0]:
                best = (d, (pa.x + pb.x) / 2, (pa.y + pb.y) / 2, L)
        if best is None:
            return None
        return {"x": round(best[1], 2), "y": round(best[2], 2), "layer": best[3]}

    # ------------------------------------------------------------------ layer changes

    def narrow_length(
        self, r: float, srcs: Sequence[PadInfo], sinks: Sequence[PadInfo], reach: float = 50.0
    ) -> Optional[float]:
        """Length (mm) of the copper narrower than ``2 r`` the current must cross.

        At ``r`` everything narrower than ``2 r`` is gone (pads and vias stay, with their spread
        zone). The islands left are joined by gaps; a gap counts only inside one un-eroded copper
        island (it is bridged by copper). The shortest chain of gaps from the source side to the
        sink side, summed as straight distances, approximates how long the narrow copper is: a
        neck at a fine-pitch pin is a fraction of a millimetre, a whole track tens of mm.
        """
        snap, base = self.snapshot(r), self.snapshot(0.0)
        s_cls = self.pad_islands(snap, srcs)
        t_cls = self.pad_islands(snap, sinks)
        if s_cls & t_cls:
            return 0.0
        edges: Dict[Any, Dict[Any, float]] = defaultdict(dict)
        for L in self.layers:
            comps = snap.comps[L]
            if len(comps) < 2:
                continue
            owner = []
            for g in comps:
                hit = self._containing(base.comps, base.trees, g.representative_point(), [L])
                owner.append(hit[0] if hit else None)
            tree = snap.trees[L]
            for i, g in enumerate(comps):
                ci = snap.uf.find((L, i))
                for j in tree.query(g.buffer(reach), predicate="intersects"):
                    j = int(j)
                    if j <= i or owner[i] is None or owner[i] != owner[j]:
                        continue
                    cj = snap.uf.find((L, j))
                    if ci == cj:
                        continue
                    d = g.distance(comps[j])
                    if d < edges[ci].get(cj, INF):
                        edges[ci][cj] = d
                        edges[cj][ci] = d
        dist: Dict[Any, float] = {}
        heap: List[Tuple[float, int, Any]] = []
        tie = 0
        for s in s_cls:
            dist[s] = 0.0
            heap.append((0.0, tie, s))
            tie += 1
        heapq.heapify(heap)
        while heap:
            d, _, u = heapq.heappop(heap)
            if u in t_cls:
                return d
            if d > dist.get(u, INF):
                continue
            for v, w in edges.get(u, {}).items():
                nd = d + w
                if nd < dist.get(v, INF):
                    dist[v] = nd
                    heapq.heappush(heap, (nd, tie, v))
                    tie += 1
        return None

    def via_groups(self, srcs: Sequence[PadInfo], sinks: Sequence[PadInfo]) -> Dict[str, Any]:
        """Max-flow via capacity source -> sink and the via groups of the widest path."""
        snap = self.snapshot(0.0)
        groups: Dict[Tuple[Any, Any], Dict[str, Any]] = {}
        for j, ids in zip(self.joints, snap.touched):
            for i, a in enumerate(ids):
                for b in ids[i + 1 :]:
                    if a[0] == b[0]:
                        continue
                    key = (a, b) if a < b else (b, a)
                    g = groups.setdefault(key, {"joints": [], "amps": 0.0})
                    g["joints"].append(j)
                    g["amps"] += via_amps(j.drill)
        s_nodes = self._pad_nodes(snap, srcs)
        t_nodes = self._pad_nodes(snap, sinks)
        if s_nodes & t_nodes:
            return {"capacity": None, "groups": []}
        adj: Dict[Any, Dict[Any, float]] = defaultdict(dict)
        for (a, b), g in groups.items():
            adj[a][b] = adj[a].get(b, 0.0) + g["amps"]
            adj[b][a] = adj[b].get(a, 0.0) + g["amps"]
        capacity = _max_flow(adj, s_nodes, t_nodes)
        path = _widest_path(adj, s_nodes, t_nodes)
        out_groups = []
        for a, b in zip(path, path[1:]):
            key = (a, b) if a < b else (b, a)
            grp = groups.get(key)
            if not grp:
                continue
            js = grp["joints"]
            cx = sum(j.x for j in js) / len(js)
            cy = sum(j.y for j in js) / len(js)
            vias = [j for j in js if j.kind == "via"]
            out_groups.append(
                {
                    "layers": f"{a[0]}>{b[0]}",
                    "vias": len(vias),
                    "holes": len(js) - len(vias),
                    "capacityA": round(grp["amps"], 2),
                    "text": f"{len(js)}x = {grp['amps']:.1f} A",
                    "at": {"x": round(cx, 2), "y": round(cy, 2)},
                    "_joints": js,
                    "_layers": (a[0], b[0]),
                }
            )
        return {"capacity": capacity, "groups": out_groups}

    def _pad_nodes(self, snap: _Snapshot, pads: Sequence[PadInfo]) -> Set[Tuple[str, int]]:
        """Islands (not union-find classes) the pads sit on."""
        out: Set[Tuple[str, int]] = set()
        for p in pads:
            for L, g in p.geoms.items():
                if L in snap.comps:
                    out.update(
                        self._containing(snap.comps, snap.trees, g.representative_point(), [L])
                    )
        return out


def _max_flow(adj: Dict[Any, Dict[Any, float]], sources: Set[Any], sinks: Set[Any]) -> float:
    """Edmonds-Karp on an undirected capacity graph (super source / sink with inf edges)."""
    S, T = ("__S__",), ("__T__",)
    cap: Dict[Any, Dict[Any, float]] = defaultdict(dict)
    for a, nbrs in adj.items():
        for b, c in nbrs.items():
            cap[a][b] = cap[a].get(b, 0.0) + c
    for s in sources:
        cap[S][s] = INF
        cap[s].setdefault(S, 0.0)
    for t in sinks:
        cap[t][T] = INF
        cap[T].setdefault(t, 0.0)
    flow = 0.0
    for _ in range(10000):
        prev: Dict[Any, Any] = {S: None}
        q = deque([S])
        while q and T not in prev:
            u = q.popleft()
            for v, c in cap[u].items():
                if c > 1e-9 and v not in prev:
                    prev[v] = u
                    q.append(v)
        if T not in prev:
            break
        push, v = INF, T
        while prev[v] is not None:
            push = min(push, cap[prev[v]][v])
            v = prev[v]
        if push == INF:
            return INF
        v = T
        while prev[v] is not None:
            u = prev[v]
            cap[u][v] -= push
            cap[v][u] = cap[v].get(u, 0.0) + push
            v = u
        flow += push
    return flow


def _widest_path(adj: Dict[Any, Dict[Any, float]], sources: Set[Any], sinks: Set[Any]) -> List:
    """Path source -> sink maximising its smallest edge capacity (fewest edges on ties)."""
    best: Dict[Any, Tuple[float, int]] = {}
    prev: Dict[Any, Any] = {}
    heap: List[Tuple[float, int, int, Any]] = []
    tie = 0
    for s in sources:
        best[s] = (INF, 0)
        heapq.heappush(heap, (-INF, 0, tie, s))
        tie += 1
    while heap:
        negw, hops, _, u = heapq.heappop(heap)
        w = -negw
        if (w, -hops) < (best[u][0], -best[u][1]):
            continue
        if u in sinks:
            out = [u]
            while out[-1] in prev:
                out.append(prev[out[-1]])
            return out[::-1]
        for v, c in adj.get(u, {}).items():
            cand = (min(w, c), hops + 1)
            old = best.get(v)
            if old is None or (cand[0], -cand[1]) > (old[0], -old[1]):
                best[v] = cand
                prev[v] = u
                heapq.heappush(heap, (-cand[0], cand[1], tie, v))
                tie += 1
    return []


# ----------------------------------------------------------------------------- one path


@dataclass
class CheckOptions:
    delta_t: float = DEFAULT_DELTA_T
    oz_outer: float = DEFAULT_OZ["outer"]
    oz_inner: float = DEFAULT_OZ["inner"]
    spread: float = DEFAULT_SPREAD_MM
    tolerance: float = DEFAULT_TOLERANCE
    max_neck: float = DEFAULT_MAX_NECK_MM

    def need(self, amps: float, layer: Optional[str] = None) -> float:
        inner = not is_outer(layer)
        return ipc_width(amps, self.delta_t, self.oz_inner if inner else self.oz_outer, inner)

    def carries(self, width: float, layer: Optional[str] = None) -> float:
        inner = not is_outer(layer)
        return ipc_amps(width, self.delta_t, self.oz_inner if inner else self.oz_outer, inner)


def resolve_pads(nc: NetCopper, labels: Sequence[str]) -> Tuple[List[PadInfo], List[str]]:
    """Pads of ``nc`` named by 'REF.PAD' or 'REF' (all its pads on the net); unknown labels."""
    by_label = nc.pads_by_label()
    out: List[PadInfo] = []
    missing: List[str] = []
    for lab in labels:
        if lab in by_label:
            out += by_label[lab]
            continue
        hits = [p for p in nc.pads if p.ref == lab]
        if hits:
            out += hits
        else:
            missing.append(lab)
    return out, missing


def check_path(analyzer: PathAnalyzer, spec: Dict[str, Any], opts: CheckOptions) -> Dict[str, Any]:
    """The check_current row of one path (see the module docstring)."""
    nc = analyzer.nc
    amps = float(spec["amps"])
    row: Dict[str, Any] = {
        "net": nc.net,
        "from": spec["from"],
        "to": spec["to"],
        "amps": amps,
    }
    if spec.get("source"):
        row["source"] = spec["source"]
    srcs, miss_s = resolve_pads(nc, spec["from"])
    sinks, miss_t = resolve_pads(nc, spec["to"])
    if miss_s or miss_t:
        row.update(
            status="flagged",
            flags=["badPads"],
            reason=f"pads not on net {nc.net}: {', '.join(miss_s + miss_t)}",
        )
        return row
    need_outer = opts.need(amps, "F.Cu")
    need_inner = opts.need(amps, "In1.Cu")
    row["needMm"] = {"outer": round(need_outer, 3), "inner": round(need_inner, 3)}
    rmax = max(1.2, need_outer)
    bn = analyzer.bottleneck(srcs, sinks, rmax)
    if not bn["connected"]:
        row.update(
            status="flagged",
            flags=["noPath"],
            reason="NO PATH: the source and sink copper are not connected (not routed, or a "
            "zone link with stale fills)",
        )
        return row
    flags: List[str] = []
    width = bn["width"]
    at = bn.get("at")
    layer = at["layer"] if at else None
    need = opts.need(amps, layer)
    row["bottleneckMm"] = round(width, 3)
    if bn.get("atLeast"):
        row["bottleneckAtLeast"] = True
    if at:
        row["bottleneckAt"] = at
    row["carriesA"] = round(opts.carries(width, layer), 2)
    if width < need * opts.tolerance and not bn.get("atLeast"):
        narrow = analyzer.narrow_length(need * opts.tolerance / 2, srcs, sinks)
        row["narrowMm"] = round(narrow, 2) if narrow is not None else None
        if narrow is None or narrow > opts.max_neck:
            flags.append("narrow")
        else:
            row["shortNeck"] = True
    vg = analyzer.via_groups(srcs, sinks)
    cap = vg["capacity"]
    groups = vg["groups"]
    if cap is not None:
        row["viaCapacityA"] = round(cap, 2) if cap != INF else None
        row["layerChanges"] = [
            {k: v for k, v in g.items() if not k.startswith("_")} for g in groups
        ]
        if cap < amps - 1e-6:
            flags.append("via")
    row["_groups"] = groups
    row["status"] = "flagged" if flags else "ok"
    row["flags"] = flags
    return row


def flag_hint(row: Dict[str, Any], room: Optional[Dict[str, int]] = None) -> Optional[str]:
    """A one-line reading of a flagged row (placement hint for power_finish)."""
    if row.get("status") != "flagged":
        return None
    flags = row.get("flags") or []
    parts = []
    if "noPath" in flags or "badPads" in flags:
        return row.get("reason")
    if "narrow" in flags:
        at = row.get("bottleneckAt") or {}
        where = f" at ({at.get('x')}, {at.get('y')}) {at.get('layer')}" if at else ""
        need = (row.get("needMm") or {}).get(
            "outer" if is_outer(at.get("layer") if at else None) else "inner"
        )
        parts.append(
            f"bottleneck {row.get('bottleneckMm')} mm{where}, needs {need} mm for {row['amps']} A"
        )
    if "via" in flags:
        cap = row.get("viaCapacityA") or 0.0
        txt = f"layer change carries {cap} A of {row['amps']} A"
        if room is not None:
            txt += (
                f"; path needs {room.get('needed', 0)} more via(s), there is room for "
                f"{room.get('placed', 0)}"
            )
        parts.append(txt)
    hint = "; ".join(parts)
    if room is not None and room.get("placed", 0) < room.get("needed", 0):
        hint += "; consider re-placing"
    elif "narrow" in flags:
        hint += "; widen the copper there or re-place"
    return hint


# ----------------------------------------------------------------------------- corridors


def corridor_polygons(
    nc: NetCopper, layer: str, width: float, simplify: float = 0.02, min_area: float = 0.3
) -> List[Polygon]:
    """The net's routed centrelines on ``layer`` buffered to ``width`` (round caps/joins), plus
    a disc of the same width at each of its vias; holes dropped (the fill keeps clearance)."""
    shapes: List[BaseGeometry] = []
    for t in nc.tracks:
        if t.layer == layer and math.dist(t.a, t.b) > 1e-9:
            shapes.append(LineString([t.a, t.b]).buffer(width / 2, 8, cap_style=1, join_style=1))
    if not shapes:
        return []
    for v in nc.vias:
        if layer in v.layers:
            shapes.append(Point(v.x, v.y).buffer(width / 2, 16))
    u = unary_union(shapes).simplify(simplify)
    out = []
    for p in polygons_of(u):
        if p.area < min_area:
            continue
        out.append(Polygon(p.exterior.coords))
    return out


def path_copper(
    nc: NetCopper, specs: Sequence[Dict[str, Any]], tol: float = 0.005
) -> Dict[str, Any]:
    """The tracks and vias of ``nc`` that lie on a copper path from a spec's ``from`` pads to
    its ``to`` pads (MCP_ISSUES #97): a sense divider or decap branch hanging off a power trunk
    is not part of the current path and must not be buffered or widened.

    Topology, not overlap (three tracks meeting at a junction all overlap each other, which
    would make every branch a loop): nodes are junctions (track ends within ``tol``, a track
    end landing on another track: a T, which splits that track), vias, pads and zone fills
    (anything touching one of these is that node); each track is a chain of edges between the
    nodes along it (a via or pad it passes over splits it too). Every node that is not a from /
    to pad and has at most one edge is pruned, repeatedly, so dead-end branches fall away down
    to their junction; the edges left in a component holding both a from and a to pad are the
    path. Returns ``{"tracks": {index}, "vias": {index}, "found": bool, "missing": [labels]}``
    (indexes into ``nc.tracks`` / ``nc.vias``); ``found`` is False when no spec's ends are
    joined by copper yet."""
    uf = _UF()
    tracks = nc.tracks
    via_discs = [Point(v.x, v.y).buffer(max(v.d, 1e-4) / 2, 12) for v in nc.vias]
    pad_geo: List[Tuple[int, str, BaseGeometry]] = [
        (i, L, g) for i, p in enumerate(nc.pads) for L, g in p.geoms.items() if g is not None
    ]
    zone_geo: List[Tuple[str, BaseGeometry]] = [
        (L, g) for L, polys in nc.zones.items() for g in polys if g is not None
    ]
    # attachments along each track: (parameter 0..1, node key)
    attach: Dict[int, List[Tuple[float, Any]]] = {
        i: [(0.0, ("e", i, 0)), (1.0, ("e", i, 1))] for i in range(len(tracks))
    }

    def proj(p: Tuple[float, float], t: TrackInfo) -> Tuple[float, float]:
        ax, ay = t.a
        dx, dy = t.b[0] - ax, t.b[1] - ay
        l2 = dx * dx + dy * dy
        u = 0.0 if l2 == 0 else max(0.0, min(1.0, ((p[0] - ax) * dx + (p[1] - ay) * dy) / l2))
        return u, math.hypot(ax + u * dx - p[0], ay + u * dy - p[1])

    # track ends: junctions, vias, pads, zones, T onto another track
    cell = max(tol, 1e-4) * 2
    buckets: Dict[Tuple[str, int, int], List[Tuple[int, int]]] = defaultdict(list)
    for i, t in enumerate(tracks):
        for k, p in ((0, t.a), (1, t.b)):
            buckets[(t.layer, int(p[0] // cell), int(p[1] // cell))].append((i, k))
    for i, t in enumerate(tracks):
        for k, p in ((0, t.a), (1, t.b)):
            key = ("e", i, k)
            gx, gy = int(p[0] // cell), int(p[1] // cell)
            for dx in (-1, 0, 1):
                for dy in (-1, 0, 1):
                    for j, kk in buckets.get((t.layer, gx + dx, gy + dy), ()):
                        q = tracks[j].a if kk == 0 else tracks[j].b
                        if (j, kk) != (i, k) and math.dist(p, q) <= tol:
                            uf.union(key, ("e", j, kk))
            pt = Point(p)
            for vi, v in enumerate(nc.vias):
                if t.layer in v.layers and via_discs[vi].covers(pt):
                    uf.union(key, ("v", vi))
            for pi, L, g in pad_geo:
                if L == t.layer and g.covers(pt):
                    uf.union(key, ("p", pi))
            for zi, (L, g) in enumerate(zone_geo):
                if L == t.layer and g.covers(pt):
                    uf.union(key, ("z", zi))
            for j, o in enumerate(tracks):
                if j == i or o.layer != t.layer:
                    continue
                u, d = proj(p, o)
                if d <= o.width / 2 + tol and min(math.dist(p, o.a), math.dist(p, o.b)) > max(
                    tol, o.width / 2
                ):
                    attach[j].append((u, key))
    # vias and pads a track passes over without ending in them
    for j, o in enumerate(tracks):
        line = LineString([o.a, o.b]) if math.dist(o.a, o.b) > 1e-9 else Point(o.a)
        for vi, v in enumerate(nc.vias):
            if o.layer in v.layers:
                u, d = proj((v.x, v.y), o)
                if d <= o.width / 2 + v.d / 2 and 0.0 < u < 1.0:
                    attach[j].append((u, ("v", vi)))
        for pi, L, g in pad_geo:
            if L == o.layer and line.intersects(g):
                c = nc.pads[pi].center
                u, _d = proj(c, o)
                if 0.0 < u < 1.0:
                    attach[j].append((u, ("p", pi)))
    # contacts without a track: via in a pad, via / pad in a zone fill, layers of a pad
    for vi, v in enumerate(nc.vias):
        for pi, L, g in pad_geo:
            if L in v.layers and via_discs[vi].intersects(g):
                uf.union(("v", vi), ("p", pi))
        for zi, (L, g) in enumerate(zone_geo):
            if L in v.layers and g.covers(Point(v.x, v.y)):
                uf.union(("v", vi), ("z", zi))
    for pi, L, g in pad_geo:
        for zi, (ZL, zg) in enumerate(zone_geo):
            if ZL == L and zg.intersects(g):
                uf.union(("p", pi), ("z", zi))
    # edges
    edges: List[Tuple[Any, Any, int]] = []
    for i, lst in attach.items():
        nodes_on = [uf.find(k) for _u, k in sorted(lst, key=lambda e: e[0])]
        for a, b in zip(nodes_on, nodes_on[1:]):
            if a != b:
                edges.append((a, b, i))
    out_tracks: Set[int] = set()
    out_vias: Set[int] = set()
    missing: List[str] = []
    found = False
    pad_index = {id(p): i for i, p in enumerate(nc.pads)}
    for spec in specs:
        frm, to = spec.get("from") or [], spec.get("to") or []
        src, miss_a = resolve_pads(nc, [frm] if isinstance(frm, str) else frm)
        dst, miss_b = resolve_pads(nc, [to] if isinstance(to, str) else to)
        missing += miss_a + miss_b
        if not src or not dst:
            continue
        src_n = {uf.find(("p", pad_index[id(p)])) for p in src}
        dst_n = {uf.find(("p", pad_index[id(p)])) for p in dst}
        terminals = src_n | dst_n
        alive_e = set(range(len(edges)))
        inc: Dict[Any, Set[int]] = defaultdict(set)
        for ei, (a, b, _t) in enumerate(edges):
            inc[a].add(ei)
            inc[b].add(ei)
        todo = deque(n for n in inc if len(inc[n]) <= 1 and n not in terminals)
        while todo:
            n = todo.popleft()
            for ei in list(inc[n]):
                if ei not in alive_e:
                    continue
                alive_e.discard(ei)
                a, b, _t = edges[ei]
                m = b if a == n else a
                inc[m].discard(ei)
                if len(inc[m]) <= 1 and m not in terminals:
                    todo.append(m)
            inc[n] = set()
        adj: Dict[Any, List[int]] = defaultdict(list)
        for ei in alive_e:
            a, b, _t = edges[ei]
            adj[a].append(ei)
            adj[b].append(ei)
        seen: Set[Any] = set()
        for s in src_n:
            if s in seen:
                continue
            comp_n = {s}
            comp_e: Set[int] = set()
            stack = [s]
            while stack:
                u = stack.pop()
                for ei in adj[u]:
                    comp_e.add(ei)
                    a, b, _t = edges[ei]
                    w = b if a == u else a
                    if w not in comp_n:
                        comp_n.add(w)
                        stack.append(w)
            seen |= comp_n
            if comp_n & dst_n:
                found = True
                out_tracks |= {edges[ei][2] for ei in comp_e}
                out_vias |= {vi for vi in range(len(nc.vias)) if uf.find(("v", vi)) in comp_n}
    return {"tracks": out_tracks, "vias": out_vias, "found": found, "missing": sorted(set(missing))}


def rect_polygon(x0: float, y0: float, x1: float, y1: float) -> Polygon:
    return box(min(x0, x1), min(y0, y1), max(x0, x1), max(y0, y1))


def iter_rows(rows: Iterable[Dict[str, Any]]) -> Iterable[Dict[str, Any]]:
    """Rows without private keys (``_groups``), for replies."""
    for r in rows:
        yield {k: v for k, v in r.items() if not k.startswith("_")}
