"""``return_vias``: a ground via next to every signal via that changes layers
(MCP_WISHLIST "Workflow speed" #5).

When a signal changes layers through a via, its return current changes reference plane
there; on a GND/GND stackup a ground via within about 1 mm carries it. For every via of the
selected nets whose net has copper on two or more layers at the via (tracks ending on it,
pads under it, the net's own zone fill), the tool looks for a ground via (or a plated
through-hole ground pad) within ``maxDistance``; where there is none it places one at the
nearest legal spot: rings around the signal via from the closest legal centre distance out to
``maxDistance``, each spot checked against every copper item around it with the region
checker's rules (net-class and ``.kicad_dru`` clearance, pads' own clearance, hole
clearance, hole-to-hole, board edge, via keepouts), never inside an SMD pad, and only where a
zone of the ground net covers the spot on some layer (otherwise the via would float). Vias
without such a spot are reported with the reason.

The vias are written unlocked; run refill_zones (or run_drc, which refills) afterwards so the
plane connects to them.
"""

from __future__ import annotations

import fnmatch
import logging
import math
import re
import time
from collections import defaultdict
from typing import Any, Callable, Dict, List, Optional, Sequence, Set, Tuple

from utils import copper_geometry as cg
from utils.summarize import resolve_limit

logger = logging.getLogger("kicad_interface")

GROUND_RE = re.compile(r"^(?:.*/)?(?:GND\w*|\w*GND|VSS\w*|EARTH|0V|CHASSIS)$", re.IGNORECASE)
RING_STEP = 0.05
ANGLES = 36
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


def _via_size(via: Any) -> float:
    import pcbnew

    try:
        return cg.mm(via.GetWidth(pcbnew.F_Cu))
    except TypeError:
        return cg.mm(via.GetWidth())


def ring_candidates(
    cx: float, cy: float, r_min: float, r_max: float, step: float = RING_STEP, angles: int = ANGLES
) -> List[Tuple[float, float, float]]:
    """Spots (x, y, distance) on rings around (cx, cy) from r_min to r_max, nearest first;
    each ring is rotated half a step against the previous one."""
    out: List[Tuple[float, float, float]] = []
    if r_max < r_min - 1e-9:
        return out
    k = 0
    r = max(r_min, 0.0)
    while r <= r_max + 1e-9:
        off = (k % 2) * math.pi / angles
        for i in range(angles):
            a = off + 2 * math.pi * i / angles
            out.append((cx + r * math.cos(a), cy + r * math.sin(a), r))
        k += 1
        r += step
    return out


def pick_ground_net(board: Any) -> Optional[str]:
    """The ground net: a ground-like name with a copper zone (largest outline area first), else
    a ground-like net with the most pads."""
    area: Dict[str, float] = defaultdict(float)
    for z in board.Zones():
        try:
            n = z.GetNetname() or ""
            if z.GetIsRuleArea() or not GROUND_RE.match(n):
                continue
            bb = z.GetBoundingBox()
            area[n] += cg.mm(bb.GetWidth()) * cg.mm(bb.GetHeight())
        except Exception:
            continue
    if area:
        return max(area, key=lambda n: area[n])
    pads: Dict[str, int] = defaultdict(int)
    for fp in board.GetFootprints():
        for p in fp.Pads():
            n = p.GetNetname() or ""
            if GROUND_RE.match(n):
                pads[n] += 1
    return max(pads, key=lambda n: pads[n]) if pads else None


def _zone_nets(board: Any) -> Set[str]:
    out = set()
    for z in board.Zones():
        try:
            if not z.GetIsRuleArea() and z.GetNetname():
                out.add(z.GetNetname())
        except Exception:
            continue
    return out


class ReturnViaCommands:
    def __init__(self, board_provider: Callable[[], Any]) -> None:
        self._board = board_provider

    @property
    def board(self) -> Any:
        return self._board()

    # ------------------------------------------------------------------ selection
    @staticmethod
    def _select_nets(
        board: Any,
        rules: cg.Rules,
        nets: Optional[Sequence[str]],
        classes: Optional[Sequence[str]],
        exclude: Set[str],
    ) -> Set[str]:
        names = {t.GetNetname() for t in board.GetTracks() if t.GetClass() == "PCB_VIA"}
        names.discard("")
        out = set()
        for n in names:
            if n in exclude:
                continue
            if nets and not any(n == p or fnmatch.fnmatchcase(n, p) for p in nets):
                continue
            if classes and not (set(rules.classes_of(n)) & set(classes)):
                continue
            out.add(n)
        return out

    @staticmethod
    def _layers_at(
        board: Any,
        via: Any,
        tracks: Sequence[Any],
        pads: Sequence[Any],
        zones: Sequence[Any],
        cu: Dict[int, str],
    ) -> List[str]:
        """Copper layers on which the via's net has copper at the via."""
        p = via.GetPosition()
        x, y = cg.mm(p.x), cg.mm(p.y)
        r = _via_size(via) / 2
        out = set()
        for t in tracks:
            try:
                lid = t.GetLayer()
                if lid not in cu:
                    continue
                a, b = t.GetStart(), t.GetEnd()
                d = cg.seg_point_dist(x, y, cg.mm(a.x), cg.mm(a.y), cg.mm(b.x), cg.mm(b.y))
                if d <= r + cg.mm(t.GetWidth()) / 2:
                    out.add(cu[lid])
            except Exception:
                continue
        for pad in pads:
            for lid, name in cu.items():
                try:
                    if pad.IsOnLayer(lid) and pad.HitTest(p):
                        out.add(name)
                except Exception:
                    continue
        for z in zones:
            for lid, name in cu.items():
                try:
                    if z.IsOnLayer(lid) and z.HitTestFilledArea(lid, p):
                        out.add(name)
                except Exception:
                    continue
        return sorted(out)

    # ------------------------------------------------------------------ the tool
    def return_vias(self, params: Dict[str, Any]) -> Dict[str, Any]:
        board = self.board
        if board is None:
            return _fail("No board is loaded", "Load or create a board first")
        t0 = time.time()
        try:
            nets = params.get("nets")
            classes = params.get("classes")
            for key, val in (("nets", nets), ("classes", classes)):
                if val is not None and (
                    not isinstance(val, list) or not all(isinstance(v, str) for v in val)
                ):
                    raise ValueError(f"{key} must be a list of names")
            max_d = float(params.get("maxDistance", 1.0))
            if not 0.1 <= max_d <= 10.0:
                raise ValueError("maxDistance must be between 0.1 and 10 mm")
            ground = params.get("groundNet")
            if ground is not None and (not isinstance(ground, str) or not ground):
                raise ValueError("groundNet must be a net name")
            dry = bool(params.get("dryRun", False))
            size_p, drill_p = params.get("viaSize"), params.get("viaDrill")
            for key, val in (("viaSize", size_p), ("viaDrill", drill_p)):
                if val is not None and (
                    isinstance(val, bool) or not isinstance(val, (int, float)) or val <= 0
                ):
                    raise ValueError(f"{key} must be a positive number (mm)")
        except (TypeError, ValueError) as exc:
            return _fail("Invalid return_vias request", str(exc))
        ground = ground or pick_ground_net(board)
        if not ground:
            return _fail("return_vias: no ground net found", "pass groundNet")
        netinfo = board.FindNet(ground)
        if netinfo is None:
            return _fail(f"return_vias: net {ground} not found")
        try:
            return self._run(board, params, ground, netinfo, nets, classes, max_d, dry, t0)
        except Exception as exc:
            logger.exception("return_vias failed")
            return _fail("return_vias failed", f"{type(exc).__name__}: {exc}")

    def _run(self, board, params, ground, netinfo, nets, classes, max_d, dry, t0):
        import pcbnew

        from commands.region_check import RegionModel

        try:
            path = board.GetFileName() or None
        except Exception:
            path = None
        rules = cg.Rules(board, path)
        cu = {lid: board.GetLayerName(lid) for lid in board.GetEnabledLayers().CuStack()}
        gzones = [z for z in board.Zones() if not z.GetIsRuleArea() and z.GetNetname() == ground]
        if not gzones:
            return _fail(
                f"return_vias: {ground} has no copper zone, so a via of it would connect to "
                "nothing; pour the ground plane first (or pass groundNet)"
            )
        exclude = _zone_nets(board) | {ground}
        selected = self._select_nets(board, rules, nets, classes, exclude)
        gr = rules.for_net(ground)
        size = float(params.get("viaSize") or gr["via_diameter"])
        drill = float(params.get("viaDrill") or gr["via_drill"])
        if size <= drill:
            return _fail("return_vias: viaSize must be larger than viaDrill")
        tracks_by_net: Dict[str, List[Any]] = defaultdict(list)
        sig_vias: List[Any] = []
        ground_pts: List[Tuple[float, float]] = []
        for t in board.GetTracks():
            n = t.GetNetname() or ""
            if t.GetClass() == "PCB_VIA":
                if n == ground:
                    p = t.GetPosition()
                    ground_pts.append((cg.mm(p.x), cg.mm(p.y)))
                elif n in selected:
                    sig_vias.append(t)
            elif n in selected:
                tracks_by_net[n].append(t)
        pads_by_net: Dict[str, List[Any]] = defaultdict(list)
        for fp in board.GetFootprints():
            for p in fp.Pads():
                n = p.GetNetname() or ""
                if n in selected:
                    pads_by_net[n].append(p)
                elif n == ground and p.GetAttribute() == pcbnew.PAD_ATTRIB_PTH:
                    q = p.GetPosition()
                    ground_pts.append((cg.mm(q.x), cg.mm(q.y)))
        zones_by_net: Dict[str, List[Any]] = defaultdict(list)
        for z in board.Zones():
            if not z.GetIsRuleArea() and z.GetNetname() in selected:
                zones_by_net[z.GetNetname()].append(z)
        changing = []
        for v in sig_vias:
            n = v.GetNetname()
            layers = self._layers_at(
                board, v, tracks_by_net[n], pads_by_net[n], zones_by_net[n], cu
            )
            if len(layers) >= 2:
                changing.append((v, layers))
        served = 0
        todo = []
        for v, layers in changing:
            p = v.GetPosition()
            x, y = cg.mm(p.x), cg.mm(p.y)
            if any(math.hypot(gx - x, gy - y) <= max_d + 1e-9 for gx, gy in ground_pts):
                served += 1
            else:
                todo.append((v, layers, x, y))
        placed: List[Dict[str, Any]] = []
        no_room: List[Dict[str, Any]] = []
        if todo:
            xs = [x for _, _, x, _ in todo]
            ys = [y for _, _, _, y in todo]
            window = (
                min(xs) - max_d - 3,
                min(ys) - max_d - 3,
                max(xs) + max_d + 3,
                max(ys) + max_d + 3,
            )
            rm = RegionModel(board, window, path, rules)
            outlines = cg.board_outlines(board, pcbnew)
            checker = _SpotChecker(rm, ground, size, drill, gzones, outlines)
            for v, layers, x, y in todo:
                # a ground via placed for an earlier signal via may serve this one too
                if any(math.hypot(p["at"][0] - x, p["at"][1] - y) <= max_d for p in placed):
                    served += 1
                    continue
                net = v.GetNetname()
                r_sig = _via_size(v) / 2
                r_min = r_sig + size / 2 + rules.clearance(net, ground)
                spot = None
                reasons: Dict[str, int] = defaultdict(int)
                checker.prepare(x, y, max_d)
                for sx, sy, d in ring_candidates(x, y, r_min, max_d):
                    why = checker.why_not(sx, sy)
                    if why is None:
                        spot = (sx, sy, d)
                        break
                    reasons[why] += 1
                row = {"uuid": _uuid(v), "net": net, "at": [round(x, 3), round(y, 3)]}
                if spot is None:
                    row["layers"] = layers
                    if r_min > max_d:
                        row["reason"] = (
                            f"maxDistance {max_d:g} mm is less than the closest legal centre "
                            f"distance {r_min:.3f} mm"
                        )
                    else:
                        top = sorted(reasons.items(), key=lambda kv: -kv[1])[:2]
                        row["reason"] = "no legal spot: " + ", ".join(f"{k} ({n})" for k, n in top)
                    no_room.append(row)
                    continue
                sx, sy, d = spot
                checker.add(sx, sy)
                row.update(
                    {"at": [round(sx, 4), round(sy, 4)], "for": _uuid(v), "distanceMm": round(d, 3)}
                )
                row.pop("uuid")
                placed.append(row)
        written: List[str] = []
        if placed and not dry:
            mm = pcbnew.FromMM
            added = []
            try:
                for row in placed:
                    via = pcbnew.PCB_VIA(board)
                    via.SetPosition(pcbnew.VECTOR2I(mm(row["at"][0]), mm(row["at"][1])))
                    try:
                        via.SetWidth(mm(size))
                    except TypeError:
                        via.SetWidth(pcbnew.F_Cu, mm(size))
                    via.SetDrill(mm(drill))
                    via.SetNet(netinfo)
                    board.Add(via)
                    added.append(via)
                    row["uuid"] = _uuid(via)
                    written.append(row["uuid"])
            except Exception:
                from utils.board_items import delete_board_item

                for item in added:
                    try:
                        delete_board_item(board, item)
                    except Exception:
                        pass
                raise
        limit = resolve_limit(params, default=10)
        out: Dict[str, Any] = {
            "success": True,
            "groundNet": ground,
            "maxDistanceMm": max_d,
            "via": {"size": size, "drill": drill},
            "nets": len(selected),
            "signalVias": len(sig_vias),
            "layerChanging": len(changing),
            "alreadyServed": served,
            "placed": len(placed),
            "noRoom": len(no_room),
            "placedVias": placed if limit is None else placed[:limit],
            "withoutRoom": no_room if limit is None else no_room[:limit],
            "seconds": round(time.time() - t0, 2),
        }
        if limit is not None and len(placed) > limit:
            out["placedViasOmitted"] = len(placed) - limit
        if limit is not None and len(no_room) > limit:
            out["withoutRoomOmitted"] = len(no_room) - limit
        verb = "would place" if dry else "placed"
        out["message"] = (
            f"{len(changing)} layer-changing via(s) on {len(selected)} net(s): {served} already "
            f"have a {ground} via within {max_d:g} mm, {verb} {len(placed)}, {len(no_room)} "
            "without room"
        )
        if dry:
            out["dryRun"] = True
        elif written:
            out["message"] += "; refill the zones (refill_zones) so the plane connects to them"
        if dry or not written:
            out["_skipAutoSave"] = True
        return out


class _SpotChecker:
    """Is a ground via of ``size``/``drill`` legal at (x, y)? Against the region model's
    copper (incl. vias placed in this run), drills, keepouts and the board edge."""

    def __init__(self, rm: Any, ground: str, size: float, drill: float, zones, outlines):
        self.rm = rm
        self.ground = ground
        self.r = size / 2
        self.dr = drill / 2
        self.zones = zones
        self.outlines = outlines
        self.cu = list(rm.cu.values())
        rules = rm.rules
        self.hole_clr = float(rules.hole_clearance or 0.0)
        self.h2h = float(getattr(rules, "hole_to_hole", 0.0) or 0.0)
        self.edge = float(rules.edge_clearance or 0.0)
        self.reach = max(rm.max_need(), self.h2h) + self.r + 0.6

    def add(self, x: float, y: float) -> None:
        s = cg.Shape(
            "circle", (x, y, self.r), self.cu, self.ground, "via", meta={"drill": 2 * self.dr}
        )
        self.rm.index.add(s)
        self.rm.drill_index.add(
            cg.Shape("circle", (x, y, self.dr), self.cu, self.ground, "drill", meta={"of": "via"})
        )

    def prepare(self, x: float, y: float, radius: float) -> None:
        """Collect the obstacles around a signal via once for all of its candidate spots."""
        m = radius + self.reach
        q = (x - m, y - m, x + m, y + m)
        self._local = (
            self.rm.edge_index.query(*q),
            self.rm.index.query(*q),
            self.rm.drill_index.query(*q),
        )

    def _in_plane(self, x: float, y: float) -> bool:
        import pcbnew

        pt = pcbnew.VECTOR2I(pcbnew.FromMM(x), pcbnew.FromMM(y))
        for z in self.zones:
            try:
                if z.HitTestFilledArea(z.GetFirstLayer(), pt):
                    return True
            except Exception:
                pass
            try:
                ol = z.Outline()
                try:
                    if ol.Contains(pt, -1, 0, True):
                        return True
                except TypeError:
                    if ol.Contains(pt):
                        return True
            except Exception:
                continue
        return False

    def why_not(self, x: float, y: float) -> Optional[str]:
        rm, r, dr = self.rm, self.r, self.dr
        if self.outlines and not cg.inside_board(x, y, self.outlines):
            return "outside the board"
        q = (x - self.reach, y - self.reach, x + self.reach, y + self.reach)
        local = getattr(self, "_local", None)
        edges, shapes, drills = (
            local
            if local is not None
            else (
                rm.edge_index.query(*q),
                rm.index.query(*q),
                rm.drill_index.query(*q),
            )
        )

        def near(sh: cg.Shape) -> bool:
            b = sh.bbox
            return not (b[2] < q[0] or b[0] > q[2] or b[3] < q[1] or b[1] > q[3])

        for e in edges:
            if near(e) and e.distance(x, y) - r < self.edge - TOL:
                return "board edge"
        for o in shapes:
            if not near(o):
                continue
            d = o.distance(x, y)
            if o.role == "keepout":
                if o.meta.get("noVias") and d < r:
                    return "via keepout"
                continue
            if o.role == "hole":
                if d - r < self.hole_clr - TOL or d - dr < self.h2h - TOL:
                    return "hole"
                continue
            if o.net == self.ground and o.net:
                if o.role == "pad" and not o.meta.get("pth") and d < r - TOL:
                    return "in an SMD pad"
                continue
            if d - r < rm.need(self.ground, "via", o, None) - TOL:
                return f"clearance to {o.role}" + (f" {o.ref}" if o.ref else "")
            if d - dr < self.hole_clr - TOL:
                return "hole clearance"
        for dshape in drills:
            if not near(dshape):
                continue
            d = math.hypot(dshape.geom[0] - x, dshape.geom[1] - y) - dshape.geom[2]
            if d - dr < self.h2h - TOL:
                return "hole to hole"
            if dshape.net != self.ground and d - r < self.hole_clr - TOL:
                return "hole clearance"
        if not self._in_plane(x, y):
            return f"no {self.ground} zone here"
        return None


def return_via_routes(board_provider: Callable[[], Any]) -> Dict[str, Callable]:
    cmds = ReturnViaCommands(board_provider)
    return {"return_vias": cmds.return_vias}


__all__ = ["ReturnViaCommands", "pick_ground_net", "ring_candidates", "return_via_routes"]
