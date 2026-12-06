"""Finishing by completion windows: ``plan_escapes``, ``complete_opens``,
``resolve_boxed_pins``, ``apply_escape_template`` and ``resolve_hotspot``
(MCP_UPGRADE_SPEC 3.4, 3.5, section 6; MCP_ISSUES #59, #61, #76; MCP_WISHLIST
``plan_escapes`` / ``reserve_escapes``, ``resolve_hotspot``).

Ports of the routability lab's prototypes (``BC_Player_v2_lab/tools``): ``plan_escapes.py`` +
``commit_escapes.py`` (escapes, planned in ``commands/escape_planner.py``), ``e14_escround.py``
(escape-first completion windows), ``e15b_template.py`` + ``e18_plan.py`` (escape templates),
``e15_order.py`` / ``probe_pin.py`` (boxed pins) and ``e6.py`` (``clusters``,
``real_open_points``).

Every step that changes copper is **keep-if-better** (spec section 1): a checkpoint
(``commands/checkpoints.py``), the step, one kicad-cli DRC measure on a staged copy with zones
refilled, then ``utils.keep_rule.verdict`` (completion kind: real opens fewer, DRC errors not
more); a rejected step is reverted to its checkpoint. Freerouting never rips copper it did not
create (#59, lab E7), so a window **deletes** the copper it wants re-planned first.

Windows run one at a time and are never batched (spec section 7). ``parallel: true`` runs a
round's windows (and their ``attempts``) on board copies in the worker pool
(``utils/worker_pool.py``) and merges the kept ones **in sequence**, each merge measured again.
``async: true`` runs the whole tool in one pool worker on a copy of the board; ``job_status``
shows the window being worked on; ``job_apply`` writes the finished board back.

Replies are summary-first: before/after real opens and DRC errors, what was kept or reverted,
seconds, and the first ``limit`` windows/jobs (``detail: "items"`` / ``"full"`` for more).
``logFile`` appends one JSON line per window/job (the lab's ``build/*_results.jsonl``).
"""

from __future__ import annotations

import json
import logging
import math
import os
import re
import shutil
import sys
import tempfile
import time
from collections import defaultdict
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Set, Tuple

from utils import completion_geom as cgeom
from utils import copper_geometry as cg
from utils.board_items import delete_board_item
from utils.rect_params import rect_from_mapping
from utils.summarize import resolve_limit

logger = logging.getLogger("kicad_interface")

GROUND_RE = re.compile(r"^(?:.*/)?(?:GND\w*|\w*GND|VSS\w*|EARTH|0V|CHASSIS)$", re.IGNORECASE)
CORRIDOR_PREFIX = "PWR_"
DEFAULT_SIGNAL_LAYERS = ("F.Cu", "B.Cu")
DRC_TIMEOUT_S = 900
POLISH_TRIES = 6
POLISH_SECONDS = 30.0
DEFAULT_MAX_SECONDS = 4 * 3600.0
EVENT_PREFIX = "@@pool "
POOL_CHILD_ENV = "KICAD_MCP_POOL_CHILD"


def _fail(message: str, details: Any = None, **extra: Any) -> Dict[str, Any]:
    out: Dict[str, Any] = {"success": False, "message": message}
    if details is not None:
        out["errorDetails"] = details
    out.update(extra)
    return out


def _r(v: Any, nd: int = 2) -> Any:
    return round(float(v), nd) if isinstance(v, (int, float)) and not isinstance(v, bool) else v


def _num(params: Dict[str, Any], key: str, default: float, lo: float, hi: float) -> float:
    v = params.get(key, default)
    if v is None:
        v = default
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        raise ValueError(f"{key} must be a number")
    v = float(v)
    if not (lo <= v <= hi):
        raise ValueError(f"{key} must be between {lo:g} and {hi:g}")
    return v


def _int(params: Dict[str, Any], key: str, default: int, lo: int, hi: int) -> int:
    return int(_num(params, key, default, lo, hi))


def _choice(params: Dict[str, Any], key: str, allowed: Sequence[str], default: str) -> str:
    v = params.get(key)
    if v is None or v is True:
        return default
    if v is False:
        return "off" if "off" in allowed else default
    if v not in allowed:
        raise ValueError(f"{key} must be one of {list(allowed)}")
    return str(v)


def _opt_path(params: Dict[str, Any], key: str) -> Optional[str]:
    v = params.get(key)
    if v is None or v == "":
        return None
    if not isinstance(v, str):
        raise ValueError(f"{key} must be a path")
    return os.path.abspath(v)


def _is_ground(net: str) -> bool:
    return bool(GROUND_RE.match(net or ""))


def _uuid(item: Any) -> str:
    try:
        return item.m_Uuid.AsString()
    except Exception:
        return ""


def _brief(m: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """The keep-rule part of a measure, for replies and logs."""
    if not m:
        return m
    out: Dict[str, Any] = {k: m.get(k) for k in ("realOpens", "drcErrorCount") if k in m}
    if m.get("error"):
        out["error"] = m["error"]
    return out


def _emit(event: str, **fields: Any) -> None:
    """Progress line for the worker pool (``@@pool {json}``); only inside a pool worker."""
    if not os.environ.get(POOL_CHILD_ENV):
        return
    try:
        sys.stdout.write(
            EVENT_PREFIX + json.dumps({"event": event, "t": round(time.time(), 2), **fields}) + "\n"
        )
        sys.stdout.flush()
    except Exception:
        pass


# ============================================================================ board -> planner


def _shape_geom(s: cg.Shape) -> Any:
    from shapely.geometry import LineString, Point, Polygon, box

    g = s.geom
    if s.kind == "circle":
        return Point(g[0], g[1]).buffer(max(g[2], 1e-4), 16)
    if s.kind == "rect":
        return box(*g)
    if s.kind == "capsule":
        if (g[0], g[1]) == (g[2], g[3]):
            return Point(g[0], g[1]).buffer(max(g[4], 1e-4), 12)
        return LineString([(g[0], g[1]), (g[2], g[3])]).buffer(max(g[4], 1e-4), 8)
    return Polygon(g[0])


def _esc_dir(fp: Any, pad: Any, pcbnew: Any) -> Optional[Tuple[float, float]]:
    """Unit vector out of the package along the pad's long axis (lab export_route_data)."""
    try:
        if len(list(fp.Pads())) <= 3 or pad.GetAttribute() != pcbnew.PAD_ATTRIB_SMD:
            return None
        bb = pad.GetBoundingBox()
        w, h = cg.mm(bb.GetWidth()), cg.mm(bb.GetHeight())
        if abs(w - h) <= 0.05:
            return None
        ax = (1.0, 0.0) if w > h else (0.0, 1.0)
        pos, c = pad.GetPosition(), fp.GetPosition()
        dx, dy = cg.mm(pos.x - c.x), cg.mm(pos.y - c.y)
        if ax[0] * dx + ax[1] * dy < 0:
            ax = (-ax[0], -ax[1])
        return ax
    except Exception:
        return None


class BoardModel:
    """The planner's view of the board: pads, copper, outline, rules, plane regions."""

    def __init__(self, board: Any, board_path: Optional[str], fixed_all: bool = True) -> None:
        import pcbnew
        from shapely.geometry import Point, Polygon
        from shapely.ops import unary_union

        from commands.escape_planner import CopperRec, PadRec
        from commands.escape_planner import Rules as PlanRules

        self.board = board
        self.rules = cg.Rules(board, board_path)
        cu = {lid: board.GetLayerName(lid) for lid in board.GetEnabledLayers().CuStack()}
        self.cu = cu
        polys = cg.board_outlines(board, pcbnew)
        outline = None
        try:
            shapes = [Polygon(p) for p in polys if len(p) >= 3]
            outline = unary_union(shapes) if shapes else None
            # even-odd: an outline inside another is a hole
            if shapes and len(shapes) > 1:
                acc = None
                for sh in shapes:
                    acc = sh if acc is None else acc.symmetric_difference(sh)
                outline = acc
        except Exception:
            outline = None
        self.outline = outline
        self.plan_rules = PlanRules(
            hole_clearance=self.rules.hole_clearance,
            hole_to_hole=self.rules.hole_to_hole,
            edge_clearance=self.rules.edge_clearance,
            default_width=float(self.rules.default.get("track_width") or 0.0),
            default_via=float(self.rules.default.get("via_diameter") or 0.0),
            default_drill=float(self.rules.default.get("via_drill") or 0.0),
        )
        # same-net copper ends, to tell bare pads
        ends: Dict[str, List[Tuple[float, float]]] = defaultdict(list)
        locked_ends: Dict[str, List[Tuple[float, float]]] = defaultdict(list)
        self.copper: List[Any] = []
        for t in board.GetTracks():
            net = t.GetNetname() or ""
            locked = bool(t.IsLocked())
            if t.GetClass() == "PCB_VIA":
                p = t.GetPosition()
                xy = [(cg.mm(p.x), cg.mm(p.y))]
            else:
                a, b = t.GetStart(), t.GetEnd()
                xy = [(cg.mm(a.x), cg.mm(a.y)), (cg.mm(b.x), cg.mm(b.y))]
            ends[net] += xy
            if locked:
                locked_ends[net] += xy
            if not (fixed_all or locked):
                continue
            for s in cg.track_shapes(board, t, pcbnew, cu):
                if s.role == "via":
                    self.copper.append(
                        CopperRec(
                            _shape_geom(s),
                            net,
                            frozenset(s.layers),
                            "via",
                            float(s.meta.get("drill", 0.0)),
                            locked,
                            center=(s.geom[0], s.geom[1]),
                        )
                    )
                else:
                    self.copper.append(
                        CopperRec(_shape_geom(s), net, frozenset(s.layers), "track", 0.0, locked)
                    )
        # zones: plane regions per net (fills decide whether a pad is served)
        self.plane_regions: Dict[str, List[Tuple[str, Any]]] = defaultdict(list)
        zones = []
        for z in board.Zones():
            try:
                if z.GetIsRuleArea() or not z.GetNetname():
                    continue
                if str(z.GetZoneName()).startswith(CORRIDOR_PREFIX):
                    continue
                layers = [board.GetLayerName(lid) for lid in z.GetLayerSet().CuStack()]
                outline_z = z.Outline()
                for i in range(outline_z.OutlineCount()):
                    pts = cg._poly_points(outline_z.COutline(i))
                    if len(pts) >= 3:
                        poly = Polygon(pts)
                        if not poly.is_valid:
                            poly = poly.buffer(0)
                        for L in layers:
                            self.plane_regions[z.GetNetname()].append((L, poly))
                zones.append(z)
            except Exception:
                continue
        self.pads: List[Any] = []
        self.pad_obj: Dict[str, Any] = {}
        for fp in board.GetFootprints():
            ref = fp.GetReference()
            for pad in fp.Pads():
                net = pad.GetNetname() or ""
                shapes = cg.pad_shapes(board, pad, pcbnew, cu)
                if not shapes:
                    continue
                geom = unary_union([_shape_geom(s) for s in shapes])
                pad_layers = frozenset(L for s in shapes for L in s.layers)
                smd = pad.GetAttribute() == pcbnew.PAD_ATTRIB_SMD
                layer = cg.pad_copper_layer(pad, cu) if smd else None
                pos = pad.GetPosition()
                x, y = cg.mm(pos.x), cg.mm(pos.y)
                bb = pad.GetBoundingBox()
                drill = 0.0
                if not smd:
                    try:
                        d = pad.GetDrillSize()
                        drill = max(cg.mm(d.x), cg.mm(d.y))
                    except Exception:
                        drill = 0.0
                rules = self.rules.for_net(net) if net else self.rules.default
                rec = PadRec(
                    ref=ref,
                    num=str(pad.GetNumber()),
                    net=net,
                    x=x,
                    y=y,
                    w=cg.mm(bb.GetWidth()),
                    h=cg.mm(bb.GetHeight()),
                    layer=layer,
                    layers=pad_layers,
                    esc=_esc_dir(fp, pad, pcbnew),
                    geom=geom,
                    drill=drill,
                    width=float(rules["track_width"]),
                    clearance=float(rules["clearance"]),
                    via=float(rules["via_diameter"]),
                    via_drill=float(rules["via_drill"]),
                )
                if net:
                    half_w, half_h = rec.w / 2 + 0.02, rec.h / 2 + 0.02
                    rec.served = any(
                        abs(ex - x) <= half_w and abs(ey - y) <= half_h for ex, ey in ends[net]
                    )
                    rec.locked_copper = any(
                        abs(ex - x) <= half_w and abs(ey - y) <= half_h
                        for ex, ey in locked_ends[net]
                    )
                    if not rec.served and layer is not None:
                        for z in zones:
                            try:
                                if z.GetNetname() != net:
                                    continue
                                lid = [k for k, v in cu.items() if v == layer][0]
                                if z.IsOnLayer(lid) and z.HitTestFilledArea(lid, pos):
                                    rec.served = True
                                    break
                            except Exception:
                                continue
                self.pads.append(rec)
                self.pad_obj[rec.label] = pad
        self._point = Point

    def planner(self) -> Any:
        from commands.escape_planner import EscapePlanner

        return EscapePlanner(
            self.pads, self.copper, self.outline, self.plan_rules, self.plane_regions
        )

    def plane_nets(self) -> Set[str]:
        return set(self.plane_regions)

    def pads_in(self, box: cgeom.Box) -> List[Any]:
        return [p for p in self.pads if cgeom.point_in_box(box, p.x, p.y)]


def write_plan(board: Any, plan: Dict[str, Dict[str, Any]], lock: bool = True) -> Dict[str, Any]:
    """Commit an escape plan: stubs on the pin's layer, vias at the planned size; all new items
    are removed again if any write fails. Returns ``{segments, vias, uuids}``."""
    import pcbnew

    ids = {board.GetLayerName(lid): lid for lid in board.GetEnabledLayers().CuStack()}
    mm = pcbnew.FromMM
    added: List[Any] = []
    nseg = nvia = 0
    try:
        for ref, r in plan.items():
            for c in r.get("commits") or []:
                netinfo = board.FindNet(c["net"])
                if netinfo is None:
                    continue
                pts = c["poly"]
                for a, b in zip(pts, pts[1:]):
                    if abs(a[0] - b[0]) + abs(a[1] - b[1]) < 1e-4:
                        continue
                    t = pcbnew.PCB_TRACK(board)
                    t.SetStart(pcbnew.VECTOR2I(mm(a[0]), mm(a[1])))
                    t.SetEnd(pcbnew.VECTOR2I(mm(b[0]), mm(b[1])))
                    t.SetWidth(mm(c["width"]))
                    t.SetLayer(ids[c["layer"]])
                    t.SetNet(netinfo)
                    t.SetLocked(bool(lock))
                    board.Add(t)
                    added.append(t)
                    nseg += 1
                v = c.get("via")
                if v:
                    via = pcbnew.PCB_VIA(board)
                    via.SetPosition(pcbnew.VECTOR2I(mm(v["x"]), mm(v["y"])))
                    try:
                        via.SetWidth(mm(v["d"]))
                    except TypeError:
                        via.SetWidth(pcbnew.F_Cu, mm(v["d"]))
                    via.SetDrill(mm(v["drill"]))
                    via.SetNet(netinfo)
                    via.SetLocked(bool(lock))
                    board.Add(via)
                    added.append(via)
                    nvia += 1
    except Exception:
        for item in added:
            try:
                delete_board_item(board, item)
            except Exception:
                pass
        raise
    return {"segments": nseg, "vias": nvia, "uuids": [_uuid(t) for t in added]}


# ============================================================================ boxed-pin test


def pad_escape_reachable(
    board: Any,
    pad: Any,
    radius: float,
    ignore_copper: bool,
    rules: Optional[cg.Rules] = None,
    shapes: Optional[Sequence[cg.Shape]] = None,
    step: float = 0.025,
) -> Dict[str, Any]:
    """Can a track of the pad's net get out of the pad within ``radius`` (a grid search on the
    pad's layer, 8-connected, obstacles inflated by clearance + half width): out of the
    circle, onto a spot where a via fits, or onto other same-net copper? With
    ``ignore_copper`` other-net tracks and vias are ignored (pads still count)."""
    import numpy as np
    import pcbnew

    rules = rules or cg.Rules(board)
    cu = {lid: board.GetLayerName(lid) for lid in board.GetEnabledLayers().CuStack()}
    net = pad.GetNetname() or ""
    layer = cg.pad_copper_layer(pad, cu) or next(iter(cu.values()))
    pos = pad.GetPosition()
    cx, cy = cg.mm(pos.x), cg.mm(pos.y)
    nr = rules.for_net(net)
    w = float(nr["track_width"])
    vd, vdr = float(nr["via_diameter"]), float(nr["via_drill"])
    if shapes is None:
        shapes, _ = cg.collect_copper(board, pcbnew)
    near = [
        s
        for s in shapes
        if s.bbox[2] >= cx - radius - 1
        and s.bbox[0] <= cx + radius + 1
        and s.bbox[3] >= cy - radius - 1
        and s.bbox[1] <= cy + radius + 1
    ]
    xs = np.arange(cx - radius, cx + radius + step / 2, step)
    ys = np.arange(cy - radius, cy + radius + step / 2, step)
    gx, gy = np.meshgrid(xs, ys)
    rr = np.hypot(gx - cx, gy - cy)
    inside = rr <= radius
    blocked = ~inside
    via_ok = inside.copy()
    own = np.zeros(gx.shape, dtype=bool)
    same = np.zeros(gx.shape, dtype=bool)
    own_ref = f"{pad.GetParentFootprint().GetReference()}.{pad.GetNumber()}"
    for s in near:
        d = s.distance_grid(gx, gy)
        if s.role == "pad" and s.ref == own_ref:
            own |= d <= 1e-9
        if s.role == "pad" and s.meta.get("pth") is False and "drill" not in s.meta:
            pass
        is_smd_pad = s.role == "pad" and not s.meta.get("pth")
        if is_smd_pad:
            via_ok &= d >= vd / 2 + 0.05
        if s.net == net and net:
            if s.role != "pad" or s.ref != own_ref:
                if layer in s.layers or s.role == "via":
                    same |= d <= w / 2
            continue
        if ignore_copper and s.role in ("track", "via"):
            continue
        clr = max(nr["clearance"], rules.for_net(s.net)["clearance"] if s.net else 0.0)
        if layer in s.layers or s.role in ("via", "hole"):
            blocked |= d < clr + w / 2 - 1e-6
        via_ok &= d >= max(clr + vd / 2, rules.hole_clearance + vdr / 2) - 1e-6
    blocked &= ~own
    free = ~blocked
    goal = (rr >= radius - step * 1.5) | via_ok | same
    goal &= free
    goal &= ~own
    start = np.argwhere(own & free)
    if start.size == 0:
        return {"reachable": False, "reason": "pad not on the grid"}
    from collections import deque

    seen = np.zeros(gx.shape, dtype=bool)
    q: Any = deque()
    for i, j in start:
        seen[i, j] = True
        q.append((int(i), int(j)))
    H, W = gx.shape
    while q:
        i, j = q.popleft()
        if goal[i, j]:
            how = "via" if via_ok[i, j] else ("copper" if same[i, j] else "edge")
            return {
                "reachable": True,
                "how": how,
                "at": [round(float(gx[i, j]), 3), round(float(gy[i, j]), 3)],
            }
        for di in (-1, 0, 1):
            for dj in (-1, 0, 1):
                if di == 0 and dj == 0:
                    continue
                a, b = i + di, j + dj
                if 0 <= a < H and 0 <= b < W and not seen[a, b] and free[a, b]:
                    seen[a, b] = True
                    q.append((a, b))
    return {"reachable": False}


#: Triage classes (wishlist Router speed plan #4). Only FAR and RIP opens are worth router time:
#: RIP is boxed by unlocked other-net copper, which a window rips and re-routes.
TRIAGE_ROUTABLE = ("far", "rip")
TRIAGE_FIX = {
    "far": "route it (window autoroute / route_connection)",
    "rip": "a window rips the unlocked copper around the pin (complete_opens) or route_connection ripupRadius",
    "boxedLocked": "locked copper of an earlier tier walls the pin: route_connection ripupLocked / "
    "unlockRadius, or resolve_boxed_pins",
    "boxedCorridor": "a power corridor zone covers the pin's way out: power_corridors remove / "
    "rebuild with escapeReachMm",
    "boxedPads": "pads wall the pin in: a placement fix (move the named part) or a pin swap",
    "walled": "no relaxed path between the ends (pads / locked copper / keepouts in the way): "
    "placement or an unlocked tier",
    "pinOrder": "the connection crosses a sibling net between the same two parts: swap pins "
    "(plan_pin_swaps) or swap the order of the series parts",
}


def corridor_zone_shapes(board: Any, cu: Dict[int, str]) -> List[cg.Shape]:
    """Power corridor zones (``PWR_*``) as copper obstacles (poly shapes, net-owned)."""
    out: List[cg.Shape] = []
    for z in board.Zones():
        try:
            if z.GetIsRuleArea() or not str(z.GetZoneName()).startswith(CORRIDOR_PREFIX):
                continue
            layers = [name for lid, name in cu.items() if z.IsOnLayer(lid)]
            outline = z.Outline()
            for i in range(outline.OutlineCount()):
                pts = tuple(cg._poly_points(outline.COutline(i)))
                if len(pts) >= 3:
                    out.append(
                        cg.Shape(
                            "poly",
                            (pts,),
                            layers,
                            z.GetNetname() or "",
                            "zone",
                            meta={"corridor": 1},
                        )
                    )
        except Exception:
            continue
    return out


def classify_pad_exit(
    board: Any,
    pad: Any,
    radius: float,
    rules: cg.Rules,
    shapes: Sequence[cg.Shape],
    corridors: Sequence[cg.Shape] = (),
) -> Optional[str]:
    """Why a pad cannot get out (None: it can). Each test drops one kind of obstacle:
    power corridors, unlocked other-net copper, every track/via; what is left is pads."""

    def reach(sh: Sequence[cg.Shape]) -> bool:
        return bool(pad_escape_reachable(board, pad, radius, False, rules, sh).get("reachable"))

    full = list(shapes) + list(corridors)
    if reach(full):
        return None
    if corridors and reach(shapes):
        return "boxedCorridor"
    unlocked_free = [
        s for s in shapes if not (s.role in ("track", "via") and not s.meta.get("locked"))
    ]
    if reach(unlocked_free):
        return "rip"
    if reach([s for s in shapes if s.role not in ("track", "via")]):
        return "boxedLocked"
    return "boxedPads"


def board_opens(board: Any, nets: Optional[Iterable[str]] = None) -> List[Dict[str, Any]]:
    """The missing connections of ``nets`` (default every net with pads) from KiCad's own
    connectivity, without a DRC run: per net, the pad groups that are not joined, linked
    nearest-first (Prim over the groups); each link is ``{net, points: [a, b]}`` with the
    closest anchors (pad centres, track ends, via centres) of the two groups."""
    import pcbnew

    wanted = set(nets) if nets is not None else None
    pads: Dict[str, List[Any]] = defaultdict(list)
    for fp in board.GetFootprints():
        for pad in fp.Pads():
            n = pad.GetNetname() or ""
            if (
                not n
                or n.lower().startswith("unconnected")
                or (wanted is not None and n not in wanted)
            ):
                continue
            pads[n].append(pad)
    board.BuildConnectivity()
    conn = board.GetConnectivity()
    out: List[Dict[str, Any]] = []

    def anchors(item: Any) -> List[Tuple[float, float]]:
        try:
            if isinstance(item, pcbnew.PCB_TRACK) and item.GetClass() != "PCB_VIA":
                a, b = item.GetStart(), item.GetEnd()
                return [(cg.mm(a.x), cg.mm(a.y)), (cg.mm(b.x), cg.mm(b.y))]
            p = item.GetPosition()
            return [(cg.mm(p.x), cg.mm(p.y))]
        except Exception:
            return []

    for net, plist in pads.items():
        if len(plist) < 2:
            continue
        seen: Set[str] = set()
        groups: List[List[Tuple[float, float]]] = []
        for pad in plist:
            key = pad.m_Uuid.AsString()
            if key in seen:
                continue
            seen.add(key)
            pts = anchors(pad)
            try:
                for item in conn.GetConnectedItems(pad):
                    if isinstance(item, pcbnew.PAD):
                        seen.add(item.m_Uuid.AsString())
                    pts += anchors(item)
            except Exception:
                pass
            # big groups (a plane net's copper): a stride sample keeps the search small
            groups.append(pts[:: max(1, len(pts) // 200)])
        if len(groups) < 2:
            continue
        joined = [groups[0]]
        rest = groups[1:]
        while rest:
            best = None
            for gi, g in enumerate(rest):
                for a in g:
                    for j in joined:
                        for b in j:
                            d = math.dist(a, b)
                            if best is None or d < best[0]:
                                best = (d, gi, a, b)
            assert best is not None
            _, gi, a, b = best
            out.append(
                {
                    "net": net,
                    "points": [(round(b[0], 4), round(b[1], 4)), (round(a[0], 4), round(a[1], 4))],
                }
            )
            joined.append(rest.pop(gi))
    return out


def boxed_test(
    board: Any, pad: Any, radius: float, rules: Optional[cg.Rules] = None
) -> Dict[str, Any]:
    """Spec 3.5: a pad is boxed in when a route out of it fails within ``radius`` but succeeds
    once the other-net copper in that radius is ignored."""
    import pcbnew

    shapes, _ = cg.collect_copper(board, pcbnew)
    with_cu = pad_escape_reachable(board, pad, radius, False, rules, shapes)
    if with_cu.get("reachable"):
        return {"boxed": False, "reason": f"escapes ({with_cu.get('how')})"}
    without = pad_escape_reachable(board, pad, radius, True, rules, shapes)
    if without.get("reachable"):
        return {"boxed": True, "reason": "blocked by other-net copper within radius"}
    return {"boxed": False, "reason": "blocked by pads (no copper rip helps)"}


# ============================================================================ the commands


class CompletionCommands:
    """``plan_escapes``, ``complete_opens``, ``resolve_boxed_pins``, ``apply_escape_template``,
    ``resolve_hotspot``. ``iface`` is the backend (``KiCADInterface``): sub-steps run through
    its dispatcher (``handle_command``) like Code Mode does."""

    def __init__(self, iface: Any, measure: Optional[Callable[..., Any]] = None) -> None:
        self.iface = iface
        self._measure_override = measure
        self._log_path: Optional[str] = None
        self._progress_cb: Optional[Callable[[str], None]] = None

    # ------------------------------------------------------------------ plumbing

    @property
    def board(self) -> Any:
        return getattr(self.iface, "board", None)

    def _board_path(self) -> Optional[str]:
        try:
            return self.iface._current_board_path()
        except Exception:
            try:
                return self.board.GetFileName()
            except Exception:
                return None

    def _call(self, name: str, params: Dict[str, Any]) -> Dict[str, Any]:
        try:
            r = self.iface.handle_command(name, dict(params))
        except Exception as exc:  # the dispatcher catches; be safe anyway
            return {"success": False, "message": f"{name}: {type(exc).__name__}: {exc}"}
        return r if isinstance(r, dict) else {"success": True, "value": r}

    @staticmethod
    def _supports(tool: str, param: str) -> bool:
        try:
            from schemas.tool_schemas import TOOL_SCHEMAS

            props = TOOL_SCHEMAS[tool]["inputSchema"]["properties"]
            return param in props
        except Exception:
            return False

    def _progress(self, message: str, fraction: Optional[float] = None) -> None:
        logger.info(f"completion: {message}")
        _emit("progress", message=message, fraction=fraction)
        if self._progress_cb is not None:
            try:
                self._progress_cb(message)
            except Exception:
                pass

    def _log(self, record: Dict[str, Any]) -> None:
        if not self._log_path:
            return
        try:
            with open(self._log_path, "a", encoding="utf-8", newline="") as fh:
                fh.write(json.dumps(record, default=str) + "\n")
        except Exception as exc:
            logger.warning(f"completion: could not write the log file: {exc}")

    def _setup_log(self, params: Dict[str, Any]) -> None:
        path = params.get("logFile")
        if not path:
            self._log_path = None
            return
        path = str(path)
        if not os.path.isabs(path):
            base = os.path.dirname(self._board_path() or "") or os.getcwd()
            path = os.path.join(base, path)
        self._log_path = path

    def _measure(
        self, timeout: float = DRC_TIMEOUT_S
    ) -> Tuple[Dict[str, Any], List[Dict[str, Any]]]:
        """Keep-rule metrics (``utils.keep_rule.measure`` fields) plus the real opens with
        their endpoints, from one kicad-cli DRC run (zones refilled) on a staged copy."""
        if self._measure_override is not None:
            return self._measure_override(self)
        from utils import route_audit
        from utils.board_outlines import split_cross_board, violation_nets

        t0 = time.time()
        board, path = self.board, self._board_path()
        out: Dict[str, Any] = {"realOpens": None, "drcErrorCount": None}
        report, info = route_audit.drc_report_for_board(board, path, timeout=timeout)
        opens: List[Dict[str, Any]] = []
        if report is None:
            out["error"] = info.get("error") or "DRC failed"
        else:
            violations = route_audit.report_violations(report)
            unconnected = [
                v
                for v in violations
                if v.get("type") == "unconnected_items" or v.get("category") == "unconnected_items"
            ]
            cross, real = split_cross_board(unconnected, board, board_path=path)
            errors = route_audit.errors_by_type(violations)
            by_net: Dict[str, int] = {}
            for v in real:
                for n in violation_nets(v) or ["?"]:
                    by_net[n] = by_net.get(n, 0) + 1
            out.update(
                realOpens=len(real),
                unconnected=len(unconnected),
                crossesBoards=len(cross),
                drcErrors=errors,
                drcErrorCount=sum(errors.values()),
                openNets=dict(sorted(by_net.items(), key=lambda kv: (-kv[1], kv[0]))[:10]),
            )
            opens = cgeom.open_items(real, net_of=violation_nets)
        try:
            tl = route_audit.track_per_layer(board)
            out["vias"], out["trackMm"] = tl.get("vias"), tl.get("trackMm")
        except Exception:
            pass
        out["seconds"] = round(time.time() - t0, 1)
        return out, opens

    def _checkpoint(self, label: str) -> str:
        from commands.checkpoints import create_checkpoint

        return create_checkpoint(self.iface, label)["id"]

    def _revert(self, key: str) -> None:
        from commands.checkpoints import revert_checkpoint

        revert_checkpoint(self.iface, key)

    def _verdict(self, after: Dict[str, Any], before: Dict[str, Any]) -> Dict[str, Any]:
        from utils.keep_rule import verdict

        return verdict(after, before, "completion")

    # ------------------------------------------------------------------ copper edits

    def _rip(
        self, pick: Callable[[Any], bool]
    ) -> Tuple[int, Set[str], List[Tuple[float, float, float, float]]]:
        """Delete every unlocked track/via ``pick`` selects; returns (count, nets, extents)."""
        board = self.board
        doomed = []
        nets: Set[str] = set()
        boxes = []
        for t in list(board.GetTracks()):
            try:
                if t.IsLocked() or not pick(t):
                    continue
            except Exception:
                continue
            doomed.append(t)
            nets.add(t.GetNetname() or "")
            if t.GetClass() == "PCB_VIA":
                p = t.GetPosition()
                boxes.append((cg.mm(p.x), cg.mm(p.y), cg.mm(p.x), cg.mm(p.y)))
            else:
                a, b = t.GetStart(), t.GetEnd()
                boxes.append(
                    (
                        cg.mm(min(a.x, b.x)),
                        cg.mm(min(a.y, b.y)),
                        cg.mm(max(a.x, b.x)),
                        cg.mm(max(a.y, b.y)),
                    )
                )
        for t in doomed:
            delete_board_item(board, t)
        nets.discard("")
        return len(doomed), nets, boxes

    @staticmethod
    def _track_hits_box(box: cgeom.Box) -> Callable[[Any], bool]:
        def pick(t: Any) -> bool:
            if t.GetClass() == "PCB_VIA":
                p = t.GetPosition()
                x, y = cg.mm(p.x), cg.mm(p.y)
                return cgeom.seg_hits_box(box, x, y, x, y)
            a, b = t.GetStart(), t.GetEnd()
            return cgeom.seg_hits_box(box, cg.mm(a.x), cg.mm(a.y), cg.mm(b.x), cg.mm(b.y))

        return pick

    def _unlock(self, uuids: Iterable[str]) -> int:
        want = set(uuids)
        n = 0
        if not want:
            return 0
        for t in self.board.GetTracks():
            if _uuid(t) in want:
                try:
                    t.SetLocked(False)
                    n += 1
                except Exception:
                    pass
        return n

    def _suspend(self, box: cgeom.Box) -> Optional[Dict[str, Any]]:
        try:
            from commands.power_finishing import suspend_corridors

            rec = suspend_corridors(self.board, tuple(box))  # type: ignore[arg-type]
            return rec if rec.get("removed") else None
        except Exception as exc:
            logger.warning(f"completion: suspend_corridors failed: {exc}")
            return None

    def _rebuild(self, record: Optional[Dict[str, Any]]) -> Optional[int]:
        if not record:
            return None
        try:
            from commands.power_finishing import rebuild_corridors

            return int(rebuild_corridors(self.board, record).get("zones") or 0)
        except Exception as exc:
            logger.warning(f"completion: rebuild_corridors failed: {exc}")
            return None

    # ------------------------------------------------------------------ escapes

    def _plan(
        self,
        refs: Optional[Sequence[str]],
        only_bare: bool,
        fixed_all: bool,
        include_plane_pins: bool,
        pins: Optional[Dict[str, Set[str]]] = None,
        max_pitch: float = 0.66,
        joint_mm: float = 1.6,
        via_only: Optional[Dict[str, Set[str]]] = None,
        prove_lanes: bool = True,
    ) -> Dict[str, Dict[str, Any]]:
        from commands.escape_planner import plan_escapes

        model = BoardModel(self.board, self._board_path(), fixed_all=fixed_all)
        planner = model.planner()
        return plan_escapes(
            planner,
            model.pads,
            refs=refs,
            only_bare=only_bare,
            include_plane_pins=include_plane_pins,
            pins=pins,
            max_pitch=max_pitch,
            joint_mm=joint_mm,
            via_only=via_only,
            prove_lanes=prove_lanes,
        )

    def _fine_pitch_refs(
        self, box: cgeom.Box, min_pads: int = 12, max_pitch: float = 0.66
    ) -> List[str]:
        board = self.board
        out = set()
        for fp in board.GetFootprints():
            pads = list(fp.Pads())
            if len(pads) < min_pads:
                continue
            if not any(
                cgeom.point_in_box(box, cg.mm(p.GetPosition().x), cg.mm(p.GetPosition().y))
                for p in pads
            ):
                continue
            pts = [(cg.mm(p.GetPosition().x), cg.mm(p.GetPosition().y)) for p in pads]
            pitch = min(
                (math.dist(a, b) for i, a in enumerate(pts) for b in pts[i + 1 : i + 6]),
                default=9.0,
            )
            if pitch <= max_pitch + 1e-6:
                out.add(fp.GetReference())
        return sorted(out)

    def _escapes_in_box(self, box: cgeom.Box, max_pitch: float) -> Dict[str, Any]:
        refs = self._fine_pitch_refs(box, max_pitch=max_pitch)
        if not refs:
            return {"refs": [], "items": 0, "uuids": []}
        try:
            plan = self._plan(refs, True, True, True, max_pitch=max_pitch)
            written = write_plan(self.board, plan, lock=True)
        except Exception as exc:
            logger.warning(f"completion: escapes failed: {exc}")
            return {"refs": refs, "error": str(exc)[:200], "uuids": []}
        return {
            "refs": refs,
            "items": written["segments"] + written["vias"],
            "unplanned": sum(len(r.get("unplanned") or []) for r in plan.values()),
            "uuids": written["uuids"],
        }

    def _plane_nets_with_pads_in(self, box: cgeom.Box) -> List[str]:
        board = self.board
        zone_nets = set()
        for z in board.Zones():
            try:
                if (
                    not z.GetIsRuleArea()
                    and z.GetNetname()
                    and not str(z.GetZoneName()).startswith(CORRIDOR_PREFIX)
                ):
                    zone_nets.add(z.GetNetname())
            except Exception:
                continue
        nets = set()
        for fp in board.GetFootprints():
            for p in fp.Pads():
                n = p.GetNetname()
                if n in zone_nets:
                    pos = p.GetPosition()
                    if cgeom.point_in_box(box, cg.mm(pos.x), cg.mm(pos.y)):
                        nets.add(n)
        return sorted(nets)

    def _inner_plane_nets(self) -> Set[str]:
        """Nets with a copper zone (not a rule area, not a power corridor) on an inner layer."""
        import pcbnew

        out: Set[str] = set()
        for z in self.board.Zones():
            try:
                if z.GetIsRuleArea() or not z.GetNetname():
                    continue
                if str(z.GetZoneName()).startswith(CORRIDOR_PREFIX):
                    continue
                if any(lid not in (pcbnew.F_Cu, pcbnew.B_Cu) for lid in z.GetLayerSet().CuStack()):
                    out.add(z.GetNetname())
            except Exception:
                continue
        return out

    def _fanout(self, box: cgeom.Box) -> Optional[int]:
        nets = self._plane_nets_with_pads_in(box)
        if not nets:
            return 0
        r = self._call(
            "fanout_to_planes",
            {
                "nets": nets,
                "maxStub": 1.6,
                "servedRadius": 1.0,
                "skipFinePitch": False,
                "avoidCourtyards": True,
                "locked": False,
                "limit": 5,
                "exclude": {"regions": cgeom.outside_regions(box)},
            },
        )
        placed = r.get("placed") if isinstance(r.get("placed"), dict) else {}
        return (placed or {}).get("vias")

    def _pad_nets_in(self, box: cgeom.Box) -> Set[str]:
        out = set()
        for fp in self.board.GetFootprints():
            for p in fp.Pads():
                n = p.GetNetname() or ""
                if not n or n.lower().startswith("unconnected"):
                    continue
                pos = p.GetPosition()
                if cgeom.point_in_box(box, cg.mm(pos.x), cg.mm(pos.y)):
                    out.add(n)
        return out

    @staticmethod
    def _window_budget(n_nets: int, cfg: Dict[str, Any]) -> float:
        """MCP_ISSUES #81: a window's Freerouting time scales with its net count (budgetPerNet
        per net, at least minWindowBudget, at most budget) and never runs past the run's
        deadline (maxSeconds / route_board's finishBudget)."""
        cap = float(cfg["budget"])
        per = float(cfg.get("budgetPerNet") or 0.0)
        budget = (
            cap if per <= 0 else min(cap, max(float(cfg.get("minWindowBudget", 0.0)), per * n_nets))
        )
        deadline = cfg.get("_deadline")
        if deadline:
            budget = min(budget, max(30.0, float(deadline) - time.time()))
        return max(1.0, budget)

    def _save_window_log(
        self, reply: Dict[str, Any], cfg: Dict[str, Any], label: str
    ) -> Optional[str]:
        """MCP_ISSUES #95: the window's Freerouting output (the autoroute job's log, its last
        LOG_LINES_KEPT lines) under ``windowLogDir/<label>.freerouting.log``."""
        folder = cfg.get("windowLogDir")
        job_id = reply.get("jobId")
        if not folder or not job_id:
            return None
        try:
            from utils.file_io import write_text_atomic
            from utils.jobs import JOBS

            job = JOBS.get(str(job_id))
            if job is None:
                return None
            with job.lock:
                lines = list(job.log)
            os.makedirs(str(folder), exist_ok=True)
            safe = re.sub(r"[^\w.\-]+", "_", str(label)) or "window"
            path = os.path.join(str(folder), f"{safe}.freerouting.log")
            write_text_atomic(Path(path), "\n".join(lines) + "\n", "\n")
            return path
        except Exception as exc:
            logger.warning(f"completion: could not keep the window log: {exc}")
            return None

    def _autoroute(
        self, nets: Sequence[str], cfg: Dict[str, Any], label: Optional[str] = None
    ) -> Dict[str, Any]:
        budget = self._window_budget(len(set(nets)), cfg)
        params: Dict[str, Any] = {
            "nets": sorted(set(nets)),
            "signalLayers": list(cfg["signalLayers"]),
            "timeout": int(budget),
            "maxPasses": 40,
            "importMode": "always",
            "saveFirst": True,
        }
        if cfg.get("routerSettings"):
            params["routerSettings"] = cfg["routerSettings"]
        if cfg.get("stallSeconds"):
            params["stallTimeout"] = float(cfg["stallSeconds"])
            params["stopWhenUnroutedStallsFor"] = 2  # ignored by 2.6.1-fast.2, harmless elsewhere
        t0 = time.time()
        r = self._call("autoroute", params)
        out = {
            "success": r.get("success", False) is not False,
            "seconds": round(time.time() - t0, 1),
            "budget": int(budget),
            "message": str(r.get("message") or r.get("errorDetails") or "")[:160],
        }
        log = self._save_window_log(r, cfg, label) if label else None
        if log:
            out["log"] = log
        return out

    def _polish(
        self, nets: Sequence[str], cfg: Dict[str, Any], skip: Iterable[str] = ()
    ) -> Dict[str, Any]:
        """A* polish (spec 3.4 step 5): route_connection keepIf fewerUnconnected on each net
        while it has board-local opens. A net stops at its first failed try; a net that found
        no route (or ran into the time limit) earlier in the run is in ``skip`` and not tried
        again (MCP_ISSUES #93). ``cfg['_unlockRadius']`` (an escalated retry) is passed to
        route_connection as ``unlockRadius`` when this build's route_connection has it."""
        calls = routed = 0
        no_route: List[str] = []
        skipped = [n for n in nets if n in set(skip)]
        t_end = time.time() + float(cfg.get("polishBudget", 600))
        extra: Dict[str, Any] = {}
        unlock = cfg.get("_unlockRadius") or cfg.get("unlockRadius")
        if unlock and self._supports("route_connection", "unlockRadius"):
            extra["unlockRadius"] = float(unlock)
        deadline = cfg.get("_deadline")
        for net in nets:
            if net in skipped:
                continue
            for _ in range(int(cfg.get("polishTries", POLISH_TRIES))):
                if time.time() > t_end or (deadline and time.time() > float(deadline)):
                    break
                q = self._call(
                    "route_connection",
                    {
                        "net": net,
                        "layersAllowed": list(cfg["signalLayers"]),
                        "maxSeconds": float(cfg.get("polishSeconds", POLISH_SECONDS)),
                        "gridStep": 0.05,
                        "keepIf": "fewerUnconnected",
                        **extra,
                    },
                )
                calls += 1
                msg = str(q.get("message") or q.get("errorDetails") or "")
                if q.get("alreadyConnected") or "no missing connection" in msg:
                    break
                if not q.get("success"):
                    if ("No route found" in msg or "time limit" in msg) and net not in no_route:
                        no_route.append(net)
                    break
                routed += 1
        out: Dict[str, Any] = {"calls": calls, "routed": routed, "noRoute": no_route}
        if skipped:
            out["skippedNoRoute"] = skipped
        if extra:
            out["unlockRadius"] = extra["unlockRadius"]
        return out

    def _nets_with_opens(self, nets: Iterable[str]) -> Optional[Set[str]]:
        """The nets among ``nets`` whose pads KiCad's connectivity does not see joined (None
        when it cannot tell)."""
        try:
            from commands.copper_normalize import _kicad_groups

            groups = _kicad_groups(self.board, list(nets))
        except Exception:
            return None
        if groups is None:
            return None
        return {n for n, g in groups.items() if g > 1}

    def _normalize(self, nets: Iterable[str]) -> Optional[Dict[str, Any]]:
        """MCP_ISSUES #131: same-net debris of the window's nets (covered duplicates, overshoots,
        near-misses, off-centre via ends, dead islands) cleaned before the measure, per net
        rolled back when KiCad's connectivity would see it split."""
        try:
            from commands.copper_normalize import normalize_nets

            res = normalize_nets(self.board, sorted(set(nets)), board_path=self._board_path())
        except Exception as exc:
            logger.warning(f"completion: normalize_nets failed: {exc}")
            return {"error": str(exc)[:160]}
        changed = {k: v for k, v in (res.get("changed") or {}).items() if v}
        out: Dict[str, Any] = {}
        if changed:
            out["changed"] = changed
        if res.get("netsRolledBack"):
            out["netsRolledBack"] = sorted(res["netsRolledBack"])[:6]
        return out or None

    # ------------------------------------------------------------------ one window

    def _window(
        self,
        w: Dict[str, Any],
        before: Dict[str, Any],
        cfg: Dict[str, Any],
        label: str,
        commit: bool = True,
    ) -> Dict[str, Any]:
        """One completion window (spec 3.4): checkpoint, rip, escapes, fan-out, window
        autoroute, A* polish, measure, keep or revert. ``w`` is ``{kind: "box", box, nets}`` or
        ``{kind: "corridor", net, a, b}``."""
        t0 = time.time()
        rec: Dict[str, Any] = {"window": label, "kind": w["kind"]}
        cp = self._checkpoint(f"complete_opens {label}")
        before_uuids = {_uuid(t) for t in self.board.GetTracks()}
        esc_uuids: List[str] = []
        try:
            if w["kind"] == "box":
                box = cgeom.expand(tuple(w["box"]), cfg["margin"])  # type: ignore[arg-type]
                rec["box"] = cgeom.rounded_box(box, 1)
                rec["openNets"] = list(w.get("nets") or [])
                n, hit, extents = self._rip(self._track_hits_box(box))
                rec["ripped"] = n
                susp = self._suspend(box)
                pad_nets = self._pad_nets_in(box)
                if cfg["escapes"]:
                    esc = self._escapes_in_box(box, cfg["maxPitch"])
                    esc_uuids = esc.pop("uuids", [])
                    rec["escapes"] = esc
                if cfg["fanout"]:
                    rec["fanoutVias"] = self._fanout(box)
                nets = sorted(hit | pad_nets | set(w.get("nets") or []))
                first = list(w.get("nets") or [])
            else:
                a, b = tuple(w["a"]), tuple(w["b"])
                rp = self._relaxed_path(w["net"], a, b, cfg)  # type: ignore[arg-type]
                path = rp["path"]
                rec.update(net=w["net"], lengthMm=round(math.dist(a, b), 1), path=rp["source"])
                crossed = set(rp.get("crossedNets") or [])
                buf = cfg["corridorMm"]

                def pick(t: Any) -> bool:
                    net = t.GetNetname() or ""
                    if net == w["net"] or (crossed and net not in crossed):
                        return False
                    if t.GetClass() == "PCB_VIA":
                        p = t.GetPosition()
                        xy = (cg.mm(p.x), cg.mm(p.y))
                        return cgeom.path_hits(path, xy, xy, buf)
                    s, e = t.GetStart(), t.GetEnd()
                    return cgeom.path_hits(
                        path, (cg.mm(s.x), cg.mm(s.y)), (cg.mm(e.x), cg.mm(e.y)), buf
                    )

                n, hit, extents = self._rip(pick)
                rec["ripped"] = n
                box = cgeom.path_box(path, buf)
                rec["box"] = cgeom.rounded_box(box, 1)
                susp = self._suspend(box)
                nets = sorted(hit | {w["net"]})
                first = [w["net"]]
            rec["nets"] = len(nets)
            # MCP_ISSUES #94: plane nets (GND: 300+ pads) are joined by the fan-out above and the A*
            # polish below; in Freerouting they are board-wide nets that cannot complete on the
            # signal layers and made every pass ~1.6x slower (483 vs 48 fan-out pins).
            auto_nets = list(nets)
            if not cfg.get("planeNetsInAutoroute"):
                planes = self._inner_plane_nets()
                auto_nets = [n_ for n_ in nets if n_ not in planes]
                left_out = sorted(set(nets) - set(auto_nets))
                if left_out:
                    rec["planeNetsLeftOut"] = left_out
            rec["autoroute"] = (
                self._autoroute(auto_nets, cfg, label) if cfg["budget"] > 0 and auto_nets else None
            )
            rest = [n_ for n_ in nets if n_ not in first]
            if cfg.get("polishScope", "open") == "open" and rest:
                # wishlist Router speed plan #10: polish the window's open nets, and of the
                # other nets only those the window left unjoined
                still = self._nets_with_opens(rest)
                if still is not None:
                    rest = [n_ for n_ in rest if n_ in still]
            order = first + rest
            pol = self._polish(order, cfg, skip=set(cfg.get("_noRoute") or ()) - set(first))
            rec["polish"] = {k: v for k, v in pol.items() if v}
            rec["corridorsRebuilt"] = self._rebuild(susp)
            if cfg.get("normalize", True):
                norm = self._normalize(nets)
                if norm:
                    rec["normalized"] = norm
            after, opens = self._measure(cfg["drcTimeout"])
        except Exception as exc:
            logger.exception("completion window failed")
            rec["error"] = f"{type(exc).__name__}: {exc}"[:300]
            try:
                self._revert(cp)
            except Exception as exc2:
                rec["revertError"] = str(exc2)[:200]
            rec.update(kept=False, seconds=round(time.time() - t0, 1))
            return {"record": rec, "after": before, "opens": None, "kept": False}
        v = self._verdict(after, before)
        rec.update(before=_brief(before), after=_brief(after), kept=v["kept"], reason=v["reason"])
        if v["kept"] and commit:
            self._unlock(esc_uuids)
            extents_new = []
            for t in self.board.GetTracks():
                if _uuid(t) in before_uuids:
                    continue
                bb = t.GetBoundingBox()
                extents_new.append(
                    (
                        cg.mm(bb.GetLeft()),
                        cg.mm(bb.GetTop()),
                        cg.mm(bb.GetRight()),
                        cg.mm(bb.GetBottom()),
                    )
                )
            allx = extents + extents_new
            if allx:
                rec["changed"] = cgeom.rounded_box(
                    cgeom.expand(
                        (
                            min(b[0] for b in allx),
                            min(b[1] for b in allx),
                            max(b[2] for b in allx),
                            max(b[3] for b in allx),
                        ),
                        0.5,
                    ),
                    2,
                )
        elif not v["kept"]:
            self._revert(cp)
        rec["seconds"] = round(time.time() - t0, 1)
        return {
            "record": rec,
            "after": after if v["kept"] else before,
            "opens": opens if v["kept"] else None,
            "kept": v["kept"],
            "noRoute": pol.get("noRoute") or [],
        }

    def _relaxed_path(
        self, net: str, a: Tuple[float, float], b: Tuple[float, float], cfg: Dict[str, Any]
    ) -> Dict[str, Any]:
        """The corridor of a long open (spec 3.4): A* with other-net unlocked copper as a cost
        instead of an obstacle. Uses ``commands.astar_router.relaxed_path(board, net, frm, to,
        other_net_cost, layers, ..., max_seconds)`` when it exists, else the tool form
        ``route_connection {relaxed: true}`` when the schema offers it, else the straight or
        L-shaped path that crosses the least unlocked copper. ``crossedNets`` is a list of
        net names (the router's ``{net: [uuid, ...]}`` is reduced to its keys)."""
        secs = max(60.0, float(cfg.get("polishSeconds", POLISH_SECONDS)) * 2)
        frm, to = {"x": a[0], "y": a[1]}, {"x": b[0], "y": b[1]}
        r: Optional[Dict[str, Any]] = None
        try:
            from commands import astar_router

            fn = getattr(astar_router, "relaxed_path", None)
        except Exception:
            fn = None
        if callable(fn):
            try:
                r = fn(
                    self.board,
                    net,
                    frm=frm,
                    to=to,
                    other_net_cost=float(cfg.get("otherNetCost", 20.0)),
                    layers=list(cfg["signalLayers"]),
                    max_seconds=secs,
                )
            except Exception as exc:
                logger.warning(f"completion: relaxed_path failed: {exc}")
                r = None
        elif self._supports("route_connection", "relaxed"):
            r = self._call(
                "route_connection",
                {
                    "net": net,
                    "from": frm,
                    "to": to,
                    "relaxed": True,
                    "otherNetCost": float(cfg.get("otherNetCost", 20.0)),
                    "dryRun": True,
                    "detail": "full",
                    "layersAllowed": list(cfg["signalLayers"]),
                    "maxSeconds": secs,
                },
            )
        if isinstance(r, dict):
            path = r.get("path") or (r.get("relaxed") or {}).get("path")
            if path:
                pts = [
                    (
                        (float(p["x"]), float(p["y"]))
                        if isinstance(p, dict)
                        else (float(p[0]), float(p[1]))
                    )
                    for p in path
                ]
                crossed = r.get("crossedNets") or (r.get("relaxed") or {}).get("crossedNets")
                if isinstance(crossed, dict):
                    crossed = sorted(crossed)
                return {"path": pts, "crossedNets": crossed, "source": "astar-relaxed"}
        buf = cfg["corridorMm"]
        tracks = []
        for t in self.board.GetTracks():
            try:
                if t.IsLocked() or (t.GetNetname() or "") == net:
                    continue
                if t.GetClass() == "PCB_VIA":
                    p = t.GetPosition()
                    xy = (cg.mm(p.x), cg.mm(p.y))
                    tracks.append((xy, xy))
                else:
                    s, e = t.GetStart(), t.GetEnd()
                    tracks.append(((cg.mm(s.x), cg.mm(s.y)), (cg.mm(e.x), cg.mm(e.y))))
            except Exception:
                continue
        best = None
        for k, path in enumerate(cgeom.corridor_paths(a, b)):
            pb = cgeom.path_box(path, buf)
            hits = sum(
                1
                for s, e in tracks
                if cgeom.seg_hits_box(pb, s[0], s[1], e[0], e[1])
                and cgeom.path_hits(path, s, e, buf)
            )
            if best is None or hits < best[0]:
                best = (hits, path, "straight" if k == 0 else "L")
        assert best is not None
        return {"path": best[1], "crossedNets": None, "source": best[2]}

    # ------------------------------------------------------------------ config

    def _cfg(self, params: Dict[str, Any]) -> Dict[str, Any]:
        layers = params.get("signalLayers") or list(DEFAULT_SIGNAL_LAYERS)
        if not isinstance(layers, list) or not all(isinstance(x, str) for x in layers):
            raise ValueError("signalLayers must be a list of layer names")
        return {
            "rounds": _int(params, "rounds", 2, 1, 10),
            "margin": _num(params, "margin", 3.0, 0.0, 50.0),
            "budget": _num(params, "budget", 900.0, 0.0, 14400.0),
            # MCP_ISSUES #93: a window holds a hard open by construction, so Freerouting never
            # finishes it early and burned the whole budget (841-847 s per window, score unchanged
            # after pass 1). Stop an attempt after this many seconds without a better pass
            # (autoroute stallTimeout: stop file, best result kept). 0 = off.
            "stallSeconds": _num(params, "stallSeconds", 150.0, 0.0, 14400.0),
            "planeNetsInAutoroute": params.get("planeNetsInAutoroute") is True,  # #94
            "clusterMm": _num(params, "clusterMm", 6.0, 0.1, 100.0),
            "corridor": params.get("corridor", True) is not False,
            "corridorMm": _num(params, "corridorMm", 1.25, 0.2, 5.0),
            "attempts": _int(params, "attempts", 1, 1, 8),
            "maxWindows": _int(params, "maxWindows", 20, 1, 500),
            "maxSeconds": _num(params, "maxSeconds", DEFAULT_MAX_SECONDS, 10.0, 6 * 3600.0),
            "signalLayers": layers,
            "escapes": params.get("escapes", True) is not False,
            "fanout": params.get("fanout", True) is not False,
            "polishSeconds": _num(params, "polishSeconds", POLISH_SECONDS, 1.0, 600.0),
            "polishTries": POLISH_TRIES,
            "maxPitch": _num(params, "maxPitch", 0.66, 0.2, 1.5),
            "drcTimeout": DRC_TIMEOUT_S,
            "routerSettings": params.get("routerSettings"),
            "otherNetCost": _num(params, "otherNetCost", 20.0, 1.0, 10000.0),
            # MCP_ISSUES #81: per-window Freerouting time = budgetPerNet x nets, at least
            # minWindowBudget, at most budget (0: always budget)
            "budgetPerNet": _num(params, "budgetPerNet", 30.0, 0.0, 3600.0),
            "minWindowBudget": _num(params, "minWindowBudget", 120.0, 0.0, 14400.0),
            "triage": _choice(params, "triage", ("skip", "report", "off"), "skip"),
            "triageRadius": _num(params, "triageRadius", 1.5, 0.3, 10.0),
            "polishScope": _choice(params, "polishScope", ("open", "all"), "open"),
            "unlockRadius": (
                _num(params, "unlockRadius", 1.0, 0.0, 20.0)
                if params.get("unlockRadius") is not None
                else None
            ),
            "normalize": params.get("normalize", True) is not False,
            "windowLogDir": _opt_path(params, "windowLogDir"),
            "stateDir": _opt_path(params, "stateDir"),
            "statePrefix": str(params.get("statePrefix") or "complete_opens"),
            "stopFile": _opt_path(params, "stopFile"),
            "skipWindowsFile": _opt_path(params, "skipWindowsFile"),
        }

    def _reply_items(
        self, params: Dict[str, Any], records: List[Dict[str, Any]], key: str
    ) -> Dict[str, Any]:
        detail = str(params.get("detail") or "summary")
        limit = resolve_limit(params, default=8)
        out: Dict[str, Any] = {}
        if detail == "full":
            out[key] = records
        else:
            keys = (
                "window",
                "job",
                "kind",
                "openNets",
                "net",
                "pad",
                "before",
                "after",
                "kept",
                "reason",
                "seconds",
                "error",
                "skipped",
            )
            short = [{k: r[k] for k in keys if k in r} for r in records]
            if detail == "items":
                short = [dict(r) for r in records]
            out[key] = short[:limit]
            if limit is not None and len(records) > limit:
                out[f"{key}Omitted"] = len(records) - limit
        return out

    # ------------------------------------------------------------------ async

    def _async(self, command: str, params: Dict[str, Any], seconds: float) -> Dict[str, Any]:
        """Run the whole tool in one pool worker on a copy of the board; ``job_apply``
        writes the finished copy back (whole-board replace, snapshot first)."""
        from utils import worker_pool as wp
        from utils.jobs import JOBS

        if os.environ.get(POOL_CHILD_ENV):
            return _fail(f"{command}: async is not available inside a pool worker")
        board_path = self._board_path()
        if self.board is None or not board_path:
            return _fail("No board is loaded")
        stage = tempfile.mkdtemp(prefix=f"kicad-mcp-{command}-")
        src = wp.stage_source(self.board, board_path, os.path.join(stage, "src"))
        child = {k: v for k, v in params.items() if k not in ("async", "notifyFile")}
        holder: Dict[str, Any] = {}

        def work(ctx: Any) -> Dict[str, Any]:
            def on_event(label: str, event: str, fields: Dict[str, Any]) -> None:
                if event == "progress":
                    ctx.progress(fields.get("fraction"), str(fields.get("message") or ""))
                    ctx.log(str(fields.get("message") or ""))
                elif event in ("start", "opened", "finished"):
                    ctx.progress(None, f"{command}: {event}")

            pool = wp.WorkerPool(
                size=1,
                work_root=os.path.join(stage, "pool"),
                keep_outputs=True,
                on_event=on_event,
                cancel_check=lambda: ctx.cancelled,
            )
            try:
                job = wp.PoolJob(
                    label=command,
                    board_path=src,
                    commands=[{"command": command, "params": child}],
                    timeout=min(wp.MAX_JOB_TIMEOUT, seconds + 900),
                )
                res = pool.submit(job).result()
            finally:
                pool.shutdown(keep_outputs=True)
            holder["result"] = res
            reply = (res.replies[-1].get("reply") if res.replies else None) or {}
            out = dict(reply) if isinstance(reply, dict) else {"value": reply}
            if not res.success and out.get("success") is not False:
                out["success"] = False
                out["message"] = res.error or f"{command} failed in its worker"
            if out.get("success") is not False and res.output_board:
                out["applyStep"] = "call job_apply with this jobId to write the finished board"
            return out

        def apply_fn(job: Any, options: Dict[str, Any]) -> Dict[str, Any]:
            res = holder.get("result")
            if res is None:
                return _fail("the job has no result to apply")
            out = wp.apply_result(self.iface, res, label=command)
            if out.get("success"):
                shutil.rmtree(stage, ignore_errors=True)
            return out

        job = JOBS.start(
            command,
            work,
            params={"boardPath": board_path},
            apply_fn=apply_fn,
            cleanup_fn=lambda job: shutil.rmtree(stage, ignore_errors=True),
        )
        return {
            "success": True,
            "async": True,
            "jobId": job.id,
            "state": job.state,
            "message": f"{command} started on a copy of the board; job_status shows progress, "
            "job_apply writes the result",
            "_skipAutoSave": True,
        }

    # ================================================================== plan_escapes

    def plan_escapes(self, params: Dict[str, Any]) -> Dict[str, Any]:
        if self.board is None:
            return _fail("No board is loaded", "Load or create a board first")
        t0 = time.time()
        try:
            refs = params.get("refs")
            if refs is not None and (
                not isinstance(refs, list) or not all(isinstance(r, str) for r in refs)
            ):
                raise ValueError("refs must be a list of references")
            pins_param = params.get("pins")
            pins: Optional[Dict[str, Set[str]]] = None
            if pins_param is not None:
                if not isinstance(pins_param, list):
                    raise ValueError('pins must be a list like ["U401.50", "U401.51"]')
                pins = defaultdict(set)
                for s in pins_param:
                    if not isinstance(s, str) or "." not in s:
                        raise ValueError(f'pin {s!r} must look like "U401.50"')
                    ref, num = s.split(".", 1)
                    pins[ref].add(num)
                refs = sorted(set(refs or []) | set(pins))
            region = params.get("region")
            if region is not None:
                rb = rect_from_mapping(region)
                if rb is None:
                    raise ValueError("region must be a rectangle {x1, y1, x2, y2} (or x0/y0/x1/y1)")
                in_box = self._fine_pitch_refs(
                    rb, min_pads=6, max_pitch=_num(params, "maxPitch", 0.66, 0.2, 1.5)
                )
                refs = sorted(set(refs) & set(in_box)) if refs else in_box
                if not refs:
                    return {
                        "success": True,
                        "planned": 0,
                        "message": "no fine-pitch IC has a pad in the region",
                    }
            only_bare = params.get("onlyBare", True) is not False
            fixed_all = params.get("fixedAll", True) is not False
            include_plane = params.get("includePlanePins", True) is not False
            dry = bool(params.get("dryRun", False)) or params.get("commit", True) is False
            lock = params.get("lock", True) is not False
            max_pitch = _num(params, "maxPitch", 0.66, 0.2, 1.5)
            joint_mm = _num(params, "jointMm", 1.6, 0.0, 6.0)
            prove = params.get("proveLanes", True) is not False
        except ValueError as exc:
            return _fail("Invalid plan_escapes request", str(exc))
        try:
            plan = self._plan(
                refs,
                only_bare,
                fixed_all,
                include_plane,
                pins,
                max_pitch,
                joint_mm,
                prove_lanes=prove,
            )
        except Exception as exc:
            logger.exception("plan_escapes failed")
            return _fail("plan_escapes failed", f"{type(exc).__name__}: {exc}")
        planned = sum(len(r["commits"]) for r in plan.values())
        vias = sum(1 for r in plan.values() for c in r["commits"] if c.get("via"))
        unplanned = sum(len(r["unplanned"]) for r in plan.values())
        out: Dict[str, Any] = {
            "success": True,
            "planned": planned,
            "vias": vias,
            "unplanned": unplanned,
            "byRef": {
                ref: {
                    "planned": len(r["commits"]),
                    "vias": sum(1 for c in r["commits"] if c.get("via")),
                    "unplanned": [f"{u['pin']}:{u['net']}" for u in r["unplanned"]][:6],
                    **({"joint": r["joint"]} if r.get("joint") else {}),
                    **(
                        {
                            "noLane": [
                                f"{u['pin']}: {u['blocker']}"
                                for u in r["unplanned"]
                                if u.get("reason") == "noLane"
                            ][:6]
                        }
                        if any(u.get("reason") == "noLane" for u in r["unplanned"])
                        else {}
                    ),
                }
                for ref, r in plan.items()
            },
        }
        detail = str(params.get("detail") or "summary")
        limit = resolve_limit(params, default=10)
        commits = [dict(c, ref=ref) for ref, r in plan.items() for c in r["commits"]]
        if detail == "full":
            out["plan"] = plan
        elif detail == "items":
            out["commits"] = commits[:limit]
        else:
            out["commits"] = [
                {
                    "pin": f"{c['ref']}.{c['pin']}",
                    "net": c["net"],
                    "kind": c["kind"],
                    "via": [c["via"]["x"], c["via"]["y"]] if c.get("via") else None,
                }
                for c in commits[:limit]
            ]
        if limit is not None and len(commits) > limit and detail != "full":
            out["commitsOmitted"] = len(commits) - limit
        if dry:
            out["dryRun"] = True
            out["message"] = f"{planned} escape(s) planned, nothing written"
        else:
            try:
                w = write_plan(self.board, plan, lock=lock)
            except Exception as exc:
                logger.exception("plan_escapes commit failed")
                return _fail(
                    "plan_escapes: writing the escapes failed", f"{type(exc).__name__}: {exc}"
                )
            out["written"] = {"segments": w["segments"], "vias": w["vias"], "locked": lock}
            out["message"] = (
                f"{planned} escape(s) written ({w['vias']} vias), {unplanned} pin(s) without one"
            )
        out["seconds"] = round(time.time() - t0, 1)
        return out

    # ================================================================== audit_escapes

    def audit_escapes(self, params: Dict[str, Any]) -> Dict[str, Any]:
        """Read-only: can every bare pin of every fine-pitch IC get out, and what walls it in
        (commands/escape_audit.py)."""
        if self.board is None:
            return _fail("No board is loaded", "Load or create a board first")
        t0 = time.time()
        try:
            refs = params.get("refs")
            if refs is not None and (
                not isinstance(refs, list) or not all(isinstance(r, str) for r in refs)
            ):
                raise ValueError("refs must be a list of references")
            region = params.get("region")
            if region is not None:
                rb = rect_from_mapping(region)
                if rb is None:
                    raise ValueError("region must be a rectangle {x1, y1, x2, y2}")
                in_box = self._fine_pitch_refs(
                    rb, min_pads=6, max_pitch=_num(params, "maxPitch", 0.66, 0.2, 1.5)
                )
                refs = sorted(set(refs) & set(in_box)) if refs else in_box
                if not refs:
                    return {
                        "success": True,
                        "refs": {},
                        "message": "no fine-pitch IC in the region",
                    }
            radius = _num(params, "radius", 3.0, 0.5, 15.0)
            cuts = params.get("cuts") or [0.5, 1.0, 2.0, 3.0]
            if not isinstance(cuts, list) or not all(isinstance(c, (int, float)) for c in cuts):
                raise ValueError("cuts must be a list of distances in mm")
            max_pitch = _num(params, "maxPitch", 0.66, 0.2, 1.5)
            only_bare = params.get("onlyBare", True) is not False
            small_parts = params.get("smallParts", True) is not False
            detail = str(params.get("detail") or "summary")
        except ValueError as exc:
            return _fail("Invalid audit_escapes request", str(exc))
        try:
            from commands.escape_audit import audit_escapes as _audit

            model = BoardModel(self.board, self._board_path(), fixed_all=True)
            res = _audit(
                model,
                refs=refs,
                max_pitch=max_pitch,
                radius=radius,
                cuts=[float(c) for c in cuts],
                only_bare=only_bare,
                small_parts=small_parts,
            )
        except Exception as exc:
            logger.exception("audit_escapes failed")
            return _fail("audit_escapes failed", f"{type(exc).__name__}: {exc}")
        boxed = sum(r["boxed"] for r in res.values())
        near_boxed = sum((r.get("neighbours") or {}).get("boxed", 0) for r in res.values())
        short = [f"{ref}:{s['side']}" for ref, r in res.items() for s in r["sides"] if s["short"]]
        for r in res.values():
            rows = r.pop("_rows")
            if detail == "full":
                r["pinRows"] = rows
            if detail == "summary":
                r["sides"] = [s for s in r["sides"] if s["short"]]
                for s in r["sides"]:
                    s["cuts"] = [c for c in s["cuts"] if "short" in c]
        return {
            "success": True,
            "boxed": boxed,
            **({"neighbourPadsBoxed": near_boxed} if near_boxed else {}),
            "shortSides": short,
            "refs": res,
            "seconds": round(time.time() - t0, 1),
            "message": (
                f"{len(res)} IC(s): {boxed} boxed pin(s), {len(short)} side(s) short of lanes"
                + (f", {near_boxed} small-part pad(s) boxed near them" if near_boxed else "")
            ),
        }

    # ================================================================== triage

    def _triage(
        self,
        opens: Sequence[Dict[str, Any]],
        radius: float = 1.5,
        probe_seconds: float = 1.0,
        layers: Optional[Sequence[str]] = None,
        other_net_cost: float = 20.0,
    ) -> List[Dict[str, Any]]:
        """Classify each open (wishlist Router speed plan #4): the pad ends' way out
        (``classify_pad_exit``), then one relaxed A* probe between the ends (other nets'
        unlocked copper a cost). Returns one row per open: ``{net, a, b, lengthMm, class,
        why?, blockers?, crossedNets?, seconds}``."""
        import pcbnew

        board = self.board
        rules = cg.Rules(board, self._board_path())
        shapes, cu = cg.collect_copper(board, pcbnew)
        corridors = corridor_zone_shapes(board, cu)
        try:
            from commands import astar_router

            relaxed = getattr(astar_router, "relaxed_path", None)
        except Exception:
            relaxed = None
        # pad -> nets of its footprint, for the pin-order test
        fp_nets: Dict[str, Set[str]] = {}
        rows: List[Dict[str, Any]] = []
        exits: Dict[Tuple[str, str], Optional[str]] = {}
        for op in opens:
            t0 = time.time()
            pts = [tuple(p) for p in (op.get("points") or [])][:2]
            net = op.get("net") or ""
            row: Dict[str, Any] = {"net": net}
            if len(pts) == 2:
                row.update(
                    a=[round(pts[0][0], 2), round(pts[0][1], 2)],
                    b=[round(pts[1][0], 2), round(pts[1][1], 2)],
                    lengthMm=round(math.dist(pts[0], pts[1]), 1),
                )
            ends = []
            for xy in pts:
                hit = self._pad_at(net, (float(xy[0]), float(xy[1])), 1)
                ends.append(hit)
            cls: Optional[str] = None
            for hit in ends:
                if hit is None:
                    continue
                fp, pad = hit
                key = (fp.GetReference(), str(pad.GetNumber()))
                if key not in exits:
                    exits[key] = classify_pad_exit(board, pad, radius, rules, shapes, corridors)
                why = exits[key]
                if why and why != "rip":
                    cls = why
                    row["pin"] = f"{key[0]}.{key[1]}"
                    break
                if why == "rip":
                    cls = "rip"
                    row["pin"] = f"{key[0]}.{key[1]}"
            if cls is None or cls == "rip":
                probe: Optional[Dict[str, Any]] = None
                if callable(relaxed) and len(pts) == 2:
                    try:
                        probe = relaxed(
                            board,
                            net,
                            frm={"x": pts[0][0], "y": pts[0][1]},
                            to={"x": pts[1][0], "y": pts[1][1]},
                            other_net_cost=other_net_cost,
                            layers=list(layers) if layers else None,
                            max_seconds=probe_seconds,
                        )
                    except Exception as exc:
                        row["probeError"] = str(exc)[:120]
                if probe is not None and not probe.get("success"):
                    why = str(probe.get("errorDetails") or probe.get("message") or "")
                    if "time limit" in why.lower() or "timed out" in why.lower():
                        row["probe"] = "time limit"
                        cls = cls or "far"
                    elif not probe.get("alreadyConnected"):
                        cls = "walled"
                        row["why"] = why.strip().splitlines()[0][:140] if why else None
                elif probe is not None:
                    crossed = probe.get("crossedNets") or {}
                    if crossed:
                        row["crossedNets"] = sorted(crossed)[:6]
                    refs = [h[0].GetReference() for h in ends if h is not None]
                    if len(refs) == 2 and refs[0] != refs[1] and crossed:
                        for r_ in refs:
                            if r_ not in fp_nets:
                                fpo = board.FindFootprintByReference(r_)
                                fp_nets[r_] = {
                                    p.GetNetname() or "" for p in (fpo.Pads() if fpo else [])
                                }
                        both = fp_nets[refs[0]] & fp_nets[refs[1]]
                        sib = sorted(n for n in crossed if n in both and not _is_ground(n))
                        if sib:
                            cls = "pinOrder"
                            row["siblings"] = sib[:4]
                    if cls is None:
                        cls = "rip" if crossed else "far"
                cls = cls or "far"
            row["class"] = cls
            row["seconds"] = round(time.time() - t0, 2)
            rows.append(row)
        return rows

    def triage_opens(self, params: Dict[str, Any]) -> Dict[str, Any]:
        """Read-only: classify every open (``board_opens``: KiCad's connectivity, no DRC) as
        far / rip (router work) or boxedLocked / boxedCorridor / boxedPads / walled / pinOrder
        (no router time fixes them) with the fix for each class."""
        if self.board is None:
            return _fail("No board is loaded", "Load or create a board first")
        t0 = time.time()
        try:
            nets = params.get("nets")
            if nets is not None and (
                not isinstance(nets, list) or not all(isinstance(n, str) for n in nets)
            ):
                raise ValueError("nets must be a list of net names")
            radius = _num(params, "radius", 1.5, 0.3, 10.0)
            probe = _num(params, "probeSeconds", 1.0, 0.1, 30.0)
            max_opens = _int(params, "maxOpens", 60, 1, 2000)
            layers = params.get("signalLayers")
            if layers is not None and (
                not isinstance(layers, list) or not all(isinstance(x, str) for x in layers)
            ):
                raise ValueError("signalLayers must be a list of layer names")
            planes = params.get("includePlaneNets") is True
        except ValueError as exc:
            return _fail("Invalid triage_opens request", str(exc))
        try:
            opens = board_opens(self.board, nets)
            if not planes and nets is None:
                skip = self._inner_plane_nets()
                opens = [o for o in opens if o["net"] not in skip]
            total = len(opens)
            opens = sorted(opens, key=lambda o: cgeom.open_length(o))[:max_opens]
            rows = self._triage(opens, radius, probe, layers)
        except Exception as exc:
            logger.exception("triage_opens failed")
            return _fail("triage_opens failed", f"{type(exc).__name__}: {exc}")
        counts: Dict[str, int] = defaultdict(int)
        for r in rows:
            counts[r["class"]] += 1
        order = {c: i for i, c in enumerate(TRIAGE_FIX)}
        rows.sort(key=lambda r: (order.get(r["class"], 99), r["net"]))
        detail = str(params.get("detail") or "summary")
        limit = resolve_limit(params, default=20)
        out: Dict[str, Any] = {
            "success": True,
            "opens": total,
            "triaged": len(rows),
            "counts": dict(counts),
            "routable": sum(counts[c] for c in TRIAGE_ROUTABLE),
            "fixes": {c: TRIAGE_FIX[c] for c in counts if c in TRIAGE_FIX},
            "items": rows if detail == "full" else rows[:limit],
            "seconds": round(time.time() - t0, 1),
        }
        if limit is not None and detail != "full" and len(rows) > limit:
            out["itemsOmitted"] = len(rows) - limit
        if total > len(rows):
            out["notTriaged"] = total - len(rows)
        out["message"] = (
            f"{len(rows)} open(s) triaged in {out['seconds']} s: "
            + ", ".join(f"{k} {v}" for k, v in sorted(counts.items(), key=lambda kv: -kv[1]))
            + f"; {out['routable']} worth router time"
        )
        return out

    # ================================================================== complete_opens

    def complete_opens(self, params: Dict[str, Any]) -> Dict[str, Any]:
        if self.board is None:
            return _fail("No board is loaded", "Load or create a board first")
        try:
            cfg = self._cfg(params)
        except ValueError as exc:
            return _fail("Invalid complete_opens request", str(exc))
        if params.get("async"):
            return self._async("complete_opens", params, cfg["maxSeconds"] + cfg["budget"])
        # internal modes used by the parallel run's pool workers
        if params.get("_window") is not None:
            return self._window_job(params, cfg)
        if params.get("_merge") is not None:
            return self._merge_job(params, cfg)
        self._setup_log(params)
        if (
            params.get("parallel")
            and not os.environ.get(POOL_CHILD_ENV)
            and not params.get("dryRun")
        ):
            return self._parallel(params, cfg)
        t0 = time.time()
        cfg["_deadline"] = t0 + cfg["maxSeconds"]
        before, opens = self._measure(cfg["drcTimeout"])
        if before.get("realOpens") is None:
            return _fail("complete_opens: the DRC measure failed", before.get("error"))
        start = dict(before)
        records: List[Dict[str, Any]] = []
        windows_run = kept = 0
        no_route: Set[str] = set()
        cfg["_noRoute"] = no_route  # the A* polish skips these nets in later windows (#93)
        notes: List[str] = []
        warnings = self._neck_warnings()
        reverted: Dict[Any, int] = {}  # window -> times it was tried and reverted
        # MCP_ISSUES #93: windows another candidate (route_board) already reverted
        skip_keys = _read_window_keys(cfg.get("skipWindowsFile"))
        triage_rows: Dict[Any, Dict[str, Any]] = {}
        held: List[Dict[str, Any]] = []  # opens triage kept away from the router
        stopped: Optional[str] = None
        for rnd in range(cfg["rounds"]):
            if before["realOpens"] == 0:
                break
            route_opens = self._triaged(opens, cfg, triage_rows, held, notes)
            windows = self._windows(route_opens, cfg, no_route)
            if params.get("dryRun"):
                out_dry: Dict[str, Any] = {
                    "success": True,
                    "dryRun": True,
                    "before": _brief(before),
                    "windows": [
                        {
                            k: (cgeom.rounded_box(v, 1) if k == "box" else v)
                            for k, v in w.items()
                            if k != "points"
                        }
                        for w in windows[: resolve_limit(params, default=20)]
                    ],
                    "windowCount": len(windows),
                    "seconds": round(time.time() - t0, 1),
                }
                if triage_rows:
                    out_dry["triage"] = _triage_summary(triage_rows, held)
                if warnings:
                    out_dry["warnings"] = warnings
                return out_dry
            if not windows:
                break
            kept_round = False
            for k, w in enumerate(windows):
                stopped = self._stop_reason(cfg)
                if stopped:
                    notes.append(f"stopped before window {k + 1} of round {rnd + 1}: {stopped}")
                    break
                fkey = _window_file_key(w)
                if fkey in skip_keys:
                    rec = {
                        "window": f"r{rnd}w{k}",
                        "kind": w["kind"],
                        "openNets": list(w.get("nets") or [w.get("net")]),
                        "kept": False,
                        "skipped": "reverted with the same nets and box in another candidate",
                    }
                    records.append(rec)
                    self._log({"tool": "complete_opens", **rec})
                    continue
                wkey = _window_key(w)
                widened = reverted.get(wkey, 0)
                for att in range(cfg["attempts"]):
                    if att and self._stop_reason(cfg):
                        break
                    # after a revert the same autoroute would give the same result: every
                    # retry escalates (wider rip, unlockRadius for the polish), #81/#93
                    wcfg = _widened(cfg, widened + att)
                    label = f"r{rnd}w{k}" + (f"a{att}" if cfg["attempts"] > 1 else "")
                    self._progress(
                        f"round {rnd + 1}/{cfg['rounds']} window {k + 1}/{len(windows)} "
                        f"({w['kind']}: {', '.join((w.get('nets') or [w.get('net', '')])[:3])}); "
                        f"real opens {before['realOpens']}",
                        (rnd + (k + 1) / max(1, len(windows))) / cfg["rounds"],
                    )
                    res = self._window(w, before, wcfg, label)
                    windows_run += 1
                    rec = dict(res["record"], round=rnd, attempt=att, t=round(time.time() - t0))
                    if widened + att:
                        rec["widened"] = widened + att
                    no_route |= set(res.get("noRoute") or [])
                    if res["kept"]:
                        kept += 1
                        kept_round = True
                        before = res["after"]
                        opens = res["opens"] or opens
                        state = self._save_state(cfg, kept, label, before)
                        if state:
                            rec["state"] = state
                    records.append(rec)
                    self._log({"tool": "complete_opens", **rec})
                    b_, a_ = (rec.get("before") or {}), (rec.get("after") or {})
                    self._progress(
                        f"window {label}: real opens {b_.get('realOpens')} -> "
                        f"{a_.get('realOpens')}, DRC {b_.get('drcErrorCount')} -> "
                        f"{a_.get('drcErrorCount')}, {'kept' if res['kept'] else 'reverted'} "
                        f"({rec.get('seconds')} s)"
                    )
                    if res["kept"]:
                        break
                else:
                    reverted[wkey] = widened + cfg["attempts"]
                    _append_window_key(cfg.get("skipWindowsFile"), fkey)
                if before["realOpens"] == 0:
                    break
            if stopped or not kept_round:
                break
            # the last kept window's measure holds the endpoints of what is left
        out: Dict[str, Any] = {
            "success": True,
            "before": _brief(start),
            "after": _brief(before),
            "windows": windows_run,
            "kept": kept,
            "seconds": round(time.time() - t0, 1),
        }
        if before.get("openNets"):
            out["openNets"] = before["openNets"]
        if triage_rows:
            out["triage"] = _triage_summary(triage_rows, held)
        out.update(self._reply_items(params, records, "log"))
        if stopped:
            out["stoppedEarly"] = stopped
        if notes:
            out["notes"] = notes
        if warnings:
            out["warnings"] = warnings
        out["message"] = (
            f"real opens {start['realOpens']} -> {before['realOpens']}, DRC errors "
            f"{start.get('drcErrorCount')} -> {before.get('drcErrorCount')}; {kept} of {windows_run} window(s) kept"
        )
        if held:
            out["message"] += f"; {len(held)} open(s) held back by triage (see triage.fixes)"
        self._log(
            {
                "tool": "complete_opens",
                "final": _brief(before),
                "start": _brief(start),
                "t": out["seconds"],
            }
        )
        if kept == 0:
            out["_skipAutoSave"] = True
        return out

    # ------------------------------------------------------------------ run helpers

    def _neck_warnings(self) -> List[str]:
        try:
            from utils.neck_preflight import neck_down_preflight

            return list(neck_down_preflight(self.board, self._board_path()).get("warnings") or [])
        except Exception as exc:
            logger.debug(f"completion: neck-down preflight skipped: {exc}")
            return []

    @staticmethod
    def _stop_reason(cfg: Dict[str, Any]) -> Optional[str]:
        """Why no new window may start: job_cancel (route_board's stop file) or the run's
        deadline (maxSeconds, route_board finishBudget) -- #95."""
        stop = cfg.get("stopFile")
        if stop and os.path.exists(str(stop)):
            return "cancelled"
        deadline = cfg.get("_deadline")
        if deadline and time.time() > float(deadline):
            return "maxSeconds"
        return None

    def _save_state(
        self, cfg: Dict[str, Any], n: int, label: str, after: Dict[str, Any]
    ) -> Optional[str]:
        """MCP_ISSUES #95: the board after every kept window, ``stateDir/<prefix>_wNN.kicad_pcb``,
        with a ``windows.jsonl`` line {state, window, after} so a cancelled or killed run can
        still hand back its best board."""
        folder = cfg.get("stateDir")
        if not folder:
            return None
        try:
            from commands.autoroute_pipeline import serialize_board

            os.makedirs(str(folder), exist_ok=True)
            path = os.path.join(
                str(folder), f"{cfg.get('statePrefix') or 'complete_opens'}_w{n:02d}.kicad_pcb"
            )
            tmp = path + ".tmp"
            if not serialize_board(self.board, tmp):
                return None
            os.replace(tmp, path)
            with open(
                os.path.join(str(folder), "windows.jsonl"), "a", encoding="utf-8", newline=""
            ) as fh:
                fh.write(
                    json.dumps(
                        {
                            "state": path,
                            "window": label,
                            "after": _brief(after),
                            "t": round(time.time(), 1),
                        }
                    )
                    + "\n"
                )
            return path
        except Exception as exc:
            logger.warning(f"completion: could not save the window state: {exc}")
            return None

    def _triaged(
        self,
        opens: List[Dict[str, Any]],
        cfg: Dict[str, Any],
        rows: Dict[Any, Dict[str, Any]],
        held: List[Dict[str, Any]],
        notes: List[str],
    ) -> List[Dict[str, Any]]:
        """Wishlist Router speed plan #4: classify the opens (cached per open) and, with triage
        'skip', hand only far / rip opens to the windows."""
        if cfg.get("triage", "skip") == "off" or not opens:
            return opens
        todo = [o for o in opens if _open_key(o) not in rows]
        if todo:
            try:
                for op, row in zip(
                    todo,
                    self._triage(
                        todo,
                        radius=float(cfg.get("triageRadius", 1.5)),
                        layers=cfg["signalLayers"],
                        other_net_cost=float(cfg.get("otherNetCost", 20.0)),
                    ),
                ):
                    rows[_open_key(op)] = row
            except Exception as exc:
                logger.warning(f"completion: triage failed: {exc}")
                if "triage failed" not in " ".join(notes):
                    notes.append(f"triage failed ({type(exc).__name__}); every open was routed")
                return opens
        if cfg.get("triage") != "skip":
            return opens
        keep = []
        for op in opens:
            hit = rows.get(_open_key(op))
            if hit is None or hit.get("class") in TRIAGE_ROUTABLE:
                keep.append(op)
            elif hit not in held:
                held.append(hit)
        return keep

    def _windows(
        self, opens: List[Dict[str, Any]], cfg: Dict[str, Any], no_route: Set[str]
    ) -> List[Dict[str, Any]]:
        """Endpoint-cluster windows, then corridor windows for long opens (and, from the second
        round on, for opens whose net A* could not route in an endpoint window)."""
        long_mm = cfg["clusterMm"] if cfg["corridor"] else None
        short: List[Dict[str, Any]] = []
        longs: List[Dict[str, Any]] = []
        for op in opens:
            if cfg["corridor"] and op["net"] in no_route and cgeom.open_length(op) > 2.0:
                longs.append(op)
            else:
                short.append(op)
        clusters, long_opens = cgeom.cluster_opens(short, cfg["clusterMm"], long_mm)
        longs += long_opens
        out: List[Dict[str, Any]] = [
            {"kind": "box", "box": c["box"], "nets": c["nets"], "points": c["points"]}
            for c in clusters
        ]
        for op in longs:
            pts = op["points"]
            if len(pts) < 2:
                continue
            out.append({"kind": "corridor", "net": op["net"], "a": list(pts[0]), "b": list(pts[1])})
        return out[: cfg["maxWindows"]]

    # ------------------------------------------------------------------ parallel

    def _window_job(self, params: Dict[str, Any], cfg: Dict[str, Any]) -> Dict[str, Any]:
        """Pool worker side of ``parallel``: one window on this copy; the copy keeps the
        result only when the keep rule passed."""
        before = params.get("_before")
        if not isinstance(before, dict):
            before, _ = self._measure(cfg["drcTimeout"])
        res = self._window(params["_window"], before, cfg, str(params.get("_label") or "w"))
        rec = res["record"]
        return {
            "success": True,
            "kept": res["kept"],
            "record": rec,
            "after": res["after"],
            "changed": rec.get("changed"),
        }

    def _merge_job(self, params: Dict[str, Any], cfg: Dict[str, Any]) -> Dict[str, Any]:
        """Pool worker side of ``parallel``: merge kept window results into this copy one at a
        time (``merge_routes`` over the changed region), each measured and kept or reverted."""
        before = params.get("_before")
        if not isinstance(before, dict):
            before, _ = self._measure(cfg["drcTimeout"])
        merged = []
        for m in params["_merge"]:
            cp = self._checkpoint(f"merge {m.get('label')}")
            r = self._call(
                "merge_routes",
                {"fromBoard": m["board"], "region": m["region"], "regionMode": "touch"},
            )
            if not r.get("success"):
                self._revert(cp)
                merged.append(
                    {"label": m.get("label"), "kept": False, "reason": str(r.get("message"))[:120]}
                )
                continue
            after, _ = self._measure(cfg["drcTimeout"])
            v = self._verdict(after, before)
            if v["kept"]:
                before = after
            else:
                self._revert(cp)
            merged.append(
                {
                    "label": m.get("label"),
                    "kept": v["kept"],
                    "reason": v["reason"],
                    "after": _brief(after),
                }
            )
        return {"success": True, "merged": merged, "after": before}

    def _parallel(self, params: Dict[str, Any], cfg: Dict[str, Any]) -> Dict[str, Any]:
        from utils import worker_pool as wp

        t0 = time.time()
        board_path = self._board_path()
        if not board_path:
            return _fail("No board file")
        stage = tempfile.mkdtemp(prefix="kicad-mcp-complete-par-")
        current = wp.stage_source(self.board, board_path, os.path.join(stage, "base"))
        child = {
            k: v
            for k, v in params.items()
            if k not in ("async", "parallel", "notifyFile", "logFile", "detail", "limit")
        }
        before, opens = self._measure(cfg["drcTimeout"])
        if before.get("realOpens") is None:
            return _fail("complete_opens: the DRC measure failed", before.get("error"))
        start = dict(before)
        records: List[Dict[str, Any]] = []
        kept_total = 0
        size = int(params.get("workers") or 0) or None
        pool = wp.WorkerPool(size=size, work_root=os.path.join(stage, "pool"), keep_outputs=True)
        try:
            for rnd in range(cfg["rounds"]):
                if not before["realOpens"]:
                    break
                windows = self._windows(opens, cfg, set())
                if not windows:
                    break
                self._progress(
                    f"round {rnd + 1}: {len(windows)} window(s) x {cfg['attempts']} in parallel"
                )
                jobs = []
                for k, w in enumerate(windows):
                    for att in range(cfg["attempts"]):
                        label = f"r{rnd}w{k}a{att}"
                        jobs.append(
                            wp.PoolJob(
                                label=label,
                                board_path=current,
                                commands=[
                                    {
                                        "command": "complete_opens",
                                        "params": dict(
                                            child, _window=w, _before=before, _label=label
                                        ),
                                    }
                                ],
                                timeout=min(wp.MAX_JOB_TIMEOUT, cfg["budget"] + 2400),
                            )
                        )
                results = pool.run(jobs)
                cands = []
                for res in results:
                    reply = (res.replies[-1].get("reply") if res.replies else None) or {}
                    rec = dict(
                        reply.get("record") or {"window": res.label, "error": res.error}, round=rnd
                    )
                    records.append(rec)
                    self._log({"tool": "complete_opens", "parallel": True, **rec})
                    if (
                        res.success
                        and reply.get("kept")
                        and reply.get("changed")
                        and res.output_board
                    ):
                        a = reply.get("after") or {}
                        cands.append(
                            (a.get("realOpens", 1e9), a.get("drcErrorCount", 1e9), res, reply)
                        )
                if not cands:
                    break
                cands.sort(key=lambda c: (c[0], c[1]))
                # one window per area: the best attempt of each window
                seen = set()
                merges = []
                for _, _, res, reply in cands:
                    wkey = res.label.rsplit("a", 1)[0]
                    if wkey in seen:
                        continue
                    seen.add(wkey)
                    ch = reply["changed"]
                    merges.append(
                        {
                            "board": res.output_board,
                            "label": res.label,
                            "region": {"x1": ch[0], "y1": ch[1], "x2": ch[2], "y2": ch[3]},
                        }
                    )
                self._progress(f"round {rnd + 1}: merging {len(merges)} kept window(s) in sequence")
                mres = pool.run(
                    [
                        wp.PoolJob(
                            label=f"r{rnd}merge",
                            board_path=current,
                            commands=[
                                {
                                    "command": "complete_opens",
                                    "params": dict(child, _merge=merges, _before=before),
                                }
                            ],
                            timeout=min(wp.MAX_JOB_TIMEOUT, 1200 * (len(merges) + 1)),
                        )
                    ]
                )[0]
                reply = (mres.replies[-1].get("reply") if mres.replies else None) or {}
                merged = reply.get("merged") or []
                records.append({"window": f"r{rnd}merge", "kind": "merge", "merged": merged})
                n_kept = sum(1 for m in merged if m.get("kept"))
                if not mres.success or not n_kept or not mres.output_board:
                    break
                kept_total += n_kept
                nxt = os.path.join(stage, f"round{rnd}")
                os.makedirs(nxt, exist_ok=True)
                current = wp.copy_project(mres.output_board, nxt)
                before = reply.get("after") or before
                if before.get("realOpens") and rnd + 1 < cfg["rounds"]:
                    # endpoints of what is left: measure the merged copy in a worker
                    plan = pool.run(
                        [
                            wp.PoolJob(
                                label=f"r{rnd}measure",
                                board_path=current,
                                commands=[
                                    {
                                        "command": "complete_opens",
                                        "params": dict(child, dryRun=True, rounds=1),
                                    }
                                ],
                                timeout=1800,
                            )
                        ]
                    )[0]
                    preply = (plan.replies[-1].get("reply") if plan.replies else None) or {}
                    opens = [
                        (
                            {
                                "net": w.get("net") or (w.get("nets") or ["?"])[0],
                                "points": [tuple(w["a"]), tuple(w["b"])],
                            }
                            if w.get("kind") == "corridor"
                            else {
                                "net": (w.get("nets") or ["?"])[0],
                                "points": [tuple(w["box"][:2]), tuple(w["box"][2:])],
                            }
                        )
                        for w in preply.get("windows") or []
                    ]
            out: Dict[str, Any] = {
                "success": True,
                "parallel": True,
                "before": _brief(start),
                "after": _brief(before),
                "kept": kept_total,
                "windows": sum(1 for r in records if r.get("kind") != "merge"),
                "seconds": round(time.time() - t0, 1),
            }
            if kept_total:
                applied = wp.apply_result(
                    self.iface, current, label="complete_opens", snapshot=True
                )
                out["applied"] = {
                    k: applied.get(k) for k in ("success", "mode", "snapshot", "message")
                }
                if applied.get("_boardFileWritten"):
                    out["_boardFileWritten"] = applied["_boardFileWritten"]
                out["_skipAutoSave"] = True
            else:
                out["_skipAutoSave"] = True
            out.update(self._reply_items(params, records, "log"))
            out["message"] = (
                f"real opens {start['realOpens']} -> {before.get('realOpens')}; {kept_total} window(s) kept (parallel)"
            )
            return out
        finally:
            pool.shutdown(keep_outputs=True)
            shutil.rmtree(stage, ignore_errors=True)

    # ================================================================== boxed pins

    def _pad_at(
        self, net: str, xy: Tuple[float, float], min_pads: int
    ) -> Optional[Tuple[Any, Any]]:
        best = None
        for fp in self.board.GetFootprints():
            pads = list(fp.Pads())
            if len(pads) < min_pads:
                continue
            for p in pads:
                if (p.GetNetname() or "") != net:
                    continue
                pos = p.GetPosition()
                d = math.hypot(cg.mm(pos.x) - xy[0], cg.mm(pos.y) - xy[1])
                if d < 0.05 and (best is None or d < best[0]):
                    best = (d, fp, p)
        return (best[1], best[2]) if best else None

    def _critical_nets(self) -> Set[str]:
        """Nets routed by hand and locked (SATA, USB, crystals): at least 80 % of their track
        length is locked. Plane nets with locked fan-out stubs are not critical."""
        total: Dict[str, float] = defaultdict(float)
        locked: Dict[str, float] = defaultdict(float)
        for t in self.board.GetTracks():
            try:
                if t.GetClass() == "PCB_VIA":
                    continue
                n = t.GetNetname() or ""
                ln = t.GetLength() / cg.NM
                total[n] += ln
                if t.IsLocked():
                    locked[n] += ln
            except Exception:
                continue
        return {n for n, ln in total.items() if ln > 0 and locked[n] >= 0.8 * ln}

    def _job_nets(self, fp: Any, pad: Any, net: str, neighbour_mm: float) -> List[str]:
        """The open net plus the nets of the IC's pins within ``neighbour_mm`` of the pad,
        without ground (exposed-pad vias) and locked critical nets (lab e18_plan)."""
        critical = self._critical_nets()
        pos = pad.GetPosition()
        px, py = cg.mm(pos.x), cg.mm(pos.y)
        nb = set()
        for q in fp.Pads():
            qp = q.GetPosition()
            if math.hypot(cg.mm(qp.x) - px, cg.mm(qp.y) - py) < neighbour_mm:
                nb.add(q.GetNetname() or "")
        return sorted(
            n
            for n in nb | {net}
            if n
            and not n.lower().startswith("unconnected")
            and (n == net or (not _is_ground(n) and n not in critical))
        )

    def _neighbour_pins(
        self, fp: Any, pad: Any, nets: Sequence[str], neighbour_mm: float
    ) -> Set[str]:
        pos = pad.GetPosition()
        px, py = cg.mm(pos.x), cg.mm(pos.y)
        out = {str(pad.GetNumber())}
        for q in fp.Pads():
            qp = q.GetPosition()
            if (q.GetNetname() or "") in nets and math.hypot(
                cg.mm(qp.x) - px, cg.mm(qp.y) - py
            ) < neighbour_mm:
                out.add(str(q.GetNumber()))
        return out

    def _boxed_jobs(
        self, opens: List[Dict[str, Any]], cfg: Dict[str, Any]
    ) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
        """(jobs for really boxed pins, opens that are not boxed)."""
        jobs: List[Dict[str, Any]] = []
        unboxed: List[Dict[str, Any]] = []
        seen = set()
        rules = cg.Rules(self.board, self._board_path())
        for op in opens:
            found = False
            for xy in op.get("points") or []:
                hit = self._pad_at(op["net"], (float(xy[0]), float(xy[1])), cfg["minPads"])
                if hit is None:
                    continue
                fp, pad = hit
                key = (fp.GetReference(), str(pad.GetNumber()))
                if key in seen:
                    found = True
                    continue
                test = boxed_test(self.board, pad, cfg["radius"], rules)
                if not test["boxed"]:
                    continue
                seen.add(key)
                found = True
                nets = self._job_nets(fp, pad, op["net"], cfg["neighbourMm"])
                jobs.append(
                    {
                        "ref": key[0],
                        "pad": key[1],
                        "net": op["net"],
                        "nets": nets,
                        "pins": sorted(self._neighbour_pins(fp, pad, nets, cfg["neighbourMm"])),
                        "boxed": test["reason"],
                    }
                )
            if not found:
                unboxed.append(op)
        return jobs[: cfg["maxJobs"]], unboxed

    def _template_copy(
        self,
        src_path: str,
        ref: str,
        pad_num: str,
        radius: float,
        nets: Sequence[str],
        lock: bool = True,
        dry: bool = False,
    ) -> Dict[str, Any]:
        """Copy ``src_path``'s copper of ``nets`` lying wholly within ``radius`` of ``ref.pad``
        (positions mapped through the footprint's placement), after checking that every source
        item's net matches the target pad it touches (MCP_ISSUES #76)."""
        import pcbnew

        board = self.board
        src = pcbnew.LoadBoard(src_path)
        if src is None:
            return {"skipped": f"could not load {src_path}"}
        sfp, tfp = src.FindFootprintByReference(ref), board.FindFootprintByReference(ref)
        if sfp is None or tfp is None:
            return {"skipped": f"{ref} is not on both boards"}
        if bool(sfp.IsFlipped()) != bool(tfp.IsFlipped()):
            return {"skipped": f"{ref} is on different sides"}
        spad = [p for p in sfp.Pads() if str(p.GetNumber()) == pad_num]
        tpad = [p for p in tfp.Pads() if str(p.GetNumber()) == pad_num]
        if not spad or not tpad:
            return {"skipped": f"pad {pad_num} missing"}
        sc, tc = sfp.GetPosition(), tfp.GetPosition()
        scx, scy, tcx, tcy = cg.mm(sc.x), cg.mm(sc.y), cg.mm(tc.x), cg.mm(tc.y)
        da = math.radians(tfp.GetOrientationDegrees() - sfp.GetOrientationDegrees())
        spads = {
            str(p.GetNumber()): (cg.mm(p.GetPosition().x), cg.mm(p.GetPosition().y))
            for p in sfp.Pads()
        }
        tpads = {
            str(p.GetNumber()): (cg.mm(p.GetPosition().x), cg.mm(p.GetPosition().y))
            for p in tfp.Pads()
        }

        def make(sign: float) -> Callable[[float, float], Tuple[float, float]]:
            c, s = math.cos(da), sign * math.sin(da)

            def tf(x: float, y: float) -> Tuple[float, float]:
                dx, dy = x - scx, y - scy
                return (tcx + dx * c + dy * s, tcy - dx * s + dy * c)

            return tf

        best = None
        for sign in (1.0, -1.0):
            tf = make(sign)
            err = max(
                (math.dist(tf(*spads[k]), tpads[k]) for k in spads if k in tpads), default=1e9
            )
            if best is None or err < best[0]:
                best = (err, tf)
        assert best is not None
        if best[0] > 0.02:
            return {"skipped": f"{ref}'s pads do not line up between the boards ({best[0]:.3f} mm)"}
        tf = best[1]
        cx, cy = spads[pad_num]
        wanted = set(nets)
        items = []
        for t in src.GetTracks():
            n = t.GetNetname() or ""
            if n not in wanted:
                continue
            if t.GetClass() == "PCB_VIA":
                p = t.GetPosition()
                if math.hypot(cg.mm(p.x) - cx, cg.mm(p.y) - cy) <= radius:
                    items.append(t)
            else:
                a, b = t.GetStart(), t.GetEnd()
                if (
                    math.hypot(cg.mm(a.x) - cx, cg.mm(a.y) - cy) <= radius
                    and math.hypot(cg.mm(b.x) - cx, cg.mm(b.y) - cy) <= radius
                ):
                    items.append(t)
        if not items:
            return {"skipped": "the source has no copper of these nets within radius"}
        # MCP_ISSUES #76: every source item's net must match the target pad it touches
        mismatches = []
        tnet = {
            f"{fp.GetReference()}.{p.GetNumber()}": p.GetNetname()
            for fp in board.GetFootprints()
            for p in fp.Pads()
        }
        near_src_pads = []
        for fp in src.GetFootprints():
            for p in fp.Pads():
                pp = p.GetPosition()
                if math.hypot(cg.mm(pp.x) - cx, cg.mm(pp.y) - cy) <= radius + 3:
                    near_src_pads.append((fp.GetReference(), p))
        for t in items:
            pts = [t.GetPosition()] if t.GetClass() == "PCB_VIA" else [t.GetStart(), t.GetEnd()]
            for r_, p in near_src_pads:
                try:
                    touches = any(p.HitTest(pt) for pt in pts)
                except Exception:
                    touches = False
                if not touches:
                    continue
                key = f"{r_}.{p.GetNumber()}"
                want = t.GetNetname()
                have = tnet.get(key)
                if have != want:
                    mismatches.append(f"{key}: source {want}, target {have}")
        if mismatches:
            return {
                "skipped": "pinout differs (MCP_ISSUES #76)",
                "mismatches": sorted(set(mismatches))[:6],
            }
        if dry:
            return {
                "segments": sum(1 for t in items if t.GetClass() != "PCB_VIA"),
                "vias": sum(1 for t in items if t.GetClass() == "PCB_VIA"),
                "dryRun": True,
            }
        ids = {board.GetLayerName(lid): lid for lid in board.GetEnabledLayers().CuStack()}
        mm = pcbnew.FromMM
        added = []
        nseg = nvia = 0
        try:
            for t in items:
                netinfo = board.FindNet(t.GetNetname())
                if netinfo is None:
                    continue
                if t.GetClass() == "PCB_VIA":
                    p = t.GetPosition()
                    x, y = tf(cg.mm(p.x), cg.mm(p.y))
                    v = pcbnew.PCB_VIA(board)
                    v.SetPosition(pcbnew.VECTOR2I(mm(x), mm(y)))
                    try:
                        w = t.GetWidth(pcbnew.F_Cu)
                    except TypeError:
                        w = t.GetWidth()
                    try:
                        v.SetWidth(w)
                    except TypeError:
                        v.SetWidth(pcbnew.F_Cu, w)
                    v.SetDrill(t.GetDrillValue())
                    v.SetNet(netinfo)
                    v.SetLocked(bool(lock))
                    board.Add(v)
                    added.append(v)
                    nvia += 1
                else:
                    lname = src.GetLayerName(t.GetLayer())
                    if lname not in ids:
                        continue
                    a, b = t.GetStart(), t.GetEnd()
                    ax, ay = tf(cg.mm(a.x), cg.mm(a.y))
                    bx, by = tf(cg.mm(b.x), cg.mm(b.y))
                    n = pcbnew.PCB_TRACK(board)
                    n.SetStart(pcbnew.VECTOR2I(mm(ax), mm(ay)))
                    n.SetEnd(pcbnew.VECTOR2I(mm(bx), mm(by)))
                    n.SetWidth(t.GetWidth())
                    n.SetLayer(ids[lname])
                    n.SetNet(netinfo)
                    n.SetLocked(bool(lock))
                    board.Add(n)
                    added.append(n)
                    nseg += 1
        except Exception:
            for item in added:
                try:
                    delete_board_item(board, item)
                except Exception:
                    pass
            raise
        return {"segments": nseg, "vias": nvia, "uuids": [_uuid(t) for t in added]}

    def _boxed_cfg(self, params: Dict[str, Any]) -> Dict[str, Any]:
        cfg = self._cfg(params)
        cfg.update(
            radius=_num(params, "radius", 2.0, 0.3, 10.0),
            neighbourMm=_num(params, "neighbourMm", 0.85, 0.0, 5.0),
            minPads=_int(params, "minPads", 12, 2, 2000),
            maxJobs=_int(params, "maxJobs", 10, 1, 100),
            unboxed=str(params.get("unboxed") or "corridor"),
            fallback=params.get("fallback", True) is not False,
        )
        if cfg["unboxed"] not in ("corridor", "skip"):
            raise ValueError('unboxed must be "corridor" or "skip"')
        src = params.get("sourceBoard")
        if src is not None:
            if not isinstance(src, str) or not os.path.isfile(src):
                raise ValueError(f"sourceBoard not found: {src}")
            here = self._board_path() or ""
            if here and os.path.normcase(os.path.abspath(here)) == os.path.normcase(
                os.path.abspath(src)
            ):
                raise ValueError("sourceBoard is the board being edited")
        cfg["sourceBoard"] = src
        return cfg

    def _boxed_job(
        self, job: Dict[str, Any], before: Dict[str, Any], cfg: Dict[str, Any], label: str
    ) -> Dict[str, Any]:
        """One boxed-pin job (spec 3.5): rip the pad box, template or joint escapes (locked),
        plane fan-out, window autoroute, A* per net, keep rule; then the #61 fallback."""
        t0 = time.time()
        rec: Dict[str, Any] = {
            "job": label,
            "pad": f"{job['ref']}.{job['pad']}",
            "net": job["net"],
            "nets": job["nets"],
        }
        fp = self.board.FindFootprintByReference(job["ref"])
        pad = [p for p in fp.Pads() if str(p.GetNumber()) == job["pad"]][0]
        pos = pad.GetPosition()
        cx, cy = cg.mm(pos.x), cg.mm(pos.y)
        rb = cfg["radius"] + 0.4
        box = (cx - rb, cy - rb, cx + rb, cy + rb)
        if cfg.get("sourceBoard"):
            # check the template before ripping anything (#76)
            probe = self._template_copy(
                cfg["sourceBoard"], job["ref"], job["pad"], cfg["radius"], job["nets"], dry=True
            )
            if probe.get("skipped"):
                rec.update(
                    mode="template",
                    skipped=probe["skipped"],
                    kept=False,
                    seconds=round(time.time() - t0, 1),
                )
                if probe.get("mismatches"):
                    rec["mismatches"] = probe["mismatches"]
                return {"record": rec, "after": before, "opens": None, "kept": False}
        res = self._boxed_attempt(job, before, cfg, label, box, (cx, cy), None)
        rec.update(res["record"])
        stuck = res["record"].get("joint", {}).get("stuckKind")
        if not res["kept"] and not cfg.get("sourceBoard") and stuck in ("stub", "direct"):
            # the stuck pin got a bare stub the router could not continue from: plan again
            # with a via exit forced on it (joint variant 2)
            res2 = self._boxed_attempt(job, before, cfg, label + "v", box, (cx, cy), {job["pad"]})
            rec["viaVariant"] = {
                k: res2["record"].get(k) for k in ("joint", "after", "kept", "reason")
            }
            if res2["kept"]:
                rec.update(
                    kept=True,
                    after=res2["record"].get("after"),
                    reason="via variant: " + res2["record"].get("reason", ""),
                )
                rec["seconds"] = round(time.time() - t0, 1)
                return {"record": rec, "after": res2["after"], "opens": res2["opens"], "kept": True}
        if res["kept"]:
            rec["seconds"] = round(time.time() - t0, 1)
            return {"record": rec, "after": res["after"], "opens": res["opens"], "kept": True}
        if not cfg.get("sourceBoard") and cfg["fallback"] and not res["record"].get("error"):
            fb = self._fallback(job, before, cfg)
            rec["fallback"] = fb["record"]
            if fb["kept"]:
                rec.update(
                    kept=True,
                    after=_brief(fb["after"]),
                    reason="fallback: " + fb["record"].get("reason", ""),
                )
                rec["seconds"] = round(time.time() - t0, 1)
                return {"record": rec, "after": fb["after"], "opens": fb["opens"], "kept": True}
        rec["seconds"] = round(time.time() - t0, 1)
        return {"record": rec, "after": before, "opens": None, "kept": False}

    def _boxed_attempt(
        self,
        job: Dict[str, Any],
        before: Dict[str, Any],
        cfg: Dict[str, Any],
        label: str,
        box: cgeom.Box,
        center: Tuple[float, float],
        via_only: Optional[Set[str]],
    ) -> Dict[str, Any]:
        """One try of a boxed-pin job under a checkpoint; reverted unless kept."""
        rec: Dict[str, Any] = {}
        cx, cy = center
        cp = self._checkpoint(f"resolve_boxed_pins {label}")
        tmpl_uuids: List[str] = []
        try:
            n, hit, _ = self._rip(self._track_hits_box(box))
            rec["ripped"] = n
            susp = self._suspend(box)
            if cfg.get("sourceBoard"):
                rec["mode"] = "template"
                tc = self._template_copy(
                    cfg["sourceBoard"], job["ref"], job["pad"], cfg["radius"], job["nets"]
                )
                tmpl_uuids = tc.pop("uuids", [])
                rec["template"] = tc
            else:
                rec["mode"] = "joint"
                plan = self._plan(
                    [job["ref"]],
                    True,
                    True,
                    True,
                    {job["ref"]: set(job["pins"])},
                    cfg["maxPitch"],
                    via_only={job["ref"]: set(via_only)} if via_only else None,
                )
                w = write_plan(self.board, plan, lock=True)
                tmpl_uuids = w["uuids"]
                r = plan.get(job["ref"]) or {"commits": [], "unplanned": []}
                rec["joint"] = {
                    "planned": [f"{c['pin']}:{c['kind']}" for c in r["commits"]],
                    "unplanned": [u["pin"] for u in r["unplanned"]],
                }
                mine = [c for c in r["commits"] if str(c["pin"]) == str(job["pad"])]
                if mine:
                    rec["joint"]["stuckKind"] = mine[0]["kind"]
            fan_box = (cx - 5, cy - 5, cx + 5, cy + 5)
            rec["fanoutVias"] = self._fanout(fan_box)
            nets = sorted(hit | set(job["nets"]))
            label = f"boxed_{job['ref']}.{job['pad']}"
            rec["autoroute"] = self._autoroute(nets, cfg, label) if cfg["budget"] > 0 else None
            order = [job["net"]] + [x for x in nets if x != job["net"]]
            rec["polish"] = {k: v for k, v in self._polish(order, cfg).items() if v}
            rec["corridorsRebuilt"] = self._rebuild(susp)
            after, opens = self._measure(cfg["drcTimeout"])
        except Exception as exc:
            logger.exception("boxed-pin job failed")
            rec["error"] = f"{type(exc).__name__}: {exc}"[:300]
            self._revert(cp)
            rec["kept"] = False
            return {"record": rec, "after": before, "opens": None, "kept": False}
        v = self._verdict(after, before)
        rec.update(before=_brief(before), after=_brief(after), kept=v["kept"], reason=v["reason"])
        if v["kept"]:
            if not cfg.get("sourceBoard"):
                self._unlock(tmpl_uuids)
            return {"record": rec, "after": after, "opens": opens, "kept": True}
        self._revert(cp)
        return {"record": rec, "after": before, "opens": None, "kept": False}

    def _fallback(
        self, job: Dict[str, Any], before: Dict[str, Any], cfg: Dict[str, Any]
    ) -> Dict[str, Any]:
        """Spec 3.5 fallback (#61): route_connection {ripupRadius, rerouteWith: freerouting}."""
        rec: Dict[str, Any] = {}
        cp = self._checkpoint(f"resolve_boxed_pins fallback {job['ref']}.{job['pad']}")
        p: Dict[str, Any] = {
            "net": job["net"],
            "from": {"ref": job["ref"], "pad": job["pad"]},
            "ripupRadius": cfg["radius"],
            "layersAllowed": list(cfg["signalLayers"]),
            "maxSeconds": max(60.0, float(cfg.get("polishSeconds", POLISH_SECONDS)) * 4),
        }
        if cfg.get("unlockRadius") and self._supports("route_connection", "unlockRadius"):
            p["unlockRadius"] = float(cfg["unlockRadius"])
            rec["unlockRadius"] = p["unlockRadius"]
        if self._supports("route_connection", "rerouteWith"):
            p["rerouteWith"] = "freerouting"
            p["rerouteSeconds"] = int(cfg["budget"]) or 900
            rec["rerouteWith"] = "freerouting"
        r = self._call("route_connection", p)
        rec["route"] = str(
            r.get("message") or r.get("errorDetails") or ("routed" if r.get("success") else "")
        )[:160]
        if not r.get("success"):
            self._revert(cp)
            rec.update(kept=False, reason="route_connection failed")
            return {"record": rec, "kept": False, "after": before, "opens": None}
        after, opens = self._measure(cfg["drcTimeout"])
        v = self._verdict(after, before)
        rec.update(after=_brief(after), kept=v["kept"], reason=v["reason"])
        if not v["kept"]:
            self._revert(cp)
        return {
            "record": rec,
            "kept": v["kept"],
            "after": after if v["kept"] else before,
            "opens": opens,
        }

    def resolve_boxed_pins(self, params: Dict[str, Any]) -> Dict[str, Any]:
        if self.board is None:
            return _fail("No board is loaded", "Load or create a board first")
        try:
            cfg = self._boxed_cfg(params)
        except ValueError as exc:
            return _fail("Invalid resolve_boxed_pins request", str(exc))
        if params.get("async"):
            return self._async("resolve_boxed_pins", params, cfg["maxSeconds"] + cfg["budget"])
        self._setup_log(params)
        t0 = time.time()
        cfg["_deadline"] = t0 + cfg["maxSeconds"]
        before, opens = self._measure(cfg["drcTimeout"])
        if before.get("realOpens") is None:
            return _fail("resolve_boxed_pins: the DRC measure failed", before.get("error"))
        start = dict(before)
        jobs, unboxed = self._boxed_jobs(opens, cfg)
        if params.get("dryRun"):
            return {
                "success": True,
                "dryRun": True,
                "before": _brief(before),
                "jobs": jobs[: resolve_limit(params, default=10)],
                "unboxed": [
                    {"net": o["net"], "lengthMm": round(cgeom.open_length(o), 1)}
                    for o in unboxed[: resolve_limit(params, default=10)]
                ],
                "seconds": round(time.time() - t0, 1),
            }
        records: List[Dict[str, Any]] = []
        kept = 0
        for k, job in enumerate(jobs):
            if self._stop_reason(cfg) or not before["realOpens"]:
                break
            self._progress(
                f"boxed pin {k + 1}/{len(jobs)} {job['ref']}.{job['pad']} ({job['net']}); real opens {before['realOpens']}"
            )
            res = self._boxed_job(job, before, cfg, f"j{k}")
            records.append(res["record"])
            self._log({"tool": "resolve_boxed_pins", **res["record"]})
            if res["kept"]:
                kept += 1
                before = res["after"]
        if cfg["unboxed"] == "corridor" and cfg["corridor"]:
            for k, op in enumerate(unboxed):
                if self._stop_reason(cfg) or not before["realOpens"]:
                    break
                pts = op.get("points") or []
                if len(pts) < 2:
                    continue
                w = {"kind": "corridor", "net": op["net"], "a": list(pts[0]), "b": list(pts[1])}
                self._progress(
                    f"corridor {k + 1}/{len(unboxed)} {op['net']}; real opens {before['realOpens']}"
                )
                res = self._window(w, before, cfg, f"c{k}")
                records.append(res["record"])
                self._log({"tool": "resolve_boxed_pins", **res["record"]})
                if res["kept"]:
                    kept += 1
                    before = res["after"]
        out: Dict[str, Any] = {
            "success": True,
            "before": _brief(start),
            "after": _brief(before),
            "jobs": len(jobs),
            "corridors": sum(1 for r in records if r.get("kind") == "corridor"),
            "kept": kept,
            "seconds": round(time.time() - t0, 1),
        }
        if before.get("openNets"):
            out["openNets"] = before["openNets"]
        out.update(self._reply_items(params, records, "log"))
        out["message"] = (
            f"real opens {start['realOpens']} -> {before['realOpens']}; {len(jobs)} boxed pin job(s), "
            f"{kept} step(s) kept"
        )
        if not kept:
            out["_skipAutoSave"] = True
        return out

    def apply_escape_template(self, params: Dict[str, Any]) -> Dict[str, Any]:
        if self.board is None:
            return _fail("No board is loaded", "Load or create a board first")
        try:
            ref = params.get("ref")
            if not isinstance(ref, str) or not ref:
                raise ValueError("ref is required")
            pins = params.get("pins")
            if pins is None and params.get("pad") is not None:
                pins = [str(params["pad"])]
            if not isinstance(pins, list) or not pins:
                raise ValueError("pins (list of pad numbers) or pad is required")
            pins = [str(p) for p in pins]
            cfg = self._boxed_cfg(params)
            if not cfg.get("sourceBoard"):
                raise ValueError("sourceBoard is required")
            fp = self.board.FindFootprintByReference(ref)
            if fp is None:
                raise ValueError(f"footprint {ref} not found")
            pads = {str(p.GetNumber()): p for p in fp.Pads()}
            for p in pins:
                if p not in pads:
                    raise ValueError(f"pad {p} not found on {ref}")
        except ValueError as exc:
            return _fail("Invalid apply_escape_template request", str(exc))
        dry = bool(params.get("dryRun", False))
        reroute = bool(params.get("reroute", False))
        t0 = time.time()
        results = []
        if reroute and not dry:
            before, _ = self._measure(cfg["drcTimeout"])
        for num in pins:
            pad = pads[num]
            net = pad.GetNetname() or ""
            nets = params.get("nets") or self._job_nets(fp, pad, net, cfg["neighbourMm"])
            job = {"ref": ref, "pad": num, "net": net, "nets": list(nets), "pins": [num]}
            if reroute and not dry:
                res = self._boxed_job(job, before, dict(cfg, fallback=False), f"t{num}")
                results.append(res["record"])
                if res["kept"]:
                    before = res["after"]
                continue
            probe = self._template_copy(cfg["sourceBoard"], ref, num, cfg["radius"], nets, dry=True)
            if probe.get("skipped") or dry:
                results.append({"pad": f"{ref}.{num}", "nets": list(nets), **probe})
                continue
            pos = pad.GetPosition()
            cx, cy = cg.mm(pos.x), cg.mm(pos.y)
            rb = cfg["radius"] + 0.4
            n, hit, _ = self._rip(self._track_hits_box((cx - rb, cy - rb, cx + rb, cy + rb)))
            tc = self._template_copy(
                cfg["sourceBoard"],
                ref,
                num,
                cfg["radius"],
                nets,
                lock=params.get("lock", True) is not False,
            )
            tc.pop("uuids", None)
            results.append(
                {
                    "pad": f"{ref}.{num}",
                    "nets": list(nets),
                    "ripped": n,
                    "rippedNets": sorted(hit)[:20],
                    **tc,
                }
            )
        out: Dict[str, Any] = {
            "success": True,
            "results": results,
            "seconds": round(time.time() - t0, 1),
        }
        if dry:
            out["dryRun"] = True
        elif not reroute:
            out["message"] = (
                "template copied and locked; the ripped nets are unrouted now: re-route them "
                "(autoroute / route_connection) or use reroute:true"
            )
        if dry or all(r.get("skipped") for r in results):
            out["_skipAutoSave"] = True
        return out

    # ================================================================== hotspot

    def resolve_hotspot(self, params: Dict[str, Any]) -> Dict[str, Any]:
        """Wishlist ``resolve_hotspot``: rip the other-net copper in a boxed pad's escape cone,
        route the stuck net first, the ripped nets after, in a few orders; keep the best."""
        if self.board is None:
            return _fail("No board is loaded", "Load or create a board first")
        try:
            ref, pad_num = params.get("ref"), params.get("pad")
            if not isinstance(ref, str) or pad_num is None:
                raise ValueError("ref and pad are required")
            pad_num = str(pad_num)
            radius = _num(params, "radius", 2.0, 0.3, 10.0)
            max_nets = _int(params, "maxNets", 6, 1, 30)
            orders = _int(params, "orders", 3, 1, 6)
            cfg = self._cfg(params)
            fp = self.board.FindFootprintByReference(ref)
            if fp is None:
                raise ValueError(f"footprint {ref} not found")
            pads = [p for p in fp.Pads() if str(p.GetNumber()) == pad_num]
            if not pads:
                raise ValueError(f"pad {pad_num} not found on {ref}")
        except ValueError as exc:
            return _fail("Invalid resolve_hotspot request", str(exc))
        t0 = time.time()
        import pcbnew

        pad = pads[0]
        net = pad.GetNetname() or ""
        pos = pad.GetPosition()
        cx, cy = cg.mm(pos.x), cg.mm(pos.y)
        esc = _esc_dir(fp, pad, pcbnew)
        cone = _escape_cone(cx, cy, esc, radius)
        found: Dict[str, float] = {}
        for t in self.board.GetTracks():
            try:
                n = t.GetNetname() or ""
                if t.IsLocked() or n == net or not n:
                    continue
                if t.GetClass() == "PCB_VIA":
                    p = t.GetPosition()
                    seg = [(cg.mm(p.x), cg.mm(p.y))] * 2
                else:
                    a, b = t.GetStart(), t.GetEnd()
                    seg = [(cg.mm(a.x), cg.mm(a.y)), (cg.mm(b.x), cg.mm(b.y))]
                d = _cone_hit(cone, seg)
                if d is not None:
                    found[n] = min(found.get(n, 1e9), d)
            except Exception:
                continue
        ranked = sorted(found, key=lambda n: found[n])[:max_nets]
        out: Dict[str, Any] = {"pad": f"{ref}.{pad_num}", "net": net, "coneNets": ranked}
        if not ranked:
            out.update(
                success=True,
                message="no unlocked other-net copper in the pad's escape cone",
                _skipAutoSave=True,
            )
            return out
        if params.get("dryRun"):
            out.update(success=True, dryRun=True)
            return out
        before, _ = self._measure(cfg["drcTimeout"])
        if before.get("realOpens") is None:
            return _fail("resolve_hotspot: the DRC measure failed", before.get("error"))
        cp = self._checkpoint(f"resolve_hotspot {ref}.{pad_num}")
        seqs = [list(ranked), list(reversed(ranked)), sorted(ranked)][:orders]
        while len(seqs) < orders:
            seqs.append(ranked[1:] + ranked[:1])
        tries = []
        best: Optional[Tuple[Dict[str, Any], str, int]] = None
        for k, seq in enumerate(seqs):
            if k:
                self._revert(cp)
            wanted = set(seq)

            def pick(t: Any) -> bool:
                if (t.GetNetname() or "") not in wanted:
                    return False
                if t.GetClass() == "PCB_VIA":
                    p = t.GetPosition()
                    return math.hypot(cg.mm(p.x) - cx, cg.mm(p.y) - cy) <= radius
                a, b = t.GetStart(), t.GetEnd()
                return (
                    cg.seg_point_dist(cx, cy, cg.mm(a.x), cg.mm(a.y), cg.mm(b.x), cg.mm(b.y))
                    <= radius
                )

            n, _, _ = self._rip(pick)
            first = self._polish([net], dict(cfg, polishSeconds=max(60.0, cfg["polishSeconds"])))
            rest = self._polish(seq, cfg)
            plane_box = (cx - radius - 1, cy - radius - 1, cx + radius + 1, cy + radius + 1)
            fo = self._fanout(plane_box) if cfg["fanout"] else None
            if fo:
                self._polish(seq, cfg)
            after, _ = self._measure(cfg["drcTimeout"])
            v = self._verdict(after, before)
            tries.append(
                {
                    "order": seq,
                    "ripped": n,
                    "stuckRouted": bool(first["routed"]),
                    "rerouted": rest["routed"],
                    "after": _brief(after),
                    "kept": v["kept"],
                }
            )
            better_than_best = best is None or (
                (after.get("realOpens"), after.get("drcErrorCount"))
                < (best[0].get("realOpens"), best[0].get("drcErrorCount"))
            )
            if v["kept"] and better_than_best:
                best = (after, self._checkpoint(f"resolve_hotspot best {k}"), k)
        if best is None:
            self._revert(cp)
            out.update(
                success=True, kept=False, before=_brief(before), after=_brief(before), tries=tries
            )
            out["message"] = "no order made the board better; reverted"
            out["_skipAutoSave"] = True
        else:
            self._revert(best[1])
            out.update(
                success=True,
                kept=True,
                before=_brief(before),
                after=_brief(best[0]),
                order=seqs[best[2]],
                tries=tries,
            )
            out["message"] = (
                f"real opens {before['realOpens']} -> {best[0]['realOpens']} with order {best[2] + 1}"
            )
        out["seconds"] = round(time.time() - t0, 1)
        return out


def _escape_cone(
    cx: float, cy: float, esc: Optional[Tuple[float, float]], radius: float
) -> Dict[str, Any]:
    return {"c": (cx, cy), "esc": esc, "r": radius}


def _cone_hit(cone: Dict[str, Any], seg: Sequence[Tuple[float, float]]) -> Optional[float]:
    """Distance from the pad when the segment enters its escape cone (a 120-degree cone along
    the escape direction, or the whole disc for a pad without one), else None."""
    cx, cy = cone["c"]
    r = cone["r"]
    a, b = seg[0], seg[1]
    n = max(2, int(math.dist(a, b) / 0.1) + 1)
    best = None
    for i in range(n + 1):
        t = i / n
        x, y = a[0] + (b[0] - a[0]) * t, a[1] + (b[1] - a[1]) * t
        d = math.hypot(x - cx, y - cy)
        if d > r:
            continue
        esc = cone["esc"]
        if esc is not None and d > 0.3:
            cosang = ((x - cx) * esc[0] + (y - cy) * esc[1]) / d
            if cosang < 0.5:
                continue
        if best is None or d < best:
            best = d
    return best


def _open_key(op: Dict[str, Any]) -> Any:
    pts = tuple((round(float(p[0]), 2), round(float(p[1]), 2)) for p in (op.get("points") or []))
    return (op.get("net"), pts)


def _triage_summary(rows: Dict[Any, Dict[str, Any]], held: List[Dict[str, Any]]) -> Dict[str, Any]:
    counts: Dict[str, int] = defaultdict(int)
    for r in rows.values():
        counts[r.get("class") or "?"] += 1
    out: Dict[str, Any] = {"counts": dict(counts), "heldBack": len(held)}
    if held:
        out["held"] = [
            {k: r[k] for k in ("net", "class", "pin", "siblings", "why") if r.get(k)}
            for r in held[:8]
        ]
        out["fixes"] = {
            r["class"]: TRIAGE_FIX[r["class"]] for r in held if r.get("class") in TRIAGE_FIX
        }
    return out


def _window_file_key(w: Dict[str, Any]) -> str:
    """A window's identity across candidates (#93): kind, nets and the box on a 0.5 mm grid."""
    nets = sorted(w.get("nets") or [w.get("net") or ""])
    box = w.get("box")
    if box is None and w.get("a") and w.get("b"):
        box = list(w["a"]) + list(w["b"])
    grid = [round(float(v) * 2) / 2 for v in box] if box else None
    return json.dumps([w.get("kind"), nets, grid])


def _read_window_keys(path: Optional[str]) -> Set[str]:
    if not path or not os.path.isfile(path):
        return set()
    try:
        with open(path, "r", encoding="utf-8") as fh:
            return {line.strip() for line in fh if line.strip()}
    except OSError:
        return set()


def _append_window_key(path: Optional[str], key: str) -> None:
    if not path:
        return
    try:
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        with open(path, "a", encoding="utf-8", newline="") as fh:
            fh.write(key + "\n")
    except OSError:
        pass


def _window_key(w: Dict[str, Any]) -> Any:
    """What makes two windows the same try: kind, nets and (rounded) box."""
    nets = tuple(sorted(w.get("nets") or [w.get("net") or ""]))
    box = w.get("box")
    return (w.get("kind"), nets, tuple(round(float(v), 1) for v in box) if box else None)


def _widened(cfg: Dict[str, Any], times: int) -> Dict[str, Any]:
    """Options for a window that was already tried and reverted ``times`` times.

    Replaying it unchanged gives the same result (BC_Player C2b: UI_DATA's corridor traded it
    for UI_SDA twice, 16 min each), so every retry rips 40 % wider and 1 mm further out.
    """
    if times <= 0:
        return cfg
    unlock = cfg.get("unlockRadius")
    return dict(
        cfg,
        corridorMm=min(5.0, float(cfg["corridorMm"]) * 1.4**times),
        margin=min(50.0, float(cfg["margin"]) + times),
        # the A* polish may also free locked copper next to the stuck pin (route_connection
        # unlockRadius, when the build has it); unlockRadius 0 turns that off
        _unlockRadius=(1.0 * times if unlock is None else float(unlock)) or None,
    )


def completion_routes(iface: Any) -> Dict[str, Callable[[Dict[str, Any]], Dict[str, Any]]]:
    cmds = CompletionCommands(iface)
    return {
        "plan_escapes": cmds.plan_escapes,
        "audit_escapes": cmds.audit_escapes,
        "complete_opens": cmds.complete_opens,
        "resolve_boxed_pins": cmds.resolve_boxed_pins,
        "apply_escape_template": cmds.apply_escape_template,
        "resolve_hotspot": cmds.resolve_hotspot,
        "triage_opens": cmds.triage_opens,
    }
