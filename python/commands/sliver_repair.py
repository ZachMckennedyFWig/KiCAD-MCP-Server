"""``repair_slivers``: fix the hairline clearance errors a router leaves (MCP_UPGRADE_SPEC 3.8,
MCP_ISSUES #74, spec 5 A7).

Freerouting leaves 0.002-0.003 mm clearance slivers, mostly against solder-jumper pads (custom
pad shapes the DSN approximates a little smaller than KiCad's checker does): DBG_TX against
JP201.2 at 0.1481 of 0.15 mm, I2S_LRCK against JP402.2 at 0.1474 mm. A keep-if-not-worse
finishing step never removes such an error, so it survives to the end. This tool does:

1. **Find**: one KiCad DRC (kicad-cli on a staged copy, zones refilled). Every ``clearance``
   error whose shortfall (required - actual, from the message) is below ``maxShortfall`` and
   that names a straight, unlocked track segment is a sliver.
2. **Move**, trying in order until KiCad's own geometry says the moved copper is clear:
   a. the whole segment, along the separating normal (from the nearest points of the segment's
      centre line and the other item's real copper outline: KiCad's pad polygon, so custom pads
      count as KiCad sees them) by ``shortfall + margin``; segments of the net that end on a
      moved endpoint are dragged with it;
   b. only the endpoint nearer the sliver, by enough to open the gap there;
   c. only the other endpoint;
   d. (``reroute``, default true) rip the segment and re-route that one connection with the A*
      router (``route_connection {from, to, keepIf: 'fewerUnconnected'}``) at its width.
   The check ("exact checker") is KiCad's ``SHAPE::Collide`` of each moved segment against every
   other-net pad, track and via on its layer with the pair's clearance
   (``utils.clearance_model``, at least the DRC's own figure for the item in the error), plus
   board-edge clearance. An endpoint that sat in a same-net pad must stay in it.
3. **Keep**: a second DRC; a fix whose sliver is still reported, or whose moved copper a new
   error names, is put back; then (``verify``) a last DRC, and everything is put back unless
   DRC errors dropped and real opens did not rise.

``dryRun`` finds the slivers and plans the moves (the geometry is tried and put back), without
the A* step and without the second DRC.
"""

from __future__ import annotations

import logging
import math
import time
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from utils import drc_delta
from utils.board_items import delete_board_item
from utils.clearance_model import ClearanceModel, own_clearance_mm
from utils.summarize import group_counts, resolve_limit, summarize_items

from utils import copper_geometry as cg

logger = logging.getLogger("kicad_interface")

DEFAULT_MAX_SHORTFALL = 0.01
DEFAULT_MARGIN = 0.005
ENDPOINT_TOL_NM = 1000  # 1 um: track ends that coincide

Point = Tuple[float, float]


def _r(v: float, nd: int = 4) -> float:
    return round(float(v), nd)


def _uuid(item: Any) -> str:
    try:
        u = item.m_Uuid.AsString()
        return u if isinstance(u, str) else ""
    except Exception:
        return ""


# ---------------------------------------------------------------- pure geometry


def endpoint_moves(
    a: Point, b: Point, near: Point, normal: Point, dist: float
) -> List[Tuple[str, Dict[str, Point]]]:
    """Candidate moves (strategy name, {"a"|"b": new point}) that push the point ``near`` of
    segment a-b by ``dist`` along ``normal``: the whole segment, then the nearer endpoint,
    then the other one (each endpoint move scaled by its lever, at most 4x)."""
    nx, ny = normal
    seg = (b[0] - a[0], b[1] - a[1])
    l2 = seg[0] ** 2 + seg[1] ** 2
    t = (
        0.5
        if l2 <= 0
        else max(0.0, min(1.0, ((near[0] - a[0]) * seg[0] + (near[1] - a[1]) * seg[1]) / l2))
    )

    def shift(p: Point, k: float) -> Point:
        return (p[0] + nx * dist * k, p[1] + ny * dist * k)

    out: List[Tuple[str, Dict[str, Point]]] = [
        ("segment", {"a": shift(a, 1.0), "b": shift(b, 1.0)})
    ]
    ends = [("b", t), ("a", 1.0 - t)]
    ends.sort(key=lambda e: -e[1])  # nearer endpoint (bigger lever) first
    for i, (name, lever) in enumerate(ends):
        if lever < 0.25:
            continue
        p = b if name == "b" else a
        out.append(
            ("nearEndpoint" if i == 0 else "otherEndpoint", {name: shift(p, min(4.0, 1.0 / lever))})
        )
    return out


def separating_normal(a: Point, b: Point, other: Any) -> Tuple[Point, Point, float]:
    """(unit normal from the other item towards the segment, nearest point on the segment's
    centre line, centre-line distance). ``other`` is a shapely geometry."""
    from shapely.geometry import LineString, Point as SPoint
    from shapely.ops import nearest_points

    line = LineString([a, b]) if a != b else SPoint(a)
    p_seg, p_oth = nearest_points(line, other)
    dx, dy = p_seg.x - p_oth.x, p_seg.y - p_oth.y
    d = math.hypot(dx, dy)
    if d < 1e-9:  # centre line touches the other copper: push perpendicular, away from it
        ux, uy = b[0] - a[0], b[1] - a[1]
        n = math.hypot(ux, uy) or 1.0
        px, py = -uy / n, ux / n
        c = other.centroid
        if (p_seg.x - c.x) * px + (p_seg.y - c.y) * py < 0:
            px, py = -px, -py
        return (px, py), (p_seg.x, p_seg.y), 0.0
    return (dx / d, dy / d), (p_seg.x, p_seg.y), d


# ---------------------------------------------------------------- board helpers


def _poly_to_shapely(poly_set: Any) -> Any:
    from shapely.geometry import Polygon
    from shapely.ops import unary_union

    parts = []
    for i in range(poly_set.OutlineCount()):
        ch = poly_set.COutline(i)
        pts = [(cg.mm(ch.CPoint(k).x), cg.mm(ch.CPoint(k).y)) for k in range(ch.PointCount())]
        if len(pts) >= 3:
            parts.append(Polygon(pts).buffer(0))
    return unary_union(parts) if parts else None


def item_outline(item: Any, layer_id: int, pcbnew: Any) -> Any:
    """Shapely outline of a pad / track / via on a layer (the real pad polygon, error outside)."""
    from shapely.geometry import LineString, Point as SPoint

    cls = item.GetClass()
    if cls == "PCB_PAD" or cls == "PAD":
        err = getattr(pcbnew, "ERROR_OUTSIDE", 1)
        return _poly_to_shapely(item.GetEffectivePolygon(layer_id, err))
    if cls == "PCB_VIA":
        pos = item.GetPosition()
        try:
            w = cg.mm(item.GetWidth(layer_id))
        except TypeError:
            w = cg.mm(item.GetWidth())
        return SPoint(cg.mm(pos.x), cg.mm(pos.y)).buffer(w / 2, 32)
    a, b = item.GetStart(), item.GetEnd()
    pa, pb = (cg.mm(a.x), cg.mm(a.y)), (cg.mm(b.x), cg.mm(b.y))
    geom = LineString([pa, pb]) if pa != pb else SPoint(pa)
    return geom.buffer(cg.mm(item.GetWidth()) / 2, 32)


class Board:
    """Uuid lookups and the exact clearance check on a pcbnew board."""

    def __init__(self, board: Any, pcbnew: Any) -> None:
        self.board = board
        self.pcbnew = pcbnew
        self.rules = cg.Rules(board)
        self.cm = ClearanceModel.for_board(board, self.rules)
        self.cu_names = {lid: board.GetLayerName(lid) for lid in board.GetEnabledLayers().CuStack()}
        try:
            self.edges = cg.SpatialIndex(cg.outline_edges(cg.board_outlines(board, pcbnew)))
        except Exception:
            self.edges = cg.SpatialIndex([])

    def tracks(self) -> Dict[str, Any]:
        return {_uuid(t): t for t in self.board.GetTracks()}

    def pads(self) -> Dict[str, Any]:
        out = {}
        for fp in self.board.GetFootprints():
            for p in fp.Pads():
                out[_uuid(p)] = p
        return out

    def find(self, uuid: str) -> Any:
        t = self.tracks().get(uuid)
        return t if t is not None else self.pads().get(uuid)

    def _kind(self, item: Any) -> str:
        cls = item.GetClass()
        if cls == "PCB_VIA":
            return "via"
        if cls in ("PCB_PAD", "PAD"):
            return "pad"
        return "track"

    def clear(
        self, seg: Any, need_for: Dict[str, float], skip: Sequence[str] = ()
    ) -> Tuple[bool, Optional[str]]:
        """KiCad's exact check of one track segment against other-net copper on its layer."""
        lid = seg.GetLayer()
        layer = self.cu_names.get(lid)
        net = seg.GetNetname()
        own = own_clearance_mm(seg, lid)
        shape = seg.GetEffectiveShape(lid)
        bb = seg.GetBoundingBox()
        m = self.pcbnew.FromMM(1.0)
        x0, y0, x1, y1 = bb.GetLeft() - m, bb.GetTop() - m, bb.GetRight() + m, bb.GetBottom() + m
        skip_set = set(skip) | {_uuid(seg)}

        def inside(item: Any) -> bool:
            ob = item.GetBoundingBox()
            return not (
                ob.GetRight() < x0 or ob.GetLeft() > x1 or ob.GetBottom() < y0 or ob.GetTop() > y1
            )

        others: List[Any] = [t for t in self.board.GetTracks() if t.IsOnLayer(lid)]
        for fp in self.board.GetFootprints():
            others += [p for p in fp.Pads() if p.IsOnLayer(lid)]
        for o in others:
            u = _uuid(o)
            if u in skip_set or (o.GetNetname() == net and net) or not inside(o):
                continue
            kind = self._kind(o)
            need = self.cm.pair(
                net, "track", o.GetNetname(), kind, layer, own, own_clearance_mm(o, lid)
            )
            need = max(need, need_for.get(u, 0.0))
            if shape.Collide(o.GetEffectiveShape(lid), self.pcbnew.FromMM(need)):
                ref = ""
                if kind == "pad":
                    ref = f"{o.GetParentFootprint().GetReference()}.{o.GetNumber()}"
                return False, f"{kind} {ref or o.GetNetname()}".strip()
        a, b = seg.GetStart(), seg.GetEnd()
        pa, pb = (cg.mm(a.x), cg.mm(a.y)), (cg.mm(b.x), cg.mm(b.y))
        hw = cg.mm(seg.GetWidth()) / 2
        r = hw + self.rules.edge_clearance + 0.1
        for e in self.edges.query(
            min(pa[0], pb[0]) - r,
            min(pa[1], pb[1]) - r,
            max(pa[0], pb[0]) + r,
            max(pa[1], pb[1]) + r,
        ):
            if e.segment_distance(pa, pb) - hw < self.rules.edge_clearance - 1e-6:
                return False, "board edge"
        return True, None


def _nm_point(pcbnew: Any, p: Point) -> Any:
    return pcbnew.VECTOR2I(pcbnew.FromMM(p[0]), pcbnew.FromMM(p[1]))


def _copy(pcbnew: Any, v: Any) -> Any:
    return pcbnew.VECTOR2I(int(v.x), int(v.y))


def _same(v1: Any, v2: Any) -> bool:
    return abs(v1.x - v2.x) <= ENDPOINT_TOL_NM and abs(v1.y - v2.y) <= ENDPOINT_TOL_NM


class SliverFixer:
    def __init__(
        self,
        board: Any,
        params: Dict[str, Any],
        drc: Optional[
            Callable[[Any], Tuple[Optional[List[Dict[str, Any]]], Dict[str, Any]]]
        ] = None,
        router: Optional[Callable[[Dict[str, Any]], Dict[str, Any]]] = None,
    ) -> None:
        import pcbnew

        self.board = board
        self.pcbnew = pcbnew
        self.params = params
        self.drc = drc or (lambda b: drc_delta.board_violations(b))
        self.router = router
        self.view = Board(board, pcbnew)

    # ------------------------------------------------------------ find

    def slivers(
        self, violations: Sequence[Dict[str, Any]], max_short: float
    ) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
        tracks = self.view.tracks()
        pads = self.view.pads()
        found, unfixable = [], []
        for v in drc_delta.errors(violations):
            if v.get("type") != "clearance":
                continue
            rq = drc_delta.parse_clearance(v.get("message", ""))
            if rq is None:
                continue
            short = rq[0] - rq[1]
            if not 0 < short < max_short:
                continue
            uuids = [str(it.get("uuid")) for it in v.get("items") or [] if it.get("uuid")]
            row = {
                "required": rq[0],
                "actual": rq[1],
                "shortfall": _r(short, 4),
                "items": [str(it.get("description", ""))[:60] for it in v.get("items") or []],
                "_key": drc_delta.key(v),
                "_uuids": uuids,
            }
            segs = [
                tracks[u]
                for u in uuids
                if u in tracks and tracks[u].GetClass() == "PCB_TRACK" and not tracks[u].IsLocked()
            ]
            if not segs:
                unfixable.append(dict(row, reason="no unlocked straight track segment in it"))
                continue
            row["_segs"] = [_uuid(s) for s in segs]
            row["_other"] = {u: (tracks.get(u) or pads.get(u)) for u in uuids}
            row["net"] = segs[0].GetNetname()
            found.append(row)
        return found, unfixable

    # ------------------------------------------------------------ move

    def _connected(self, seg: Any, end: Any) -> List[Tuple[Any, str]]:
        """Same-net tracks on seg's layer with an endpoint at ``end`` (to drag along)."""
        out = []
        lid, net, me = seg.GetLayer(), seg.GetNetname(), _uuid(seg)
        for t in self.board.GetTracks():
            if t.GetClass() != "PCB_TRACK" or _uuid(t) == me:
                continue
            if t.GetNetname() != net or t.GetLayer() != lid:
                continue
            if _same(t.GetStart(), end):
                out.append((t, "start"))
            elif _same(t.GetEnd(), end):
                out.append((t, "end"))
        return out

    def _in_pad_ok(self, seg: Any, old: Any, new: Any) -> bool:
        """An endpoint that sat inside a same-net pad must still be inside one."""
        lid = seg.GetLayer()
        for fp in self.board.GetFootprints():
            for p in fp.Pads():
                if p.GetNetname() != seg.GetNetname() or not p.IsOnLayer(lid):
                    continue
                if p.HitTest(old) and not p.HitTest(new):
                    return False
        return True

    def try_moves(self, row: Dict[str, Any], margin: float) -> Optional[Dict[str, Any]]:
        """Apply the first legal move of one sliver; returns the fix record (with ``undo``)."""
        pcbnew = self.pcbnew
        tracks = self.view.tracks()
        for su in row["_segs"]:
            seg = tracks.get(su)
            if seg is None:
                continue
            lid = seg.GetLayer()
            others = [o for u, o in row["_other"].items() if u != su and o is not None]
            if not others:
                continue
            other = others[0]
            outline = item_outline(other, lid, pcbnew)
            if outline is None or outline.is_empty:
                continue
            # copies: SWIG returns the track's own point, which SetStart would change
            a0, b0 = _copy(pcbnew, seg.GetStart()), _copy(pcbnew, seg.GetEnd())
            a, b = (cg.mm(a0.x), cg.mm(a0.y)), (cg.mm(b0.x), cg.mm(b0.y))
            normal, near, _d = separating_normal(a, b, outline)
            dist = row["shortfall"] + margin
            need_for = {_uuid(other): row["required"]}
            for name, ends in endpoint_moves(a, b, near, normal, dist):
                undo: List[Tuple[str, str, Any]] = []
                ok = True
                moved_ids = [su]
                for which, p in ends.items():
                    old = a0 if which == "a" else b0
                    new = _nm_point(pcbnew, p)
                    if not self._in_pad_ok(seg, old, new):
                        ok = False
                        break
                    for t, side in self._connected(seg, old):
                        here = t.GetStart() if side == "start" else t.GetEnd()
                        undo.append((_uuid(t), side, _copy(pcbnew, here)))
                        (t.SetStart if side == "start" else t.SetEnd)(new)
                        moved_ids.append(_uuid(t))
                    undo.append((su, "start" if which == "a" else "end", old))
                    (seg.SetStart if which == "a" else seg.SetEnd)(new)
                bad = None
                if ok:
                    live = self.view.tracks()
                    for u in dict.fromkeys(moved_ids):
                        good, why = self.view.clear(live[u], need_for)
                        if not good:
                            bad = why
                            break
                if ok and bad is None:
                    return {
                        "method": name,
                        "moveMm": _r(dist, 4),
                        "undo": undo,
                        "moved": list(dict.fromkeys(moved_ids)),
                    }
                self._undo_moves(undo)
        return None

    def _undo_moves(self, undo: Sequence[Tuple[str, str, Any]]) -> None:
        live = self.view.tracks()
        for u, side, pos in reversed(list(undo)):
            t = live.get(u)
            if t is None:
                continue
            p = self.pcbnew.VECTOR2I(int(pos.x), int(pos.y))
            (t.SetStart if side == "start" else t.SetEnd)(p)

    def try_reroute(self, row: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        """Rip the segment and re-route that one connection with A*."""
        tracks = self.view.tracks()
        for su in row["_segs"]:
            seg = tracks.get(su)
            if seg is None:
                continue
            spec = {
                "start": (seg.GetStart().x, seg.GetStart().y),
                "end": (seg.GetEnd().x, seg.GetEnd().y),
                "width": seg.GetWidth(),
                "layer": seg.GetLayer(),
                "net": seg.GetNetname(),
            }
            layer = self.view.cu_names.get(spec["layer"])
            before = set(tracks)
            delete_board_item(self.board, seg)
            p = {
                "net": spec["net"],
                "from": {
                    "x": cg.mm(spec["start"][0]),
                    "y": cg.mm(spec["start"][1]),
                    "layer": layer,
                },
                "to": {"x": cg.mm(spec["end"][0]), "y": cg.mm(spec["end"][1]), "layer": layer},
                "keepIf": "fewerUnconnected",
                "width": cg.mm(spec["width"]),
                "maxSeconds": float(self.params.get("maxSeconds", 20)),
            }
            try:
                res = self._route(p)
            except Exception as exc:
                res = {"success": False, "message": f"{type(exc).__name__}: {exc}"}
            added = [u for u in self.view.tracks() if u not in before]
            if res.get("success") and res.get("written") and added:
                return {"method": "reroute", "added": added, "removed": spec, "moved": added}
            for t in [t for t in self.board.GetTracks() if _uuid(t) in set(added)]:
                delete_board_item(self.board, t)
            self._readd(spec)
        return None

    def _route(self, p: Dict[str, Any]) -> Dict[str, Any]:
        if self.router is not None:
            return self.router(p)
        from commands.astar_router import RouterCommands

        board = self.board
        return RouterCommands(board_provider=lambda: board).route_connection(p)

    def _readd(self, spec: Dict[str, Any]) -> str:
        pcbnew = self.pcbnew
        t = pcbnew.PCB_TRACK(self.board)
        t.SetStart(pcbnew.VECTOR2I(int(spec["start"][0]), int(spec["start"][1])))
        t.SetEnd(pcbnew.VECTOR2I(int(spec["end"][0]), int(spec["end"][1])))
        t.SetWidth(int(spec["width"]))
        t.SetLayer(spec["layer"])
        t.SetNet(self.board.FindNet(spec["net"]))
        self.board.Add(t)
        return _uuid(t)

    def undo(self, fix: Dict[str, Any]) -> None:
        if fix["method"] == "reroute":
            added = set(fix["added"])
            for t in [t for t in self.board.GetTracks() if _uuid(t) in added]:
                delete_board_item(self.board, t)
            self._readd(fix["removed"])
        else:
            self._undo_moves(fix["undo"])
        fix["undone"] = True

    # ------------------------------------------------------------ run

    def run(self) -> Dict[str, Any]:
        p = self.params
        t0 = time.time()
        max_short = _num(p, "maxShortfall", DEFAULT_MAX_SHORTFALL, 1e-5, 0.1)
        margin = _num(p, "margin", DEFAULT_MARGIN, 0.0, 0.05)
        dry = bool(p.get("dryRun", False))
        reroute = p.get("reroute", True) is not False
        limit = resolve_limit(p)
        board_path = None
        try:
            board_path = str(self.board.GetFileName() or "") or None
        except Exception:
            pass
        before, info = self.drc(self.board)
        runs = 1
        if before is None:
            raise RuntimeError(f"repair_slivers needs a DRC run, which failed: {info.get('error')}")
        found, unfixable = self.slivers(before, max_short)
        fixes: List[Tuple[Dict[str, Any], Dict[str, Any]]] = []
        failed: List[Dict[str, Any]] = []
        for row in found:
            fix = self.try_moves(row, margin)
            if fix is None and reroute and not dry:
                fix = self.try_reroute(row)
            if fix is None:
                failed.append(
                    dict(
                        row,
                        reason="no legal move"
                        + ("" if dry or not reroute else "; A* reroute failed"),
                    )
                )
                continue
            fixes.append((row, fix))
        m_before = drc_delta.metrics(before, self.board, board_path)
        out: Dict[str, Any] = {"success": True, "dryRun": dry}
        verdict = None
        m_after = None
        if dry:
            for _row, fix in fixes:
                self.undo(fix)
                fix["undone"] = False  # planned, not put back for a reason
        elif fixes:
            after, info = self.drc(self.board)
            runs += 1
            if after is None:
                for _row, fix in fixes:
                    self.undo(fix)
                raise RuntimeError(
                    f"DRC after the repairs failed (all put back): {info.get('error')}"
                )
            still = {drc_delta.key(v) for v in drc_delta.errors(after)}
            new_named = drc_delta.named(drc_delta.new_errors(before, after))
            undone = 0
            for row, fix in fixes:
                if row["_key"] in still:
                    why = "the sliver is still reported"
                elif set(fix["moved"]) & new_named:
                    why = "the moved copper is named in a new DRC error"
                else:
                    continue
                self.undo(fix)
                undone += 1
                failed.append(dict(row, reason=f"put back: {why}", method=fix["method"]))
            final: Optional[List[Dict[str, Any]]] = after
            if undone and p.get("verify", True) is not False:
                final, info = self.drc(self.board)
                runs += 1
                if final is None:
                    for _row, fix in fixes:
                        if not fix.get("undone"):
                            self.undo(fix)
                    raise RuntimeError(f"verify DRC failed (all put back): {info.get('error')}")
            m_after = drc_delta.metrics(final, self.board, board_path)
            live = [f for _r2, f in fixes if not f.get("undone")]
            ok = (
                live
                and m_after["drcErrorCount"] < m_before["drcErrorCount"]
                and m_after["realOpens"] <= m_before["realOpens"]
            )
            verdict = {
                "kept": bool(ok),
                "reason": (
                    f"DRC errors {m_before['drcErrorCount']} -> {m_after['drcErrorCount']}, "
                    f"real opens {m_before['realOpens']} -> {m_after['realOpens']}"
                ),
            }
            if not ok:
                for row, fix in fixes:
                    if not fix.get("undone"):
                        self.undo(fix)
                        failed.append(dict(row, reason="put back: keep rule", method=fix["method"]))
        fixed_rows = [
            _public(dict(row, method=fix["method"], moveMm=fix.get("moveMm")))
            for row, fix in fixes
            if not fix.get("undone")
        ]
        failed_rows = [_public(r) for r in failed]
        out.update(
            {
                "message": (
                    f"{'Would fix' if dry else 'Fixed'} {len(fixed_rows)} of {len(found) + len(unfixable)} "
                    f"clearance sliver(s) under {max_short:g} mm"
                    + (f"; {len(failed_rows)} not fixed" if failed_rows else "")
                    + (f"; {len(unfixable)} without a movable track" if unfixable else "")
                ),
                "counts": {
                    "slivers": len(found) + len(unfixable),
                    "fixed": len(fixed_rows),
                    "failed": len(failed_rows),
                    "unfixable": len(unfixable),
                },
                "fixedBy": group_counts(fixed_rows, lambda r: r["method"]),
                **summarize_items(fixed_rows, limit, "fixed"),
                **summarize_items(failed_rows, limit, "failed"),
                **summarize_items([_public(r) for r in unfixable], limit, "unfixable"),
                "drc": {
                    "before": drc_delta.short_metrics(m_before),
                    "after": drc_delta.short_metrics(m_after),
                    "runs": runs,
                },
                "seconds": round(time.time() - t0, 1),
            }
        )
        if verdict is not None:
            out["keepRule"] = verdict
        out["_changed"] = bool(fixed_rows) and not dry
        return out


def _public(row: Dict[str, Any]) -> Dict[str, Any]:
    return {k: v for k, v in row.items() if not k.startswith("_")}


def _num(params: Dict[str, Any], key: str, default: float, lo: float, hi: float) -> float:
    raw = params.get(key)
    if raw is None:
        return default
    if isinstance(raw, bool) or not isinstance(raw, (int, float)) or not lo <= raw <= hi:
        raise ValueError(f"{key} must be a number in [{lo}, {hi}] mm")
    return float(raw)


def repair_slivers(board: Any, params: Dict[str, Any]) -> Dict[str, Any]:
    """Entry point (see the module docstring): validates the options, then runs."""
    opts = dict(params)
    opts["maxShortfall"] = _num(params, "maxShortfall", DEFAULT_MAX_SHORTFALL, 1e-5, 0.1)
    opts["margin"] = _num(params, "margin", DEFAULT_MARGIN, 0.0, 0.05)
    opts["maxSeconds"] = _num(params, "maxSeconds", 20.0, 1.0, 300.0)
    opts["reroute"] = params.get("reroute", True) is not False
    opts["verify"] = params.get("verify", True) is not False
    opts["dryRun"] = bool(params.get("dryRun", False))
    return SliverFixer(board, opts).run()
