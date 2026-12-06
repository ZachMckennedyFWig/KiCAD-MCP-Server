"""Power finishing: ``check_current``, ``add_parallel_vias``, ``power_corridors`` and
``power_finish`` (MCP_UPGRADE_SPEC 3.3; MCP_ISSUES #62, #75; MCP_WISHLIST "v2 audit").

Ports of the BC_Player_v2 prototypes ``tools/current_check.py`` (bottleneck mode),
``parallel_vias.py``, ``power_corridors.py``, ``export_power_copper.py`` and the lab's
``e19_corridors.py``. The geometry lives in ``commands/power_paths.py`` (shapely, no pcbnew);
this module reads the board, resolves the current paths, writes vias / stubs / zones and runs
the keep rule.

**Current paths** ``{net, from, to, amps}`` come from, in order:

1. the ``paths`` parameter;
2. a project file ``power_paths.yaml`` / ``.yml`` / ``.json`` next to the board (or
   ``pathsFile``; format in :func:`commands.power_paths.load_power_paths`);
3. inference, per board: on every net (or the ``nets`` given) each part with ``power_out``
   pins feeds each other part with ``power_in`` pins on the net. Pin types come from the pads
   (a board updated from the schematic carries them) or from the project's schematic. A net
   given in ``nets`` without a ``power_out`` pin is fed from its connector (J/P/CN/USB) or
   inductor/ferrite (L/FB) pads. Amps: ``amps`` (a number, or ``{net: A}``), else
   ``defaultAmps`` (1 A).

**Zone fills must be current**: the read-only tools refill the zones of the checked nets in
memory before measuring and put the old fills back afterwards (``refill: false`` uses the fills
as they are); ``power_corridors`` and ``power_finish`` refill every zone and keep the fills.

**Corridors** are zones named ``PWR_<net>_<layer>_<i>``. Every rip-and-reroute tool must remove
the corridors in its window first (spec A9: stale corridor pours made every router fail there):
:func:`suspend_corridors` deletes those touching a window and returns what it removed,
:func:`rebuild_corridors` rebuilds them from the new routes.

**Keep rule** (``power_finish``, a quality step): measured on a staged copy of the in-memory
board with kicad-cli DRC (zones refilled) through the shared ``utils/keep_rule.py``: kept only
if neither the real opens nor the DRC errors rose. A board that cannot be measured is put back.
"""

from __future__ import annotations

import logging
import math
import os
import re
import time
from collections import defaultdict
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Set, Tuple

from utils.board_items import delete_board_item, detach_board_item
from utils.rect_params import SPELLINGS, rect_from_mapping
from utils.standards_profile import net_matches_any
from utils.summarize import resolve_limit

from utils import copper_geometry as cg

try:  # shapely is a server requirement; without it these four tools explain and refuse
    from commands import power_paths as pp
    from shapely.geometry import LineString, Point, Polygon, box
    from shapely.ops import unary_union

    _SHAPELY_ERROR: Optional[str] = None
except ImportError as _exc:  # pragma: no cover - depends on the environment
    _SHAPELY_ERROR = f"the power finishing tools need shapely (pip install shapely): {_exc}"

logger = logging.getLogger("kicad_interface")

CORRIDOR_PREFIX = "PWR_"
CORRIDOR_NAME_RE = re.compile(r"^PWR_(?P<net>.+)_(?P<layer>[A-Za-z0-9.]+Cu)_(?P<i>\d+)$")
CORRIDOR_MIN_WIDTH_MM = 0.2
DEFAULT_AMPS = 1.0
DEFAULT_SEARCH_MM = 1.6
GROUND_RE = re.compile(r"^(?:.*/)?(?:GND\w*|\w*GND|VSS\w*|EARTH|0V|CHASSIS)$", re.IGNORECASE)
SOURCE_FALLBACK_RE = re.compile(r"^(?:J|P|CN|USB|L|FB)\d", re.IGNORECASE)
DRC_TIMEOUT_S = 900


def _fail(message: str, details: Any = None) -> Dict[str, Any]:
    out: Dict[str, Any] = {"success": False, "message": message}
    if details is not None:
        out["errorDetails"] = details
    return out


def _r(v: float, nd: int = 3) -> float:
    return round(float(v), nd)


# ============================================================================ board reading


def _cu_names(board: Any) -> Dict[int, str]:
    return {lid: board.GetLayerName(lid) for lid in board.GetEnabledLayers().CuStack()}


def _poly_set_polygons(poly_set: Any) -> List[Polygon]:
    out = []
    for i in range(poly_set.OutlineCount()):
        ol = poly_set.Outline(i)
        shell = [(cg.mm(ol.CPoint(k).x), cg.mm(ol.CPoint(k).y)) for k in range(ol.PointCount())]
        if len(shell) < 3:
            continue
        holes = []
        for h in range(poly_set.HoleCount(i)):
            hc = poly_set.Hole(i, h)
            ring = [(cg.mm(hc.CPoint(k).x), cg.mm(hc.CPoint(k).y)) for k in range(hc.PointCount())]
            if len(ring) >= 3:
                holes.append(ring)
        poly = Polygon(shell, holes)
        if not poly.is_valid:
            poly = poly.buffer(0)
        out += pp.polygons_of(poly)
    return out


def _shape_geom(s: cg.Shape) -> Any:
    g = s.geom
    if s.kind == "circle":
        return Point(g[0], g[1]).buffer(g[2], 16)
    if s.kind == "rect":
        return box(g[0], g[1], g[2], g[3])
    if s.kind == "capsule":
        return pp.capsule((g[0], g[1]), (g[2], g[3]), g[4])
    if s.kind == "poly":
        poly = Polygon(g[0])
        return poly if poly.is_valid else poly.buffer(0)
    return None


def _via_diameter(via: Any) -> float:
    import pcbnew

    try:
        return cg.mm(via.GetWidth(pcbnew.F_Cu))
    except TypeError:
        return cg.mm(via.GetWidth())


def _pin_roles(board: Any) -> Dict[str, Dict[str, Dict[str, str]]]:
    try:
        from commands.schematic_pin_roles import load_pin_roles, root_schematic_for

        root = root_schematic_for(str(board.GetFileName() or ""))
        return load_pin_roles(root) if root is not None else {}
    except Exception:
        logger.debug("power paths: schematic pin roles unavailable", exc_info=True)
        return {}


def read_net_copper(board: Any, nets: Iterable[str]) -> Dict[str, pp.NetCopper]:
    """:class:`power_paths.NetCopper` of each net: zone fills, tracks, pads, vias (mm)."""
    import pcbnew

    wanted = set(nets)
    cu_names = _cu_names(board)
    layers = list(cu_names.values())
    out = {n: pp.NetCopper(n, layers) for n in wanted}
    for z in board.Zones():
        try:
            if z.GetIsRuleArea() or z.GetNetname() not in wanted:
                continue
        except Exception:
            continue
        nc = out[z.GetNetname()]
        for lid in z.GetLayerSet().CuStack():
            name = cu_names.get(lid)
            if name is None:
                continue
            try:
                polys = _poly_set_polygons(z.GetFilledPolysList(lid))
            except Exception:
                continue
            if polys:
                nc.zones.setdefault(name, []).extend(polys)
    for t in board.GetTracks():
        net = t.GetNetname()
        if net not in wanted:
            continue
        nc = out[net]
        if t.GetClass() == "PCB_VIA":
            p = t.GetPosition()
            nc.vias.append(
                pp.ViaInfo(
                    cg.mm(p.x),
                    cg.mm(p.y),
                    _via_diameter(t),
                    cg.mm(t.GetDrillValue()),
                    [name for lid, name in cu_names.items() if t.IsOnLayer(lid)] or layers,
                    t.m_Uuid.AsString(),
                )
            )
            continue
        uid = t.m_Uuid.AsString()
        for s in cg.track_shapes(board, t, pcbnew, cu_names):
            ax, ay, bx, by, r = s.geom
            nc.tracks.append(pp.TrackInfo(next(iter(s.layers)), (ax, ay), (bx, by), 2 * r, uid))
    roles: Optional[Dict[str, Dict[str, Dict[str, str]]]] = None
    for fp in board.GetFootprints():
        ref = fp.GetReference()
        for pad in fp.Pads():
            net = pad.GetNetname()
            if net not in wanted:
                continue
            geoms: Dict[str, Any] = {}
            pth, drill = False, 0.0
            for s in cg.pad_shapes(board, pad, pcbnew, cu_names):
                if s.role != "pad":
                    continue
                g = _shape_geom(s)
                if g is None or g.is_empty:
                    continue
                for L in s.layers:
                    geoms[L] = g
                pth = pth or bool(s.meta.get("pth"))
                drill = max(drill, float(s.meta.get("drill") or 0.0))
            if not geoms:
                continue
            pin_type = ""
            try:
                pin_type = str(pad.GetPinType() or "")
            except Exception:
                pass
            if not pin_type:
                if roles is None:
                    roles = _pin_roles(board)
                pin_type = ((roles.get(ref) or {}).get(str(pad.GetNumber())) or {}).get("type", "")
            pos = pad.GetPosition()
            out[net].pads.append(
                pp.PadInfo(
                    ref,
                    str(pad.GetNumber()),
                    geoms,
                    pth,
                    drill,
                    (cg.mm(pos.x), cg.mm(pos.y)),
                    pin_type,
                )
            )
    return out


def _pad_types(board: Any) -> Dict[str, List[Tuple[str, str, str]]]:
    """``{net: [(ref, pad number, pin type)]}`` for every pad on a named net."""
    roles: Optional[Dict[str, Dict[str, Dict[str, str]]]] = None
    out: Dict[str, List[Tuple[str, str, str]]] = defaultdict(list)
    for fp in board.GetFootprints():
        ref = fp.GetReference()
        for pad in fp.Pads():
            net = pad.GetNetname()
            if not net:
                continue
            num = str(pad.GetNumber())
            pin_type = ""
            try:
                pin_type = str(pad.GetPinType() or "")
            except Exception:
                pass
            if not pin_type:
                if roles is None:
                    roles = _pin_roles(board)
                pin_type = ((roles.get(ref) or {}).get(num) or {}).get("type", "")
            out[net].append((ref, num, pin_type))
    return out


# ============================================================================ path resolution


def _amps_for(net: str, amps: Any, default_amps: float) -> float:
    if isinstance(amps, (int, float)) and not isinstance(amps, bool):
        return float(amps)
    if isinstance(amps, dict):
        for k, v in amps.items():
            if net_matches_any(net, [str(k)]):
                return float(v)
    return default_amps


def _natural(ref: str) -> Tuple[str, int]:
    m = re.match(r"^([A-Za-z_]+)(\d+)", ref)
    return (m.group(1), int(m.group(2))) if m else (ref, 0)


def infer_paths(
    board: Any,
    nets: Optional[Sequence[str]],
    amps: Any = None,
    default_amps: float = DEFAULT_AMPS,
) -> Tuple[List[Dict[str, Any]], Dict[str, str]]:
    """Paths per board: each part's ``power_out`` pins -> every other part's ``power_in`` pins
    on the same net. Returns (paths, {net: why no path was inferred})."""
    by_net = _pad_types(board)
    explicit = list(nets or [])
    paths: List[Dict[str, Any]] = []
    skipped: Dict[str, str] = {}
    for net in sorted(by_net):
        if explicit and not net_matches_any(net, explicit):
            continue
        if not explicit and GROUND_RE.match(net):
            continue
        pads = by_net[net]
        refs = {r for r, _, _ in pads}
        if len(refs) < 2:
            if explicit:
                skipped[net] = "the net reaches one part only"
            continue
        sources: Dict[str, List[str]] = defaultdict(list)
        sinks: Dict[str, List[str]] = defaultdict(list)
        for ref, num, typ in pads:
            if typ == "power_out":
                sources[ref].append(f"{ref}.{num}")
        if not sources and explicit:
            for ref, num, _ in pads:
                if SOURCE_FALLBACK_RE.match(ref):
                    sources[ref].append(f"{ref}.{num}")
        if not sources:
            if explicit:
                skipped[net] = "no power_out pin (nor a connector / inductor pad) on the net"
            continue
        for ref, num, typ in pads:
            if typ == "power_in" and ref not in sources:
                sinks[ref].append(f"{ref}.{num}")
        if not sinks:
            if explicit:
                skipped[net] = "no power_in pin of another part on the net"
            continue
        a = _amps_for(net, amps, default_amps)
        for s in sorted(sources, key=_natural):
            for t in sorted(sinks, key=_natural):
                paths.append(
                    {
                        "net": net,
                        "from": sources[s],
                        "to": sinks[t],
                        "amps": a,
                        "source": "inferred",
                    }
                )
    return paths, skipped


def _pad_net(board: Any, label: str) -> Optional[str]:
    ref, _, num = label.partition(".")
    fp = board.FindFootprintByReference(ref)
    if fp is None:
        return None
    for pad in fp.Pads():
        if not num or str(pad.GetNumber()) == num:
            if pad.GetNetname():
                return str(pad.GetNetname())
    return None


def resolve_paths(board: Any, params: Dict[str, Any]) -> Dict[str, Any]:
    """``{"paths": [normalized], "source": "params"|"<file>"|"inferred", "skipped"?: {...}}``."""
    nets = params.get("nets")
    if isinstance(nets, str):
        nets = [nets]
    default_amps = params.get("defaultAmps", DEFAULT_AMPS)
    amps = params.get("amps")
    raw: List[Any] = []
    source = ""
    file_defaults: Dict[str, Any] = {}
    if params.get("paths"):
        raw, source = list(params["paths"]), "params"
    else:
        path = params.get("pathsFile")
        if not path:
            board_file = str(board.GetFileName() or "")
            path = pp.find_power_paths_file(os.path.dirname(board_file)) if board_file else None
        elif not os.path.isfile(str(path)):
            raise pp.PathSpecError(f"pathsFile {path} does not exist")
        if path:
            data = pp.load_power_paths(str(path))
            raw = list(data["paths"])
            file_defaults = data.get("defaults") or {}
            source = os.path.basename(str(path))
    out: List[Dict[str, Any]] = []
    skipped: Dict[str, str] = {}
    if raw:
        dflt = file_defaults.get("amps", default_amps)
        for item in raw:
            spec = pp.normalize_path(item, dflt if not isinstance(amps, (int, float)) else amps)
            if spec["net"] is None:
                spec["net"] = _pad_net(board, spec["from"][0])
                if spec["net"] is None:
                    raise pp.PathSpecError(f"cannot tell the net of {spec['from'][0]}; give net")
            if nets and not net_matches_any(spec["net"], list(nets)):
                continue
            spec["source"] = source
            out.append(spec)
    else:
        source = "inferred"
        inferred, skipped = infer_paths(board, nets, amps, float(default_amps))
        out = [pp.normalize_path(p) | {"source": "inferred"} for p in inferred]
    res: Dict[str, Any] = {"paths": out, "source": source}
    if skipped:
        res["skipped"] = skipped
    if file_defaults:
        res["defaults"] = file_defaults
    return res


def _check_options(
    params: Dict[str, Any], defaults: Optional[Dict[str, Any]] = None
) -> pp.CheckOptions:
    d = defaults or {}
    oz = params.get("copperOz") or d.get("copperOz") or {}
    if isinstance(oz, (int, float)):
        oz = {"outer": oz, "inner": oz}
    return pp.CheckOptions(
        delta_t=float(params.get("deltaT", d.get("deltaT", pp.DEFAULT_DELTA_T))),
        oz_outer=float(oz.get("outer", pp.DEFAULT_OZ["outer"])),
        oz_inner=float(oz.get("inner", pp.DEFAULT_OZ["inner"])),
        spread=float(params.get("spreadMm", d.get("spreadMm", pp.DEFAULT_SPREAD_MM))),
        tolerance=float(params.get("tolerance", d.get("tolerance", pp.DEFAULT_TOLERANCE))),
        max_neck=float(params.get("maxNeckMm", d.get("maxNeckMm", pp.DEFAULT_MAX_NECK_MM))),
    )


# ============================================================================ fills


def _refill(board: Any, nets: Optional[Set[str]] = None) -> int:
    """Refill the zones (of ``nets``, else all) in memory; returns how many."""
    import pcbnew

    zones = [
        z
        for z in board.Zones()
        if not z.GetIsRuleArea() and (nets is None or z.GetNetname() in nets)
    ]
    if zones:
        pcbnew.ZONE_FILLER(board).Fill(zones)
    return len(zones)


# ============================================================================ check_current


def run_check(
    board: Any, paths: List[Dict[str, Any]], opts: pp.CheckOptions
) -> Tuple[List[Dict[str, Any]], Dict[str, pp.NetCopper]]:
    nets = sorted({p["net"] for p in paths})
    copper = read_net_copper(board, nets)
    rows: List[Dict[str, Any]] = []
    analyzers: Dict[str, pp.PathAnalyzer] = {}
    for spec in paths:
        nc = copper[spec["net"]]
        if not nc.pads and not nc.tracks:
            rows.append(
                {
                    **{k: spec[k] for k in ("net", "from", "to", "amps")},
                    "status": "flagged",
                    "flags": ["badPads"],
                    "reason": f"net {spec['net']} has no copper on the board",
                }
            )
            continue
        an = analyzers.get(spec["net"])
        if an is None:
            an = analyzers[spec["net"]] = pp.PathAnalyzer(nc, opts.spread)
        rows.append(pp.check_path(an, spec, opts))
    return rows, copper


def _summary(rows: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
    flagged = [r for r in rows if r.get("status") == "flagged"]
    by_flag: Dict[str, int] = defaultdict(int)
    for r in flagged:
        for f in r.get("flags") or []:
            by_flag[f] += 1
    return {"paths": len(rows), "flagged": len(flagged), "byFlag": dict(by_flag)}


def _compact_row(row: Dict[str, Any], full: bool) -> Dict[str, Any]:
    out = {k: v for k, v in row.items() if not k.startswith("_")}
    if not full and row.get("status") == "ok":
        out.pop("needMm", None)
        out.pop("layerChanges", None)
    return out


def _region_box(raw: Any) -> Optional[Tuple[float, float, float, float]]:
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise ValueError(f"region must be a box {SPELLINGS}")
    rect = rect_from_mapping(raw)
    if rect is None:
        raise ValueError(f"region must be a box {SPELLINGS}")
    return rect


# ============================================================================ parallel vias


class _ViaPlanner:
    """Clearance checks for new vias and their stubs (net-class clearance to other-net copper
    on every layer, hole-to-hole, board edge, via keepouts, no via in any SMD pad)."""

    def __init__(self, board: Any, protected: Dict[str, Dict[str, Any]]) -> None:
        import pcbnew

        self.board = board
        shapes, cu_names = cg.collect_copper(board, pcbnew)
        self.index = cg.SpatialIndex(shapes + cg.keepout_shapes(board, pcbnew, cu_names))
        self.outlines = cg.board_outlines(board, pcbnew)
        self.edges = cg.SpatialIndex(cg.outline_edges(self.outlines))
        self.rules = cg.Rules(board)
        self.smd = cg.SpatialIndex(
            [s for s in shapes if s.role == "pad" and not s.meta.get("pth") and s.kind != "hole"]
        )
        self.holes: List[Tuple[float, float, float]] = []
        for t in board.GetTracks():
            if t.GetClass() == "PCB_VIA":
                p = t.GetPosition()
                self.holes.append((cg.mm(p.x), cg.mm(p.y), cg.mm(t.GetDrillValue()) / 2))
        for s in shapes:
            if s.meta.get("pth") and s.meta.get("drill"):
                ax, ay = s.meta.get("at") or (0.0, 0.0)
                self.holes.append((ax, ay, float(s.meta["drill"]) / 2))
            elif s.role == "hole":
                self.holes.append((s.geom[0], s.geom[1], s.geom[2]))
        # filled zones of the other power nets (and corridors): a new via must not cut them
        self.protected = protected

    def via_reason(self, net: str, x: float, y: float, vr: float, drill: float) -> Optional[str]:
        rules = self.rules
        if self.outlines and not cg.inside_board(x, y, self.outlines):
            return "outsideBoard"
        for e in self.edges.query(x - 2, y - 2, x + 2, y + 2):
            if e.distance(x, y) - vr < rules.edge_clearance - 1e-6:
                return "boardEdge"
        for hx, hy, hr in self.holes:
            if abs(hx - x) < 3 and abs(hy - y) < 3:
                if math.hypot(hx - x, hy - y) - hr - drill / 2 < rules.hole_to_hole - 1e-6:
                    return "holeToHole"
        for s in self.smd.query(x - vr - 0.1, y - vr - 0.1, x + vr + 0.1, y + vr + 0.1):
            if s.distance(x, y) - vr < 0.05:
                return "viaInPad"
        reach = vr + 1.0
        for s in self.index.query(x - reach, y - reach, x + reach, y + reach):
            if s.role == "keepout":
                if s.meta.get("noVias") and s.distance(x, y) < vr:
                    return "keepout"
                continue
            if not s.layers or s.net == net:
                continue
            need = rules.hole_clearance if s.role == "hole" else rules.clearance(net, s.net)
            if s.distance(x, y) - vr < need - 1e-6:
                return "clearance"
        disc = Point(x, y).buffer(vr, 16)
        for other, by_layer in self.protected.items():
            if other == net:
                continue
            clr = rules.clearance(net, other)
            for geom in by_layer.values():
                if geom is not None and geom.distance(disc) < clr - 1e-6:
                    return "otherPowerCopper"
        return None

    def stub_ok(self, net: str, layer: str, a, b, hw: float) -> bool:
        rules = self.rules
        x0, y0 = min(a[0], b[0]) - 1.5, min(a[1], b[1]) - 1.5
        x1, y1 = max(a[0], b[0]) + 1.5, max(a[1], b[1]) + 1.5
        for s in self.index.query(x0, y0, x1, y1):
            if layer not in s.layers:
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
        for e in self.edges.query(x0, y0, x1, y1):
            if e.segment_distance(a, b) - hw < rules.edge_clearance - 1e-6:
                return False
        seg = pp.capsule(a, b, hw)
        for other, by_layer in self.protected.items():
            if other == net:
                continue
            geom = by_layer.get(layer)
            if geom is not None and geom.distance(seg) < rules.clearance(net, other) - 1e-6:
                return False
        return True

    def add_via(self, net: str, x: float, y: float, size: float, drill: float) -> None:
        self.holes.append((x, y, drill / 2))
        self.index.add(cg.Shape("circle", (x, y, size / 2), self.all_layers, net, "via"))

    def add_stub(self, net: str, layer: str, a, b, width: float) -> None:
        self.index.add(
            cg.Shape("capsule", (a[0], a[1], b[0], b[1], width / 2), [layer], net, "track")
        )

    @property
    def all_layers(self) -> List[str]:
        return [self.board.GetLayerName(lid) for lid in self.board.GetEnabledLayers().CuStack()]


def plan_parallel_vias(
    board: Any,
    rows: Sequence[Dict[str, Any]],
    copper: Dict[str, pp.NetCopper],
    search_mm: float = DEFAULT_SEARCH_MM,
    grid_mm: float = 0.1,
) -> List[Dict[str, Any]]:
    """Per short layer change on a flagged path: the class-size vias to add and their stubs."""
    protected: Dict[str, Dict[str, Any]] = {}
    for net, nc in copper.items():
        protected[net] = {L: nc.zone_fill(L) for L in nc.zones}
    for z in board.Zones():
        try:
            if z.GetIsRuleArea() or not str(z.GetZoneName()).startswith(CORRIDOR_PREFIX):
                continue
        except Exception:
            continue
        net = z.GetNetname()
        if net in protected:
            continue
        geoms: Dict[str, Any] = {}
        for lid in z.GetLayerSet().CuStack():
            polys = _poly_set_polygons(z.GetFilledPolysList(lid))
            if polys:
                geoms[board.GetLayerName(lid)] = unary_union(polys)
        protected.setdefault(net, {}).update(geoms)
    planner = _ViaPlanner(board, protected)
    plan: List[Dict[str, Any]] = []
    done: Set[Tuple[Tuple[float, float], ...]] = set()
    for row in rows:
        if "via" not in (row.get("flags") or []):
            continue
        net = row["net"]
        nc = copper[net]
        spec = planner.rules.for_net(net)
        size, drill = float(spec["via_diameter"]), float(spec["via_drill"])
        width = float(spec["track_width"])
        cls = planner.rules.class_of(net)
        amps = float(row["amps"])
        each = pp.via_amps(drill)
        for g in row.get("_groups") or []:
            if g["capacityA"] >= amps - 1e-6:
                continue
            joints = g["_joints"]
            key = tuple(sorted((round(j.x, 3), round(j.y, 3)) for j in joints))
            if key in done:
                continue
            done.add(key)
            needed = max(1, math.ceil((amps - g["capacityA"]) / each - 1e-9))
            layers = list(g["_layers"])
            fills = {L: nc.zone_fill(L) for L in layers}
            cx = sum(j.x for j in joints) / len(joints)
            cy = sum(j.y for j in joints) / len(joints)
            cands: List[Tuple[float, float, float, Tuple[float, float], List[str]]] = []
            steps = int(round(search_mm / grid_mm))
            seen: Set[Tuple[int, int]] = set()
            for j in joints:
                for i in range(-steps, steps + 1):
                    for k in range(-steps, steps + 1):
                        x, y = j.x + i * grid_mm, j.y + k * grid_mm
                        cell = (int(round(x / grid_mm)), int(round(y / grid_mm)))
                        if cell in seen:
                            continue
                        seen.add(cell)
                        d = math.hypot(x - j.x, y - j.y)
                        if d > search_mm or d < size:
                            continue
                        cands.append((math.hypot(x - cx, y - cy), x, y, (j.x, j.y), layers))
            cands.sort()
            got: List[Dict[str, Any]] = []
            reasons: Dict[str, int] = defaultdict(int)
            for _, x, y, anchor, lyrs in cands:
                if len(got) >= needed:
                    break
                if any(math.hypot(x - n["x"], y - n["y"]) < size + 0.2 for n in got):
                    continue
                why = planner.via_reason(net, x, y, size / 2, drill)
                if why:
                    reasons[why] += 1
                    continue
                disc = Point(x, y).buffer(size / 2, 16)
                stubs = []
                ok = True
                for L in lyrs:
                    fill = fills.get(L)
                    if fill is not None and fill.contains(disc):
                        continue  # the net's pour on that layer joins the via by itself
                    if not planner.stub_ok(net, L, anchor, (x, y), width / 2):
                        ok = False
                        break
                    stubs.append(L)
                if not ok:
                    reasons["stub"] += 1
                    continue
                planner.add_via(net, x, y, size, drill)
                for L in stubs:
                    planner.add_stub(net, L, anchor, (x, y), width)
                got.append(
                    {"x": _r(x), "y": _r(y), "from": [_r(anchor[0]), _r(anchor[1])], "stubs": stubs}
                )
            entry: Dict[str, Any] = {
                "net": net,
                "at": g["at"],
                "layers": g["layers"],
                "amps": amps,
                "have": g["text"],
                "needed": needed,
                "placed": len(got),
                "via": {"size": size, "drill": drill, "netClass": cls},
                "stubWidth": width,
                "new": got,
            }
            if len(got) < needed:
                entry["rejected"] = dict(reasons)
            plan.append(entry)
    return plan


def write_parallel_vias(board: Any, plan: Sequence[Dict[str, Any]]) -> List[Any]:
    """Add the planned vias and stubs; returns the new board items (all removed on error)."""
    import pcbnew

    ids = {board.GetLayerName(lid): lid for lid in board.GetEnabledLayers().CuStack()}
    mm = pcbnew.FromMM
    added: List[Any] = []
    try:
        for entry in plan:
            netinfo = board.FindNet(entry["net"])
            size, drill = entry["via"]["size"], entry["via"]["drill"]
            for n in entry["new"]:
                for L in n["stubs"]:
                    t = pcbnew.PCB_TRACK(board)
                    t.SetStart(pcbnew.VECTOR2I(mm(n["from"][0]), mm(n["from"][1])))
                    t.SetEnd(pcbnew.VECTOR2I(mm(n["x"]), mm(n["y"])))
                    t.SetWidth(mm(entry["stubWidth"]))
                    t.SetLayer(ids[L])
                    t.SetNet(netinfo)
                    board.Add(t)
                    added.append(t)
                v = pcbnew.PCB_VIA(board)
                v.SetPosition(pcbnew.VECTOR2I(mm(n["x"]), mm(n["y"])))
                try:
                    v.SetWidth(mm(size))
                except TypeError:
                    v.SetWidth(pcbnew.F_Cu, mm(size))
                v.SetDrill(mm(drill))
                v.SetNet(netinfo)
                board.Add(v)
                added.append(v)
    except Exception:
        for item in added:
            try:
                delete_board_item(board, item)
            except Exception:
                pass
        raise
    return added


# ============================================================================ corridors


def corridor_zones(board: Any) -> List[Any]:
    out = []
    for z in board.Zones():
        try:
            if not z.GetIsRuleArea() and str(z.GetZoneName()).startswith(CORRIDOR_PREFIX):
                out.append(z)
        except Exception:
            continue
    return out


def _zone_layers(board: Any, z: Any) -> List[str]:
    return [board.GetLayerName(lid) for lid in z.GetLayerSet().CuStack()]


def _zone_box(z: Any) -> Tuple[float, float, float, float]:
    bb = z.GetBoundingBox()
    return (cg.mm(bb.GetLeft()), cg.mm(bb.GetTop()), cg.mm(bb.GetRight()), cg.mm(bb.GetBottom()))


def _boxes_touch(
    a: Tuple[float, float, float, float], b: Tuple[float, float, float, float]
) -> bool:
    return a[0] <= b[2] and b[0] <= a[2] and a[1] <= b[3] and b[1] <= a[3]


def _corridor_record(board: Any, z: Any) -> Dict[str, Any]:
    layers = _zone_layers(board, z)
    return {
        "name": str(z.GetZoneName()),
        "net": z.GetNetname(),
        "layer": layers[0] if layers else "",
        "priority": int(z.GetAssignedPriority()),
        "uuid": z.m_Uuid.AsString(),
    }


def suspend_corridors(
    board: Any,
    region: Optional[Tuple[float, float, float, float]] = None,
    nets: Optional[Sequence[str]] = None,
    detach: bool = False,
) -> Dict[str, Any]:
    """Remove the corridor zones (``PWR_*``) touching ``region`` (all when None) of ``nets``.

    For rip-and-reroute tools (spec A9): call before routing in a window, then
    :func:`rebuild_corridors` with the returned record. ``detach`` keeps the zones alive for a
    transaction (``record["_detached"]``: re-add with ``board.Add`` to roll back); otherwise they
    are deleted. Zones are not refilled here.
    """
    removed, detached = [], []
    for z in corridor_zones(board):
        if nets and not net_matches_any(z.GetNetname(), list(nets)):
            continue
        if region is not None and not _boxes_touch(_zone_box(z), region):
            continue
        removed.append(_corridor_record(board, z))
        if detach:
            detached.append(detach_board_item(board, z))
        else:
            delete_board_item(board, z)
    out: Dict[str, Any] = {"removed": removed, "region": list(region) if region else None}
    if detach:
        out["_detached"] = detached
    return out


def _corridor_widths(
    paths: Sequence[Dict[str, Any]], widths: Any, opts: pp.CheckOptions
) -> Dict[str, Dict[str, float]]:
    """``{net: {"amps", "width"}}``: the IPC outer width for the largest current on the net."""
    out: Dict[str, Dict[str, float]] = {}
    for p in paths:
        cur = out.setdefault(p["net"], {"amps": 0.0, "width": 0.0})
        cur["amps"] = max(cur["amps"], float(p["amps"]))
    for net, cur in out.items():
        cur["width"] = opts.need(cur["amps"], "F.Cu")
    if isinstance(widths, dict):
        for k, v in widths.items():
            hits = [n for n in out if net_matches_any(n, [str(k)])] or [str(k)]
            for n in hits:
                out.setdefault(n, {"amps": 0.0, "width": 0.0})["width"] = float(v)
    elif isinstance(widths, (int, float)) and not isinstance(widths, bool):
        for cur in out.values():
            cur["width"] = float(widths)
    return out


def build_corridors(
    board: Any,
    targets: Dict[str, Dict[str, float]],
    layers: Sequence[str],
    region: Optional[Tuple[float, float, float, float]] = None,
    detach_old: bool = False,
    dry_run: bool = False,
    escape_reach: Optional[float] = None,
    paths: Optional[Sequence[Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """Replace the corridors of ``targets`` (net -> {width}) on ``layers`` by fresh ones.

    The escape corridors of other nets' unrouted pads of multi-pin footprints (reaching
    ``escape_reach`` mm past the pad end, default CORRIDOR_ESCAPE_REACH_MM; 0 turns it off) are
    cut out of every corridor, so a pour never walls in a pin row the routes kept free
    (MCP_ISSUES #101, #103).

    With ``paths`` (current path specs ``{net, from, to}``), a net that has specs is buffered
    only along the copper of its from -> to paths (:func:`power_paths.path_copper`): a sense
    or decap branch hanging off the trunk gets no corridor (MCP_ISSUES #97). Nets without a
    spec, or whose ends are not joined by copper yet, keep every routed segment."""
    import pcbnew

    copper = read_net_copper(board, list(targets))
    left_out: Dict[str, Any] = {}
    if paths:
        specs_of: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
        for spec in paths:
            specs_of[str(spec.get("net"))].append(spec)
        for net in list(copper):
            if specs_of.get(net):
                copper[net], info = path_only_copper(copper[net], specs_of[net])
                if info:
                    left_out[net] = info
    ids = {board.GetLayerName(lid): lid for lid in board.GetEnabledLayers().CuStack()}
    existing = corridor_zones(board)
    base: Dict[str, int] = defaultdict(int)  # layer -> 1 + highest priority of the other zones
    for z in board.Zones():
        try:
            if z.GetIsRuleArea() or str(z.GetZoneName()).startswith(CORRIDOR_PREFIX):
                continue
            for L in _zone_layers(board, z):
                base[L] = max(base[L], int(z.GetAssignedPriority()) + 1)
        except Exception:
            continue
    built: List[Tuple[str, str, Polygon, float]] = []
    skipped: Dict[str, str] = {}
    pairs: List[Tuple[str, str]] = []
    for net in sorted(targets, key=lambda n: -targets[n]["amps"]):
        nc = copper.get(net)
        width = targets[net]["width"]
        if width <= 0:
            skipped[net] = "no width (give widths or amps)"
            continue
        if nc is None or not nc.tracks:
            skipped[net] = "no routed track"
            continue
        for L in layers:
            if L not in ids:
                continue
            if region is not None:
                rbox = pp.rect_polygon(*region)
                own = [t for t in nc.tracks if t.layer == L]
                touches = any(LineString([t.a, t.b]).intersects(rbox) for t in own if t.a != t.b)
                touches = touches or any(
                    z.GetNetname() == net
                    and L in _zone_layers(board, z)
                    and _boxes_touch(_zone_box(z), region)
                    for z in existing
                )
                if not touches:
                    continue
            pairs.append((net, L))
            for poly in pp.corridor_polygons(nc, L, width):
                for piece in _cut_escapes(board, ids, net, L, poly, nc, escape_reach):
                    built.append((net, L, piece, width))
    # old corridors of the rebuilt pairs go
    pair_set = set(pairs)
    old = [z for z in existing if (z.GetNetname(), (_zone_layers(board, z) or [""])[0]) in pair_set]
    result: Dict[str, Any] = {
        "pairs": len(pairs),
        "zones": len(built),
        "replaced": len(old),
        "skipped": skipped,
    }
    if left_out:
        result["offPath"] = left_out
    if dry_run:
        result["corridors"] = [
            {"net": n, "layer": L, "width": _r(w), "areaMm2": _r(p.area, 2)} for n, L, p, w in built
        ]
        return result
    detached = []
    for z in old:
        if detach_old:
            detached.append(detach_board_item(board, z))
        else:
            delete_board_item(board, z)
    # distinct priority per net on a layer, above every other zone there; the higher current
    # wins where two corridors overlap
    used: Dict[str, Dict[int, str]] = defaultdict(dict)
    for z in corridor_zones(board):
        for L in _zone_layers(board, z):
            used[L][int(z.GetAssignedPriority())] = z.GetNetname()
    order = sorted({n for n, _, _, _ in built}, key=lambda n: targets[n]["amps"])
    prio: Dict[Tuple[str, str], int] = {}
    for L in layers:
        p = base[L]
        for net in order:
            while used[L].get(p, net) != net:
                p += 1
            prio[(net, L)] = p
            used[L][p] = net
            p += 1
    added = []
    counters: Dict[Tuple[str, str], int] = defaultdict(int)
    mm = pcbnew.FromMM
    try:
        for net, L, poly, width in built:
            z = pcbnew.ZONE(board)
            z.SetLayer(ids[L])
            z.SetNet(board.FindNet(net))
            z.SetAssignedPriority(prio[(net, L)])
            z.SetMinThickness(mm(CORRIDOR_MIN_WIDTH_MM))
            z.SetPadConnection(pcbnew.ZONE_CONNECTION_FULL)
            i = counters[(net, L)]
            counters[(net, L)] += 1
            z.SetZoneName(f"{CORRIDOR_PREFIX}{net}_{L}_{i}")
            for x, y in list(poly.exterior.coords)[:-1]:
                z.AppendCorner(pcbnew.VECTOR2I(mm(x), mm(y)), -1)
            for h, ring in enumerate(poly.interiors):
                try:
                    z.NewHole()
                    for x, y in list(ring.coords)[:-1]:
                        z.AppendCorner(pcbnew.VECTOR2I(mm(x), mm(y)), h)
                except Exception:
                    logger.debug("corridor hole not written", exc_info=True)
            board.Add(z)
            added.append(z)
    except Exception:
        for z in added:
            try:
                delete_board_item(board, z)
            except Exception:
                pass
        for z in detached:
            board.Add(z)
        raise
    result["_added"] = added
    result["_detached"] = detached
    result["byNet"] = {
        n: {"width": _r(targets[n]["width"]), "zones": sum(1 for b in built if b[0] == n)}
        for n in order
    }
    return result


CORRIDOR_ESCAPE_REACH_MM = 1.0
CORRIDOR_ESCAPE_CLEARANCE_MM = 0.2


def path_only_copper(
    nc: "pp.NetCopper", specs: Sequence[Dict[str, Any]]
) -> Tuple["pp.NetCopper", Optional[Dict[str, Any]]]:
    """``nc`` reduced to the tracks and vias on a from -> to copper path of ``specs``, and what
    was left out (``{segments, mm}``, or ``{pathNotFound}`` when the ends are not joined yet:
    then ``nc`` is returned whole)."""
    # corridor pours (and planes) are left out: a corridor is built from the tracks, and a zone
    # would merge the whole net into one node
    res = pp.path_copper(_without_zones(nc), specs)
    if not res["found"]:
        info: Dict[str, Any] = {"pathNotFound": True, "note": "ends not joined: all copper kept"}
        if res["missing"]:
            info["missingPads"] = res["missing"][:6]
        return nc, info
    keep_t = res["tracks"]
    keep_v = res["vias"]
    out_t = [t for i, t in enumerate(nc.tracks) if i not in keep_t]
    out_v = [v for i, v in enumerate(nc.vias) if i not in keep_v]
    reduced = pp.NetCopper(
        nc.net,
        nc.layers,
        zones=nc.zones,
        tracks=[t for i, t in enumerate(nc.tracks) if i in keep_t],
        pads=nc.pads,
        vias=[v for i, v in enumerate(nc.vias) if i in keep_v],
    )
    if not out_t and not out_v:
        return reduced, None
    return reduced, {
        "segments": len({t.uuid or id(t) for t in out_t}),
        "mm": _r(sum(math.dist(t.a, t.b) for t in out_t), 1),
        "vias": len(out_v),
    }


def _without_zones(nc: "pp.NetCopper") -> "pp.NetCopper":
    return pp.NetCopper(nc.net, nc.layers, tracks=nc.tracks, pads=nc.pads, vias=nc.vias)


def path_track_uuids(board: Any, paths: Sequence[Dict[str, Any]]) -> Dict[str, Dict[str, Any]]:
    """``{net: {"on": {uuid}, "found": bool}}``: the tracks of each spec'd net on a from -> to
    copper path (for widen_tracks pathsOnly)."""
    specs_of: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    for spec in paths:
        if spec.get("net"):
            specs_of[str(spec["net"])].append(spec)
    copper = read_net_copper(board, list(specs_of))
    out: Dict[str, Dict[str, Any]] = {}
    for net, specs in specs_of.items():
        nc = copper[net]
        res = pp.path_copper(_without_zones(nc), specs)
        on = {nc.tracks[i].uuid for i in res["tracks"] if nc.tracks[i].uuid}
        # an arc is several pieces: on the path when any piece is
        out[net] = {"on": on, "found": bool(res["found"])}
    return out


def _escape_reach(params: Dict[str, Any]) -> Optional[float]:
    """``escapeReachMm`` (None: the module default); 0 turns the escape cut off."""
    v = params.get("escapeReachMm")
    if v is None:
        return None
    if isinstance(v, bool) or not isinstance(v, (int, float)) or not 0 <= float(v) <= 10:
        raise ValueError("escapeReachMm must be a number of mm in [0, 10]")
    return float(v)


def _cut_escapes(
    board: Any,
    ids: Dict[str, int],
    net: str,
    layer: str,
    poly: Any,
    nc: Any,
    reach: Optional[float],
) -> List[Any]:
    """``poly`` minus the escape corridors of other nets' unrouted pads on ``layer``; only the
    pieces that still touch the net's own tracks on that layer are kept."""
    reach = CORRIDOR_ESCAPE_REACH_MM if reach is None else float(reach)
    if reach <= 0:
        return [poly]
    try:
        from commands.astar_support import escape_corridors

        # a pad further than escape_corridors' own 2 mm margin can still reach into the
        # corridor with a long reach: widen the window by the reach
        x0, y0, x1, y1 = poly.bounds
        win = (x0 - reach, y0 - reach, x1 + reach, y1 + reach)
        caps = escape_corridors(board, {"cu_ids": ids}, net, win, reach=reach)
        cuts = []
        for c in caps:
            if layer not in c.layers:
                continue
            ax, ay, bx, by, r = c.geom
            line = LineString([(ax, ay), (bx, by)]) if (ax, ay) != (bx, by) else Point(ax, ay)
            cuts.append(line.buffer(r + CORRIDOR_ESCAPE_CLEARANCE_MM, 8))
        if not cuts:
            return [poly]
        rest = poly.difference(unary_union(cuts))
        if rest.is_empty:
            return []
        own = [LineString([t.a, t.b]) for t in nc.tracks if t.layer == layer and t.a != t.b]
        pieces = list(getattr(rest, "geoms", [rest]))
        keep = [
            g
            for g in pieces
            if g.geom_type == "Polygon" and g.area > 0.01 and any(g.intersects(o) for o in own)
        ]
        return keep
    except Exception:
        logger.debug("corridor escape cut failed", exc_info=True)
        return [poly]


def rebuild_corridors(
    board: Any,
    record: Dict[str, Any],
    widths: Optional[Dict[str, float]] = None,
    params: Optional[Dict[str, Any]] = None,
    refill: bool = True,
) -> Dict[str, Any]:
    """Rebuild the corridors :func:`suspend_corridors` removed, from the current routes.

    Widths: ``widths`` ({net: mm}), else the IPC width of the net's current from the project's
    current paths (``power_paths.yaml`` / inferred, see :func:`resolve_paths`).
    """
    removed = record.get("removed") or []
    if not removed:
        return {"zones": 0, "pairs": 0}
    nets = sorted({r["net"] for r in removed})
    layers = sorted({r["layer"] for r in removed if r.get("layer")})
    p = dict(params or {})
    p.setdefault("nets", nets)
    opts = _check_options(p)
    paths = resolve_paths(board, p)["paths"]
    targets = _corridor_widths(paths, widths, opts)
    targets = {n: targets.get(n, {"amps": 0.0, "width": 0.0}) for n in nets}
    res = build_corridors(
        board,
        targets,
        layers,
        escape_reach=_escape_reach(p),
        paths=paths if p.get("pathsOnly", True) is not False else None,
    )
    if refill:
        _refill(board)
    res.pop("_added", None)
    res.pop("_detached", None)
    return res


# ============================================================================ keep rule


def _measure_board(board: Any) -> Optional[Dict[str, Any]]:
    """The shared keep-rule metrics (``utils/keep_rule.py``: kicad-cli DRC, zones refilled, on a
    staged copy; cable gaps between boards are not opens). None when it cannot be measured."""
    from utils import keep_rule

    try:
        m = keep_rule.measure(board, timeout=DRC_TIMEOUT_S)
    except Exception as exc:
        logger.warning(f"keep-rule measure failed: {exc}")
        return None
    if m.get("realOpens") is None:
        logger.warning(f"keep-rule measure failed: {m.get('error')}")
        return None
    return {
        k: m[k]
        for k in ("realOpens", "unconnected", "crossesBoards", "drcErrors", "drcErrorCount")
        if k in m
    }


def _keep_or_revert(
    before: Optional[Dict[str, Any]], after: Optional[Dict[str, Any]]
) -> Tuple[bool, str]:
    """The shared quality keep rule; a board that cannot be measured is put back."""
    from utils import keep_rule

    v = keep_rule.verdict(after or {}, before or {}, kind="quality")
    if not v["kept"]:
        return False, f"reverted: {v['reason']}"
    b, a = before or {}, after or {}
    return True, (
        f"kept: real opens {b['realOpens']} -> {a['realOpens']}, "
        f"DRC errors {b['drcErrorCount']} -> {a['drcErrorCount']}"
    )


# ============================================================================ commands


class PowerCommands:
    def __init__(
        self,
        board_provider: Callable[[], Any],
        measure: Optional[Callable[[Any], Optional[Dict[str, Any]]]] = None,
    ) -> None:
        self._board = board_provider
        self._measure = measure or _measure_board

    @property
    def board(self) -> Any:
        return self._board()

    def _guard(self, name: str, run: Callable[[], Dict[str, Any]]) -> Dict[str, Any]:
        if _SHAPELY_ERROR:
            return _fail(f"{name} needs shapely: pip install shapely", _SHAPELY_ERROR)
        if self.board is None:
            return _fail("No board is loaded", "Load or create a board first")
        try:
            return run()
        except ValueError as exc:  # includes power_paths.PathSpecError
            return _fail(f"{name}: {exc}")
        except Exception as exc:
            logger.exception(f"{name} failed")
            return _fail(f"{name} failed", str(exc))

    # ------------------------------------------------------------------ shared

    def _paths(self, params: Dict[str, Any]) -> Tuple[Dict[str, Any], pp.CheckOptions]:
        resolved = resolve_paths(self.board, params)
        return resolved, _check_options(params, resolved.get("defaults"))

    def _check(
        self, params: Dict[str, Any], refill_default: bool = True
    ) -> Tuple[Dict[str, Any], List[Dict[str, Any]], Dict[str, pp.NetCopper], pp.CheckOptions]:
        from commands.finishing_geom import restore_fills, snapshot_fills

        board = self.board
        resolved, opts = self._paths(params)
        paths = resolved["paths"]
        refill = params.get("refill", refill_default) is not False
        snap = None
        refilled = 0
        try:
            if refill and paths:
                snap = snapshot_fills(board)
                refilled = _refill(board, {p["net"] for p in paths})
            rows, copper = run_check(board, paths, opts)
        finally:
            if snap is not None:
                restore_fills(snap)
        info = {
            "pathSource": resolved["source"],
            "refilled": refilled if refill else "no (refill: false: the fills as they are)",
        }
        if resolved.get("skipped"):
            info["notInferred"] = resolved["skipped"]
        return info, rows, copper, opts

    # ------------------------------------------------------------------ check_current

    def check_current(self, params: Dict[str, Any]) -> Dict[str, Any]:
        return self._guard("check_current", lambda: self._check_current(params))

    def _check_current(self, params: Dict[str, Any]) -> Dict[str, Any]:
        t0 = time.time()
        info, rows, _copper, opts = self._check(params)
        limit = resolve_limit(params)
        full = str(params.get("detail", "")).lower() == "full"
        items = str(params.get("detail", "")).lower() in ("items", "full")
        flagged = [r for r in rows if r.get("status") == "flagged"]
        ordered = flagged + [r for r in rows if r.get("status") != "flagged"]
        shown = ordered if items else flagged
        if limit is not None:
            shown = shown[:limit]
        out: Dict[str, Any] = {
            "success": True,
            "summary": _summary(rows),
            **info,
            "settings": {
                "deltaT": opts.delta_t,
                "copperOz": {"outer": opts.oz_outer, "inner": opts.oz_inner},
                "spreadMm": opts.spread,
            },
            "paths": [_compact_row(r, full) for r in shown],
            "seconds": round(time.time() - t0, 1),
        }
        for r, row in zip(out["paths"], shown):
            hint = pp.flag_hint(row)
            if hint:
                r["hint"] = hint
        if not rows:
            out["message"] = (
                "no current paths: give paths, add a power_paths.yaml next to the board, or "
                "name nets whose parts have power_out / power_in pins"
            )
        else:
            s = out["summary"]
            out["message"] = f"{s['flagged']} of {s['paths']} current paths flagged"
        return out

    # ------------------------------------------------------------------ add_parallel_vias

    def add_parallel_vias(self, params: Dict[str, Any]) -> Dict[str, Any]:
        return self._guard("add_parallel_vias", lambda: self._add_parallel_vias(params))

    def _plan_vias(
        self, params: Dict[str, Any]
    ) -> Tuple[Dict[str, Any], List[Dict[str, Any]], List]:
        info, rows, copper, _opts = self._check(params)
        search = float(params.get("searchMm", DEFAULT_SEARCH_MM))
        if not 0 < search <= 5:
            raise ValueError("searchMm must be in (0, 5]")
        plan = plan_parallel_vias(self.board, rows, copper, search)
        return info, plan, rows

    def _add_parallel_vias(self, params: Dict[str, Any]) -> Dict[str, Any]:
        dry = bool(params.get("dryRun", False))
        info, plan, rows = self._plan_vias(params)
        added = [] if dry else write_parallel_vias(self.board, plan)
        limit = resolve_limit(params)
        needed = sum(p["needed"] for p in plan)
        placed = sum(p["placed"] for p in plan)
        out: Dict[str, Any] = {
            "success": True,
            "dryRun": dry,
            "counts": {
                "pathsChecked": len(rows),
                "viaFlagged": sum(1 for r in rows if "via" in (r.get("flags") or [])),
                "layerChangesShort": len(plan),
                "viasNeeded": needed,
                "viasPlaced": placed,
            },
            **info,
            "plan": plan if limit is None else plan[:limit],
            "written": len(added),
        }
        short = [p for p in plan if p["placed"] < p["needed"]]
        if short:
            out["hints"] = [
                f"{p['net']} at ({p['at']['x']}, {p['at']['y']}): needs {p['needed']} more "
                f"via(s), there is room for {p['placed']}; consider re-placing"
                for p in short[:10]
            ]
        out["message"] = (
            f"{'would add' if dry else 'added'} {placed} of {needed} parallel vias at "
            f"{len(plan)} short layer changes"
        )
        if not dry and added:
            out["next"] = "refill_zones, then run_drc and check_current"
        if dry or not added:
            out["_skipAutoSave"] = True
        return out

    # ------------------------------------------------------------------ power_corridors

    def power_corridors(self, params: Dict[str, Any]) -> Dict[str, Any]:
        return self._guard("power_corridors", lambda: self._power_corridors(params))

    def _layers(self, params: Dict[str, Any]) -> List[str]:
        board = self.board
        names = [board.GetLayerName(lid) for lid in board.GetEnabledLayers().CuStack()]
        want = params.get("layers")
        if want:
            bad = [L for L in want if L not in names]
            if bad:
                raise ValueError(f"unknown copper layers {bad}")
            return list(want)
        return [L for L in pp.OUTER_LAYERS if L in names]

    def _corridor_targets(
        self, params: Dict[str, Any]
    ) -> Tuple[Dict[str, Dict[str, float]], Optional[List[Dict[str, Any]]]]:
        """(targets, the path specs that limit each net's corridor to its from -> to copper, or
        None with ``pathsOnly: false``)."""
        resolved, opts = self._paths(params)
        targets = _corridor_widths(resolved["paths"], params.get("widths"), opts)
        nets = params.get("nets")
        if nets:
            targets = {n: v for n, v in targets.items() if net_matches_any(n, list(nets))}
        only = params.get("pathsOnly", True) is not False
        return targets, (list(resolved["paths"]) if only else None)

    def _power_corridors(self, params: Dict[str, Any]) -> Dict[str, Any]:
        board = self.board
        dry = bool(params.get("dryRun", False))
        region = _region_box(params.get("region"))
        refill = params.get("refill", True) is not False
        if params.get("remove"):
            if dry:
                hits = [
                    _corridor_record(board, z)
                    for z in corridor_zones(board)
                    if (not params.get("nets") or net_matches_any(z.GetNetname(), params["nets"]))
                    and (region is None or _boxes_touch(_zone_box(z), region))
                ]
                return {
                    "success": True,
                    "dryRun": True,
                    "removed": len(hits),
                    "zones": hits[: resolve_limit(params) or len(hits)],
                    "_skipAutoSave": True,
                }
            rec = suspend_corridors(board, region, params.get("nets"))
            if refill and rec["removed"]:
                _refill(board)
            limit = resolve_limit(params)
            out = {
                "success": True,
                "removed": len(rec["removed"]),
                "zones": rec["removed"] if limit is None else rec["removed"][:limit],
                "refilled": bool(refill and rec["removed"]),
                "message": f"removed {len(rec['removed'])} corridor zones",
            }
            if not rec["removed"]:
                out["_skipAutoSave"] = True
            return out
        targets, specs = self._corridor_targets(params)
        if not targets:
            raise ValueError(
                "no nets with a current: give nets with widths, paths, a power_paths.yaml, or "
                "nets whose parts have power_out / power_in pins"
            )
        res = build_corridors(
            board,
            targets,
            self._layers(params),
            region,
            dry_run=dry,
            escape_reach=_escape_reach(params),
            paths=specs,
        )
        added = res.pop("_added", [])
        res.pop("_detached", None)
        if not dry and refill and added:
            _refill(board)
        limit = resolve_limit(params)
        if "corridors" in res and limit is not None:
            res["corridors"] = res["corridors"][:limit]
        out = {
            "success": True,
            "dryRun": dry,
            **res,
            "refilled": bool(not dry and refill and added),
        }
        out["message"] = (
            f"{'would build' if dry else 'built'} {res['zones']} corridor zones for "
            f"{res['pairs']} net/layer pairs"
            + (f" (replacing {res['replaced']})" if res["replaced"] else "")
        )
        if dry or not (added or res["replaced"]):
            out["_skipAutoSave"] = True
        return out

    # ------------------------------------------------------------------ power_finish

    def power_finish(self, params: Dict[str, Any]) -> Dict[str, Any]:
        return self._guard("power_finish", lambda: self._power_finish(params))

    def _power_finish(self, params: Dict[str, Any]) -> Dict[str, Any]:
        from commands.finishing_geom import snapshot_fills

        board = self.board
        t0 = time.time()
        dry = bool(params.get("dryRun", False))
        limit = resolve_limit(params)
        info, plan, rows_before = self._plan_vias(params)
        sum_before = _summary(rows_before)
        if not rows_before:
            return {
                "success": True,
                "dryRun": dry,
                **info,
                "message": (
                    "no current paths, nothing to do: give paths, add a power_paths.yaml next "
                    "to the board, or name nets whose parts have power_out / power_in pins"
                ),
                "_skipAutoSave": True,
            }
        targets, specs = self._corridor_targets(params)
        layers = self._layers(params)
        reach = _escape_reach(params)
        if dry:
            cor = build_corridors(
                board, targets, layers, dry_run=True, escape_reach=reach, paths=specs
            )
            cor.pop("corridors", None)
            return {
                "success": True,
                "dryRun": True,
                **info,
                "currentBefore": sum_before,
                "parallelVias": {
                    "needed": sum(p["needed"] for p in plan),
                    "placeable": sum(p["placed"] for p in plan),
                },
                "corridors": cor,
                "message": "dry run: nothing written, DRC not run",
                "_skipAutoSave": True,
            }
        measured_before = self._measure(board)
        snap = snapshot_fills(board)
        added: List[Any] = []
        detached: List[Any] = []
        steps: Dict[str, Any] = {}
        try:
            added += write_parallel_vias(board, plan)
            steps["parallelVias"] = {
                "added": sum(p["placed"] for p in plan),
                "needed": sum(p["needed"] for p in plan),
            }
            cor = build_corridors(
                board, targets, layers, detach_old=True, escape_reach=reach, paths=specs
            )
            added += cor.pop("_added", [])
            detached += cor.pop("_detached", [])
            steps["corridors"] = {
                k: cor[k] for k in ("zones", "pairs", "replaced", "skipped", "offPath") if k in cor
            }
            steps["refilled"] = _refill(board)
        except Exception:
            self._revert(added, detached, snap)
            raise
        measured_after = self._measure(board)
        keep, reason = _keep_or_revert(measured_before, measured_after)
        if keep:
            for z in detached:
                board.Add(z)
                delete_board_item(board, z)
        else:
            self._revert(added, detached, snap)
        _info2, rows_after, _c, _o = self._check(params, refill_default=False)
        sum_after = _summary(rows_after)
        room = {}
        for p in plan:
            room.setdefault(p["net"], {"needed": 0, "placed": 0})
            room[p["net"]]["needed"] += p["needed"]
            room[p["net"]]["placed"] += p["placed"]
        remaining = [r for r in rows_after if r.get("status") == "flagged"]
        flags = []
        for r in remaining if limit is None else remaining[:limit]:
            row = {k: v for k, v in r.items() if not k.startswith("_")}
            row["hint"] = pp.flag_hint(
                r, room.get(r["net"]) if "via" in r.get("flags", []) else None
            )
            flags.append(row)
        out: Dict[str, Any] = {
            "success": True,
            "kept": keep,
            "keepRule": reason,
            "measure": {"before": measured_before, "after": measured_after},
            **info,
            "steps": steps,
            "current": {"before": sum_before, "after": sum_after},
            "flags": flags,
            "seconds": round(time.time() - t0, 1),
        }
        if remaining:
            out["message"] = (
                f"{len(remaining)} current flag(s) remain ({sum_before['flagged']} before): a flag "
                "left after power_finish is a placement problem (see flags[].hint)"
            )
        else:
            out["message"] = f"current flags {sum_before['flagged']} -> 0"
        if not keep:
            out["_skipAutoSave"] = True
        return out

    def _revert(self, added: List[Any], detached: List[Any], snap: Any) -> None:
        from commands.finishing_geom import restore_fills

        board = self.board
        for item in added:
            try:
                delete_board_item(board, item)
            except Exception:
                logger.warning("power_finish: could not remove an added item", exc_info=True)
        for z in detached:
            board.Add(z)
        restore_fills(snap)


def power_finishing_routes(
    board_provider: Callable[[], Any],
    measure: Optional[Callable[[Any], Optional[Dict[str, Any]]]] = None,
) -> Dict[str, Callable]:
    cmds = PowerCommands(board_provider, measure)
    return {
        "check_current": cmds.check_current,
        "add_parallel_vias": cmds.add_parallel_vias,
        "power_corridors": cmds.power_corridors,
        "power_finish": cmds.power_finish,
    }
