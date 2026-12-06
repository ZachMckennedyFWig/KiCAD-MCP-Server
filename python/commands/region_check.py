"""``check_region``: a fast in-memory clearance / short check of the copper in a box
(MCP_WISHLIST "Workflow speed" #6: region DRC, so a transaction can check itself without a
15-20 s kicad-cli DRC).

The subjects are the tracks, arcs and vias touching the box (or the listed item uuids, or
the copper of the listed nets inside the box). Each is checked against every other copper
item near it, with the exact shape distances of ``utils.copper_geometry`` (the model the A*
router's final check uses) and the required clearance of ``utils.clearance_model``
(net classes, the project's ``.kicad_dru`` clearance rules, the pads' own clearances, the
board minimum):

* ``short``: copper of another net overlaps (gap <= 0);
* ``clearance``: another net's copper closer than the rule;
* ``hole``: a drill (via, plated or NPTH pad hole) closer to other-net copper than the hole
  clearance;
* ``holeToHole``: two drills closer than ``min_hole_to_hole`` (vias only as subjects);
* ``edge``: copper closer to the board outline than the copper-to-edge clearance;
* ``keepout``: a track or via inside a rule area that forbids it.

Rounded-rectangle and chamfered pads are measured on KiCad's own polygon (not their bounding
rectangle), so a track that passes a rounded corner legally is not flagged. Pad-to-pad
clearance (placement) and zones (fills are rebuilt by a refill) are not checked: run_drc
covers them.

``region_violations(board, box, ...)`` is the in-process form (route_tiers' gate,
merge_routes).
"""

from __future__ import annotations

import logging
import math
import time
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Set, Tuple

from utils import copper_geometry as cg
from utils.summarize import resolve_limit

logger = logging.getLogger("kicad_interface")

Box = Tuple[float, float, float, float]

#: How far beyond the box obstacles are collected (mm): larger than any clearance rule.
DEFAULT_MARGIN = 2.0
#: A gap may fall short of its rule by this much (mm): coordinates are exact nm, so a gap
#: exactly on the rule passes, as in KiCad's DRC (MCP_ISSUES #110).
TOL = 1e-4


def _fail(message: str, details: Any = None) -> Dict[str, Any]:
    out: Dict[str, Any] = {"success": False, "message": message}
    if details is not None:
        out["errorDetails"] = details
    return out


def _uuid(item: Any) -> str:
    try:
        return item.m_Uuid.AsString()
    except Exception:
        return ""


def _box_hits(b: Box, x0: float, y0: float, x1: float, y1: float) -> bool:
    return not (x1 < b[0] or x0 > b[2] or y1 < b[1] or y0 > b[3])


def expand(b: Box, m: float) -> Box:
    return (b[0] - m, b[1] - m, b[2] + m, b[3] + m)


# --------------------------------------------------------------------------- the model


def _exact_pad_shapes(board: Any, pad: Any, pcbnew: Any, cu: Dict[int, str]) -> List[cg.Shape]:
    """``cg.pad_shapes`` with rounded / chamfered rectangles replaced by KiCad's polygon (the
    router's rectangle is conservative; a checker must not flag a legal pass at a corner)."""
    shapes = cg.pad_shapes(board, pad, pcbnew, cu)
    rounded = {getattr(pcbnew, n, -97) for n in ("PAD_SHAPE_ROUNDRECT", "PAD_SHAPE_CHAMFERED_RECT")}
    ids = {name: lid for lid, name in cu.items()}
    out = []
    for s in shapes:
        if s.role == "pad" and s.kind == "rect" and s.layers:
            lid = ids.get(sorted(s.layers)[0])
            try:
                try:
                    kind = pad.GetShape(lid)
                except TypeError:
                    kind = pad.GetShape()
                if kind in rounded:
                    poly = pad.GetEffectivePolygon(lid, getattr(pcbnew, "ERROR_INSIDE", 0))
                    pts = tuple(cg._poly_points(poly.COutline(0)))
                    if len(pts) >= 3:
                        s = cg.Shape("poly", (pts,), s.layers, s.net, "pad", s.ref, meta=s.meta)
            except Exception:
                pass
        out.append(s)
    return out


class RegionModel:
    """The copper of a board window: obstacles (pads, tracks, vias, NPTH holes), drills,
    keepouts and board edges, with the subjects (tracks/vias) that touch the inner box."""

    def __init__(
        self,
        board: Any,
        window: Box,
        board_path: Optional[str] = None,
        rules: Optional[cg.Rules] = None,
        model: Any = None,
    ) -> None:
        import pcbnew

        from utils.clearance_model import ClearanceModel

        self.board = board
        self.pcbnew = pcbnew
        self.window = window
        self.cu = {lid: board.GetLayerName(lid) for lid in board.GetEnabledLayers().CuStack()}
        self.cu_ids = {name: lid for lid, name in self.cu.items()}
        self.rules = rules or cg.Rules(board, board_path)
        try:
            self.model = model or ClearanceModel.for_board(board, self.rules)
        except Exception:
            self.model = None
        self.shapes: List[cg.Shape] = []
        self.items: Dict[str, Any] = {}  # uuid -> board track/via
        self.item_shapes: Dict[str, List[cg.Shape]] = {}
        w = window
        for fp in board.GetFootprints():
            try:
                bb = fp.GetBoundingBox(False, False)
                if not _box_hits(
                    w,
                    cg.mm(bb.GetLeft()),
                    cg.mm(bb.GetTop()),
                    cg.mm(bb.GetRight()),
                    cg.mm(bb.GetBottom()),
                ):
                    continue
            except Exception:
                pass
            for pad in fp.Pads():
                bb = pad.GetBoundingBox()
                if not _box_hits(
                    w,
                    cg.mm(bb.GetLeft()),
                    cg.mm(bb.GetTop()),
                    cg.mm(bb.GetRight()),
                    cg.mm(bb.GetBottom()),
                ):
                    continue
                for s in _exact_pad_shapes(board, pad, pcbnew, self.cu):
                    s.meta.setdefault("pad", pad)
                    self.shapes.append(s)
        for t in board.GetTracks():
            try:
                if t.GetClass() == "PCB_VIA":
                    p = t.GetPosition()
                    x, y = cg.mm(p.x), cg.mm(p.y)
                    if not _box_hits(w, x - 1, y - 1, x + 1, y + 1):
                        continue
                else:
                    a, b = t.GetStart(), t.GetEnd()
                    ax, ay, bx, by = cg.mm(a.x), cg.mm(a.y), cg.mm(b.x), cg.mm(b.y)
                    if t.GetClass() == "PCB_ARC":
                        bb = t.GetBoundingBox()
                        ax, ay = cg.mm(bb.GetLeft()), cg.mm(bb.GetTop())
                        bx, by = cg.mm(bb.GetRight()), cg.mm(bb.GetBottom())
                    if not _box_hits(w, min(ax, bx), min(ay, by), max(ax, bx), max(ay, by)):
                        continue
                ss = cg.track_shapes(board, t, pcbnew, self.cu)
            except Exception:
                continue
            u = _uuid(t)
            if u:
                self.items[u] = t
                self.item_shapes[u] = ss
            self.shapes.extend(ss)
        self.drills = cg.drill_shapes(self.shapes, list(self.cu.values()))
        self.keepouts = [
            k
            for k in cg.keepout_shapes(board, pcbnew, self.cu)
            if _box_hits(w, *k.bbox)  # type: ignore[arg-type]
        ]
        try:
            self.edges = [
                e
                for e in cg.outline_edges(cg.board_outlines(board, pcbnew))
                if _box_hits(w, *e.bbox)  # type: ignore[arg-type]
            ]
        except Exception:
            self.edges = []
        self.index = cg.SpatialIndex(self.shapes + self.keepouts)
        self.drill_index = cg.SpatialIndex(self.drills)
        self.edge_index = cg.SpatialIndex(self.edges)
        self._own: Dict[Tuple[str, Optional[str]], float] = {}
        self._max_need: Optional[float] = None

    # ------------------------------------------------------------------ rules
    def own(self, s: cg.Shape, layer: Optional[str]) -> float:
        """A pad's own clearance (local pad / footprint override) from KiCad's rule engine."""
        if s.role != "pad" or s.meta.get("pad") is None:
            return 0.0
        key = (s.ref, layer)
        if key not in self._own:
            from utils.clearance_model import own_clearance_mm

            lids = [self.cu_ids[layer]] if layer in self.cu_ids else []
            lids = lids or [self.cu_ids[L] for L in s.layers if L in self.cu_ids]
            self._own[key] = max([0.0] + [own_clearance_mm(s.meta["pad"], lid) for lid in lids])
        return self._own[key]

    def max_need(self) -> float:
        """An upper bound of every clearance rule (net classes, .kicad_dru rules, the board
        minimum, hole and edge rules): copper further apart than this is never checked."""
        if self._max_need is None:
            vals = [self.rules.min_clearance, self.rules.hole_clearance, self.rules.edge_clearance]
            vals.append(float(getattr(self.rules, "hole_to_hole", 0.0) or 0.0))
            vals += [float(c.get("clearance") or 0.0) for c in self.rules.classes.values()]
            vals.append(float(self.rules.default.get("clearance") or 0.0))
            if self.model is not None:
                vals += [float(r.mm) for r in getattr(self.model, "dru_rules", [])]
            self._max_need = max(vals)
        return float(self._max_need)

    def need(self, net: str, kind: str, o: cg.Shape, layer: Optional[str]) -> float:
        """Required copper clearance between an item of ``net`` (kind track/via) and ``o``."""
        if o.role == "hole":
            return self.rules.hole_clearance
        if o.role == "keepout":
            return 0.0
        req = self.rules.clearance(net, o.net)
        if self.model is not None:
            req = max(
                req, self.model.pair(net, kind, o.net, o.role, layer, 0.0, self.own(o, layer))
            )
        return max(req, self.rules.min_clearance)

    # ------------------------------------------------------------------ subjects
    def subjects(
        self,
        box: Optional[Box] = None,
        uuids: Optional[Set[str]] = None,
        nets: Optional[Set[str]] = None,
        layers: Optional[Set[str]] = None,
    ) -> List[Tuple[str, Any, List[cg.Shape]]]:
        out = []
        for u, ss in self.item_shapes.items():
            if uuids is not None and u not in uuids and u[:8] not in uuids:
                continue
            if not ss:
                continue
            if nets is not None and ss[0].net not in nets:
                continue
            if layers is not None and not (ss[0].layers & layers):
                continue
            if box is not None and not any(_shape_hits_box(s, box) for s in ss):
                continue
            out.append((u, self.items[u], ss))
        return out


def _shape_hits_box(s: cg.Shape, box: Box) -> bool:
    if not _box_hits(box, *s.bbox):
        return False
    if s.kind == "capsule":
        # the centreline (inflated by the radius) against the box
        g = s.geom
        probe = cg.Shape("rect", box, s.layers)
        return probe.segment_distance((g[0], g[1]), (g[2], g[3])) <= g[4]
    return True


# --------------------------------------------------------------------------- geometry


def _closest_on_segment(px: float, py: float, a, b) -> Tuple[float, float]:
    vx, vy = b[0] - a[0], b[1] - a[1]
    l2 = vx * vx + vy * vy
    t = 0.0 if l2 == 0 else max(0.0, min(1.0, ((px - a[0]) * vx + (py - a[1]) * vy) / l2))
    return (a[0] + t * vx, a[1] + t * vy)


def _anchor_points(o: cg.Shape) -> List[Tuple[float, float]]:
    g = o.geom
    if o.kind == "circle":
        return [(g[0], g[1])]
    if o.kind == "capsule":
        return [(g[0], g[1]), (g[2], g[3])]
    if o.kind == "rect":
        return [(g[0], g[1]), (g[2], g[1]), (g[2], g[3]), (g[0], g[3])]
    return list(g[0])


def _where(s: cg.Shape, o: cg.Shape) -> Tuple[float, float]:
    """A point on ``s`` near the closest approach to ``o`` (for the report)."""
    if s.kind == "circle":
        return (s.geom[0], s.geom[1])
    a, b = (s.geom[0], s.geom[1]), (s.geom[2], s.geom[3])
    best = None
    for p in _anchor_points(o):
        q = _closest_on_segment(p[0], p[1], a, b)
        d = o.distance(*q)
        if best is None or d < best[0]:
            best = (d, q)
    for q in (a, b):
        d = o.distance(*q)
        if best is None or d < best[0]:
            best = (d, q)
    assert best is not None
    return best[1]


def _gap(s: cg.Shape, o: cg.Shape) -> float:
    """Edge-to-edge distance between a track/via shape ``s`` and ``o``."""
    g = s.geom
    if s.kind == "circle":
        return o.distance(g[0], g[1]) - g[2]
    return o.segment_distance((g[0], g[1]), (g[2], g[3])) - g[4]


def _centre_gap(s: cg.Shape, o: cg.Shape, r: float) -> float:
    """Distance from ``o`` to a circle of radius ``r`` at a via's centre / along a track."""
    g = s.geom
    if s.kind == "circle":
        return o.distance(g[0], g[1]) - r
    return o.segment_distance((g[0], g[1]), (g[2], g[3])) - r


def _label(o: cg.Shape) -> str:
    return o.role + (f" {o.ref}" if o.ref else "") + (f" [{o.net}]" if o.net else "")


# --------------------------------------------------------------------------- the check


def check_subjects(
    rm: RegionModel,
    subjects: Sequence[Tuple[str, Any, List[cg.Shape]]],
    tol: float = TOL,
) -> List[Dict[str, Any]]:
    """Violations of ``subjects`` (``RegionModel.subjects``) against the window's copper."""
    out: List[Dict[str, Any]] = []
    seen: Set[Tuple[Any, ...]] = set()
    rules = rm.rules
    h2h = float(getattr(rules, "hole_to_hole", 0.0) or 0.0)
    hole_clr = float(rules.hole_clearance or 0.0)
    edge_clr = float(rules.edge_clearance or 0.0)

    def add(kind, u, s, o, gap, need, layer, other_id) -> None:
        key = (kind,) + tuple(sorted((u, other_id)))
        if key in seen:
            return
        seen.add(key)
        at = _where(s, o)
        row: Dict[str, Any] = {
            "kind": kind,
            "net": s.net,
            "other": o.net if o.role not in ("edge", "keepout") else o.role,
            "layer": layer,
            "at": [round(at[0], 3), round(at[1], 3)],
            "gapMm": round(gap, 4),
            "requiredMm": round(need, 4),
            "item": s.role,
            "obstacle": _label(o),
            "uuids": [x for x in (u, other_id) if x and not x.startswith("@")],
        }
        out.append(row)

    bound = rm.max_need()
    reach = bound + 0.05

    def bbox_gap(a, b) -> float:
        dx = max(a[0] - b[2], b[0] - a[2], 0.0)
        dy = max(a[1] - b[3], b[1] - a[3], 0.0)
        return math.hypot(dx, dy)

    for u, _item, ss in subjects:
        for s in ss:
            net, kind = s.net, s.role  # track / via
            x0, y0, x1, y1 = s.bbox
            q = (x0 - reach - 0.5, y0 - reach - 0.5, x1 + reach + 0.5, y1 + reach + 0.5)
            near = [
                o
                for o in rm.index.query(*q)
                if o is not s
                and bbox_gap(s.bbox, o.bbox) <= reach + (0.5 if o.role == "pad" else 0)
            ]
            for o in near:
                ouid = str(o.meta.get("uuid") or (f"@{o.ref}" if o.ref else f"@{id(o)}"))
                if ouid == u:
                    continue
                common = s.layers & o.layers
                if o.role == "keepout":
                    forbid = o.meta.get("noVias") if kind == "via" else o.meta.get("noTracks")
                    if not forbid or not common:
                        continue
                    gap = _gap(s, o)
                    if gap < -tol:
                        add("keepout", u, s, o, gap, 0.0, sorted(common)[0], ouid)
                    continue
                if o.role == "hole":
                    gap = _gap(s, o)
                    if gap < hole_clr - tol:
                        add("hole", u, s, o, gap, hole_clr, None, ouid)
                    continue
                if not common or (net and o.net == net):
                    continue
                gap = _gap(s, o)
                if gap >= bound and (o.role != "pad" or gap >= rm.own(o, None)):
                    continue
                layer = sorted(common)[0] if len(common) == 1 or kind != "via" else None
                need = rm.need(net, kind, o, layer)
                if gap <= 0 and o.net and net:
                    add("short", u, s, o, gap, need, layer, ouid)
                elif gap < need - tol:
                    add("clearance", u, s, o, gap, need, layer, ouid)
            # drills near this copper: hole clearance (other nets), hole to hole (vias)
            my_drill = s.meta.get("drill") if kind == "via" else None
            for d in rm.drill_index.query(*q):
                same_spot = (
                    kind == "via"
                    and abs(d.geom[0] - s.geom[0]) < 1e-6
                    and abs(d.geom[1] - s.geom[1]) < 1e-6
                )
                if same_spot or bbox_gap(s.bbox, d.bbox) > reach:
                    continue
                did = str(d.meta.get("uuid") or (f"@{d.ref}" if d.ref else f"@{id(d)}"))
                if d.net != net or not net:
                    gap = _gap(s, d)
                    if gap < hole_clr - tol:
                        add("hole", u, s, d, gap, hole_clr, None, did)
                if my_drill and h2h > 0:
                    gap = _centre_gap(s, d, my_drill / 2)
                    if gap < h2h - tol:
                        add("holeToHole", u, s, d, gap, h2h, None, did)
            if my_drill:
                # this via's drill to other-net copper
                for o in near:
                    if o.role in ("keepout", "hole") or not o.net or o.net == net:
                        continue
                    gap = _centre_gap(s, o, my_drill / 2)
                    if gap < hole_clr - tol:
                        ouid = str(o.meta.get("uuid") or (f"@{o.ref}" if o.ref else ""))
                        add("hole", u, s, o, gap, hole_clr, None, ouid)
            for e in rm.edge_index.query(*q):
                gap = _gap(s, e)
                if gap < edge_clr - tol:
                    add("edge", u, s, e, gap, edge_clr, None, f"@edge{id(e)}")
    order = {"short": 0, "clearance": 1, "hole": 2, "holeToHole": 3, "edge": 4, "keepout": 5}
    out.sort(key=lambda r: (order.get(r["kind"], 9), r["gapMm"] - r["requiredMm"]))
    return out


def _items_box(board: Any, uuids: Set[str]) -> Optional[Box]:
    xs: List[float] = []
    ys: List[float] = []
    for t in board.GetTracks():
        u = _uuid(t)
        if u not in uuids and u[:8] not in uuids:
            continue
        bb = t.GetBoundingBox()
        xs += [cg.mm(bb.GetLeft()), cg.mm(bb.GetRight())]
        ys += [cg.mm(bb.GetTop()), cg.mm(bb.GetBottom())]
    if not xs:
        return None
    return (min(xs), min(ys), max(xs), max(ys))


def region_violations(
    board: Any,
    box: Optional[Box] = None,
    board_path: Optional[str] = None,
    nets: Optional[Iterable[str]] = None,
    uuids: Optional[Iterable[str]] = None,
    layers: Optional[Iterable[str]] = None,
    rules: Optional[cg.Rules] = None,
) -> List[Dict[str, Any]]:
    """In-process region DRC: the violations of the tracks/vias touching ``box`` (or of the
    items ``uuids``, or of ``nets`` inside the box) against everything around them. Raises
    ValueError when neither a box nor items are given."""
    uu = {str(u) for u in uuids} if uuids is not None else None
    if box is None:
        if not uu:
            raise ValueError("region_violations needs a box or item uuids")
        box = _items_box(board, uu)
        if box is None:
            return []
    rm = RegionModel(board, expand(box, DEFAULT_MARGIN), board_path, rules)
    subj = rm.subjects(
        box if uu is None else None,
        uu,
        set(nets) if nets is not None else None,
        set(layers) if layers is not None else None,
    )
    return check_subjects(rm, subj)


# --------------------------------------------------------------------------- the tool


def _parse_box(raw: Any) -> Optional[Box]:
    if raw is None:
        return None
    from utils.rect_params import rect_from_mapping

    if isinstance(raw, (list, tuple)) and len(raw) == 4:
        x0, y0, x1, y1 = (float(v) for v in raw)
        return (min(x0, x1), min(y0, y1), max(x0, x1), max(y0, y1))
    if isinstance(raw, dict):
        b = rect_from_mapping(raw)
        if b is None:
            raise ValueError("region must be a rectangle {x1, y1, x2, y2} (or x0/y0/x1/y1)")
        return tuple(float(v) for v in b)  # type: ignore[return-value]
    raise ValueError("region must be a rectangle {x1, y1, x2, y2} or [x1, y1, x2, y2]")


class RegionCheckCommands:
    def __init__(self, board_provider: Callable[[], Any]) -> None:
        self._board = board_provider

    @property
    def board(self) -> Any:
        return self._board()

    def check_region(self, params: Dict[str, Any]) -> Dict[str, Any]:
        board = self.board
        if board is None:
            return _fail("No board is loaded", "Load or create a board first")
        t0 = time.time()
        try:
            box = _parse_box(params.get("region"))
            items = params.get("items")
            if items is not None and (
                not isinstance(items, list) or not all(isinstance(u, str) for u in items)
            ):
                raise ValueError("items must be a list of uuids (or 8+ character prefixes)")
            nets = params.get("nets")
            if nets is not None and (
                not isinstance(nets, list) or not all(isinstance(n, str) for n in nets)
            ):
                raise ValueError("nets must be a list of net names")
            layers = params.get("layers")
            if layers is not None and (
                not isinstance(layers, list) or not all(isinstance(n, str) for n in layers)
            ):
                raise ValueError("layers must be a list of copper layer names")
            if box is None and not items:
                raise ValueError("give region {x1, y1, x2, y2} or items [uuid, ...]")
            margin = float(params.get("margin", DEFAULT_MARGIN))
            if not 0.0 <= margin <= 20.0:
                raise ValueError("margin must be between 0 and 20 mm")
        except (TypeError, ValueError) as exc:
            return _fail("Invalid check_region request", str(exc))
        try:
            try:
                path = board.GetFileName() or None
            except Exception:
                path = None
            uu = {u for u in items} if items else None
            inner = box
            if inner is None:
                inner = _items_box(board, uu or set())
                if inner is None:
                    return _fail("check_region: none of the items was found", sorted(uu or [])[:5])
            rm = RegionModel(board, expand(inner, margin), path)
            subj = rm.subjects(
                box if uu is None else None,
                uu,
                set(nets) if nets else None,
                set(layers) if layers else None,
            )
            if uu is not None and box is not None:
                subj = [s for s in subj if any(_shape_hits_box(x, box) for x in s[2])]
            bad = check_subjects(rm, subj)
        except Exception as exc:
            logger.exception("check_region failed")
            return _fail("check_region failed", f"{type(exc).__name__}: {exc}")
        by_kind: Dict[str, int] = {}
        by_net: Dict[str, int] = {}
        for v in bad:
            by_kind[v["kind"]] = by_kind.get(v["kind"], 0) + 1
            by_net[v["net"] or "?"] = by_net.get(v["net"] or "?", 0) + 1
        limit = resolve_limit(params, default=10)
        detail = str(params.get("detail") or "summary")
        rows = bad if limit is None else bad[:limit]
        if detail == "summary":
            rows = [{k: v for k, v in r.items() if k != "obstacle"} for r in rows]
        out: Dict[str, Any] = {
            "success": True,
            "clean": not bad,
            "violations": len(bad),
            "byKind": by_kind,
            "byNet": dict(sorted(by_net.items(), key=lambda kv: -kv[1])[:10]),
            "checked": {
                "tracks": sum(1 for s in subj if s[2] and s[2][0].role == "track"),
                "vias": sum(1 for s in subj if s[2] and s[2][0].role == "via"),
            },
            "items": rows,
            "seconds": round(time.time() - t0, 3),
        }
        if limit is not None and len(bad) > limit:
            out["itemsOmitted"] = len(bad) - limit
        if box is not None:
            out["region"] = [round(v, 3) for v in box]
        out["message"] = (
            "clean: no short or clearance violation in the region"
            if not bad
            else f"{len(bad)} violation(s): "
            + ", ".join(f"{n} {k}" for k, n in sorted(by_kind.items(), key=lambda kv: -kv[1]))
        )
        return out


def region_check_routes(board_provider: Callable[[], Any]) -> Dict[str, Callable]:
    cmds = RegionCheckCommands(board_provider)
    return {"check_region": cmds.check_region}


__all__ = ["RegionModel", "check_subjects", "region_violations", "region_check_routes"]
