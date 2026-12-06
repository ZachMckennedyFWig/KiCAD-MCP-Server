"""``net_topology``: multi-load tree and coupling report (MCP_WISHLIST #19). Read-only.

1. **Trees** (``trees``): for each net with ``minPads`` or more pads, the driver (a ``drivers``
   entry, else a pad whose pin type is an output, else, when the net starts at a series
   resistor whose other side meets an output pin, that resistor; else the pad of the part with
   the most pads), and along the copper (tracks, arcs as chords, vias; track ends join
   anchor-in-shape, a track end on another track's middle is a T) the path length from the
   driver to every load pad, the branch points (copper junctions of three or more tree
   branches) and, for a series-terminated line, where the termination sits
   (``terminationFromDriverMm``, measured on the source-side net). Flags: ``nearEndLoad`` (a
   load whose path is shorter than ``nearEndFraction`` of the longest on a series-terminated
   line: it sees the half-amplitude step), ``loadBeforeTermination`` (a load on the driver side
   of the series resistor), ``terminationFar`` (resistor more than ``terminationMaxMm`` from
   the driver), ``notConnected`` (a load the copper does not reach).
2. **Coupling** (``coupling``): same-layer parallel run length within ``couplingMm``
   (edge to edge) between nets of different groups (``groups`` {name: [globs]}, else the
   net classes), with the reference plane under each net's coupled copper (the nearest
   copper layer of the stack-up that carries a zone at the segment).
"""

from __future__ import annotations

import fnmatch
import heapq
import logging
import math
import re
import time
from collections import defaultdict
from typing import Any, Callable, Dict, List, Optional, Sequence, Set, Tuple

from utils import copper_geometry as cg
from utils.summarize import resolve_limit

logger = logging.getLogger("kicad_interface")

OUTPUT_TYPES = {"output", "tri_state", "bidirectional", "power_out"}
RESISTOR_RE = re.compile(r"^R[A-Z]*\d", re.IGNORECASE)
GROUND_RE = re.compile(r"^(?:.*/)?(?:GND\w*|\w*GND|VSS\w*|EARTH|0V|CHASSIS)$", re.IGNORECASE)
PARALLEL_DEG = 10.0

Pt = Tuple[float, float]


def _fail(message: str, details: Any = None) -> Dict[str, Any]:
    out: Dict[str, Any] = {"success": False, "message": message}
    if details is not None:
        out["errorDetails"] = details
    return out


def _proj(p: Pt, a: Pt, b: Pt) -> Tuple[float, float]:
    """(t along a->b clamped to [0, 1], distance of p to the segment)."""
    vx, vy = b[0] - a[0], b[1] - a[1]
    l2 = vx * vx + vy * vy
    t = 0.0 if l2 == 0 else max(0.0, min(1.0, ((p[0] - a[0]) * vx + (p[1] - a[1]) * vy) / l2))
    return t, math.hypot(a[0] + t * vx - p[0], a[1] + t * vy - p[1])


# --------------------------------------------------------------------------- copper graph


class CopperGraph:
    """Weighted graph of one net's copper: nodes are points (track ends, junctions, via
    centres, pad centres), edges the copper between them (mm)."""

    def __init__(self) -> None:
        self.adj: Dict[str, Dict[str, float]] = defaultdict(dict)
        self.xy: Dict[str, Pt] = {}

    def node(self, key: str, xy: Pt) -> str:
        self.xy.setdefault(key, xy)
        self.adj.setdefault(key, {})
        return key

    def edge(self, a: str, b: str, w: float) -> None:
        if a == b:
            return
        w = max(0.0, float(w))
        if w < self.adj[a].get(b, math.inf):
            self.adj[a][b] = w
            self.adj[b][a] = w

    def dijkstra(self, src: str) -> Tuple[Dict[str, float], Dict[str, str]]:
        dist = {src: 0.0}
        prev: Dict[str, str] = {}
        heap = [(0.0, src)]
        while heap:
            d, u = heapq.heappop(heap)
            if d > dist.get(u, math.inf):
                continue
            for v, w in self.adj[u].items():
                nd = d + w
                if nd < dist.get(v, math.inf) - 1e-12:
                    dist[v] = nd
                    prev[v] = u
                    heapq.heappush(heap, (nd, v))
        return dist, prev


def build_graph(
    tracks: Sequence[Tuple[str, Pt, Pt, float, str]],
    vias: Sequence[Tuple[str, Pt, float]],
    pads: Sequence[Tuple[str, Pt, Any, Set[str]]],
    zones: Sequence[Tuple[str, Any]] = (),
) -> CopperGraph:
    """``tracks``: (id, a, b, width, layer); ``vias``: (id, centre, radius); ``pads``:
    (label, centre, contains(x, y, layer) -> bool, layers). Track ends join what their end
    lies in (KiCad: anchor in shape); an end on another track's middle splits that track."""
    g = CopperGraph()
    for vid, c, _r in vias:
        g.node("V:" + vid, c)
    for label, c, _f, _ls in pads:
        g.node("P:" + label, c)
    # attach points along each track (t, node)
    attach: Dict[int, List[Tuple[float, str]]] = defaultdict(list)
    for i, (tid, a, b, _w, _L) in enumerate(tracks):
        attach[i].append((0.0, g.node(f"T:{tid}:a", a)))
        attach[i].append((1.0, g.node(f"T:{tid}:b", b)))
    for i, (tid, a, b, w, L) in enumerate(tracks):
        for end, key in ((a, f"T:{tid}:a"), (b, f"T:{tid}:b")):
            for vid, c, r in vias:
                d = math.dist(end, c)
                if d <= r + 1e-6:
                    g.edge(key, "V:" + vid, d)
            for label, c, contains, layers in pads:
                if L in layers and contains(end[0], end[1], L):
                    g.edge(key, "P:" + label, math.dist(end, c))
            for j, (tid2, a2, b2, w2, L2) in enumerate(tracks):
                if j == i or L2 != L:
                    continue
                t, d = _proj(end, a2, b2)
                if d > w2 / 2 + 1e-6:
                    continue
                if t <= 1e-9 or math.dist(end, a2) <= 1e-6:
                    g.edge(key, f"T:{tid2}:a", math.dist(end, a2))
                elif t >= 1 - 1e-9 or math.dist(end, b2) <= 1e-6:
                    g.edge(key, f"T:{tid2}:b", math.dist(end, b2))
                else:
                    p = (a2[0] + t * (b2[0] - a2[0]), a2[1] + t * (b2[1] - a2[1]))
                    k = g.node(f"J:{tid2}:{round(t, 6)}", p)
                    attach[j].append((t, k))
                    g.edge(key, k, d)
    # a track that runs through a pad without ending in it still joins it (copper overlap)
    for i, (tid, a, b, _w, L) in enumerate(tracks):
        for label, c, contains, layers in pads:
            if L not in layers:
                continue
            t, _d = _proj(c, a, b)
            if t <= 1e-9 or t >= 1 - 1e-9:
                continue
            p = (a[0] + t * (b[0] - a[0]), a[1] + t * (b[1] - a[1]))
            if contains(p[0], p[1], L):
                k = g.node(f"J:{tid}:{round(t, 6)}", p)
                attach[i].append((t, k))
                g.edge(k, "P:" + label, math.dist(p, c))
    for i, (_tid, a, b, _w, _L) in enumerate(tracks):
        length = math.dist(a, b)
        pts = sorted(set(attach[i]))
        for (t1, k1), (t2, k2) in zip(pts, pts[1:]):
            g.edge(k1, k2, (t2 - t1) * length)
    # zone fills: the anchors (track ends, via centres, pad centres) inside one fill are
    # joined by straight lines (a pour has no single path; the chord is its shortest)
    for zlayer, inside in zones:
        anchors: List[Tuple[str, Pt]] = []
        for tid, a, b, _w, L in tracks:
            if L == zlayer:
                anchors += [(f"T:{tid}:a", a), (f"T:{tid}:b", b)]
        anchors += [("V:" + vid, c) for vid, c, _r in vias]
        anchors += [("P:" + lab, c) for lab, c, _f, ls in pads if zlayer in ls]
        hits = [(k, xy) for k, xy in anchors if inside(xy[0], xy[1])][:300]
        for x in range(len(hits)):
            for y in range(x + 1, len(hits)):
                g.edge(hits[x][0], hits[y][0], math.dist(hits[x][1], hits[y][1]))
    # pads crossed by a via (via in pad)
    for vid, c, r in vias:
        for label, pc, contains, layers in pads:
            if any(contains(c[0], c[1], L) for L in layers):
                g.edge("V:" + vid, "P:" + label, math.dist(c, pc))
    return g


def tree_report(
    g: CopperGraph,
    driver: str,
    loads: Sequence[str],
) -> Dict[str, Any]:
    """Path length driver -> each load and the branch points of the union of those paths."""
    dist, prev = g.dijkstra("P:" + driver)
    lengths: Dict[str, Optional[float]] = {}
    used: Dict[str, Set[str]] = defaultdict(set)
    for ld in loads:
        key = "P:" + ld
        if key not in dist:
            lengths[ld] = None
            continue
        lengths[ld] = round(dist[key], 3)
        u = key
        while u in prev:
            p = prev[u]
            used[u].add(p)
            used[p].add(u)
            u = p
    branches: List[Dict[str, Any]] = []
    for k, nb in used.items():
        if len(nb) >= 3 and not k.startswith("P:"):
            branches.append(
                {
                    "at": [round(g.xy[k][0], 3), round(g.xy[k][1], 3)],
                    "fromDriverMm": round(dist[k], 3),
                    "ways": len(nb),
                }
            )
    branches.sort(key=lambda b: float(b["fromDriverMm"]))
    # merge junction points closer than 0.05 mm (a via with several track ends)
    merged: List[Dict[str, Any]] = []
    for b in branches:
        if merged and math.dist(merged[-1]["at"], b["at"]) < 0.05:
            continue
        merged.append(b)
    return {"lengths": lengths, "branchPoints": merged}


# --------------------------------------------------------------------------- coupling


def parallel_overlap(
    a1: Pt, a2: Pt, wa: float, b1: Pt, b2: Pt, wb: float, max_gap: float
) -> Optional[Tuple[float, float]]:
    """(parallel length, edge-to-edge gap) of two near-parallel segments within ``max_gap``
    edge to edge, else None."""
    ax, ay = a2[0] - a1[0], a2[1] - a1[1]
    la = math.hypot(ax, ay)
    lb = math.dist(b1, b2)
    if la < 1e-6 or lb < 1e-6:
        return None
    ux, uy = ax / la, ay / la
    bx, by = (b2[0] - b1[0]) / lb, (b2[1] - b1[1]) / lb
    cos = abs(ux * bx + uy * by)
    if cos < math.cos(math.radians(PARALLEL_DEG)):
        return None
    t1 = (b1[0] - a1[0]) * ux + (b1[1] - a1[1]) * uy
    t2 = (b2[0] - a1[0]) * ux + (b2[1] - a1[1]) * uy
    lo, hi = max(0.0, min(t1, t2)), min(la, max(t1, t2))
    if hi - lo <= 1e-6:
        return None

    # perpendicular offsets of b's overlapped part from a's line
    def off(t: float) -> float:
        s = (t - t1) / (t2 - t1) if abs(t2 - t1) > 1e-12 else 0.0
        px, py = b1[0] + s * (b2[0] - b1[0]), b1[1] + s * (b2[1] - b1[1])
        return abs((px - a1[0]) * uy - (py - a1[1]) * ux)

    perp = min(off(lo), off(hi))
    gap = perp - wa / 2 - wb / 2
    if gap > max_gap + 1e-9:
        return None
    return (hi - lo, max(gap, 0.0))


def _group_of(net: str, groups: Optional[Dict[str, List[str]]], rules: Any) -> Optional[str]:
    if groups:
        for name, pats in groups.items():
            if any(net == p or fnmatch.fnmatchcase(net, p) for p in pats):
                return name
        return None
    return rules.class_of(net) if rules is not None else None


# --------------------------------------------------------------------------- the tool


class NetTopologyCommands:
    def __init__(self, board_provider: Callable[[], Any]) -> None:
        self._board = board_provider

    @property
    def board(self) -> Any:
        return self._board()

    # ------------------------------------------------------------------ board reading
    def _copper(self, board: Any) -> Tuple[Dict[str, List], Dict[str, List], Dict[str, List]]:
        import pcbnew

        cu = {lid: board.GetLayerName(lid) for lid in board.GetEnabledLayers().CuStack()}
        tracks: Dict[str, List] = defaultdict(list)
        vias: Dict[str, List] = defaultdict(list)
        pads: Dict[str, List] = defaultdict(list)
        for t in board.GetTracks():
            n = t.GetNetname() or ""
            if not n:
                continue
            uid = t.m_Uuid.AsString()
            if t.GetClass() == "PCB_VIA":
                p = t.GetPosition()
                try:
                    w = cg.mm(t.GetWidth(pcbnew.F_Cu))
                except TypeError:
                    w = cg.mm(t.GetWidth())
                vias[n].append((uid, (cg.mm(p.x), cg.mm(p.y)), w / 2))
                continue
            L = cu.get(t.GetLayer())
            if L is None:
                continue
            a, b = t.GetStart(), t.GetEnd()
            tracks[n].append(
                (uid, (cg.mm(a.x), cg.mm(a.y)), (cg.mm(b.x), cg.mm(b.y)), cg.mm(t.GetWidth()), L)
            )
        for fp in board.GetFootprints():
            for pad in fp.Pads():
                n = pad.GetNetname() or ""
                if not n:
                    continue
                shapes = cg.pad_shapes(board, pad, pcbnew, cu)
                if not shapes:
                    continue
                p = pad.GetPosition()

                def contains(x, y, L, _s=shapes):
                    return any(L in s.layers and s.distance(x, y) <= 1e-6 for s in _s)

                layers = {L for s in shapes for L in s.layers}
                label = f"{fp.GetReference()}.{pad.GetNumber()}"
                try:
                    ptype = str(pad.GetPinType() or "")
                except Exception:
                    ptype = ""
                pads[n].append(
                    {
                        "label": label,
                        "ref": fp.GetReference(),
                        "xy": (cg.mm(p.x), cg.mm(p.y)),
                        "contains": contains,
                        "layers": layers,
                        "type": ptype,
                        "count": len(list(fp.Pads())),
                    }
                )
        return tracks, vias, pads

    def _graph(self, net: str, tracks, vias, pads) -> CopperGraph:
        return build_graph(
            tracks.get(net, []),
            vias.get(net, []),
            [(p["label"], p["xy"], p["contains"], p["layers"]) for p in pads.get(net, [])],
            self._zone_tests(net),
        )

    def _zone_tests(self, net: str) -> List[Tuple[str, Any]]:
        import pcbnew

        board = self.board
        out: List[Tuple[str, Any]] = []
        for z in board.Zones():
            try:
                if z.GetIsRuleArea() or z.GetNetname() != net:
                    continue
                for lid in z.GetLayerSet().CuStack():

                    def inside(x, y, _z=z, _l=lid):
                        pt = pcbnew.VECTOR2I(pcbnew.FromMM(x), pcbnew.FromMM(y))
                        return bool(_z.HitTestFilledArea(_l, pt))

                    out.append((board.GetLayerName(lid), inside))
            except Exception:
                continue
        return out

    def _driver(
        self, net: str, pads, drivers: Dict[str, str]
    ) -> Tuple[Optional[Dict[str, Any]], str, Optional[Dict[str, Any]]]:
        """(driver pad, how, series {resistor, sourceNet, sourceDriver})."""
        plist = pads.get(net, [])
        if net in drivers:
            hit = [p for p in plist if p["label"] == drivers[net]]
            if hit:
                return hit[0], "given", None
        outs = [p for p in plist if p["type"] in OUTPUT_TYPES and p["count"] > 2]
        strict = [p for p in outs if p["type"] in ("output", "tri_state", "power_out")]
        if strict or outs:
            return (strict or outs)[0], "pin type " + (strict or outs)[0]["type"], None
        # a series resistor whose other side meets an output pin (or a given driver)
        for p in plist:
            if p["count"] != 2 or not RESISTOR_RE.match(p["ref"]):
                continue
            for other_net, opads in pads.items():
                if other_net == net:
                    continue
                twin = [q for q in opads if q["ref"] == p["ref"]]
                if not twin:
                    continue
                src = None
                if other_net in drivers:
                    src = next((q for q in opads if q["label"] == drivers[other_net]), None)
                if src is None:
                    cands = [q for q in opads if q["type"] in OUTPUT_TYPES and q["count"] > 2]
                    src = cands[0] if cands else None
                if src is None and len(opads) == 2:
                    # no pin types (#126): a short source net R -> one other pin is a series
                    # termination whatever that pin is
                    src = next(q for q in opads if q is not twin[0])
                if src is not None:
                    return (
                        p,
                        "series resistor " + p["ref"],
                        {"resistor": p, "sourceNet": other_net, "twin": twin[0], "source": src},
                    )
        big = sorted(plist, key=lambda p: (-p["count"], p["label"]))
        return (big[0] if big else None), "largest part", None

    def _series_on_driver_net(self, net, driver, pads, zone_nets=()) -> Optional[Dict[str, Any]]:
        """When the analysed net is the source side: a 2-pad resistor on it whose other pad is
        on a signal net that continues to an IC (a pull-up / divider to a rail is not one)."""
        for p in pads.get(net, []):
            if p is driver or p["count"] != 2 or not RESISTOR_RE.match(p["ref"]):
                continue
            for other_net, opads in pads.items():
                if other_net == net or not any(q["ref"] == p["ref"] for q in opads):
                    continue
                if (
                    other_net in zone_nets
                    or other_net.startswith(("+", "-"))
                    or GROUND_RE.match(other_net)
                ):
                    continue
                if any(q["count"] > 2 for q in opads if q["ref"] != p["ref"]):
                    return {"resistor": p, "loadNet": other_net}
        return None

    def net_topology(self, params: Dict[str, Any]) -> Dict[str, Any]:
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
            groups = params.get("groups")
            if groups is not None and (
                not isinstance(groups, dict)
                or not all(
                    isinstance(v, list) and all(isinstance(x, str) for x in v)
                    for v in groups.values()
                )
            ):
                raise ValueError('groups must be {name: [net globs]}, e.g. {"clock": ["*CLK*"]}')
            drivers = params.get("drivers") or {}
            if not isinstance(drivers, dict):
                raise ValueError('drivers must be {net: "REF.PAD"}')
            coupling_mm = float(params.get("couplingMm", 0.5))
            min_par = float(params.get("minParallelMm", 1.0))
            min_pads = int(params.get("minPads", 3))
            near_frac = float(params.get("nearEndFraction", 0.5))
            term_max = float(params.get("terminationMaxMm", 5.0))
            report = str(params.get("report") or "both")
            if report not in ("both", "trees", "coupling"):
                raise ValueError("report must be 'both', 'trees' or 'coupling'")
            if not 0 < coupling_mm <= 10 or min_par < 0 or min_pads < 2:
                raise ValueError("couplingMm must be in (0, 10], minParallelMm >= 0, minPads >= 2")
        except (TypeError, ValueError) as exc:
            return _fail("Invalid net_topology request", str(exc))
        try:
            try:
                path = board.GetFileName() or None
            except Exception:
                path = None
            rules = cg.Rules(board, path)
            tracks, vias, pads = self._copper(board)
            zone_nets = {
                z.GetNetname() for z in board.Zones() if not z.GetIsRuleArea() and z.GetNetname()
            }

            def selected(n: str) -> bool:
                if nets and not any(n == p or fnmatch.fnmatchcase(n, p) for p in nets):
                    return False
                if classes and not (set(rules.classes_of(n)) & set(classes)):
                    return False
                return True

            limit = resolve_limit(params, default=10)
            out: Dict[str, Any] = {"success": True}
            if report in ("both", "trees"):
                rows = self._trees(
                    board,
                    pads,
                    tracks,
                    vias,
                    drivers,
                    zone_nets,
                    selected,
                    bool(nets or classes),
                    min_pads,
                    near_frac,
                    term_max,
                    rules,
                )
                flagged = [r for r in rows if r.get("flags")]
                out["trees"] = {
                    "nets": len(rows),
                    "flagged": len(flagged),
                    "items": (flagged + [r for r in rows if not r.get("flags")])[
                        : limit if limit is not None else None
                    ],
                }
            if report in ("both", "coupling"):
                pairs = self._coupling(
                    board,
                    tracks,
                    rules,
                    groups,
                    selected if (nets or classes) else None,
                    coupling_mm,
                    min_par,
                    zone_nets,
                    params.get("victims"),
                    params.get("aggressors"),
                )
                out["coupling"] = {
                    "pairs": len(pairs),
                    "couplingMm": coupling_mm,
                    "items": pairs if limit is None else pairs[:limit],
                }
        except Exception as exc:
            logger.exception("net_topology failed")
            return _fail("net_topology failed", f"{type(exc).__name__}: {exc}")
        out["seconds"] = round(time.time() - t0, 2)
        parts = []
        if "trees" in out:
            parts.append(
                f"{out['trees']['nets']} multi-load net(s), {out['trees']['flagged']} flagged"
            )
        if "coupling" in out:
            parts.append(f"{out['coupling']['pairs']} coupled pair(s) within {coupling_mm:g} mm")
        out["message"] = "; ".join(parts)
        return out

    # ------------------------------------------------------------------ trees
    def _trees(
        self,
        board,
        pads,
        tracks,
        vias,
        drivers,
        zone_nets,
        selected,
        explicit,
        min_pads,
        near_frac,
        term_max,
        rules=None,
    ) -> List[Dict[str, Any]]:
        rows = []
        power: Set[str] = set()
        try:
            from utils.route_audit import power_classes

            power = set(power_classes(rules.resolver)) if rules is not None else set()
        except Exception:
            power = set()
        if rules is None:
            explicit = True
        for net in sorted(pads):
            plist = pads[net]
            if len(plist) < min_pads or not selected(net):
                continue
            if not explicit and (
                net in zone_nets
                or len(plist) > 16
                or net.startswith(("unconnected", "+", "-"))
                or GROUND_RE.match(net)
                or set(rules.classes_of(net)) & power
            ):
                continue
            drv, how, series = self._driver(net, pads, drivers)
            if drv is None:
                continue
            g = self._graph(net, tracks, vias, pads)
            loads = [p["label"] for p in plist if p is not drv]
            rep = tree_report(g, drv["label"], loads)
            row: Dict[str, Any] = {
                "net": net,
                "driver": drv["label"],
                "driverFrom": how,
                "loads": {
                    k: v
                    for k, v in sorted(
                        rep["lengths"].items(), key=lambda kv: (kv[1] is None, kv[1] or 0)
                    )
                },
                "branchPoints": rep["branchPoints"][:6],
            }
            flags: List[Dict[str, Any]] = []
            missing = [k for k, v in rep["lengths"].items() if v is None]
            if missing:
                flags.append({"flag": "notConnected", "loads": missing[:6]})
            if series is not None:
                src_g = self._graph(series["sourceNet"], tracks, vias, pads)
                d, _ = src_g.dijkstra("P:" + series["source"]["label"])
                td = d.get("P:" + series["twin"]["label"])
                row["termination"] = {
                    "resistor": series["resistor"]["ref"],
                    "sourceNet": series["sourceNet"],
                    "sourceDriver": series["source"]["label"],
                    "terminationFromDriverMm": None if td is None else round(td, 3),
                }
                # IC / connector pins only: a filter cap or a divider resistor is no load
                ic = {p["label"] for p in plist if p["count"] > 2}
                if td is not None and td > term_max and ic:
                    flags.append({"flag": "terminationFar", "mm": round(td, 2), "maxMm": term_max})
                lens = {k: v for k, v in rep["lengths"].items() if v is not None and k in ic}
                if len(lens) >= 2:
                    far = max(lens.values())
                    near = [k for k, v in lens.items() if v < near_frac * far]
                    if near:
                        flags.append(
                            {
                                "flag": "nearEndLoad",
                                "loads": near[:6],
                                "farthestMm": far,
                                "hint": "near-end load on a series-terminated line sees the "
                                "half-amplitude step: daisy-chain to the far end or terminate "
                                "at the load",
                            }
                        )
            else:
                own = self._series_on_driver_net(net, drv, pads, zone_nets)
                if own is not None:
                    rlabel = own["resistor"]["label"]
                    rlen = rep["lengths"].get(rlabel)
                    row["termination"] = {
                        "resistor": own["resistor"]["ref"],
                        "loadNet": own["loadNet"],
                        "terminationFromDriverMm": rlen,
                    }
                    if rlen is not None and rlen > term_max:
                        flags.append({"flag": "terminationFar", "mm": rlen, "maxMm": term_max})
                    ic = {p["label"] for p in plist if p["count"] > 2}
                    before = [k for k in rep["lengths"] if k in ic]
                    if before:
                        flags.append(
                            {
                                "flag": "loadBeforeTermination",
                                "loads": before[:6],
                                "hint": f"these pads sit on the driver side of {own['resistor']['ref']}",
                            }
                        )
            if flags:
                row["flags"] = flags
            rows.append(row)
        return rows

    # ------------------------------------------------------------------ coupling
    def _coupling(
        self,
        board,
        tracks,
        rules,
        groups,
        selected,
        coupling_mm,
        min_par,
        zone_nets,
        victims,
        aggressors,
    ) -> List[Dict[str, Any]]:
        segs = []
        for net, lst in tracks.items():
            if net in zone_nets or (selected is not None and not selected(net)):
                continue
            grp = _group_of(net, groups, rules)
            if grp is None:
                continue
            for tid, a, b, w, L in lst:
                segs.append((net, grp, a, b, w, L, tid))
        cell = 2.0
        buckets: Dict[Tuple[str, int, int], List[int]] = defaultdict(list)
        for i, (_n, _g, a, b, w, L, _t) in enumerate(segs):
            m = w / 2 + coupling_mm
            for ix in range(
                int(math.floor((min(a[0], b[0]) - m) / cell)),
                int(math.floor((max(a[0], b[0]) + m) / cell)) + 1,
            ):
                for iy in range(
                    int(math.floor((min(a[1], b[1]) - m) / cell)),
                    int(math.floor((max(a[1], b[1]) + m) / cell)) + 1,
                ):
                    buckets[(L, ix, iy)].append(i)
        acc: Dict[Tuple[str, str, str], Dict[str, Any]] = {}
        seen: Set[Tuple[int, int]] = set()
        for idxs in buckets.values():
            for x in range(len(idxs)):
                i = idxs[x]
                for y in range(x + 1, len(idxs)):
                    j = idxs[y]
                    si, sj = segs[i], segs[j]
                    if si[1] == sj[1] or si[0] == sj[0]:
                        continue
                    key = (min(i, j), max(i, j))
                    if key in seen:
                        continue
                    seen.add(key)
                    ov = parallel_overlap(si[2], si[3], si[4], sj[2], sj[3], sj[4], coupling_mm)
                    if ov is None:
                        continue
                    (na, ga, ia), (nb, gb, ib) = sorted([(si[0], si[1], i), (sj[0], sj[1], j)])
                    k = (na, nb, si[5])
                    row = acc.setdefault(
                        k,
                        {"len": 0.0, "gap": math.inf, "groups": (ga, gb), "mid": {na: [], nb: []}},
                    )
                    row["len"] += ov[0]
                    row["gap"] = min(row["gap"], ov[1])
                    for idx, nm in ((ia, na), (ib, nb)):
                        s = segs[idx]
                        row["mid"][nm].append(((s[2][0] + s[3][0]) / 2, (s[2][1] + s[3][1]) / 2))
        planes = _PlaneLookup(board)
        out = []
        for (na, nb, L), row in acc.items():
            if row["len"] < min_par:
                continue
            ga, gb = row["groups"]
            item: Dict[str, Any] = {
                "layer": L,
                "parallelMm": round(row["len"], 2),
                "minGapMm": round(row["gap"], 3),
            }
            pair = [(na, ga), (nb, gb)]
            if victims or aggressors:
                vs, ag = set(victims or []), set(aggressors or [])
                if ga in vs and (not ag or gb in ag):
                    v, a = (na, ga), (nb, gb)
                elif gb in vs and (not ag or ga in ag):
                    v, a = (nb, gb), (na, ga)
                elif not vs and ga in ag:
                    v, a = (nb, gb), (na, ga)
                elif not vs and gb in ag:
                    v, a = (na, ga), (nb, gb)
                else:
                    continue
                item.update(victim=v[0], victimGroup=v[1], aggressor=a[0], aggressorGroup=a[1])
            else:
                item.update(nets=[na, nb], groups=[ga, gb])
            item["refPlane"] = {n: planes.under(L, row["mid"][n]) for n, _g in pair}
            out.append(item)
        out.sort(key=lambda r: -r["parallelMm"])
        return out


class _PlaneLookup:
    """The copper layer next to ``layer`` (nearest first) that carries a zone under a point."""

    def __init__(self, board: Any) -> None:
        import pcbnew

        self.pcbnew = pcbnew
        self.stack = [(lid, board.GetLayerName(lid)) for lid in board.GetEnabledLayers().CuStack()]
        self.zones = [z for z in board.Zones() if not z.GetIsRuleArea() and z.GetNetname()]

    def under(self, layer: str, pts: Sequence[Pt]) -> Optional[str]:
        names = [n for _, n in self.stack]
        if layer not in names or not pts:
            return None
        i = names.index(layer)
        order = sorted((k for k in range(len(names)) if k != i), key=lambda k: abs(k - i))
        votes: Dict[str, int] = defaultdict(int)
        pcb = self.pcbnew
        for x, y in pts[:20]:
            pt = pcb.VECTOR2I(pcb.FromMM(x), pcb.FromMM(y))
            for k in order:
                lid, name = self.stack[k]
                hit = None
                for z in self.zones:
                    try:
                        if z.IsOnLayer(lid) and z.HitTestFilledArea(lid, pt):
                            hit = f"{name} ({z.GetNetname()})"
                            break
                    except Exception:
                        continue
                if hit:
                    votes[hit] += 1
                    break
            else:
                votes["none"] += 1
        return max(votes, key=lambda h: votes[h]) if votes else None


def net_topology_routes(board_provider: Callable[[], Any]) -> Dict[str, Callable]:
    cmds = NetTopologyCommands(board_provider)
    return {"net_topology": cmds.net_topology}


__all__ = ["CopperGraph", "build_graph", "parallel_overlap", "tree_report", "net_topology_routes"]
