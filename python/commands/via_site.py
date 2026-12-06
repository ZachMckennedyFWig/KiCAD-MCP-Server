"""find_via_site: ranked spots for one via of a net near a point (wishlist #13).

Read-only. The search looks at a grid of candidate centres inside ``radius`` of ``near``
and keeps the ones where a via of the net's size (raised to the board minimum) clears every
other net, holes, the board edge and no-via rule areas. ``connectTo: {layer}`` keeps only
spots where the via lands in the net's copper on that layer (a filled zone, or a track,
pad or via of the net). ``avoidSmdPads`` (default true) rejects spots on the net's own SMD
pads (via-in-pad). When ``near`` is a pad, each site says whether a straight stub from the
pad on its layer is clear (``stubClear``); clear stubs rank first, then distance.

Speed: shapes are pre-filtered to the search window by their bounding boxes before the
per-candidate checks, so a dense board costs about as much as a sparse one.
"""

import logging
import math
import time
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from commands.astar_support import layer_aliases, zone_rings
from utils import copper_geometry as cg

logger = logging.getLogger("kicad_interface")

MAX_CANDIDATES = 20000


def _fail(message: str, details: str = "") -> Dict[str, Any]:
    return {"success": False, "message": message, "errorDetails": details or message}


def _in_rings(x: float, y: float, rings: Sequence[Sequence[Tuple[float, float]]]) -> bool:
    inside = False
    for ring in rings:
        if len(ring) >= 3 and cg.point_in_polygon(x, y, ring):
            inside = not inside
    return inside


def _ring_margin(x: float, y: float, rings: Sequence[Sequence[Tuple[float, float]]]) -> float:
    return min((cg.poly_point_dist(x, y, r) for r in rings if len(r) >= 2), default=0.0)


class ViaSiteCommands:
    def __init__(self, board: Any = None, board_provider: Optional[Callable[[], Any]] = None):
        self._board = board
        self._provider = board_provider

    @property
    def board(self) -> Any:
        return self._provider() if self._provider is not None else self._board

    def find_via_site(self, params: Dict[str, Any]) -> Dict[str, Any]:
        if self.board is None:
            return _fail("No board is loaded", "Open or create a board first")
        try:
            return self._find(params)
        except ValueError as e:
            return _fail("find_via_site: bad parameters", str(e))
        except Exception as e:
            logger.exception("find_via_site failed")
            return _fail("find_via_site failed", str(e))

    def _find(self, params: Dict[str, Any]) -> Dict[str, Any]:
        import pcbnew

        t0 = time.time()
        board = self.board
        if not isinstance(params.get("near"), dict):
            raise ValueError("near must be {x, y} or {ref, pad}")
        ep = cg.parse_point(params["near"], board)
        pad = ep.get("pad") if ep["kind"] == "pad" else None
        net = params.get("net") or (pad.GetNetname() if pad is not None else None)
        if not net:
            raise ValueError("net is required when near is a point")
        if board.FindNet(net) is None:
            raise ValueError(f"net '{net}' not found")
        if pad is not None:
            pos = pad.GetPosition()
            nx, ny = cg.mm(pos.x), cg.mm(pos.y)
        else:
            nx, ny = float(ep["x"]), float(ep["y"])
        radius = float(params.get("radius", 2.0))
        if not 0 < radius <= 10:
            raise ValueError("radius must be in (0, 10] mm")
        step = float(params.get("step", 0.1))
        if step < 0.02:
            raise ValueError("step must be at least 0.02 mm")
        limit = int(params.get("limit", 5))
        if limit < 1:
            raise ValueError("limit must be at least 1")
        avoid_smd = params.get("avoidSmdPads", True) is not False

        shapes, cu_names = cg.collect_copper(board, pcbnew)
        aliases = layer_aliases(cu_names, pcbnew)
        cu_ids = {name: lid for lid, name in cu_names.items()}
        cu = list(cu_names.values())
        conn = params.get("connectTo")
        conn_layer = None
        if conn is not None:
            if not isinstance(conn, dict) or not conn.get("layer"):
                raise ValueError("connectTo must be {layer}")
            conn_layer = aliases.get(conn["layer"]) or aliases.get(str(conn["layer"]).lower())
            if conn_layer is None:
                raise ValueError(f"connectTo.layer '{conn['layer']}' is not a copper layer")

        rules = cg.Rules(board)
        nr = rules.for_net(net)
        via_p = params.get("via") or {}
        size = float(via_p.get("size") or nr["via_diameter"])
        drill = float(via_p.get("drill") or nr["via_drill"])
        if size <= drill:
            raise ValueError("via size must exceed its drill")
        notes: List[str] = []
        size, drill, note = cg.clamp_via(rules, size, drill)
        if note:
            notes.append(note)
        vr = size / 2

        # bounding-box pre-filter: only shapes that can reach a candidate matter
        reach = radius + vr + 2.5
        wx0, wy0, wx1, wy1 = nx - reach, ny - reach, nx + reach, ny + reach

        def near_box(s: cg.Shape) -> bool:
            b = s.bbox
            return not (b[2] < wx0 or b[0] > wx1 or b[3] < wy0 or b[1] > wy1)

        local = [s for s in shapes if near_box(s)]
        local += [s for s in cg.keepout_shapes(board, pcbnew, cu_names) if near_box(s)]
        index = cg.SpatialIndex(local, cell=1.0)
        max_clr = max(
            [rules.clearance(net, n2) for n2 in {s.net for s in local}]
            + [rules.edge_clearance, rules.hole_clearance, rules.hole_to_hole, 0.0]
        )
        outlines = cg.board_outlines(board, pcbnew)
        edges = cg.SpatialIndex([e for e in cg.outline_edges(outlines) if near_box(e)])

        rings: List[List[Tuple[float, float]]] = []
        if conn_layer is not None:
            rings, zn = zone_rings(board, pcbnew, net, cu_ids[conn_layer])
            notes += zn
        pad_layer = None
        pad_label = ep.get("label")
        if pad is not None:
            on = [name for lid, name in cu_names.items() if pad.IsOnLayer(lid)]
            pad_layer = "F.Cu" if "F.Cu" in on else (on[0] if on else None)
        hw = float(nr.get("track_width") or 0.25) / 2

        def hole_xy(s: cg.Shape) -> Tuple[float, float]:
            at = s.meta.get("at")
            if at:
                return at
            return (s.bbox[0] + s.bbox[2]) / 2, (s.bbox[1] + s.bbox[3]) / 2

        def check(x: float, y: float) -> Optional[str]:
            if not cg.inside_board(x, y, outlines):
                return "outside board"
            for e in edges.query(x - 2, y - 2, x + 2, y + 2):
                if e.distance(x, y) - vr < rules.edge_clearance - 1e-6:
                    return "board edge"
            q = vr + max_clr + 0.5
            for s in index.query(x - q, y - q, x + q, y + q):
                if s.role == "keepout":
                    if s.meta.get("noVias") and s.distance(x, y) < vr:
                        return "rule area"
                    continue
                if not s.layers:
                    continue
                d = s.distance(x, y)
                if s.role == "hole":
                    if d - drill / 2 < rules.hole_to_hole - 1e-6 or d - vr < rules.hole_clearance:
                        return "hole"
                    continue
                other_drill = s.meta.get("drill")
                if other_drill and s.role in ("via", "pad") and s.meta.get("pth", s.role == "via"):
                    hx, hy = hole_xy(s)
                    if (
                        math.hypot(hx - x, hy - y)
                        < drill / 2 + other_drill / 2 + rules.hole_to_hole
                    ):
                        return "hole-to-hole"
                if s.net == net:
                    if avoid_smd and s.role == "pad" and not s.meta.get("pth") and d < vr:
                        return "own SMD pad"
                    continue
                if d - vr < rules.clearance(net, s.net) - 1e-6:
                    return "clearance"
                if other_drill is None and d - drill / 2 < rules.hole_clearance - 1e-6:
                    return "hole clearance"
            return None

        def lands(x: float, y: float) -> Tuple[bool, Optional[float]]:
            if conn_layer is None:
                return True, None
            if rings and _in_rings(x, y, rings):
                return True, round(_ring_margin(x, y, rings), 3)
            for s in index.query(x - vr, y - vr, x + vr, y + vr):
                if s.net == net and conn_layer in s.layers and s.role in ("pad", "track", "via"):
                    if s.distance(x, y) <= 0 or s.distance(x, y) < vr * 0.5:
                        return True, None
            return False, None

        def stub_clear(x: float, y: float) -> bool:
            if pad_layer is None:
                return False
            a, b = (nx, ny), (x, y)
            x0, y0 = min(nx, x) - 1.5, min(ny, y) - 1.5
            x1, y1 = max(nx, x) + 1.5, max(ny, y) + 1.5
            for s in index.query(x0, y0, x1, y1):
                if pad_layer not in s.layers:
                    continue
                if s.role == "keepout":
                    if s.meta.get("noTracks") and s.segment_distance(a, b) < hw:
                        return False
                    continue
                if s.net == net and s.role != "hole":
                    continue
                need = rules.hole_clearance if s.role == "hole" else rules.clearance(net, s.net)
                if s.segment_distance(a, b) - hw < need - 1e-6:
                    return False
            return True

        n = int(math.ceil(radius / step))
        while (2 * n + 1) ** 2 > MAX_CANDIDATES:
            step *= 1.25
            n = int(math.ceil(radius / step))
        if abs(step - float(params.get("step", 0.1))) > 1e-9:
            notes.append(
                f"step raised to {step:.3f} mm to keep the search under "
                f"{MAX_CANDIDATES} candidates"
            )
        rejected: Dict[str, int] = {}
        found: List[Dict[str, Any]] = []
        checked = 0
        for i in range(-n, n + 1):
            for j in range(-n, n + 1):
                x, y = nx + i * step, ny + j * step
                dist = math.hypot(x - nx, y - ny)
                if dist > radius + 1e-9:
                    continue
                checked += 1
                margin: Optional[float] = None
                why = check(x, y)
                if why is None:
                    ok, margin = lands(x, y)
                    if not ok:
                        why = f"not on {net} copper of {conn_layer}"
                if why is not None:
                    rejected[why] = rejected.get(why, 0) + 1
                    continue
                site: Dict[str, Any] = {
                    "x": round(x, 4),
                    "y": round(y, 4),
                    "distMm": round(dist, 3),
                }
                if margin is not None:
                    site["fillMarginMm"] = margin
                found.append(site)

        if pad is not None:
            for site in found:
                site["stubClear"] = stub_clear(site["x"], site["y"])
        found.sort(key=lambda s: (not s.get("stubClear", True), s["distMm"]))
        # spread the answers: no two sites closer than one via diameter
        sites: List[Dict[str, Any]] = []
        for s in found:
            if all(math.hypot(s["x"] - o["x"], s["y"] - o["y"]) >= size for o in sites):
                sites.append(s)
            if len(sites) >= limit:
                break
        secs = round(time.time() - t0, 3)
        where = pad_label or f"({nx:g}, {ny:g})"
        if sites:
            best = sites[0]
            msg = (
                f"{len(sites)} via site(s) for {net} near {where}; best ({best['x']:g}, "
                f"{best['y']:g}) {best['distMm']:g} mm away"
            )
        else:
            top = sorted(rejected.items(), key=lambda kv: -kv[1])[:3]
            msg = f"No via site for {net} within {radius:g} mm of {where}" + (
                f" (mostly: {', '.join(k for k, _ in top)})" if top else ""
            )
        out: Dict[str, Any] = {
            "success": bool(sites),
            "message": msg,
            "net": net,
            "near": {"x": round(nx, 4), "y": round(ny, 4), **({"pad": pad_label} if pad else {})},
            "via": {"size": size, "drill": drill},
            "sites": sites,
            "checked": checked,
            "rejected": rejected,
            "seconds": secs,
        }
        if conn_layer:
            out["connectTo"] = {"layer": conn_layer, "zone": bool(rings)}
        if notes:
            out["notes"] = notes
        if not sites:
            out["errorDetails"] = msg
        return out
