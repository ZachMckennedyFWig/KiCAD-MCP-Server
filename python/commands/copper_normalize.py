"""Same-net copper debris that DRC never reports (MCP_ISSUES #131 and its update).

``audit_copper_geometry`` (read-only) lists, with uuids:

* ``freeEnds``: a track end that touches nothing at its exact point (no other anchor, no pad,
  via, zone fill or track body under it);
* ``overshoots``: a free end whose own track body runs past a junction (another same-net
  item's anchor lies on it): KiCad counts it connected because the copper overlaps;
* ``offCentreVia``: a track end inside a via but more than 0.03 mm from its centre (the via
  moved, the old end stayed);
* ``duplicates``: a segment lying on another same-net segment of the same layer and at least
  its width (doubled routes);
* ``nearZero``: segments shorter than 0.01 mm;
* ``acuteCorners``: two same-net ends meeting at under 89 degrees away from pads and vias
  (V spikes);
* ``islands``: same-net copper connected to no pad (signal nets; plane nets are left out).

``normalize_copper`` repairs them (ports of the BC_Player v3 scripts ``copper_lint_scan.py``,
``copper_clean_plan.py`` and ``copper_fixups.py``):

1. geometry repair, updating the model as it goes (a snapped end is seen by the next check,
   so two ends never swap places and still miss): ends off-centre in a via are moved to its
   centre (``recentre``), near-miss ends are snapped onto the other track's end (``snap``);
2. near-zero segments (their neighbours' ends moved onto the remaining point) and covered
   duplicates are deleted while the net's pad groups stay the same under the **strict**
   topology (end to end, a real T, a via centre, a pad end that is not a track joint), so a
   route made of sub-width router segments is not hollowed out;
3. ``redundant`` (opt-in): greedy pruning of signal-net items whose removal keeps the strict
   pad groups (stubs, parallel duplicate routes, stray vias);
4. overshoots are trimmed back to the last junction on the track;
5. dead islands (no pad, signal net) are removed whole.

Connectivity follows KiCad's own rules: track ends join by anchor-in-shape, pads, vias and
zone fills join by copper overlap, and pads that share a number in one footprint are separate
items. Every edited track is checked against other-net copper with the project's clearance
rules (``utils.clearance_model``): an edit may not come closer than the rule, or than it
already was. Each touched net is verified on both the anchor model and the overlap model
(same pad groups, no new island); a net that fails keeps its copper as it was
(``netsRolledBack``). After the edit the board's own connectivity is rebuilt; if its
unconnected count rose, the nets responsible are rolled back one at a time.
"""

from __future__ import annotations

import logging
import math
import time
from collections import defaultdict
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Set, Tuple

from utils import copper_geometry as cg

logger = logging.getLogger("kicad_interface")

Pt = Tuple[float, float]

COINC = 0.002  # two anchors this close are one joint (mm)
TOL = 1e-4  # anchor-in-shape tolerance (mm)
NEAR_ZERO = 0.01
OFF_CENTRE = 0.03
RECENTRE_MIN = 0.005
DUP_TOL = 0.01
ACUTE_DEG = 89.0
SNAP_SLACK = 0.01
CLEARANCE_EPS = 1e-6

AUDIT_CATEGORIES = (
    "freeEnds",
    "overshoots",
    "offCentreVia",
    "duplicates",
    "nearZero",
    "acuteCorners",
    "islands",
)
FIX_CATEGORIES = (
    "recentre",
    "snap",
    "nearZero",
    "duplicates",
    "redundant",
    "overshoots",
    "islands",
)
DEFAULT_FIX = ("recentre", "snap", "nearZero", "duplicates", "overshoots", "islands")


def _fail(message: str, details: Any = None) -> Dict[str, Any]:
    out: Dict[str, Any] = {"success": False, "message": message}
    if details is not None:
        out["errorDetails"] = details
    return out


def _r(v: float, nd: int = 3) -> float:
    return round(float(v), nd)


def _pt(p: Pt) -> List[float]:
    return [_r(p[0], 4), _r(p[1], 4)]


# ============================================================================ the model


class Item:
    """One copper item of the model: kind T (track segment), A (arc, never edited), V (via),
    P (pad, one per layer group), Z (zone fill on one layer). ``core`` is the exact centre
    geometry (a LineString, Point or Polygon) and ``r`` the radius around it, so the copper is
    ``core.buffer(r)`` and every distance is exact."""

    __slots__ = (
        "kind",
        "net",
        "layers",
        "core",
        "r",
        "a",
        "b",
        "uuid",
        "locked",
        "w",
        "ref",
        "idx",
        "obj",
    )

    def __init__(
        self,
        kind: str,
        net: str,
        layers: Iterable[str],
        core: Any = None,
        r: float = 0.0,
        a: Optional[Pt] = None,
        b: Optional[Pt] = None,
        uuid: str = "",
        locked: bool = False,
        w: float = 0.0,
        ref: str = "",
        obj: Any = None,
    ) -> None:
        self.kind = kind
        self.net = net
        self.layers = frozenset(layers)
        self.r = float(r)
        self.uuid = uuid
        self.locked = bool(locked)
        self.w = float(w)
        self.ref = ref
        self.idx = -1
        self.obj = obj
        self.a: Pt = a if a is not None else (0.0, 0.0)
        self.b: Pt = b if b is not None else self.a
        self.core = core
        if core is None:
            self.set_ends(self.a, self.b)

    def set_ends(self, a: Pt, b: Pt) -> None:
        from shapely.geometry import LineString, Point

        self.a, self.b = (float(a[0]), float(a[1])), (float(b[0]), float(b[1]))
        if self.kind in ("T", "A") and math.dist(self.a, self.b) > 1e-9:
            self.core = LineString([self.a, self.b])
        else:
            self.core = Point(self.a)

    @property
    def anchors(self) -> List[Pt]:
        if self.kind in ("T", "A"):
            return [self.a, self.b]
        if self.kind in ("V", "P"):
            return [self.a]
        return []

    @property
    def length(self) -> float:
        return math.dist(self.a, self.b) if self.kind in ("T", "A") else 0.0

    def editable(self, include_locked: bool) -> bool:
        return self.kind in ("T", "V") and bool(self.uuid) and (include_locked or not self.locked)

    def contains(self, p: Pt) -> bool:
        from shapely.geometry import Point

        return bool(self.core.distance(Point(p)) <= self.r + TOL)

    def gap(self, other: "Item") -> float:
        return float(self.core.distance(other.core)) - self.r - other.r

    def bounds(self, pad: float = 0.0) -> Tuple[float, float, float, float]:
        x0, y0, x1, y1 = self.core.bounds
        e = self.r + pad
        return (x0 - e, y0 - e, x1 + e, y1 + e)

    def label(self) -> str:
        return self.uuid[:8] if self.uuid else self.ref

    def copy(self) -> "Item":
        it = Item(
            self.kind,
            self.net,
            self.layers,
            core=self.core,
            r=self.r,
            a=self.a,
            b=self.b,
            uuid=self.uuid,
            locked=self.locked,
            w=self.w,
            ref=self.ref,
            obj=self.obj,
        )
        it.idx = self.idx
        return it


class Model:
    """Every copper item of the board, by net, plus which nets carry a copper zone."""

    def __init__(self, items: Sequence[Item], zone_nets: Iterable[str] = ()) -> None:
        self.items = list(items)
        for i, it in enumerate(self.items):
            it.idx = i
        self.zone_nets = set(zone_nets)
        self.by_net: Dict[str, List[Item]] = defaultdict(list)
        for it in self.items:
            if it.net:
                self.by_net[it.net].append(it)
        self.by_uuid = {it.uuid: it for it in self.items if it.uuid}

    def clone(self) -> "Model":
        return Model([it.copy() for it in self.items], self.zone_nets)


def _shape_item(s: cg.Shape) -> Tuple[Any, float]:
    """(core, r) of a copper_geometry Shape."""
    from shapely.geometry import LineString, Point, Polygon, box

    g = s.geom
    if s.kind == "circle":
        return Point(g[0], g[1]), float(g[2])
    if s.kind == "rect":
        return box(*g), 0.0
    if s.kind == "capsule":
        if (g[0], g[1]) == (g[2], g[3]):
            return Point(g[0], g[1]), float(g[4])
        return LineString([(g[0], g[1]), (g[2], g[3])]), float(g[4])
    poly = Polygon(g[0])
    if not poly.is_valid:
        poly = poly.buffer(0)
    return poly, 0.0


def read_board(board: Any, with_zones: bool = True) -> Model:
    """The model of a pcbnew board (pads with their exact per-layer shapes)."""
    import pcbnew
    from shapely.geometry import LineString, Point, Polygon

    cu = {lid: board.GetLayerName(lid) for lid in board.GetEnabledLayers().CuStack()}
    items: List[Item] = []
    for fp in board.GetFootprints():
        for k, pad in enumerate(fp.Pads()):
            ref = f"{fp.GetReference()}.{pad.GetNumber()}#{k}"
            pos = pad.GetPosition()
            for s in cg.pad_shapes(board, pad, pcbnew, cu):
                if s.role != "pad":
                    continue
                core, r = _shape_item(s)
                items.append(
                    Item(
                        "P",
                        s.net,
                        s.layers,
                        core=core,
                        r=r,
                        a=(cg.mm(pos.x), cg.mm(pos.y)),
                        ref=ref,
                        locked=True,
                    )
                )
    for t in board.GetTracks():
        try:
            cls = t.GetClass()
            net = t.GetNetname() or ""
            uuid = t.m_Uuid.AsString()
            locked = bool(t.IsLocked())
        except Exception:
            continue
        if cls == "PCB_VIA":
            pos = t.GetPosition()
            try:
                d = cg.mm(t.GetWidth(pcbnew.F_Cu))
            except TypeError:
                d = cg.mm(t.GetWidth())
            layers = [n for lid, n in cu.items() if t.IsOnLayer(lid)] or list(cu.values())
            xy = (cg.mm(pos.x), cg.mm(pos.y))
            items.append(
                Item("V", net, layers, Point(xy), d / 2, xy, xy, uuid, locked, d, "", obj=t)
            )
            continue
        layer = cu.get(t.GetLayer())
        if layer is None:
            continue
        w = cg.mm(t.GetWidth())
        a, b = t.GetStart(), t.GetEnd()
        pa, pb = (cg.mm(a.x), cg.mm(a.y)), (cg.mm(b.x), cg.mm(b.y))
        if cls == "PCB_ARC":
            try:
                from commands.routing import _arc_polyline_points

                pts = [(cg.mm(x), cg.mm(y)) for x, y in _arc_polyline_points(t)]
            except Exception:
                pts = [pa, pb]
            core = LineString(pts) if len(pts) >= 2 and pts[0] != pts[-1] else Point(pa)
            items.append(Item("A", net, [layer], core, w / 2, pa, pb, uuid, locked, w, obj=t))
        else:
            items.append(Item("T", net, [layer], None, w / 2, pa, pb, uuid, locked, w, obj=t))
    zone_nets: Set[str] = set()
    for z in board.Zones():
        try:
            if z.GetIsRuleArea() or not z.GetNetname():
                continue
        except Exception:
            continue
        zone_nets.add(z.GetNetname())
        if not with_zones:
            continue
        for lid in z.GetLayerSet().CuStack():
            name = cu.get(lid)
            if name is None:
                continue
            try:
                fill = z.GetFilledPolysList(lid)
            except Exception:
                continue
            for i in range(fill.OutlineCount()):
                outer = cg._poly_points(fill.COutline(i))
                holes = [cg._poly_points(fill.CHole(i, j)) for j in range(fill.HoleCount(i))]
                if len(outer) < 3:
                    continue
                poly = Polygon(outer, [h for h in holes if len(h) >= 3])
                if not poly.is_valid:
                    poly = poly.buffer(0)
                items.append(Item("Z", z.GetNetname(), [name], poly, 0.0, ref=f"#ZONE{len(items)}"))
    return Model(items, zone_nets)


# ============================================================================ topology


class _NetIndex:
    """STRtree over one net's live items."""

    def __init__(self, items: Sequence[Item]) -> None:
        from shapely.strtree import STRtree

        self.items = list(items)
        self.tree = STRtree([it.core for it in self.items]) if self.items else None
        self.maxr = max((it.r for it in self.items), default=0.0)

    def near(self, x0: float, y0: float, x1: float, y1: float) -> List[Item]:
        from shapely.geometry import box

        if self.tree is None:
            return []
        e = self.maxr + TOL
        return [self.items[int(j)] for j in self.tree.query(box(x0 - e, y0 - e, x1 + e, y1 + e))]

    def at(self, p: Pt) -> List[Item]:
        return self.near(p[0] - COINC, p[1] - COINC, p[0] + COINC, p[1] + COINC)


def _shares_layer(x: Item, y: Item) -> bool:
    return bool(x.layers & y.layers)


def _coincident(p: Pt, item: Item) -> bool:
    return any(math.dist(p, a) < COINC for a in item.anchors)


def touches(x: Item, y: Item, mode: str, joints: Optional[Dict[Any, int]] = None) -> bool:
    """Are two same-net items joined? ``mode``: ``overlap`` (any copper overlap), ``loose``
    (KiCad: track ends by anchor-in-shape, pads/vias/zones by copper overlap) or ``strict``
    (topology for pruning: end to end, a real T, a via centre, a pad end that is not a
    joint of two tracks)."""
    if x is y or not _shares_layer(x, y):
        return False
    if x.kind == "P" and y.kind == "P":
        # one pad's layer shapes are one item; other pads join only through copper, even
        # two pads of one footprint with the same number
        return x.ref == y.ref
    if mode == "overlap":
        return x.gap(y) <= TOL
    tracks = ("T", "A")
    if x.kind not in tracks and y.kind not in tracks:
        return x.gap(y) <= TOL  # pads / vias / zones by overlap
    if x.kind not in tracks:
        x, y = y, x
    if mode == "loose":
        if y.kind in tracks:
            return any(y.contains(a) for a in x.anchors) or any(x.contains(a) for a in y.anchors)
        return x.gap(y) <= TOL
    # strict
    if y.kind in tracks:
        for p, q in ((x, y), (y, x)):
            for a in p.anchors:
                if _coincident(a, q):
                    return True
                if q.contains(a) and min(math.dist(a, b) for b in q.anchors) > (p.w + q.w) / 2:
                    return True  # a real T junction
        return False
    if y.kind == "V":
        if any(math.dist(a, y.a) < COINC for a in x.anchors):
            return True
        return x.contains(y.a) and min(math.dist(y.a, a) for a in x.anchors) > (x.w + y.w) / 2
    if y.kind == "Z":
        return any(y.contains(a) for a in x.anchors)
    # pad: a track end inside the pad, unless that end is a joint of tracks away from the
    # pad's anchor (then the track belongs to the route passing over the pad)
    for a in x.anchors:
        if y.contains(a):
            key = (min(x.layers), round(a[0], 3), round(a[1], 3))
            if math.dist(a, y.a) < COINC or not joints or joints.get(key, 0) < 2:
                return True
    # the pad's anchor on the track's body, away from the track's ends
    return x.contains(y.a) and min(math.dist(y.a, a) for a in x.anchors) > x.w / 2 + COINC


def adjacency(items: Sequence[Item], mode: str) -> Dict[int, Set[int]]:
    joints: Dict[Any, int] = defaultdict(int)
    for it in items:
        if it.kind in ("T", "A"):
            for a in it.anchors:
                joints[(min(it.layers), round(a[0], 3), round(a[1], 3))] += 1
    idx = _NetIndex(items)
    adj: Dict[int, Set[int]] = defaultdict(set)
    for it in items:
        for o in idx.near(*it.bounds()):
            if o.idx > it.idx and touches(it, o, mode, joints):
                adj[it.idx].add(o.idx)
                adj[o.idx].add(it.idx)
    return adj


def _terminal(it: Item, plane: bool) -> Optional[str]:
    if it.kind in ("P", "Z"):
        return it.ref
    if plane and it.kind == "V":
        return "#PLANE"
    return None


def partition(
    items: Sequence[Item], adj: Dict[int, Set[int]], removed: Set[int], plane: bool
) -> Tuple[frozenset, List[List[int]]]:
    """(the groups of joined terminals (pads, zone fills, plane vias), the islands: components
    with no terminal, as item index lists)."""
    alive = {it.idx: it for it in items if it.idx not in removed}
    seen: Set[int] = set()
    groups = []
    islands: List[List[int]] = []
    for s in alive:
        if s in seen:
            continue
        comp = []
        stack = [s]
        seen.add(s)
        while stack:
            u = stack.pop()
            comp.append(u)
            for v in adj.get(u, ()):
                if v in alive and v not in seen:
                    seen.add(v)
                    stack.append(v)
        terms = {t for t in (_terminal(alive[u], plane) for u in comp) if t}
        if len(terms) > 1:
            groups.append(frozenset(terms))
        if not terms:
            islands.append(comp)
    return frozenset(groups), islands


# ============================================================================ audit


def _proj(p: Pt, a: Pt, b: Pt) -> Tuple[float, float]:
    dx, dy = b[0] - a[0], b[1] - a[1]
    L = dx * dx + dy * dy
    u = 0.0 if L == 0 else ((p[0] - a[0]) * dx + (p[1] - a[1]) * dy) / L
    return u, math.hypot(a[0] + u * dx - p[0], a[1] + u * dy - p[1])


def _end_state(it: Item, k: int, idx: _NetIndex) -> Tuple[str, Any]:
    """How end ``k`` of track ``it`` is joined: joint / pad / via (offset) / zone / tee /
    free (with the junction its body runs past, if any)."""
    E = it.a if k == 0 else it.b
    near = [o for o in idx.near(E[0], E[1], E[0], E[1]) if o is not it and _shares_layer(o, it)]
    if any(o.kind in ("T", "A", "V") and _coincident(E, o) for o in near):
        return "joint", None
    inside = [o for o in near if o.contains(E)]
    if any(o.kind == "P" for o in inside):
        return "pad", None
    vias = [o for o in inside if o.kind == "V"]
    if vias:
        v = min(vias, key=lambda o: math.dist(E, o.a))
        return "via", (v, math.dist(E, v.a))
    if any(o.kind == "Z" for o in inside):
        return "zone", None
    if any(o.kind in ("T", "A") for o in inside):
        return "tee", [o for o in inside if o.kind in ("T", "A")]
    return "free", _junction_behind(it, k, idx)


def _junction_behind(it: Item, k: int, idx: _NetIndex) -> Optional[Tuple[Pt, float]]:
    """The farthest anchor of another same-net item on ``it``'s body, measured from its other
    end (the point a free end can be trimmed back to), with u in (0, 1)."""
    if it.kind != "T":
        return None
    E, O = (it.a, it.b) if k == 0 else (it.b, it.a)
    best: Optional[Tuple[Pt, float]] = None
    for o in idx.near(*it.bounds()):
        if o is it or not _shares_layer(o, it):
            continue
        for a in o.anchors:
            if not it.contains(a):
                continue
            u, _d = _proj(a, O, E)
            if 1e-6 < u < 1 - 1e-6 and (best is None or u > best[1]):
                best = ((a[0], a[1]) if o.kind != "P" else _foot(a, O, E), u)
    return best


def _foot(p: Pt, a: Pt, b: Pt) -> Pt:
    u, _ = _proj(p, a, b)
    return (a[0] + u * (b[0] - a[0]), a[1] + u * (b[1] - a[1]))


def _covered_by(it: Item, o: Item) -> bool:
    if o is it or o.kind != "T" or o.layers != it.layers or o.w < it.w - 1e-6:
        return False
    ua, da = _proj(it.a, o.a, o.b)
    ub, db = _proj(it.b, o.a, o.b)
    if not (da < DUP_TOL and db < DUP_TOL and -0.01 <= ua <= 1.01 and -0.01 <= ub <= 1.01):
        return False
    if o.w > it.w + 1e-6 or o.length > it.length + 1e-6:
        return True
    return o.idx < it.idx  # identical: the later one is the duplicate


def _corner_angle(p: Pt, x: Item, y: Item) -> Optional[float]:
    def away(t: Item) -> Pt:
        return t.b if math.dist(t.a, p) < COINC else t.a

    A, B = away(x), away(y)
    u = (A[0] - p[0], A[1] - p[1])
    w = (B[0] - p[0], B[1] - p[1])
    nu, nw = math.hypot(*u), math.hypot(*w)
    if nu < 1e-4 or nw < 1e-4:
        return None
    c = max(-1.0, min(1.0, (u[0] * w[0] + u[1] * w[1]) / nu / nw))
    return math.degrees(math.acos(c))


def _in_scope(it: Item, region: Optional[Tuple[float, float, float, float]]) -> bool:
    if region is None:
        return True
    x0, y0, x1, y1 = it.bounds()
    return not (x1 < region[0] or x0 > region[2] or y1 < region[1] or y0 > region[3])


def audit_model(
    model: Model,
    nets: Optional[Iterable[str]] = None,
    region: Optional[Tuple[float, float, float, float]] = None,
) -> Dict[str, List[Dict[str, Any]]]:
    """Rows per category (see the module docstring)."""
    rows: Dict[str, List[Dict[str, Any]]] = {c: [] for c in AUDIT_CATEGORIES}
    wanted = set(nets) if nets else None
    for net, items in model.by_net.items():
        if wanted is not None and net not in wanted:
            continue
        tracks = [t for t in items if t.kind in ("T", "A") and _in_scope(t, region)]
        if not tracks:
            continue
        idx = _NetIndex(items)
        ends: Dict[Any, List[Item]] = defaultdict(list)
        for t in tracks:
            L = min(t.layers)
            if t.kind == "T" and t.length < NEAR_ZERO:
                rows["nearZero"].append(
                    {"net": net, "layer": L, "uuid": t.uuid, "at": _pt(t.a), "len": _r(t.length, 4)}
                )
            for k in (0, 1):
                E = t.a if k == 0 else t.b
                ends[(L, round(E[0] / COINC), round(E[1] / COINC))].append(t)
                state, info = _end_state(t, k, idx)
                if state == "via" and info[1] > OFF_CENTRE:
                    rows["offCentreVia"].append(
                        {
                            "net": net,
                            "layer": L,
                            "uuid": t.uuid,
                            "via": info[0].uuid,
                            "at": _pt(E),
                            "offMm": _r(info[1]),
                        }
                    )
                elif state == "free":
                    row: Dict[str, Any] = {"net": net, "layer": L, "uuid": t.uuid, "at": _pt(E)}
                    if info is not None:
                        row["junction"] = _pt(info[0])
                        row["overMm"] = _r(math.dist(E, info[0]))
                        rows["overshoots"].append(row)
                    else:
                        rows["freeEnds"].append(row)
            if t.kind == "T" and t.length >= NEAR_ZERO:
                for o in idx.near(*t.bounds()):
                    if _covered_by(t, o):
                        rows["duplicates"].append(
                            {
                                "net": net,
                                "layer": L,
                                "uuid": t.uuid,
                                "by": o.uuid,
                                "at": _pt(t.a),
                                "len": _r(t.length),
                            }
                        )
                        break
        for (L, kx, ky), lst in ends.items():
            if len(lst) != 2 or lst[0] is lst[1]:
                continue
            p = (kx * COINC, ky * COINC)
            p = lst[0].a if math.dist(lst[0].a, p) < math.dist(lst[0].b, p) else lst[0].b
            near = idx.near(p[0], p[1], p[0], p[1])
            if any(
                o.kind in ("V", "P") and o.contains(p) and _shares_layer(o, lst[0]) for o in near
            ):
                continue
            ang = _corner_angle(p, lst[0], lst[1])
            if ang is not None and ang < ACUTE_DEG:
                rows["acuteCorners"].append(
                    {
                        "net": net,
                        "layer": L,
                        "uuids": [lst[0].uuid, lst[1].uuid],
                        "at": _pt(p),
                        "deg": round(ang),
                    }
                )
        if net in model.zone_nets or not any(i.kind == "P" for i in items):
            continue
        _groups, islands = partition(items, adjacency(items, "loose"), set(), False)
        for comp in islands:
            its = [model.items[i] for i in comp]
            if not any(_in_scope(i, region) for i in its):
                continue
            rows["islands"].append(
                {
                    "net": net,
                    "items": len(its),
                    "uuids": [i.uuid for i in its][:12],
                    "at": _pt(its[0].a),
                }
            )
    return rows


# ============================================================================ normalize


class Clearance:
    """Other-net clearance of an edited track: never closer than the rule, or than before."""

    def __init__(self, model: Model, rule: Callable[[Item, Item, str], float]) -> None:
        from shapely.strtree import STRtree

        self.items = [it for it in model.items if it.kind != "Z"]
        self.tree = STRtree([it.core for it in self.items]) if self.items else None
        self.rule = rule
        self.reach = 1.0 + max((it.r for it in self.items), default=0.0)

    def ok(self, old: Item, new: Item) -> Tuple[bool, Optional[str]]:
        from shapely.geometry import box

        if self.tree is None:
            return True, None
        x0, y0, x1, y1 = new.bounds(self.reach)
        for j in self.tree.query(box(x0, y0, x1, y1)):
            o = self.items[int(j)]
            if o.net == new.net or not _shares_layer(o, new):
                continue
            layer = min(o.layers & new.layers)
            need = self.rule(new, o, layer)
            gap = new.gap(o)
            if gap < need - CLEARANCE_EPS and gap < old.gap(o) - CLEARANCE_EPS:
                return False, f"{o.net or 'no net'} {o.label()} at {gap:.3f} < {need:.3f} mm"
        return True, None


def board_rule(board: Any, board_path: Optional[str] = None) -> Callable[[Item, Item, str], float]:
    """Clearance (mm) between two items of different nets from the project's rules."""
    from utils.clearance_model import ClearanceModel

    rules = cg.Rules(board, board_path)
    model = ClearanceModel.for_board(board, rules)
    kinds = {"T": "track", "A": "track", "V": "via", "P": "pad"}

    def rule(a: Item, b: Item, layer: str) -> float:
        return float(
            model.pair(a.net, kinds.get(a.kind, "track"), b.net, kinds.get(b.kind, "pad"), layer)
        )

    return rule


class Plan:
    def __init__(self) -> None:
        self.mods: Dict[str, Tuple[Pt, Pt]] = {}
        self.dels: Dict[str, str] = {}  # uuid -> category
        self.actions: List[Dict[str, Any]] = []
        self.rejected: Dict[str, str] = {}  # net -> reason
        self.skipped: Dict[str, int] = defaultdict(int)

    def nets(self, model: Model) -> Set[str]:
        return {
            model.by_uuid[u].net for u in list(self.mods) + list(self.dels) if u in model.by_uuid
        }

    def drop_net(self, net: str, model: Model, reason: str) -> None:
        for u in [u for u in self.mods if model.by_uuid[u].net == net]:
            del self.mods[u]
        for u in [u for u in self.dels if model.by_uuid[u].net == net]:
            del self.dels[u]
        self.actions = [a for a in self.actions if a.get("net") != net]
        self.rejected[net] = reason


def plan_normalize(
    model: Model,
    nets: Optional[Iterable[str]] = None,
    region: Optional[Tuple[float, float, float, float]] = None,
    categories: Sequence[str] = DEFAULT_FIX,
    include_locked: bool = False,
    clearance: Optional[Clearance] = None,
) -> Plan:
    """What normalize_copper would do (pure: works on a copy of ``model``)."""
    orig = model
    work = model.clone()
    if clearance is not None:
        # check against the plan's current geometry: another net's edit moves with it
        clearance = Clearance(work, clearance.rule)
    plan = Plan()
    cats = set(categories)
    wanted = set(nets) if nets else None
    todo = [
        n
        for n, its in work.by_net.items()
        if (wanted is None or n in wanted)
        and any(i.kind in ("T", "V") and _in_scope(i, region) for i in its)
    ]

    def can_edit(it: Item) -> bool:
        return it.editable(include_locked) and _in_scope(it, region)

    def act(cat: str, it: Item, **extra: Any) -> None:
        plan.actions.append({"action": cat, "net": it.net, "uuid": it.uuid, **extra})

    def try_move(it: Item, a: Pt, b: Pt, cat: str) -> bool:
        if math.dist(a, b) < RECENTRE_MIN:
            plan.skipped[f"{cat}: would collapse the track"] += 1
            return False
        old = it.copy()
        new = it.copy()
        new.set_ends(a, b)
        if clearance is not None:
            ok, why = clearance.ok(old, new)
            if not ok:
                plan.skipped[f"{cat}: clearance"] += 1
                return False
        it.set_ends(a, b)
        plan.mods[it.uuid] = (it.a, it.b)
        return True

    for net in sorted(todo):
        items = work.by_net[net]
        plane = net in work.zone_nets
        # -- 1. geometry repair, updating the model as it goes
        inside_via: List[Item] = []
        if cats & {"recentre", "snap"}:
            idx = _NetIndex(items)
            for it in [t for t in items if t.kind == "T" and can_edit(t)]:
                for k in (0, 1):
                    n_mods = len(plan.mods)
                    state, info = _end_state(it, k, idx)
                    E = it.a if k == 0 else it.b
                    if state == "via" and "recentre" in cats and info[1] > RECENTRE_MIN:
                        c = info[0].a
                        a, b = (c, it.b) if k == 0 else (it.a, c)
                        if math.dist(a, b) < RECENTRE_MIN:
                            # the whole track lies inside the via: drop it (step 2)
                            inside_via.append(it)
                        elif try_move(it, a, b, "recentre"):
                            act("recentre", it, at=_pt(E), to=_pt(c))
                    elif state == "tee" and "snap" in cats:
                        for o in info:
                            F = min(o.anchors, key=lambda p: math.dist(p, E))
                            d = math.dist(F, E)
                            if COINC <= d <= (o.w + it.w) / 2 + SNAP_SLACK:
                                a, b = (F, it.b) if k == 0 else (it.a, F)
                                if try_move(it, a, b, "snap"):
                                    act("snap", it, at=_pt(E), to=_pt(F), mm=_r(d))
                                break
                    if len(plan.mods) != n_mods or it.uuid in plan.mods:
                        idx = _NetIndex(items)  # geometry moved: later checks see it
        # -- 2. near-zero segments and covered duplicates (strict topology)
        adj = adjacency(items, "strict")
        base, _ = partition(items, adj, set(), plane)
        removed: Set[int] = set()

        def removable(group: Sequence[int]) -> bool:
            removed.update(group)
            if partition(items, adj, removed, plane)[0] != base:
                removed.difference_update(group)
                return False
            return True

        for it in inside_via:
            if it.idx in removed or it.uuid in plan.mods:
                continue
            if removable([it.idx]):
                plan.dels[it.uuid] = "recentre"
                act("recentre", it, at=_pt(it.a), deleted=True)
            else:
                plan.skipped["recentre: track inside the via needed for connectivity"] += 1
        if "nearZero" in cats:
            for it in [t for t in items if t.kind == "T" and can_edit(t) and t.length < NEAR_ZERO]:
                # move the neighbours' ends at one end onto the other, then drop the segment
                moved = []
                for o in items:
                    if o is it or o.kind != "T" or o.idx in removed or not _shares_layer(o, it):
                        continue
                    for k in (0, 1):
                        E = o.a if k == 0 else o.b
                        if math.dist(E, it.b) < COINC and math.dist(it.a, it.b) >= COINC:
                            if not can_edit(o):
                                continue
                            a, b = (it.a, o.b) if k == 0 else (o.a, it.a)
                            if try_move(o, a, b, "nearZero"):
                                moved.append(o.uuid)
                if moved:
                    adj = adjacency(items, "strict")
                if removable([it.idx]):
                    plan.dels[it.uuid] = "nearZero"
                    act("nearZero", it, at=_pt(it.a), len=_r(it.length, 4))
                else:
                    plan.skipped["nearZero: needed for connectivity"] += 1
        if "duplicates" in cats:
            tracks = [t for t in items if t.kind == "T"]
            tidx = _NetIndex(tracks)
            for it in sorted(tracks, key=lambda t: (t.w, t.length)):
                if it.idx in removed or not can_edit(it) or it.length < NEAR_ZERO:
                    continue
                for o in tidx.near(*it.bounds()):
                    if o.idx in removed or not _covered_by(it, o):
                        continue
                    if removable([it.idx]):
                        plan.dels[it.uuid] = "duplicates"
                        act("duplicates", it, by=o.uuid, at=_pt(it.a), len=_r(it.length))
                    else:
                        plan.skipped["duplicates: needed for connectivity"] += 1
                    break
        # -- 3. greedy pruning of redundant signal-net copper (opt-in)
        if "redundant" in cats and not plane:
            _prune(items, adj, removed, plane, base, can_edit, plan, act)
        # -- 4. overshoots back to the last junction
        if "overshoots" in cats:
            live = [i for i in items if i.idx not in removed]
            idx = _NetIndex(live)
            for it in [t for t in live if t.kind == "T" and can_edit(t)]:
                for k in (0, 1):
                    state, info = _end_state(it, k, idx)
                    if state != "free" or info is None:
                        continue
                    E, J = (it.a if k == 0 else it.b), info[0]
                    if math.dist(J, it.b if k == 0 else it.a) < RECENTRE_MIN:
                        continue
                    a, b = (J, it.b) if k == 0 else (it.a, J)
                    if try_move(it, a, b, "overshoots"):
                        act("overshoots", it, at=_pt(E), to=_pt(J), mm=_r(math.dist(E, J)))
                        idx = _NetIndex(live)
        # -- 5. dead islands, whole
        if "islands" in cats and not plane and any(i.kind == "P" for i in items):
            live = [i for i in items if i.idx not in removed]
            _g, islands = partition(live, adjacency(live, "loose"), set(), False)
            for comp in islands:
                its = [work.items[i] for i in comp]
                if all(can_edit(i) for i in its):
                    for i in its:
                        removed.add(i.idx)
                        plan.dels[i.uuid] = "islands"
                    act("islands", its[0], items=len(its), uuids=[i.uuid for i in its][:8])
                else:
                    plan.skipped["islands: locked or outside the region"] += 1
        for k_ in removed:
            gone = work.items[k_]
            if gone.uuid and gone.uuid not in plan.dels:
                plan.dels[gone.uuid] = "redundant"
    # -- verify each touched net on the anchor and the overlap model
    for net in sorted(plan.nets(orig)):
        why = verify_net(orig, plan, net)
        if why:
            plan.drop_net(net, orig, why)
    return plan


def _prune(items, adj, removed, plane, base, can_edit, plan, act) -> None:
    """Greedy removal of items / degree-2 chains that keep the strict pad groups
    (copper_clean_plan.py step B for signal nets)."""
    changed = True
    while changed:
        changed = False
        alive = {it.idx: it for it in items if it.idx not in removed}
        deg = {i: len(adj.get(i, set()) & set(alive)) for i in alive}
        movable = [it for it in alive.values() if it.kind in ("T", "V") and can_edit(it)]
        mid = {it.idx for it in movable if deg[it.idx] == 2}
        cands = [[it.idx] for it in movable if deg[it.idx] != 2]
        seen: Set[int] = set()
        for i in mid:
            if i in seen:
                continue
            comp, stack = [], [i]
            seen.add(i)
            while stack:
                u = stack.pop()
                comp.append(u)
                for v in adj.get(u, ()):
                    if v in mid and v not in seen:
                        seen.add(v)
                        stack.append(v)
            cands.append(comp)

        def pref(c: List[int]) -> Tuple[Any, ...]:
            its = [alive[i] for i in c]
            vias = sum(1 for i in its if i.kind == "V")
            ln = sum(i.length for i in its)
            w = min((i.w for i in its if i.kind == "T"), default=1.0)
            return (len(c) > 1 or deg[c[0]] > 1, -vias, w, -ln)

        for c in sorted(cands, key=pref):
            removed.update(c)
            if partition(items, adj, removed, plane)[0] != base:
                removed.difference_update(c)
                continue
            for i in c:
                act("redundant", alive[i], kind=alive[i].kind)
            changed = True
            break


def apply_plan_to_model(model: Model, plan: Plan, net: Optional[str] = None) -> List[Item]:
    """The items of ``net`` (or all) after the plan, as copies."""
    out = []
    for it in model.by_net.get(net, []) if net else model.items:
        if it.uuid in plan.dels:
            continue
        c = it.copy()
        if it.uuid in plan.mods:
            c.set_ends(*plan.mods[it.uuid])
        out.append(c)
    return out


def verify_net(model: Model, plan: Plan, net: str) -> Optional[str]:
    """None when ``net`` keeps its pad groups on both models and gains no island."""
    before = model.by_net.get(net, [])
    after = apply_plan_to_model(model, plan, net)
    plane = net in model.zone_nets
    for mode in ("loose", "overlap"):
        g0, i0 = partition(before, adjacency(before, mode), set(), plane)
        g1, i1 = partition(after, adjacency(after, mode), set(), plane)
        if g1 != g0:
            lost = sorted(min(g) for g in g0 - g1)[:3]
            return f"pad groups change on the {mode} model ({', '.join(lost) or 'split'})"
        if not plane and len(i1) > len(i0):
            return f"would leave a copper island ({mode} model)"
    return None


# ============================================================================ board edits


def _unconnected(board: Any) -> Optional[int]:
    """The board's unconnected count (KiCad's own connectivity, ratsnest recomputed)."""
    try:
        board.BuildConnectivity()
        conn = board.GetConnectivity()
        try:
            conn.RecalculateRatsnest()
        except Exception:
            pass
        return int(conn.GetUnconnectedCount(False))
    except Exception:
        return None


def _kicad_groups(board: Any, nets: Iterable[str]) -> Optional[Dict[str, int]]:
    """Per net: how many separately connected pad groups KiCad's connectivity sees
    (1 = fully joined). None when the connectivity cannot be read."""
    import pcbnew

    wanted = set(nets)
    pads: Dict[str, List[Any]] = defaultdict(list)
    try:
        board.BuildConnectivity()
        conn = board.GetConnectivity()
        for fp in board.GetFootprints():
            for pad in fp.Pads():
                n = pad.GetNetname() or ""
                if n in wanted:
                    pads[n].append(pad)
        out: Dict[str, int] = {}
        for net in wanted:
            seen: Set[str] = set()
            groups = 0
            for pad in pads.get(net, []):
                key = pad.m_Uuid.AsString()
                if key in seen:
                    continue
                groups += 1
                seen.add(key)
                for item in conn.GetConnectedItems(pad):
                    if isinstance(item, pcbnew.PAD):
                        seen.add(item.m_Uuid.AsString())
            out[net] = groups
        return out
    except Exception:
        logger.debug("normalize_copper: KiCad connectivity unavailable", exc_info=True)
        return None


class _Applied:
    """Board edits of one net, undoable until committed."""

    def __init__(self, board: Any) -> None:
        self.board = board
        self.moves: List[Tuple[Any, Any, Any]] = []  # (track, old start, old end)
        self.detached: List[Any] = []

    def undo(self) -> None:
        for t, s, e in reversed(self.moves):
            t.SetStart(s)
            t.SetEnd(e)
        for item in reversed(self.detached):
            self.board.Add(item)
        self.moves.clear()
        self.detached.clear()

    def commit(self) -> None:
        from utils.board_items import delete_board_item

        for item in self.detached:
            self.board.Add(item)
            delete_board_item(self.board, item)
        self.detached.clear()
        self.moves.clear()


def _apply_net(board: Any, model: Model, plan: Plan, net: str) -> _Applied:
    import pcbnew

    from utils.board_items import detach_board_item

    rec = _Applied(board)

    def v(p: Pt) -> Any:
        return pcbnew.VECTOR2I(int(round(p[0] * cg.NM)), int(round(p[1] * cg.NM)))

    for u, (a, b) in plan.mods.items():
        it = model.by_uuid.get(u)
        if it is None or it.net != net or u in plan.dels or it.obj is None:
            continue
        t = it.obj
        rec.moves.append((t, t.GetStart(), t.GetEnd()))
        t.SetStart(v(a))
        t.SetEnd(v(b))
    for u in plan.dels:
        it = model.by_uuid.get(u)
        if it is None or it.net != net or it.obj is None:
            continue
        rec.detached.append(detach_board_item(board, it.obj))
    return rec


# ============================================================================ entry points


def normalize_nets(
    board: Any,
    nets: Optional[Iterable[str]] = None,
    board_path: Optional[str] = None,
    dry_run: bool = False,
    region: Optional[Tuple[float, float, float, float]] = None,
    categories: Sequence[str] = DEFAULT_FIX,
    include_locked: bool = False,
    check_board: bool = True,
) -> Dict[str, Any]:
    """Normalise the copper of ``nets`` (None: every net) on ``board`` in memory (no save).
    Returns {changed, netsTouched, netsRolledBack, actions, skipped, dryRun?}."""
    t0 = time.time()
    model = read_board(board)
    if board_path is None:
        try:
            board_path = board.GetFileName() or None
        except Exception:
            board_path = None
    clearance = Clearance(model, board_rule(board, board_path))
    plan = plan_normalize(model, nets, region, categories, include_locked, clearance)
    out: Dict[str, Any] = {"netsRolledBack": dict(plan.rejected)}
    if not dry_run and (plan.mods or plan.dels):
        touched = sorted(plan.nets(model))
        before = _unconnected(board) if check_board else None
        g0 = _kicad_groups(board, touched) if check_board else None
        applied = {n: _apply_net(board, model, plan, n) for n in touched}
        g1 = _kicad_groups(board, touched) if g0 is not None else None
        if g0 is not None and g1 is not None:
            # KiCad's own connectivity is the judge: a net with more pad groups than before
            # is put back as it was (only that net)
            for net in touched:
                if g1.get(net, 0) > g0.get(net, 0):
                    applied[net].undo()
                    plan.drop_net(
                        net,
                        model,
                        f"KiCad's connectivity splits the net ({g0.get(net)} -> "
                        f"{g1.get(net)} pad groups)",
                    )
        after = _unconnected(board) if before is not None else None
        if before is not None and after is not None and after > before:
            # still worse on the board-wide count: keep nothing of this run
            for net, rec in applied.items():
                if net not in plan.rejected:
                    rec.undo()
                    plan.drop_net(
                        net, model, f"KiCad's unconnected count rose ({before} -> {after})"
                    )
            after = _unconnected(board)
        for net, rec in applied.items():
            if net not in plan.rejected:
                rec.commit()
        try:
            board.BuildConnectivity()
        except Exception:
            pass
        out["netsRolledBack"] = dict(plan.rejected)
        if before is not None:
            out["unconnected"] = {"before": before, "after": after}
    counts: Dict[str, int] = defaultdict(int)
    for a in plan.actions:
        counts[a["action"]] += 1 if a["action"] != "islands" else int(a.get("items", 1))
    deleted = len(plan.dels)
    out.update(
        changed={
            "deleted": deleted,
            "trimmed": counts["overshoots"],
            "snapped": counts["snap"],
            "recentred": counts["recentre"],
            "islands": counts["islands"],
            "duplicates": counts["duplicates"],
            "nearZero": counts["nearZero"],
            "redundant": counts["redundant"],
        },
        netsTouched=sorted(plan.nets(model)),
        actions=plan.actions,
        skipped=dict(plan.skipped),
        seconds=round(time.time() - t0, 2),
    )
    if dry_run:
        out["dryRun"] = True
    return out


def _parse_common(params: Dict[str, Any]) -> Tuple[Optional[List[str]], Any, str, Optional[int]]:
    from utils.rect_params import rect_from_mapping
    from utils.summarize import resolve_limit

    nets = params.get("nets")
    if nets is not None and (
        not isinstance(nets, list) or not all(isinstance(n, str) for n in nets)
    ):
        raise ValueError("nets must be a list of net names")
    region = params.get("region")
    box = None
    if region is not None:
        if not isinstance(region, dict):
            raise ValueError("region must be a rectangle {x1, y1, x2, y2}")
        box = rect_from_mapping(region)
        if box is None:
            raise ValueError("region must be a rectangle {x1, y1, x2, y2}")
    detail = str(params.get("detail") or "summary")
    if detail not in ("summary", "items", "full"):
        raise ValueError("detail must be summary, items or full")
    return nets, box, detail, resolve_limit(params, default=10)


class CopperNormalizeCommands:
    def __init__(self, board_provider: Callable[[], Any]) -> None:
        self._board = board_provider

    def audit_copper_geometry(self, params: Dict[str, Any]) -> Dict[str, Any]:
        board = self._board()
        if board is None:
            return _fail("No board is loaded", "Load or create a board first")
        try:
            nets, box, detail, limit = _parse_common(params)
        except ValueError as exc:
            return _fail("Invalid audit_copper_geometry request", str(exc))
        t0 = time.time()
        try:
            rows = audit_model(read_board(board), nets, box)
        except Exception as exc:
            logger.exception("audit_copper_geometry failed")
            return _fail("audit_copper_geometry failed", f"{type(exc).__name__}: {exc}")
        counts = {k: len(v) for k, v in rows.items()}
        out: Dict[str, Any] = {
            "success": True,
            "counts": counts,
            "total": sum(counts.values()),
            "seconds": round(time.time() - t0, 2),
        }
        if detail == "full":
            limit = None
        listed: Dict[str, Any] = {}
        for k, v in rows.items():
            if not v:
                continue
            listed[k] = v if limit is None else v[:limit]
        out["items"] = listed
        nets_hit: Dict[str, int] = defaultdict(int)
        for v in rows.values():
            for r in v:
                nets_hit[r["net"]] += 1
        out["topNets"] = dict(sorted(nets_hit.items(), key=lambda kv: (-kv[1], kv[0]))[:10])
        out["message"] = (
            f"{out['total']} same-net geometry issue(s): "
            + ", ".join(f"{k} {n}" for k, n in counts.items() if n)
            if out["total"]
            else "no same-net copper debris found"
        )
        if out["total"]:
            out["hint"] = (
                "normalize_copper(dryRun=true) shows the repair; normalize_copper applies it"
            )
        return out

    def normalize_copper(self, params: Dict[str, Any]) -> Dict[str, Any]:
        board = self._board()
        if board is None:
            return _fail("No board is loaded", "Load or create a board first")
        dry = bool(params.get("dryRun", False))
        try:
            nets, box, detail, limit = _parse_common(params)
            cats = params.get("categories")
            if cats is None:
                cats = list(DEFAULT_FIX)
            if not isinstance(cats, list) or not all(c in FIX_CATEGORIES for c in cats):
                raise ValueError(f"categories must be a list of {list(FIX_CATEGORIES)}")
            include_locked = bool(params.get("includeLocked", False))
        except ValueError as exc:
            if dry:
                return {
                    "success": False,
                    "dryRun": True,
                    "message": str(exc),
                    "_skipAutoSave": True,
                }
            return _fail("Invalid normalize_copper request", str(exc))
        try:
            res = normalize_nets(
                board,
                nets,
                dry_run=dry,
                region=box,
                categories=cats,
                include_locked=include_locked,
            )
        except Exception as exc:
            logger.exception("normalize_copper failed")
            err = _fail("normalize_copper failed", f"{type(exc).__name__}: {exc}")
            if dry:
                err["dryRun"] = True
            err["_skipAutoSave"] = True
            return err
        actions = res.pop("actions")
        out: Dict[str, Any] = {"success": True, **res}
        if detail == "full" or limit is None:
            out["items"] = actions
        else:
            out["items"] = actions[:limit]
            if len(actions) > limit:
                out["itemsOmitted"] = len(actions) - limit
        n = len(actions)
        verb = "would change" if dry else "changed"
        out["message"] = (
            f"{verb} {n} item(s) on {len(res['netsTouched'])} net(s); "
            f"{len(res['netsRolledBack'])} net(s) left as they were"
            if n
            else "nothing to normalise"
        )
        if dry or not n:
            out["_skipAutoSave"] = True
        return out


def copper_normalize_routes(board_provider: Callable[[], Any]) -> Dict[str, Callable]:
    cmds = CopperNormalizeCommands(board_provider)
    return {
        "audit_copper_geometry": cmds.audit_copper_geometry,
        "normalize_copper": cmds.normalize_copper,
    }


__all__ = [
    "Item",
    "Model",
    "audit_model",
    "copper_normalize_routes",
    "normalize_nets",
    "plan_normalize",
    "read_board",
    "verify_net",
]
