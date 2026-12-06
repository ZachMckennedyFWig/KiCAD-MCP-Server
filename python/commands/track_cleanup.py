"""Track clean-up after routing: ``dedupe_tracks`` and ``widen_tracks``.

``dedupe_tracks``
    Freerouting's SES import leaves exact duplicate and overlapping collinear track
    fragments (three identical 0.075 mm segments with widths 0.1874 / 0.125 / 0.15 plus a
    chain of 0.03-0.1 mm pieces), and their odd widths trip ``track_width`` DRC. For every
    net and copper layer, straight segments that lie on one line and overlap or touch are
    merged into the fewest segments that cover the same copper path, and exact duplicate
    vias are dropped. A merged chain is split again wherever another item of the net
    (a track or arc end, a via) joins it at a point that no single original fragment
    passed through, so every junction keeps a segment end. Arcs are never changed.

    Width rule (``width``): ``"widest"`` (default) uses the widest candidate that keeps
    clearance to other-net copper over the whole merged segment; the candidates are the
    widths of the fragments the segment replaces plus the net-class track width, all at
    least the board's minimum track width. When no candidate keeps clearance the
    narrowest candidate is used and the segment is listed under ``clearanceLimited``
    (the fragments were already that close). ``"narrowest"`` uses the narrowest fragment
    it replaces, ``"netclass"`` the net-class width; a number uses that width (mm). A
    merged segment is locked when any fragment was.

    Near fine-pitch pads (``skipNearFinePitchMm`` of a pad of a footprint with a pad
    pitch below ``finePitchMm``; ``commands.cleanup_guards``) no merged segment is wider
    than the narrowest fragment it covers, whatever the rule: there ``"widest"`` becomes
    ``"narrowest"`` (MCP_ISSUES #44, a wider merge starved a neighbouring pin's thermal
    spokes).

``widen_tracks``
    Widens straight segments of the given nets towards ``targetWidth`` wherever
    clearance allows: for every other-net pad, track and via near the segment the
    required clearance is taken for that pair (``utils.clearance_model``: net classes,
    ``.kicad_dru`` clearance rules and KiCad's own per-item clearance), plus hole and
    board-edge clearance and track keepouts. Zones are not obstacles (refill afterwards).
    Each segment becomes ``widened`` (target reached), ``limited`` (wider, but clearance
    stopped it short of the target) or ``skipped`` (already wide, blocked, below
    ``minWidth``, locked, an arc, or near a fine-pitch pad: ``nearFinePitch``).

    Copper never grows into another net's bare-pin escape corridor (``escapeReachMm``,
    default 1 mm past the pad end, 0 = off; ``astar_support.escape_corridors``): a segment
    next to an unrouted fine-pitch pin is capped where the corridor starts (``limitedBy:
    "escape U1.5"``; counted in ``escapeLimited``). ``pathsOnly: true`` widens only the
    segments on a from -> to copper path of the power paths (``paths`` / ``pathsFile`` /
    ``power_paths.yaml`` / inferred, as power_corridors): a sense or decap branch off the
    trunk is skipped as ``offPath`` (MCP_ISSUES #97, wishlist Router speed plan #12).

    ``toClassWidth: true`` switches to the class-width mode of ``commands.widen_class``
    (MCP_UPGRADE_SPEC 3.1): power-class segments up to their net-class width, then a KiCad
    DRC run that reverts every segment a new error names, a retry at ``retryFactors``, and
    the quality keep rule. ``nets`` / ``targetWidth`` are optional there.

Both are dry-runnable and summary-first; they write through the interface's auto-save.
Both take ``keepIf: "noNewUnconnected"`` (the default unless ``dryRun``; ``"none"`` turns
it off): the width changes are tried, the zones next to them refilled in memory, and the
changes that cut a pad off from copper it reached before are reverted
(``commands.cleanup_guards``).
"""

from __future__ import annotations

import logging
import math
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

from commands import widen_class
from commands.cleanup_guards import fine_pitch_guard, keep_if_mode, keep_if_no_new_unconnected
from utils.board_items import delete_board_item
from utils.clearance_model import ClearanceModel, own_clearance_mm
from utils.summarize import group_counts, resolve_limit, summarize_items

from utils import copper_geometry as cg
from utils import poly2d as g

logger = logging.getLogger("kicad_interface")

Point = Tuple[float, float]
DEFAULT_TOL_MM = 0.001
# How far past a bare pin's pad end its escape corridor reaches for widen_tracks (mm).
DEFAULT_ESCAPE_REACH_MM = 1.0


def _r(v: float, nd: int = 4) -> float:
    return round(float(v), nd)


def _uuid(item: Any) -> str:
    try:
        u = item.m_Uuid.AsString()
        return u if isinstance(u, str) else ""
    except Exception:
        return ""


# ---------------------------------------------------------------- pure geometry


class _UF:
    def __init__(self, n: int) -> None:
        self.p = list(range(n))

    def find(self, i: int) -> int:
        while self.p[i] != i:
            self.p[i] = self.p[self.p[i]]
            i = self.p[i]
        return i

    def union(self, a: int, b: int) -> None:
        ra, rb = self.find(a), self.find(b)
        if ra != rb:
            self.p[max(ra, rb)] = min(ra, rb)


def _line_dist(p: Point, a: Point, u: Point) -> float:
    """Perpendicular distance of p from the infinite line through a with unit direction u."""
    return abs((p[0] - a[0]) * u[1] - (p[1] - a[1]) * u[0])


def _unit(a: Point, b: Point) -> Tuple[Point, float]:
    dx, dy = b[0] - a[0], b[1] - a[1]
    n = math.hypot(dx, dy)
    if n <= 0:
        return (1.0, 0.0), 0.0
    return (dx / n, dy / n), n


def _canonical(a: Point, b: Point) -> Tuple[float, float]:
    """(theta in [-pi/2, pi/2), rho) of the line through a, b."""
    (ux, uy), _ = _unit(a, b)
    theta = math.atan2(uy, ux)
    if theta >= math.pi / 2 - 1e-9:
        theta -= math.pi
    elif theta < -math.pi / 2 - 1e-9:
        theta += math.pi
    rho = -math.sin(theta) * a[0] + math.cos(theta) * a[1]
    return theta, rho


def collinear_groups(
    segs: Sequence[Dict[str, Any]], tol: float = DEFAULT_TOL_MM
) -> List[List[int]]:
    """Index groups of segments that lie on one line (within ``tol``) and overlap or touch.

    ``segs``: [{"a": (x, y), "b": (x, y), ...}] of one net on one layer. A zero-length
    segment joins a group when it lies on a member's body. Groups of one are left out.
    """
    n = len(segs)
    uf = _UF(n)
    lens = [math.hypot(s["b"][0] - s["a"][0], s["b"][1] - s["a"][1]) for s in segs]
    bins: Dict[Tuple[int, int], List[int]] = {}
    keys: List[Optional[Tuple[int, int]]] = []
    for i, s in enumerate(segs):
        if lens[i] <= tol:
            keys.append(None)
            continue
        theta, rho = _canonical(s["a"], s["b"])
        key = (int(math.floor(theta / 1e-3)), int(math.floor(rho / 0.05)))
        keys.append(key)
        bins.setdefault(key, []).append(i)

    def related(i: int, j: int) -> bool:
        lo, hi = (i, j) if lens[i] >= lens[j] else (j, i)
        u, _ = _unit(segs[lo]["a"], segs[lo]["b"])
        a = segs[lo]["a"]
        if _line_dist(segs[hi]["a"], a, u) > tol or _line_dist(segs[hi]["b"], a, u) > tol:
            return False
        t = [((p[0] - a[0]) * u[0] + (p[1] - a[1]) * u[1]) for p in (segs[hi]["a"], segs[hi]["b"])]
        lo_len = lens[lo]
        return min(t) <= lo_len + tol and max(t) >= -tol

    for i, key in enumerate(keys):
        if key is None:
            continue
        for dk in (-1, 0, 1):
            for dr in (-1, 0, 1):
                for j in bins.get((key[0] + dk, key[1] + dr), ()):
                    if j > i and uf.find(i) != uf.find(j) and related(i, j):
                        uf.union(i, j)
    # wrap-around of the angle bins (near-vertical lines sit at both ends)
    lo_bin = int(math.floor(-math.pi / 2 / 1e-3))
    hi_bin = int(math.floor((math.pi / 2 - 1e-9) / 1e-3))
    for (tb, rb), members in list(bins.items()):
        if tb not in (lo_bin, lo_bin + 1):
            continue
        for tb2 in (hi_bin, hi_bin - 1):
            for dr in range(-2, 2):  # rho changes sign across the wrap
                for j in bins.get((tb2, -rb + dr), ()):
                    for i in members:
                        if uf.find(i) != uf.find(j) and related(i, j):
                            uf.union(i, j)
    # zero-length segments: join the group whose body they lie on
    for i, key in enumerate(keys):
        if key is not None:
            continue
        p = segs[i]["a"]
        for j, kj in enumerate(keys):
            if kj is None:
                continue
            if cg.seg_point_dist(p[0], p[1], *segs[j]["a"], *segs[j]["b"]) <= tol:
                uf.union(i, j)
                break
    groups: Dict[int, List[int]] = {}
    for i in range(n):
        groups.setdefault(uf.find(i), []).append(i)
    return [sorted(m) for m in groups.values() if len(m) > 1]


def plan_group(
    segs: Sequence[Dict[str, Any]],
    members: Sequence[int],
    anchors: Iterable[Point],
    tol: float = DEFAULT_TOL_MM,
) -> Optional[List[Dict[str, Any]]]:
    """The merged pieces of one collinear group, or None when nothing would change.

    Each piece: ``{"a", "b", "covers": [member indices]}``. The union of the members'
    intervals is split at every anchor that lies on it, inside it, and is not strictly
    inside any single member (where the original copper already had a segment end).
    """
    ref = max(
        members,
        key=lambda i: math.hypot(
            segs[i]["b"][0] - segs[i]["a"][0], segs[i]["b"][1] - segs[i]["a"][1]
        ),
    )
    origin = segs[ref]["a"]
    u, _ = _unit(segs[ref]["a"], segs[ref]["b"])

    def t_of(p: Point) -> float:
        return (p[0] - origin[0]) * u[0] + (p[1] - origin[1]) * u[1]

    ivals = []
    points: List[Tuple[float, Point]] = []
    for i in members:
        ta, tb = t_of(segs[i]["a"]), t_of(segs[i]["b"])
        ivals.append((min(ta, tb), max(ta, tb), i))
        points += [(ta, segs[i]["a"]), (tb, segs[i]["b"])]
    tmin = min(v[0] for v in ivals)
    tmax = max(v[1] for v in ivals)
    cuts: List[Tuple[float, Point]] = []
    for p in anchors:
        if _line_dist(p, origin, u) > tol:
            continue
        t = t_of(p)
        if t <= tmin + tol or t >= tmax - tol:
            continue
        if any(lo + tol < t < hi - tol for lo, hi, _ in ivals):
            continue
        if any(abs(t - c[0]) <= tol for c in cuts):
            continue
        # snap to an original endpoint when one is there (no rounding drift)
        near = [q for q in points if abs(q[0] - t) <= tol]
        cuts.append((t, near[0][1] if near else (p[0], p[1])))
    cuts.sort()

    def end_point(t: float) -> Point:
        best = min(points, key=lambda q: abs(q[0] - t))
        return best[1]

    stops = [(tmin, end_point(tmin))] + cuts + [(tmax, end_point(tmax))]
    pieces = []
    for (t0, p0), (t1, p1) in zip(stops, stops[1:]):
        if t1 - t0 <= tol:
            continue
        covers = [i for lo, hi, i in ivals if min(hi, t1) - max(lo, t0) > tol]
        if not covers:
            covers = [i for lo, hi, i in ivals if lo - tol <= t0 and hi + tol >= t1] or [ref]
        pieces.append({"a": p0, "b": p1, "covers": covers})
    if len(pieces) == len(members):
        same = True
        for pc in pieces:
            hit = [
                i
                for i in pc["covers"]
                if {_key(segs[i]["a"]), _key(segs[i]["b"])} == {_key(pc["a"]), _key(pc["b"])}
            ]
            if len(pc["covers"]) != 1 or not hit:
                same = False
                break
        if same:
            return None
    return pieces


def _key(p: Point) -> Tuple[int, int]:
    return (int(round(p[0] * 1e6)), int(round(p[1] * 1e6)))


# ---------------------------------------------------------------- copper model


class CopperModel:
    """Other-net obstacles of a board with per-pair clearances (see clearance_model)."""

    def __init__(self, board: Any, pcbnew: Any, escape_reach: float = 0.0) -> None:
        self.board = board
        self.rules = cg.Rules(board)
        self.cm = ClearanceModel.for_board(board, self.rules)
        self.cu_names = {lid: board.GetLayerName(lid) for lid in board.GetEnabledLayers().CuStack()}
        self.cu_ids = {name: lid for lid, name in self.cu_names.items()}
        shapes: List[cg.Shape] = []
        for fp in board.GetFootprints():
            for pad in fp.Pads():
                for s in cg.pad_shapes(board, pad, pcbnew, self.cu_names):
                    s.meta["own"] = max(
                        [own_clearance_mm(pad, self.cu_ids.get(name)) for name in s.layers] or [0]
                    )
                    shapes.append(s)
        for t in board.GetTracks():
            uid = _uuid(t)
            layer_id = t.GetLayer() if t.GetClass() != "PCB_VIA" else pcbnew.F_Cu
            own = own_clearance_mm(t, layer_id)
            for s in cg.track_shapes(board, t, pcbnew, self.cu_names):
                s.meta["uuid"] = uid
                s.meta["own"] = own
                shapes.append(s)
        shapes += cg.keepout_shapes(board, pcbnew, self.cu_names)
        self.index = cg.SpatialIndex(shapes)
        try:
            self.edges = cg.SpatialIndex(cg.outline_edges(cg.board_outlines(board, pcbnew)))
        except Exception:
            self.edges = cg.SpatialIndex([])
        # bare pins' escape corridors (other nets): copper must not grow into them
        self.escapes = cg.SpatialIndex([])
        if escape_reach > 0:
            try:
                from commands.astar_support import escape_corridors

                caps = escape_corridors(
                    board, {"cu_ids": self.cu_ids}, "", (-1e5, -1e5, 1e5, 1e5), reach=escape_reach
                )
                self.escapes = cg.SpatialIndex(caps)
            except Exception:
                logger.debug("widen: escape corridors unavailable", exc_info=True)
        biggest = [self.rules.default["clearance"], self.rules.hole_clearance]
        biggest += [c["clearance"] for c in self.rules.classes.values()]
        biggest += [r.mm for r in self.cm.dru_rules]
        self.max_clearance = max(biggest)

    def max_half_width(
        self,
        a: Point,
        b: Point,
        layer: str,
        net: str,
        own: float,
        skip: Iterable[str] = (),
        reach: float = 1.0,
        kind: str = "track",
    ) -> Tuple[float, Optional[str]]:
        """Largest half-width a straight track a-b may have, and what limits it.

        ``kind="via"`` (a = b: the via's centre) applies via clearances and via keepouts."""
        skip = set(skip)
        keepout_flag = "noVias" if kind == "via" else "noTracks"
        x0, y0 = min(a[0], b[0]) - reach, min(a[1], b[1]) - reach
        x1, y1 = max(a[0], b[0]) + reach, max(a[1], b[1]) + reach
        best, why = math.inf, None
        if kind == "track":
            for s in self.escapes.query(x0, y0, x1, y1):
                if s.net == net or layer not in s.layers:
                    continue
                d = s.segment_distance(a, b)
                if d < best:
                    best, why = d, f"escape {s.ref}"
        for s in self.index.query(x0, y0, x1, y1):
            if s.meta.get("dead") or (s.meta.get("uuid") and s.meta["uuid"] in skip):
                continue
            if layer not in s.layers:
                continue
            if s.role == "keepout":
                if s.meta.get(keepout_flag):
                    d = s.segment_distance(a, b)
                    if d < best:
                        best, why = d, "keepout"
                continue
            if s.role == "hole":
                need = self.rules.hole_clearance
            elif s.net and s.net == net:
                continue
            else:
                need = self.cm.pair(net, kind, s.net, s.role, layer, own, s.meta.get("own", 0.0))
            d = s.segment_distance(a, b) - need
            if d < best:
                best = d
                why = f"{s.role} {s.ref or s.net or 'no net'}".strip()
        for e in self.edges.query(x0, y0, x1, y1):
            d = e.segment_distance(a, b) - self.rules.edge_clearance
            if d < best:
                best, why = d, "board edge"
        return best, why

    def replace_track(
        self, uid: str, a: Point, b: Point, layer: str, net: str, hw: float, own: float
    ):
        for s in self.index.query(
            min(a[0], b[0]) - 0.01,
            min(a[1], b[1]) - 0.01,
            max(a[0], b[0]) + 0.01,
            max(a[1], b[1]) + 0.01,
        ):
            if s.meta.get("uuid") == uid:
                s.meta["dead"] = True
        self.index.add(
            cg.Shape(
                "capsule",
                (a[0], a[1], b[0], b[1], hw),
                [layer],
                net,
                "track",
                meta={"uuid": uid, "own": own},
            )
        )


def _region(params: Dict[str, Any]) -> Optional[List[Point]]:
    if params.get("region") is None:
        return None
    return g.parse_polygon(params["region"])


def _net_filter(board: Any, params: Dict[str, Any]) -> Optional[set]:
    if not params.get("nets"):
        return None
    from commands.board_repair import expand_nets

    nets, err = expand_nets(board, params["nets"])
    if err:
        raise ValueError(err)
    return set(nets)


def _min_track_width(board: Any) -> float:
    try:
        return cg.mm(board.GetDesignSettings().m_TrackMinWidth)
    except Exception:
        return 0.0


# ---------------------------------------------------------------- dedupe_tracks


def dedupe_tracks(board: Any, params: Dict[str, Any]) -> Dict[str, Any]:
    """See the module docstring. Returns the reply; the caller commits / saves."""
    import pcbnew

    tol = float(params.get("toleranceMm", DEFAULT_TOL_MM))
    if not 0 < tol <= 0.05:
        raise ValueError("toleranceMm must be in (0, 0.05]")
    width_rule = params.get("width", "widest")
    if not (
        width_rule in ("widest", "narrowest", "netclass") or isinstance(width_rule, (int, float))
    ):
        raise ValueError("width must be 'widest', 'narrowest', 'netclass' or a width in mm")
    if isinstance(width_rule, (int, float)) and width_rule <= 0:
        raise ValueError("width must be > 0 mm")
    nets = _net_filter(board, params)
    region = _region(params)
    dry = bool(params.get("dryRun", False))
    limit = resolve_limit(params)
    do_vias = params.get("vias", True) is not False
    keep_mode = keep_if_mode(params)

    def mm_pt(v: Any) -> Point:
        return (cg.mm(v.x), cg.mm(v.y))

    segs_by: Dict[Tuple[str, int], List[Dict[str, Any]]] = {}
    anchors_by: Dict[Tuple[str, int], List[Tuple[Point, str]]] = {}
    vias: List[Any] = []
    for t in board.GetTracks():
        net = t.GetNetname()
        cls = t.GetClass()
        if cls == "PCB_VIA":
            vias.append(t)
            continue
        key = (net, t.GetLayer())
        a, b = mm_pt(t.GetStart()), mm_pt(t.GetEnd())
        uid = _uuid(t)
        anchors_by.setdefault(key, []).extend([(a, uid), (b, uid)])
        if cls == "PCB_ARC":
            continue
        segs_by.setdefault(key, []).append(
            {
                "item": t,
                "uuid": uid,
                "a": a,
                "b": b,
                "w": cg.mm(t.GetWidth()),
                "locked": bool(t.IsLocked()),
            }
        )
    via_pts: Dict[str, List[Point]] = {}
    for v in vias:
        via_pts.setdefault(v.GetNetname(), []).append(mm_pt(v.GetPosition()))

    def in_scope(net: str, pts: Iterable[Point]) -> bool:
        if nets is not None and net not in nets:
            return False
        if region is None:
            return True
        return any(g.point_in_polygon(p, region) for p in pts)

    model: Optional[CopperModel] = None
    min_w = _min_track_width(board)
    rules = None
    guard: Any = False  # built on first use (False = not yet)
    kept_narrow: List[Dict[str, Any]] = []
    plans: List[Dict[str, Any]] = []
    for (net, layer_id), segs in segs_by.items():
        if len(segs) < 2:
            continue
        groups = collinear_groups(segs, tol)
        if not groups:
            continue
        own_anchor = anchors_by.get((net, layer_id), [])
        for members in groups:
            pts = [p for i in members for p in (segs[i]["a"], segs[i]["b"])]
            if not in_scope(net, pts):
                continue
            member_ids = {segs[i]["uuid"] for i in members}
            anchors = [p for p, uid in own_anchor if uid not in member_ids]
            anchors += via_pts.get(net, [])
            pieces = plan_group(segs, members, anchors, tol)
            if pieces is None:
                continue
            if rules is None:
                rules = cg.Rules(board)
            if guard is False:
                cu_names = {
                    lid: board.GetLayerName(lid) for lid in board.GetEnabledLayers().CuStack()
                }
                guard = fine_pitch_guard(board, pcbnew, cu_names, params, rules)
            layer = board.GetLayerName(layer_id)
            for pc in pieces:
                pc["coverSegs"] = [segs[i] for i in pc["covers"]]
                cover_w = sorted({_r(segs[i]["w"], 6) for i in pc["covers"]}, reverse=True)
                narrowest = min(segs[i]["w"] for i in pc["covers"])
                near_pad = guard.near(pc["a"], pc["b"], layer, net) if guard else None
                if near_pad and width_rule in ("widest", "narrowest"):
                    cands = [narrowest]
                elif isinstance(width_rule, (int, float)):
                    cands = [float(width_rule)]
                elif width_rule == "narrowest":
                    cands = [narrowest]
                elif width_rule == "netclass":
                    cands = [rules.for_net(net)["track_width"]]
                else:
                    cands = sorted(
                        {
                            w
                            for w in cover_w + [rules.for_net(net)["track_width"]]
                            if w >= min_w - 1e-9
                        },
                        reverse=True,
                    ) or [max(min_w, max(cover_w))]
                chosen, fits = cands[-1], False
                if near_pad:
                    chosen, fits = min(cands[0], narrowest), True
                    unguarded = [float(width_rule)] if isinstance(width_rule, (int, float)) else []
                    if width_rule == "widest":
                        unguarded = cover_w + [rules.for_net(net)["track_width"]]
                    elif width_rule == "netclass":
                        unguarded = [rules.for_net(net)["track_width"]]
                    if unguarded and max(unguarded) > narrowest + 1e-6:
                        kept_narrow.append(
                            {
                                "net": net,
                                "layer": layer,
                                "start": [_r(c) for c in pc["a"]],
                                "end": [_r(c) for c in pc["b"]],
                                "width": _r(chosen),
                                "nearPad": near_pad,
                            }
                        )
                elif width_rule == "widest":
                    if model is None:
                        model = CopperModel(board, pcbnew)
                    own = max(own_clearance_mm(segs[i]["item"], layer_id) for i in pc["covers"])
                    reach = max(cands) / 2 + model.max_clearance + 0.2
                    hmax, _ = model.max_half_width(
                        pc["a"], pc["b"], layer, net, own, member_ids, reach
                    )
                    for w in cands:
                        if w / 2 <= hmax + 1e-6:
                            chosen, fits = w, True
                            break
                else:
                    chosen, fits = cands[0], True
                pc["width"] = chosen
                pc["fits"] = fits
            plans.append(
                {
                    "net": net,
                    "layer": layer,
                    "layerId": layer_id,
                    "pieces": pieces,
                    "members": [segs[i] for i in members],
                }
            )

    # exact duplicate vias: same net, same position, same layer span
    dup_vias: List[Tuple[Any, Any]] = []
    if do_vias:
        seen: Dict[Tuple[Any, ...], Any] = {}
        for v in vias:
            p = mm_pt(v.GetPosition())
            if not in_scope(v.GetNetname(), [p]):
                continue
            try:
                span = (v.TopLayer(), v.BottomLayer())
            except Exception:
                span = ()
            key = (v.GetNetname(), int(round(p[0] / tol)), int(round(p[1] / tol)), span)
            if key in seen:
                keep = seen[key]
                drop = v
                if v.IsLocked() and not keep.IsLocked():
                    keep, drop = v, keep
                    seen[key] = keep
                dup_vias.append((keep, drop))
            else:
                seen[key] = v

    keep_report: Optional[Dict[str, Any]] = None
    reverted_rows: List[Dict[str, Any]] = []
    if keep_mode and plans:
        trial = _dedupe_width_changes(plans)
        if trial:
            reverted, keep_report = keep_if_no_new_unconnected(board, pcbnew, trial, not dry)
            if reverted:
                reverted_rows = [
                    {
                        "net": p["net"],
                        "layer": p["layer"],
                        "from": [_r(c) for c in p["pieces"][0]["a"]],
                        "to": [_r(c) for c in p["pieces"][-1]["b"]],
                        "widthsBefore": sorted({_r(m["w"]) for m in p["members"]}),
                    }
                    for gi, p in enumerate(plans)
                    if gi in reverted
                ]
                plans = [p for gi, p in enumerate(plans) if gi not in reverted]
        else:
            keep_report = {
                "mode": keep_mode,
                "checked": False,
                "reason": "no merged segment changes width",
                "kept": True,
            }

    limited: List[Dict[str, Any]] = [
        {
            "net": p["net"],
            "layer": p["layer"],
            "start": [_r(c) for c in pc["a"]],
            "end": [_r(c) for c in pc["b"]],
            "width": _r(pc["width"]),
        }
        for p in plans
        for pc in p["pieces"]
        if not pc["fits"]
    ]
    rows: List[Dict[str, Any]] = []
    removed = 0
    resized = 0
    for p in plans:
        before = len(p["members"])
        after = len(p["pieces"])
        removed += before - after
        widths_before = sorted({_r(m["w"]) for m in p["members"]})
        widths_after = sorted({_r(pc["width"]) for pc in p["pieces"]})
        if widths_before != widths_after:
            resized += 1
        rows.append(
            {
                "net": p["net"],
                "layer": p["layer"],
                "fragments": before,
                "segments": after,
                "widthsBefore": widths_before,
                "widthsAfter": widths_after,
                "from": [_r(c) for c in p["pieces"][0]["a"]],
                "to": [_r(c) for c in p["pieces"][-1]["b"]],
            }
        )
    rows.sort(key=lambda r: (-(r["fragments"] - r["segments"]), r["net"]))

    if not dry and (plans or dup_vias):
        _apply_dedupe(board, plans, dup_vias)

    n_groups = len(plans)
    msg = (
        f"{'Would merge' if dry else 'Merged'} {n_groups} group(s) of overlapping/collinear "
        f"track fragments ({removed} segment(s) fewer)"
    )
    if dup_vias:
        msg += f"; {'would drop' if dry else 'dropped'} {len(dup_vias)} duplicate via(s)"
    if kept_narrow:
        msg += f"; {len(kept_narrow)} kept narrow near fine-pitch pads"
    if reverted_rows:
        msg += (
            f"; {'would revert' if dry else 'reverted'} {len(reverted_rows)} group(s) that "
            "cost a connection (keepIf noNewUnconnected)"
        )
    result: Dict[str, Any] = {
        "success": True,
        "dryRun": dry,
        "message": msg,
        "counts": {
            "groups": n_groups,
            "segmentsRemoved": removed,
            "groupsResized": resized,
            "duplicateVias": len(dup_vias),
            "clearanceLimited": len(limited),
            "keptNarrow": len(kept_narrow),
        },
        "widthRule": width_rule if not isinstance(width_rule, (int, float)) else _r(width_rule),
        "byNet": group_counts(rows, lambda r: r["net"], top=20),
        **summarize_items(rows, limit, "merged"),
    }
    if guard:
        result["nearFinePitch"] = {"keptNarrow": len(kept_narrow), **guard.describe()}
        if kept_narrow:
            result.update(summarize_items(kept_narrow, limit, "keptNarrow"))
    if keep_report is not None:
        _keep_report_out(result, keep_report, dry)
        if reverted_rows:
            result.update(summarize_items(reverted_rows, limit, "reverted"))
    if limited:
        result.update(summarize_items(limited, limit, "clearanceLimited"))
        result["hint"] = (
            "clearanceLimited segments got the narrowest candidate width because no wider one "
            "keeps clearance; check them with run_drc"
        )
    return result


def _dedupe_width_changes(plans: Sequence[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """The fragment width edits that give the copper of the merged plans (for keepIf).

    A fragment lies in exactly one piece (pieces are cut only where no fragment passes),
    so giving each fragment its piece's width covers the same copper as the merge does,
    without deleting anything; the trial is undone by restoring the widths.
    """
    out: List[Dict[str, Any]] = []
    for gi, p in enumerate(plans):
        for m in p["members"]:
            widths = [pc["width"] for pc in p["pieces"] if any(c is m for c in pc["coverSegs"])]
            if not widths:
                continue
            new = max(widths)
            if abs(new - m["w"]) <= 1e-6:
                continue
            out.append(
                {
                    "item": m["item"],
                    "a": m["a"],
                    "b": m["b"],
                    "layerId": p["layerId"],
                    "net": p["net"],
                    "old": m["w"],
                    "new": new,
                    "oldNm": int(m["item"].GetWidth()),
                    "group": gi,
                }
            )
    return out


def _keep_report_out(result: Dict[str, Any], report: Dict[str, Any], dry: bool) -> None:
    """Put a keepIf report into a reply (``wouldKeep`` on a dry run)."""
    report = dict(report)
    if dry:
        report["wouldKeep"] = report.pop("kept", True)
    result["keepIf"] = report


def _apply_dedupe(board: Any, plans: Sequence[Dict[str, Any]], dup_vias) -> None:
    """Edit kept tracks first, delete the rest last (KiCad 10 SWIG: removals last)."""
    import pcbnew

    doomed: List[Any] = []
    for p in plans:
        members = list(p["members"])
        used: set = set()
        for pc in p["pieces"]:
            cands = [m for m in members if id(m) not in used and _covers(m, pc)]
            if not cands:
                cands = [m for m in members if id(m) not in used]
            # prefer a locked fragment, then one already this width
            cands.sort(key=lambda m: (not m["locked"], abs(m["w"] - pc["width"])))
            keep = cands[0]
            used.add(id(keep))
            t = keep["item"]
            t.SetStart(pcbnew.VECTOR2I(pcbnew.FromMM(pc["a"][0]), pcbnew.FromMM(pc["a"][1])))
            t.SetEnd(pcbnew.VECTOR2I(pcbnew.FromMM(pc["b"][0]), pcbnew.FromMM(pc["b"][1])))
            t.SetWidth(pcbnew.FromMM(pc["width"]))
            if any(m["locked"] for m in members if _covers(m, pc)):
                t.SetLocked(True)
        doomed += [m["item"] for m in members if id(m) not in used]
    doomed += [drop for _, drop in dup_vias]
    for item in doomed:
        delete_board_item(board, item)
    try:
        board.SetModified()
    except Exception:
        pass


def _covers(m: Dict[str, Any], pc: Dict[str, Any], tol: float = DEFAULT_TOL_MM) -> bool:
    """Whether fragment m overlaps piece pc along its line."""
    (ux, uy), length = _unit(pc["a"], pc["b"])
    if length <= 0:
        return False
    ts = [((p[0] - pc["a"][0]) * ux + (p[1] - pc["a"][1]) * uy) for p in (m["a"], m["b"])]
    return min(max(ts), length) - max(min(ts), 0.0) > tol


# ---------------------------------------------------------------- widen_tracks


def widen_tracks(board: Any, params: Dict[str, Any]) -> Dict[str, Any]:
    """See the module docstring. Returns the reply; the caller commits / saves."""
    if params.get("toClassWidth"):
        return widen_class.widen_to_class(board, params)
    import pcbnew

    if not params.get("nets"):
        raise ValueError("nets is required (names or globs), or toClassWidth: true")
    nets = _net_filter(board, params) or set()
    try:
        target = float(params["targetWidth"])
    except (KeyError, TypeError, ValueError):
        raise ValueError("targetWidth (mm) is required")
    if not 0 < target <= 10:
        raise ValueError("targetWidth must be in (0, 10] mm")
    min_width = params.get("minWidth")
    min_width = float(min_width) if min_width is not None else None
    if min_width is not None and not 0 < min_width <= target:
        raise ValueError("minWidth must be > 0 and <= targetWidth")
    step = float(params.get("stepMm", 0.005))
    if not 0 < step <= 0.1:
        raise ValueError("stepMm must be in (0, 0.1]")
    include_locked = bool(params.get("includeLocked", False))
    region = _region(params)
    layer_names = params.get("layers")
    if isinstance(layer_names, str):
        layer_names = [layer_names]
    dry = bool(params.get("dryRun", False))
    limit = resolve_limit(params)
    keep_mode = keep_if_mode(params)
    on_path = power_path_filter(board, params)

    model = CopperModel(board, pcbnew, escape_reach(params))
    if layer_names:
        bad = [n for n in layer_names if n not in model.cu_ids]
        if bad:
            raise ValueError(f"unknown copper layer(s) {bad}; board has {list(model.cu_ids)}")
    guard = fine_pitch_guard(board, pcbnew, model.cu_names, params, model.rules)
    reach = target / 2 + model.max_clearance + 0.2

    tracks = []
    for t in board.GetTracks():
        if t.GetClass() == "PCB_VIA" or t.GetNetname() not in nets:
            continue
        layer = model.cu_names.get(t.GetLayer())
        if layer is None or (layer_names and layer not in layer_names):
            continue
        a = (cg.mm(t.GetStart().x), cg.mm(t.GetStart().y))
        b = (cg.mm(t.GetEnd().x), cg.mm(t.GetEnd().y))
        if region is not None and not (
            g.point_in_polygon(a, region) or g.point_in_polygon(b, region)
        ):
            continue
        tracks.append((t, a, b, layer))
    tracks.sort(
        key=lambda e: (e[0].GetNetname(), -math.hypot(e[2][0] - e[1][0], e[2][1] - e[1][1]))
    )

    widened: List[Dict[str, Any]] = []
    limited: List[Dict[str, Any]] = []
    skipped: List[Dict[str, Any]] = []
    changes: List[Dict[str, Any]] = []
    for t, a, b, layer in tracks:
        net = t.GetNetname()
        cur = cg.mm(t.GetWidth())
        row: Dict[str, Any] = {
            "uuid": _uuid(t)[:8],
            "net": net,
            "layer": layer,
            "start": [_r(c) for c in a],
            "end": [_r(c) for c in b],
            "width": _r(cur),
        }
        if t.GetClass() == "PCB_ARC":
            skipped.append({**row, "reason": "arc"})
            continue
        if t.IsLocked() and not include_locked:
            skipped.append({**row, "reason": "locked"})
            continue
        if cur >= target - 1e-6:
            skipped.append({**row, "reason": "alreadyWide"})
            continue
        if off_path(on_path, net, _uuid(t)):
            skipped.append({**row, "reason": "offPath"})
            continue
        near_pad = guard.near(a, b, layer, net) if guard else None
        if near_pad:
            skipped.append({**row, "reason": "nearFinePitch", "nearPad": near_pad})
            continue
        own = own_clearance_mm(t, t.GetLayer())
        hmax, why = model.max_half_width(a, b, layer, net, own, [_uuid(t)], reach)
        allowed = _allowed_width(hmax, target, step)
        if allowed <= cur + 1e-6:
            skipped.append({**row, "reason": "blocked", "limitedBy": why})
            continue
        if min_width is not None and allowed < min_width - 1e-9:
            skipped.append(
                {**row, "reason": "belowMinWidth", "maxWidth": _r(allowed), "limitedBy": why}
            )
            continue
        row["newWidth"] = _r(allowed)
        if allowed >= target - 1e-9:
            widened.append(row)
        else:
            row["limitedBy"] = why
            limited.append(row)
        changes.append(
            {
                "item": t,
                "a": a,
                "b": b,
                "layerId": t.GetLayer(),
                "net": net,
                "old": cur,
                "new": allowed,
                "oldNm": int(t.GetWidth()),
                "group": len(changes),
                "row": row,
            }
        )
        model.replace_track(_uuid(t), a, b, layer, net, allowed / 2, own)

    keep_report: Optional[Dict[str, Any]] = None
    if keep_mode and changes:
        reverted, keep_report = keep_if_no_new_unconnected(board, pcbnew, changes, not dry)
        if reverted:
            gone = {id(c["row"]) for c in changes if c["group"] in reverted}
            widened = [r for r in widened if id(r) not in gone]
            limited = [r for r in limited if id(r) not in gone]
            for c in changes:
                if c["group"] in reverted:
                    row = {k: v for k, v in c["row"].items() if k != "limitedBy"}
                    skipped.append({**row, "reason": "costsConnection"})
            changes = [c for c in changes if c["group"] not in reverted]

    if not dry:
        for c in changes:
            c["item"].SetWidth(pcbnew.FromMM(c["new"]))
        if changes:
            try:
                board.SetModified()
            except Exception:
                pass
    counts = {"widened": len(widened), "limited": len(limited), "skipped": len(skipped)}
    reasons = group_counts(skipped, lambda r: r["reason"])
    message = (
        f"{'Would widen' if dry else 'Widened'} {len(widened)} segment(s) to "
        f"{_r(target)} mm, {len(limited)} part-way (clearance-limited); "
        f"{len(skipped)} skipped"
    )
    if reasons.get("nearFinePitch"):
        message += f" ({reasons['nearFinePitch']} kept narrow near fine-pitch pads)"
    if reasons.get("costsConnection"):
        message += (
            f"; {reasons['costsConnection']} {'would be' if dry else 'were'} reverted because "
            "they cost a connection (keepIf noNewUnconnected)"
        )
    result: Dict[str, Any] = {
        "success": True,
        "dryRun": dry,
        "message": message,
        "targetWidth": _r(target),
        "counts": counts,
        "skippedByReason": reasons,
        "byNet": {
            n: {
                "widened": sum(1 for r in widened if r["net"] == n),
                "limited": sum(1 for r in limited if r["net"] == n),
                "skipped": sum(1 for r in skipped if r["net"] == n),
            }
            for n in sorted({r["net"] for r in widened + limited + skipped})[:30]
        },
        "clearanceSource": {
            "netClasses": model.rules.source,
            "druClearanceRules": len(model.cm.dru_rules),
        },
        **summarize_items(limited, limit, "limited"),
        **summarize_items(widened, limit, "widened"),
        **summarize_items(skipped, limit, "skipped"),
    }
    if guard:
        result["nearFinePitch"] = {
            "keptNarrow": reasons.get("nearFinePitch", 0),
            **guard.describe(),
        }
    esc = sum(1 for r in limited + skipped if str(r.get("limitedBy") or "").startswith("escape "))
    if esc:
        result["escapeLimited"] = esc
    if on_path is not None:
        result["paths"] = path_filter_summary(on_path, reasons.get("offPath", 0))
    if keep_report is not None:
        _keep_report_out(result, keep_report, dry)
    if changes:
        result["hint"] = "refill zones (refill_zones), then run_drc"
    if counts["skipped"] and group_counts(skipped, lambda r: r["reason"]).get("locked"):
        result["lockedHint"] = (
            "locked segments were skipped; pass includeLocked: true to widen them"
        )
    result["_changed"] = bool(changes) and not dry
    return result


def escape_reach(params: Dict[str, Any]) -> float:
    """``escapeReachMm`` (default DEFAULT_ESCAPE_REACH_MM; 0 = no escape-corridor guard)."""
    v = params.get("escapeReachMm", DEFAULT_ESCAPE_REACH_MM)
    if v is None:
        return DEFAULT_ESCAPE_REACH_MM
    if isinstance(v, bool) or not isinstance(v, (int, float)) or not 0 <= float(v) <= 10:
        raise ValueError("escapeReachMm must be a number of mm in [0, 10]")
    return float(v)


def power_path_filter(board: Any, params: Dict[str, Any]) -> Optional[Dict[str, Dict[str, Any]]]:
    """With ``pathsOnly``: ``{net: {"on": {uuid}, "found": bool}}`` of the nets that have a
    current path (``power_finishing.path_track_uuids``), else None."""
    if not params.get("pathsOnly"):
        return None
    from commands.power_finishing import path_track_uuids, resolve_paths

    sub = {k: params[k] for k in ("paths", "pathsFile", "nets") if params.get(k) is not None}
    resolved = resolve_paths(board, sub)
    return path_track_uuids(board, resolved["paths"])


def off_path(on_path: Optional[Dict[str, Dict[str, Any]]], net: str, uuid: str) -> bool:
    """A segment of a net with a found current path that is not on it (a branch)."""
    if not on_path or net not in on_path or not on_path[net]["found"]:
        return False
    return uuid not in on_path[net]["on"]


def path_filter_summary(on_path: Dict[str, Dict[str, Any]], off: int) -> Dict[str, Any]:
    out: Dict[str, Any] = {
        "nets": len(on_path),
        "offPathSkipped": off,
    }
    missing = sorted(n for n, v in on_path.items() if not v["found"])
    if missing:
        out["pathNotFound"] = missing[:10]
    return out


def _allowed_width(hmax: float, target: float, step: float) -> float:
    """The width a segment may take: ``2 * hmax`` rounded down to ``step``, at most ``target``.

    ``hmax`` is ``inf`` when no obstacle is within reach (MCP_ISSUES #43: ``math.floor(inf)``
    raised OverflowError and killed the whole call); NaN counts as blocked.
    """
    if math.isnan(hmax):
        return 0.0
    if not math.isfinite(hmax):
        return _r(target, 6) if hmax > 0 else 0.0
    return _r(min(target, math.floor((2 * hmax + 1e-9) / step) * step), 6)
