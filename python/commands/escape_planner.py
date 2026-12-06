"""Escape planner for fine-pitch ICs (MCP_UPGRADE_SPEC 3.4 step 2 and 3.5 part 2; MCP_WISHLIST
``plan_escapes`` / ``reserve_escapes``). Pure geometry: shapely + numpy, no pcbnew.

Port of the routability lab's ``tools/plan_escapes.py`` (TritonRoute-style pin access), with
the *joint* planner of spec 3.5 part 2 on top:

* **Demands.** Every used pin of the IC that still needs an escape -- signal pins and, with
  ``include_plane_pins``, the pins of plane nets (a net with a copper zone on another layer
  under the pin) in the **same** problem. A plane pin needs a via (or a direct link to a
  same-net pad / its own exposed pad); a signal pin may also end in a bare stub.
* **Candidates per pin** (each checked against every other-net pad, the copper given as
  obstacles, the board edge, hole clearance and hole-to-hole, and never a via in an SMD pad):

  - ``stub`` / ``via``: straight out of the pad end (0.2-1.6 mm), optionally with a
    45-degree jog either way, ending bare or in a via (the lab's candidates);
  - ``edge``: a short stub out, then a leg sideways along the package edge to a via, also
    tucked back under the package edge (v2's hand answer at U401.50: the signal jogs to a
    via under the edge while the plane pin takes a via beside it);
  - ``inward``: from the pad's inner end inward under the body to a via;
  - ``direct``: a link to a same-net pad of another part within 2.6 mm (a decap);
  - ``ep``: a short stub onto the IC's own exposed pad of the same net.
* **Score**: ``BASE`` (20) for any legal escape (+10 for a signal pin), +10 on the planned
  layer (+6 off it), minus 2 x stub length, so the search first maximises the number of pins
  served and then prefers short stubs.
* **Selection**: the lab's second-order DP around the package ring (conflicts between pins
  i, i+1 and i, i+2), the closing pairs and all near pairs repaired, then an **exact local
  search** (branch and bound, a small CSP) over each unserved pin and its competing
  neighbours within ``joint_mm``: one exit per pin, no conflicts, most pins served, then the
  best score. This is what finds joint answers that one-pin-at-a-time ordering cannot (E15).

Inputs are plain records (:class:`PadRec`, :class:`CopperRec`) built by the board extractor in
``commands/completion.py``; output is a JSON-ready plan::

    {ref: {"commits": [{pin, net, kind, layer, poly: [[x, y], ...], width,
                        via: {x, y, d, drill} | None, plane, plan}],
           "unplanned": [{pin, net, candidates}], "lockedPins": [...], "pitch"}}
"""

from __future__ import annotations

import math
from bisect import bisect_left
from collections import defaultdict
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

try:
    import numpy as np
    from shapely.geometry import LineString, Point, box
    from shapely.strtree import STRtree

    _IMPORT_ERROR: Optional[str] = None
except ImportError as _exc:  # pragma: no cover - depends on the environment
    _IMPORT_ERROR = f"the escape planner needs shapely and numpy: {_exc}"

STUBS = (0.2, 0.35, 0.5, 0.7, 0.9, 1.1, 1.3, 1.6)
JOGS = (0.0, 0.3, 0.5)
EDGE_OUT = (0.25, 0.35, 0.5)
EDGE_SIDE = (0.4, 0.65, 0.9, 1.3)
EDGE_TUCK = (0.0, 0.35, 0.5, 0.7)
INWARD = (0.4, 0.7, 1.0, 1.3)
CORNER = (0.2, 0.35, 0.5)
LANE_MM = 0.8
# the joint search's finer sets (spec 3.5 part 2: v2's U401.50 answer is out 0.075, 45 degrees,
# 0.6 along the edge, 45 degrees back under the package edge to a via)
EXT_OUT = (0.075, 0.15, 0.25, 0.35)
EXT_DIAG = (0.0, 0.175, 0.25)
EXT_SIDE = (0.4, 0.6, 0.8, 1.0, 1.3)
EXT_TUCK = (0.0, 0.35, 0.5, 0.7)
EXT_JOGS = (0.0, 0.2, 0.3, 0.35, 0.5)
JOINT_OPTIONS = 60
DIRECT_MM = 2.6
BASE = 20.0
SIGNAL_BONUS = 10.0
KEEP_PER_KIND = {"direct": 3, "ep": 2, "stub": 8, "via": 8, "edge": 8, "inward": 4, "corner": 4}
VIA_SMD_MARGIN = 0.05
QUERY_PAD = 0.8
DEFAULT_MAX_PITCH = 0.66
DEFAULT_JOINT_MM = 1.6
JOINT_MAX_PINS = 8
JOINT_NODE_BUDGET = 250_000


@dataclass
class PadRec:
    """One pad. ``layer``: the copper layer of an SMD pad (None for a through-hole pad);
    ``layers``: every copper layer it occupies; ``esc``: unit vector out of the package along
    the pad's long axis (None for pads without one); ``geom``: board-extent shapely shape.
    ``width``/``clearance``/``via``/``drill``: the net's class rules (mm)."""

    ref: str
    num: str
    net: str
    x: float
    y: float
    w: float
    h: float
    layer: Optional[str]
    layers: frozenset
    esc: Optional[Tuple[float, float]] = None
    geom: Any = None
    drill: float = 0.0
    width: float = 0.15
    clearance: float = 0.15
    via: float = 0.45
    via_drill: float = 0.2
    served: bool = False
    locked_copper: bool = False

    @property
    def smd(self) -> bool:
        return self.layer is not None

    @property
    def used(self) -> bool:
        return bool(self.net) and not self.net.lower().startswith("unconnected")

    @property
    def label(self) -> str:
        return f"{self.ref}.{self.num}"


@dataclass
class CopperRec:
    """An existing track (``kind`` track, on ``layers`` = {its layer}) or via (all layers)."""

    geom: Any
    net: str
    layers: frozenset
    kind: str = "track"
    drill: float = 0.0
    locked: bool = False
    center: Optional[Tuple[float, float]] = None


@dataclass
class Rules:
    hole_clearance: float = 0.25
    hole_to_hole: float = 0.25
    edge_clearance: float = 0.3
    min_via: float = 0.6
    min_via_drill: float = 0.3
    default_width: float = 0.0
    default_via: float = 0.0
    default_drill: float = 0.0


@dataclass
class _Cand:
    pts: List[Tuple[float, float]]
    via: Optional[Tuple[float, float, float, float]]  # x, y, diameter, drill
    w: float
    clr: float
    length: float
    kind: str
    layer: str
    score: float = 0.0
    geom: Any = None
    line: Any = None
    lane: Any = None
    target: Optional[str] = None


@dataclass
class ICPlan:
    commits: List[Dict[str, Any]] = field(default_factory=list)
    unplanned: List[Dict[str, Any]] = field(default_factory=list)
    locked_pins: List[str] = field(default_factory=list)
    pitch: float = 0.0
    joint: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        out: Dict[str, Any] = {
            "commits": self.commits,
            "unplanned": self.unplanned,
            "lockedPins": self.locked_pins,
            "pitch": round(self.pitch, 3),
        }
        if self.joint:
            out["joint"] = self.joint
        return out


def patience_piles(seq: Sequence[float]) -> List[List[int]]:
    tops: List[float] = []
    piles: List[List[int]] = []
    for i, x in enumerate(seq):
        k = bisect_left(tops, x)
        if k == len(tops):
            tops.append(x)
            piles.append([i])
        else:
            tops[k] = x
            piles[k].append(i)
    return piles


def fine_pitch_groups(
    pads: Sequence[PadRec],
    refs: Optional[Sequence[str]] = None,
    max_pitch: float = DEFAULT_MAX_PITCH,
) -> Dict[str, Tuple[List[PadRec], float]]:
    """``{ref: (escapable SMD pads, pitch)}`` for the parts with >= 6 single-layer pads that
    have an escape direction and a pad pitch <= ``max_pitch`` (QFP/QFN/fine-pitch
    connectors)."""
    by: Dict[str, List[PadRec]] = defaultdict(list)
    for p in pads:
        by[p.ref].append(p)
    out: Dict[str, Tuple[List[PadRec], float]] = {}
    wanted = set(refs) if refs else None
    for ref, ps in by.items():
        if wanted is not None and ref not in wanted:
            continue
        esc = [p for p in ps if p.esc is not None and p.smd]
        if len(esc) < 6:
            continue
        pitch = 9.0
        for i, a in enumerate(esc):
            for b in esc[i + 1 :]:
                d = math.hypot(a.x - b.x, a.y - b.y)
                if d < pitch:
                    pitch = d
        if pitch <= max_pitch:
            out[ref] = (esc, pitch)
    return out


class EscapePlanner:
    """Plan escapes on one board (see module docstring).

    ``pads``: every pad of the board (all are obstacles). ``copper``: the tracks/vias that are
    obstacles (the caller passes all of them for ``fixedAll``, else the locked ones).
    ``outline``: the board's shapely area. ``plane_regions``: ``{net: [(layer, polygon)]}`` of
    copper zones, which makes a pin of that net a plane pin where a zone on another layer lies
    under it. ``rules``: board-wide hole / edge rules.
    """

    def __init__(
        self,
        pads: Sequence[PadRec],
        copper: Sequence[CopperRec],
        outline: Any,
        rules: Optional[Rules] = None,
        plane_regions: Optional[Dict[str, List[Tuple[str, Any]]]] = None,
    ) -> None:
        if _IMPORT_ERROR:
            raise RuntimeError(_IMPORT_ERROR)
        self.pads = list(pads)
        self.rules = rules or Rules()
        self.outline = outline
        self._inner = None
        if outline is not None:
            try:
                self._inner = outline.buffer(-self.rules.edge_clearance)
            except Exception:
                self._inner = None
        self.plane_regions = plane_regions or {}
        self.by_net: Dict[str, List[PadRec]] = defaultdict(list)
        for p in self.pads:
            if p.geom is None:
                p.geom = box(p.x - p.w / 2, p.y - p.h / 2, p.x + p.w / 2, p.y + p.h / 2)
            self.by_net[p.net].append(p)
        self.net_clr: Dict[str, float] = {}
        for p in self.pads:
            if p.net:
                self.net_clr[p.net] = max(self.net_clr.get(p.net, 0.0), p.clearance)
        # obstacles: pads then copper, one STRtree (committed copper is appended in a list)
        self._obs: List[Tuple[str, Any, Any]] = [("pad", p, p.geom) for p in self.pads]
        self._obs += [("cu", c, c.geom) for c in copper]
        self._tree = STRtree([o[2] for o in self._obs])
        self.committed: List[Tuple[str, Any, Any]] = []
        self._wide: Dict[int, List[_Cand]] = {}
        self._ext: Dict[int, List[_Cand]] = {}
        self._pin_ctx: Dict[int, Tuple[str, bool, bool]] = {}
        # pins that must leave through a via (no bare stub): REF.PAD labels
        self.via_only: Set[str] = set()
        # prove every chosen escape reaches a free lane (MCP_ISSUES #100)
        self.prove_lanes = True
        names: Set[str] = {"F.Cu", "B.Cu"}
        for p in self.pads:
            names |= set(p.layers)
        for c in copper:
            names |= set(c.layers)
        for regions in self.plane_regions.values():
            names |= {layer for layer, _ in regions}
        self.layers = sorted(names)
        self.exposed: Dict[str, PadRec] = {}
        by: Dict[str, List[PadRec]] = defaultdict(list)
        for p in self.pads:
            by[p.ref].append(p)
        for ref, qs in by.items():
            if len(qs) < 6:
                continue
            areas = sorted(q.w * q.h for q in qs)
            big = max(qs, key=lambda q: q.w * q.h)
            if big.w * big.h >= 4 * areas[len(areas) // 2] and big.net:
                self.exposed[ref] = big

    # ------------------------------------------------------------------ helpers

    def is_plane_pin(self, p: PadRec) -> bool:
        regions = self.plane_regions.get(p.net)
        if not regions:
            return False
        pt = Point(p.x, p.y)
        for layer, poly in regions:
            if layer == p.layer:
                continue
            try:
                if poly.contains(pt):
                    return True
            except Exception:
                continue
        return False

    def _near(self, geom: Any) -> List[Tuple[str, Any, Any]]:
        out = [self._obs[i] for i in self._tree.query(geom.buffer(QUERY_PAD))]
        for o in self.committed:
            if o[2].distance(geom) < QUERY_PAD:
                out.append(o)
        return out

    def _clr(self, cand: _Cand, net: str) -> float:
        return max(cand.clr, self.net_clr.get(net, 0.0))

    def legal(self, p: PadRec, c: _Cand, ignore_ep: bool = False) -> bool:
        line = c.line
        vdisc = None
        vpt = None
        if c.via is not None:
            vx, vy, vd, vdr = c.via
            vpt = Point(vx, vy)
            vdisc = vpt.buffer(vd / 2, 16)
            if self.outline is not None and not self.outline.contains(
                vpt.buffer(vd / 2 + self.rules.edge_clearance)
            ):
                return False
        if self._inner is not None and line is not None:
            try:
                if not self._inner.contains(line):
                    return False
            except Exception:
                return False
        whole = line if vdisc is None else (vdisc if line is None else line.union(vdisc))
        rules = self.rules
        ep = self.exposed.get(p.ref)
        for kind, o, g in self._near(whole):
            if kind == "pad":
                q: PadRec = o
                if vdisc is not None and q.smd and g.buffer(VIA_SMD_MARGIN).intersects(vdisc):
                    return False  # never a via in an SMD pad (own net included)
                if q is p or q.net == p.net:
                    if vpt is not None and q.drill > 0:
                        if vpt.distance(Point(q.x, q.y)) < q.drill / 2 + c.via[3] / 2 + rules.hole_to_hole - 1e-6:  # type: ignore[index]
                            return False
                    continue
                if ignore_ep and ep is not None and q is ep:
                    continue
                clr = self._clr(c, q.net)
                if line is not None and c.layer in q.layers and g.distance(line) < clr - 1e-6:
                    return False
                if vdisc is not None:
                    vx, vy, vd, vdr = c.via  # type: ignore[misc]
                    need = max(vd / 2 + clr, vdr / 2 + rules.hole_clearance)
                    if g.distance(vpt) < need - 1e-6:
                        return False
                    if q.drill > 0 and vpt.distance(Point(q.x, q.y)) < q.drill / 2 + vdr / 2 + rules.hole_to_hole - 1e-6:  # type: ignore[union-attr]
                        return False
                continue
            cu = o
            if cu.net == p.net:
                if vpt is not None and cu.kind == "via" and cu.center is not None:
                    if math.dist(cu.center, (vpt.x, vpt.y)) < cu.drill / 2 + c.via[3] / 2 + rules.hole_to_hole - 1e-6:  # type: ignore[index]
                        return False
                continue
            clr = self._clr(c, cu.net)
            if line is not None and (cu.kind == "via" or c.layer in cu.layers):
                if g.distance(line) < clr - 1e-6:
                    return False
            if vdisc is not None:
                vx, vy, vd, vdr = c.via  # type: ignore[misc]
                need = max(vd / 2 + clr, vdr / 2 + rules.hole_clearance)
                if g.distance(vpt) < need - 1e-6:
                    return False
                if cu.kind == "via" and cu.center is not None:
                    if (
                        math.dist(cu.center, (vx, vy))
                        < cu.drill / 2 + vdr / 2 + rules.hole_to_hole - 1e-6
                    ):
                        return False
        return True

    def _finish(self, c: _Cand) -> _Cand:
        c.line = LineString(c.pts).buffer(c.w / 2, 6) if len(c.pts) >= 2 else None
        g = c.line
        if c.via is not None:
            disc = Point(c.via[0], c.via[1]).buffer(c.via[2] / 2, 16)
            g = disc if g is None else g.union(disc)
        c.geom = g
        if c.via is None and c.kind == "stub" and len(c.pts) >= 2:
            # a bare stub is only an escape if the router can go on from its end: reserve a
            # lane straight on (other escapes must keep clear of it)
            (ax, ay), (bx, by) = c.pts[-2], c.pts[-1]
            d = math.hypot(bx - ax, by - ay) or 1.0
            ux, uy = (bx - ax) / d, (by - ay) / d
            c.lane = LineString([(bx, by), (bx + ux * LANE_MM, by + uy * LANE_MM)]).buffer(
                c.w / 2, 6
            )
        return c

    def conflict(self, a: Optional[_Cand], na: str, b: Optional[_Cand], nb: str) -> bool:
        """True when candidates ``a`` (net na) and ``b`` (net nb) of two pins cannot coexist."""
        if a is None or b is None or na == nb:
            if a is not None and b is not None and a.via and b.via:
                # same net: still hole-to-hole
                return (
                    math.hypot(a.via[0] - b.via[0], a.via[1] - b.via[1])
                    < a.via[3] / 2 + b.via[3] / 2 + self.rules.hole_to_hole - 1e-6
                )
            return False
        clr = max(a.clr, b.clr, self.net_clr.get(na, 0.0), self.net_clr.get(nb, 0.0))
        same_layer = a.layer == b.layer
        if a.line is not None and b.line is not None and same_layer:
            if a.line.distance(b.line) < clr - 1e-6:
                return True
        for x, y in ((a, b), (b, a)):
            if x.lane is not None and y.geom is not None:
                if (same_layer or y.via is not None) and x.lane.distance(y.geom) < clr - 1e-6:
                    return True
        for x, y in ((a, b), (b, a)):
            if x.via is None:
                continue
            vpt = Point(x.via[0], x.via[1])
            need = max(x.via[2] / 2 + clr, x.via[3] / 2 + self.rules.hole_clearance)
            if y.line is not None and vpt.distance(y.line) < need - 1e-6:
                return True
            if y.via is not None:
                d = math.hypot(x.via[0] - y.via[0], x.via[1] - y.via[1])
                if d < x.via[2] / 2 + y.via[2] / 2 + clr - 1e-6:
                    return True
                if d < x.via[3] / 2 + y.via[3] / 2 + self.rules.hole_to_hole - 1e-6:
                    return True
        return False

    # ------------------------------------------------------------------ lane proof

    def _lane_blocker(
        self,
        p: PadRec,
        c: _Cand,
        layer: str,
        a: Tuple[float, float],
        b: Tuple[float, float],
        others: Sequence[Tuple[str, str, _Cand]],
    ) -> Optional[str]:
        """None when a track of ``c``'s width from ``a`` to ``b`` on ``layer`` clears every
        other-net pad, track, via and chosen escape; else what blocks it."""
        seg = LineString([a, b]).buffer(c.w / 2, 6)
        if self._inner is not None:
            try:
                if not self._inner.contains(seg):
                    return "board edge"
            except Exception:
                return "board edge"
        for kind, o, g in self._near(seg):
            if o.net == p.net:
                continue
            if kind == "pad":
                if layer not in o.layers:
                    continue
                if g.distance(seg) < self._clr(c, o.net) - 1e-6:
                    return o.label
                continue
            if o.kind != "via" and layer not in o.layers:
                continue
            if g.distance(seg) < self._clr(c, o.net) - 1e-6:
                return f"{o.kind} [{o.net}]"
        for label, net, oc in others:
            if net == p.net:
                continue
            clr = self._clr(c, net)
            if oc.line is not None and oc.layer == layer and oc.line.distance(seg) < clr - 1e-6:
                return f"escape {label}"
            if oc.via is not None:
                disc = Point(oc.via[0], oc.via[1]).buffer(oc.via[2] / 2, 12)
                if disc.distance(seg) < clr - 1e-6:
                    return f"escape {label}"
        return None

    def lane_proof(
        self, p: PadRec, c: _Cand, plane: bool, others: Sequence[Tuple[str, str, _Cand]]
    ) -> Optional[str]:
        """None when the escape ``c`` of ``p`` reaches a free lane (MCP_ISSUES #100), else the
        most common blocker. A plane via, a direct link and an exposed-pad stub are complete
        escapes. A bare stub needs ``LANE_MM`` of free track on its layer straight on, 45 or
        90 degrees off; a signal via needs ``LANE_MM`` past its rim on some copper layer in one
        of eight directions."""
        if c.kind in ("direct", "ep") or (plane and c.via is not None):
            return None
        tries: List[Tuple[str, Tuple[float, float], Tuple[float, float]]] = []
        if c.via is not None:
            vx, vy, vd = c.via[0], c.via[1], c.via[2]
            length = vd / 2 + LANE_MM
            for layer in sorted(self.layers, key=lambda L: L == c.layer):
                for k in range(8):
                    ang = k * math.pi / 4
                    end = (vx + math.cos(ang) * length, vy + math.sin(ang) * length)
                    tries.append((layer, (vx, vy), end))
        elif len(c.pts) >= 2:
            (ax, ay), (bx, by) = c.pts[-2], c.pts[-1]
            d = math.hypot(bx - ax, by - ay) or 1.0
            ux, uy = (bx - ax) / d, (by - ay) / d
            for ang in (0.0, math.pi / 4, -math.pi / 4, math.pi / 2, -math.pi / 2):
                ca, sa = math.cos(ang), math.sin(ang)
                dx, dy = ux * ca - uy * sa, ux * sa + uy * ca
                tries.append((c.layer, (bx, by), (bx + dx * LANE_MM, by + dy * LANE_MM)))
        else:
            return None
        seen: Dict[str, int] = defaultdict(int)
        for layer, a, b in tries:
            why = self._lane_blocker(p, c, layer, a, b, others)
            if why is None:
                return None
            seen[why] += 1
        return max(seen.items(), key=lambda kv: kv[1])[0] if seen else "no lane"

    def target_dir(self, ref: str, p: PadRec) -> Optional[Tuple[float, float]]:
        others = [q for q in self.by_net[p.net] if q.ref != ref]
        if not others:
            return None
        t = min(others, key=lambda q: abs(q.x - p.x) + abs(q.y - p.y))
        return (t.x, t.y)

    # ------------------------------------------------------------------ candidates

    def _sizes(self, p: PadRec, plane: bool) -> List[Tuple[float, float, float, float]]:
        """(track width, via diameter, via drill, score penalty) variants for a pin: the net
        class first (a power-class via above ``min_via`` shrinks to it, as in the lab), then
        the board's default width/via when smaller (v2's hand escapes at U401 used them)."""
        short = min(p.w, p.h)
        w = round(min(p.width, max(0.1, short)), 3)
        vd, vdr = p.via, p.via_drill
        if plane and vd > self.rules.min_via:
            vd, vdr = self.rules.min_via, min(vdr, self.rules.min_via_drill)
        out = [(w, vd, vdr, 0.0)]
        dw = round(min(w, max(0.1, self.rules.default_width or w)), 3)
        dvd = self.rules.default_via or vd
        dvdr = self.rules.default_drill or vdr
        if dw < w - 1e-6 or dvd < vd - 1e-6:
            out.append((min(w, dw), min(vd, dvd), min(vdr, dvdr), -1.5))
        return out

    def candidates(
        self, ref: str, p: PadRec, want_via: bool, plane: bool, extended: bool = False
    ) -> List[_Cand]:
        assert p.esc is not None and p.layer is not None
        base0 = BASE + (0.0 if plane else SIGNAL_BONUS)
        clr = p.clearance
        ex, ey = p.esc
        nx, ny = -ey, ex
        half = abs(ex) * p.w / 2 + abs(ey) * p.h / 2
        x0, y0 = p.x + ex * half, p.y + ey * half  # outer end of the pad
        xi, yi = p.x - ex * half, p.y - ey * half  # inner end
        start = (x0 - ex * 0.05, y0 - ey * 0.05)
        istart = (xi + ex * 0.05, yi + ey * 0.05)
        L_ = p.layer
        out: List[_Cand] = []

        def add(c: _Cand, ignore_ep: bool = False) -> None:
            self._finish(c)
            if self.legal(p, c, ignore_ep=ignore_ep):
                out.append(c)

        on = 10.0 if want_via else 6.0
        for w, vd, vdr, pen in self._sizes(p, plane):
            base = base0 + pen
            # 1. straight stubs (+ 45-degree jog), bare or via (the lab's candidates); the via
            #    sits at the stub end or one radius beyond it
            for L in STUBS:
                for jog in EXT_JOGS if extended else JOGS:
                    for side in (1, -1) if jog else (0,):
                        pts = [start, (x0 + ex * L, y0 + ey * L)]
                        if jog:
                            s = jog / math.sqrt(2)
                            pts.append(
                                (
                                    pts[-1][0] + ex * s + nx * s * side,
                                    pts[-1][1] + ey * s + ny * s * side,
                                )
                            )
                        length = L + jog
                        if not plane and p.label not in self.via_only:
                            c = _Cand(list(pts), None, w, clr, length, "stub", L_)
                            c.score = base + (6.0 if want_via else 10.0) - 2.0 * length
                            add(c)
                        vx, vy = pts[-1]
                        for off in (vd / 2, 0.0):
                            via = (vx + ex * off, vy + ey * off, vd, vdr)
                            c = _Cand(list(pts), via, w, clr, length, "via", L_)
                            c.score = base + on - 2.0 * length - (0.3 if off == 0.0 else 0.0)
                            add(c)
            # 2. edge: out (optionally with a 45-degree start), sideways along the package
            #    edge, then (optionally) tucked back under the package edge, straight or at
            #    45 degrees, to a via. The extended set (joint search) is finer.
            outs, diags, sides, tucks = (
                (EXT_OUT, EXT_DIAG, EXT_SIDE, EXT_TUCK)
                if extended
                else (EDGE_OUT, (0.0,), EDGE_SIDE, EDGE_TUCK)
            )
            for L in outs:
                for dg in diags:
                    for S in sides:
                        for side in (1, -1):
                            a = (x0 + ex * L, y0 + ey * L)
                            pts0 = [start, a]
                            if dg:
                                a = (
                                    a[0] + ex * dg + nx * dg * side,
                                    a[1] + ey * dg + ny * dg * side,
                                )
                                pts0.append(a)
                            b = (a[0] + nx * S * side, a[1] + ny * S * side)
                            for tuck in tucks:
                                for diag in (False, True) if tuck else (False,):
                                    pts = pts0 + [b]
                                    vx, vy = b
                                    if tuck:
                                        vx = b[0] - ex * tuck + (nx * tuck * side if diag else 0.0)
                                        vy = b[1] - ey * tuck + (ny * tuck * side if diag else 0.0)
                                        pts.append((vx, vy))
                                    length = L + dg * 1.414 + S + tuck * (1.414 if diag else 1.0)
                                    c = _Cand(pts, (vx, vy, vd, vdr), w, clr, length, "edge", L_)
                                    c.score = base + on - 2.0 * length - 0.5
                                    add(c)
            # 3. inward under the body to a via
            for L in INWARD:
                end = (xi - ex * L, yi - ey * L)
                via = (end[0] - ex * vd / 2, end[1] - ey * vd / 2, vd, vdr)
                c = _Cand([istart, end], via, w, clr, L, "inward", L_)
                c.score = base + on - 2.0 * L - 1.0
                add(c)
            # 4. corner: the last pin of a row may leave sideways, past the row's end
            for L in CORNER:
                for side in (1, -1):
                    end = (p.x + nx * side * L, p.y + ny * side * L)
                    for off in (0.0, vd / 2):
                        via = (end[0] + nx * side * off, end[1] + ny * side * off, vd, vdr)
                        c = _Cand([(p.x, p.y), end], via, w, clr, L + off, "corner", L_)
                        c.score = base + on - 2.0 * (L + off) - 0.5
                        add(c)
        w = self._sizes(p, plane)[0][0]
        # 4. direct link to a same-net pad of another part nearby (a decap): no via
        for q in self.by_net[p.net]:
            if q.ref == ref or L_ not in q.layers:
                continue
            dist = math.hypot(q.x - x0, q.y - y0)
            if dist > DIRECT_MM:
                continue
            for mid in ([], [(x0 + ex * 0.25, y0 + ey * 0.25)]):
                pts = [start] + mid + [(q.x, q.y)]
                c = _Cand(pts, None, w, clr, dist, "direct", L_, target=q.label)
                c.score = base + 12.0 - dist
                before = len(out)
                add(c)
                if len(out) > before:
                    break
        # 5. plane pin beside the IC's own exposed pad of the same net: a stub onto it
        ep = self.exposed.get(ref)
        if ep is not None and ep.net == p.net and ep is not p:
            for L in (0.3, 0.5, 0.8, 1.1):
                pts = [istart, (xi - ex * L, yi - ey * L)]
                if not ep.geom.buffer(-0.05).contains(Point(pts[-1])):
                    continue
                c = _Cand(pts, None, w, clr, L, "ep", L_, target=ep.label)
                c.score = base + 11.0 - L
                before = len(out)
                add(c, ignore_ep=True)
                if len(out) > before:
                    break
        kinds: Dict[str, List[_Cand]] = defaultdict(list)
        for c in sorted(out, key=lambda c: -c.score):
            kinds[c.kind].append(c)
        keep: List[_Cand] = []
        for k, n in KEEP_PER_KIND.items():
            keep += kinds[k][:n]
        keep.sort(key=lambda c: -c.score)
        # the joint search may look further than the DP: every legal option, best first,
        # with each kind represented
        wide: List[_Cand] = []
        for k in KEEP_PER_KIND:
            wide += kinds[k][: max(KEEP_PER_KIND[k], JOINT_OPTIONS // 3)]
        wide.sort(key=lambda c: -c.score)
        self._wide[id(p)] = wide[:JOINT_OPTIONS]
        return keep

    # ------------------------------------------------------------------ selection

    def _ring_dp(self, ring: List[PadRec], cands: List[List[_Cand]]) -> Dict[int, Optional[_Cand]]:
        n = len(ring)
        gaps = [
            (math.hypot(ring[(i + 1) % n].x - ring[i].x, ring[(i + 1) % n].y - ring[i].y), i)
            for i in range(n)
        ]
        brk = max(gaps)[1] + 1
        idx = [(brk + k) % n for k in range(n)]
        opts: List[List[Optional[_Cand]]] = [list(cands[i]) + [None] for i in idx]
        nets = [ring[i].net for i in idx]
        sc = [[(c.score if c else 0.0) for c in o] for o in opts]
        if n == 1:
            choice = [int(np.argmax(sc[0]))]
        else:
            cf1 = [
                np.array(
                    [
                        [self.conflict(a, nets[k], b, nets[k + 1]) for b in opts[k + 1]]
                        for a in opts[k]
                    ]
                )
                for k in range(n - 1)
            ]
            cf2 = [
                np.array(
                    [
                        [self.conflict(a, nets[k], b, nets[k + 2]) for b in opts[k + 2]]
                        for a in opts[k]
                    ]
                )
                for k in range(n - 2)
            ]
            V = np.full((len(opts[0]), len(opts[1])), -1e9)
            for a in range(len(opts[0])):
                for b in range(len(opts[1])):
                    if not cf1[0][a, b]:
                        V[a, b] = sc[0][a] + sc[1][b]
            back = []
            for k in range(2, n):
                K1, K2 = len(opts[k - 1]), len(opts[k])
                NV = np.full((K1, K2), -1e9)
                B = np.zeros((K1, K2), int)
                for b in range(K1):
                    col = V[:, b]
                    for c in range(K2):
                        if cf1[k - 1][b, c]:
                            continue
                        ok = col.copy()
                        ok[cf2[k - 2][:, c]] = -1e9
                        a = int(np.argmax(ok))
                        if ok[a] > -1e8:
                            NV[b, c] = ok[a] + sc[k][c]
                            B[b, c] = a
                back.append(B)
                V = NV
            bi, ci = np.unravel_index(int(np.argmax(V)), V.shape)
            choice = [0] * n
            choice[n - 1], choice[n - 2] = int(ci), int(bi)
            for k in range(n - 1, 1, -1):
                choice[k - 2] = int(back[k - 2][choice[k - 1], choice[k]])
        return {idx[k]: opts[k][choice[k]] for k in range(n)}

    def _compatible(
        self,
        j: int,
        c: _Cand,
        ring: List[PadRec],
        chosen: Dict[int, Optional[_Cand]],
        skip: Set[int],
    ) -> bool:
        for m, other in chosen.items():
            if m == j or m in skip or other is None:
                continue
            if math.hypot(ring[m].x - ring[j].x, ring[m].y - ring[j].y) > 6.0:
                continue
            if self.conflict(c, ring[j].net, other, ring[m].net):
                return False
        return True

    def _repair(
        self, ring: List[PadRec], cands: List[List[_Cand]], chosen: Dict[int, Optional[_Cand]]
    ) -> None:
        """All near pairs (not only ring neighbours): re-choose whichever side loses less."""
        n = len(ring)
        for _ in range(4):
            bad = False
            for i in range(n):
                for j in range(i + 1, n):
                    ci, cj = chosen.get(i), chosen.get(j)
                    if ci is None or cj is None:
                        continue
                    if math.hypot(ring[i].x - ring[j].x, ring[i].y - ring[j].y) > 6.0:
                        continue
                    if not self.conflict(ci, ring[i].net, cj, ring[j].net):
                        continue
                    bad = True
                    best = None
                    for side in (j, i):
                        keep = chosen[side]
                        chosen[side] = None
                        alts = [
                            c for c in cands[side] if self._compatible(side, c, ring, chosen, set())
                        ]
                        chosen[side] = keep
                        new = alts[0] if alts else None
                        loss = (keep.score if keep else 0.0) - (new.score if new else 0.0)
                        if best is None or loss < best[0]:
                            best = (loss, side, new)
                    assert best is not None
                    chosen[best[1]] = best[2]
            if not bad:
                break

    def _extended(self, p: PadRec, j: int) -> List[_Cand]:
        """The joint search's options for a pin: the extended candidate set (cached)."""
        key = id(p)
        if key not in self._ext:
            ctx = self._pin_ctx.get(key)
            if ctx is None:
                return self._wide.get(key) or []
            ref, want, plane = ctx
            self.candidates(ref, p, want, plane, extended=True)
            self._ext[key] = self._wide.get(key) or []
        return self._ext[key]

    def _joint(
        self,
        ring: List[PadRec],
        cands: List[List[_Cand]],
        chosen: Dict[int, Optional[_Cand]],
        joint_mm: float,
        stats: Dict[str, Any],
    ) -> None:
        """Exact local search (branch and bound) around every pin left without an escape:
        the pin and its competing neighbours within ``joint_mm`` choose one exit each, jointly,
        with the rest of the ring fixed; most pins served first, then the best score."""
        for u in range(len(ring)):
            if chosen.get(u) is not None or not cands[u]:
                continue
            group = sorted(
                (
                    j
                    for j in range(len(ring))
                    if math.hypot(ring[j].x - ring[u].x, ring[j].y - ring[u].y) <= joint_mm
                ),
                key=lambda j: math.hypot(ring[j].x - ring[u].x, ring[j].y - ring[u].y),
            )[:JOINT_MAX_PINS]
            gset = set(group)
            options: List[List[Optional[_Cand]]] = []
            for j in group:
                pool = self._extended(ring[j], j)
                ok = [c for c in pool if self._compatible(j, c, ring, chosen, gset)]
                options.append(list(ok[:JOINT_OPTIONS]) + [None])
            cur = [chosen.get(j) for j in group]
            cur_served = sum(1 for c in cur if c is not None)
            cur_score = sum(c.score for c in cur if c is not None)
            best: Dict[str, Any] = {"served": cur_served, "score": cur_score, "pick": list(cur)}
            order = sorted(range(len(group)), key=lambda k: len(options[k]))
            max_sc = [
                max((c.score for c in options[k] if c is not None), default=0.0)
                for k in range(len(group))
            ]
            pick: List[Optional[_Cand]] = [None] * len(group)
            nodes = [0]
            memo: Dict[Tuple[int, int], bool] = {}

            def clash_of(a: _Cand, na: str, b: _Cand, nb: str) -> bool:
                key = (id(a), id(b))
                hit = memo.get(key)
                if hit is None:
                    hit = memo[key] = self.conflict(a, na, b, nb)
                return hit

            def dfs(pos: int, served: int, score: float) -> None:
                nodes[0] += 1
                if nodes[0] > JOINT_NODE_BUDGET:
                    return
                rest = order[pos:]
                if served + len(rest) < best["served"]:
                    return
                if (
                    served + len(rest) == best["served"]
                    and score + sum(max_sc[k] for k in rest) <= best["score"] + 1e-9
                ):
                    return
                if pos == len(order):
                    if (served, score) > (best["served"], best["score"]):
                        best.update(served=served, score=score, pick=list(pick))
                    return
                k = order[pos]
                for c in options[k]:
                    if c is not None:
                        clash = False
                        for kk in order[:pos]:
                            o = pick[kk]
                            if o is not None and clash_of(
                                c, ring[group[k]].net, o, ring[group[kk]].net
                            ):
                                clash = True
                                break
                        if clash:
                            continue
                    pick[k] = c
                    dfs(
                        pos + 1,
                        served + (1 if c is not None else 0),
                        score + (c.score if c else 0.0),
                    )
                pick[k] = None

            dfs(0, 0, 0.0)
            stats["searches"] = stats.get("searches", 0) + 1
            stats["nodes"] = stats.get("nodes", 0) + nodes[0]
            if best["served"] > cur_served:
                for k, j in enumerate(group):
                    chosen[j] = best["pick"][k]
                stats["improved"] = stats.get("improved", 0) + (best["served"] - cur_served)
                stats.setdefault("groups", []).append([ring[j].num for j in group])

    def plan_ic(
        self,
        ref: str,
        pins: List[PadRec],
        pitch: float,
        include_plane_pins: bool = True,
        joint_mm: float = DEFAULT_JOINT_MM,
    ) -> ICPlan:
        plan = ICPlan(pitch=pitch)
        used = [p for p in pins if p.used and p.esc is not None and p.layer is not None]
        if not used:
            return plan
        cx = sum(p.x for p in used) / len(used)
        cy = sum(p.y for p in used) / len(used)
        planes = {p.label: self.is_plane_pin(p) for p in used}
        ring = sorted(
            [p for p in used if include_plane_pins or not planes[p.label]],
            key=lambda p: math.atan2(p.y - cy, p.x - cx),
        )
        n = len(ring)
        if n == 0:
            return plan
        # layer plan (lab C.4): signal pins read around the package from the best cut, patience-
        # sorted on their targets' direction; pile 1 escapes on the pad layer, piles 2+ via
        sig = [i for i, p in enumerate(ring) if not planes[p.label]]
        want_via: Dict[int, bool] = {}
        tgt = {i: self.target_dir(ref, ring[i]) for i in sig}
        sig = [i for i in sig if tgt[i]]
        if sig:
            best = None
            for k in range(len(sig)):
                order = sig[k:] + sig[:k]
                a0 = math.atan2(ring[order[0]].y - cy, ring[order[0]].x - cx)
                seq = [
                    (math.atan2(tgt[i][1] - cy, tgt[i][0] - cx) - a0) % (2 * math.pi)  # type: ignore[index]
                    for i in order
                ]
                piles = patience_piles(seq)
                key = (len(piles), -len(piles[0]))
                if best is None or key < best[0]:
                    best = (key, order, piles)
            assert best is not None
            _, order, piles = best
            for pi, pile in enumerate(piles):
                for j in pile:
                    want_via[order[j]] = pi >= 1
        cands: List[List[_Cand]] = []
        for i, p in enumerate(ring):
            pl = planes[p.label]
            self._pin_ctx[id(p)] = (ref, want_via.get(i, pl), pl)
            cands.append(self.candidates(ref, p, want_via.get(i, pl), pl))
        chosen = self._ring_dp(ring, cands)
        self._repair(ring, cands, chosen)
        stats: Dict[str, Any] = {}
        self._joint(ring, cands, chosen, joint_mm, stats)
        self._repair(ring, cands, chosen)
        if stats:
            plan.joint = {k: v for k, v in stats.items() if k != "groups"}
            if stats.get("groups"):
                plan.joint["groups"] = stats["groups"][:6]
        no_lane: Dict[int, str] = {}
        if self.prove_lanes:
            picked = [
                (f"{ref}.{q.num}", q.net, chosen[j]) for j, q in enumerate(ring) if chosen.get(j)
            ]
            # earlier ICs' escapes are in self.committed, which _near already returns
            for i, p in enumerate(ring):
                c = chosen.get(i)
                if c is None:
                    continue
                others = [t for t in picked if t[2] is not c]
                why = self.lane_proof(p, c, planes[p.label], others)
                if why is not None:
                    no_lane[i] = why
        for i, p in enumerate(ring):
            c = chosen.get(i)
            if c is None or i in no_lane:
                row: Dict[str, Any] = {"pin": p.num, "net": p.net, "candidates": len(cands[i])}
                if i in no_lane:
                    row["reason"] = "noLane"
                    row["blocker"] = no_lane[i]
                plan.unplanned.append(row)
                continue
            entry: Dict[str, Any] = {
                "pin": p.num,
                "net": p.net,
                "kind": c.kind,
                "layer": c.layer,
                "poly": [[round(v, 4) for v in pt] for pt in c.pts],
                "width": c.w,
                "via": (
                    {
                        "x": round(c.via[0], 4),
                        "y": round(c.via[1], 4),
                        "d": c.via[2],
                        "drill": c.via[3],
                    }
                    if c.via
                    else None
                ),
                "plane": planes[p.label],
                "plan": "via" if want_via.get(i, planes[p.label]) else p.layer,
                "lengthMm": round(c.length, 3),
            }
            if c.target:
                entry["to"] = c.target
            plan.commits.append(entry)
            # committed copper is an obstacle for the ICs planned after this one
            if c.line is not None:
                self.committed.append(
                    ("cu", CopperRec(c.line, p.net, frozenset({c.layer}), "track"), c.line)
                )
            if c.via is not None:
                disc = Point(c.via[0], c.via[1]).buffer(c.via[2] / 2, 12)
                self.committed.append(
                    (
                        "cu",
                        CopperRec(
                            disc, p.net, frozenset(), "via", c.via[3], center=(c.via[0], c.via[1])
                        ),
                        disc,
                    )
                )
        return plan


def plan_escapes(
    planner: EscapePlanner,
    pads: Sequence[PadRec],
    refs: Optional[Sequence[str]] = None,
    only_bare: bool = True,
    include_plane_pins: bool = True,
    pins: Optional[Dict[str, Set[str]]] = None,
    max_pitch: float = DEFAULT_MAX_PITCH,
    joint_mm: float = DEFAULT_JOINT_MM,
    via_only: Optional[Dict[str, Set[str]]] = None,
    prove_lanes: bool = True,
) -> Dict[str, Dict[str, Any]]:
    """Plan every fine-pitch IC (biggest first; each IC's plan is an obstacle for the next).

    ``only_bare``: plan only pins with no copper of their net on them (``PadRec.served``
    False). Pins carrying locked same-net copper are never planned. ``pins``: ``{ref: {pad
    numbers}}`` restricts the demands (``resolve_boxed_pins`` plans one pin and its
    neighbours). ``prove_lanes``: drop (as unplanned, ``reason: noLane`` with the blocker) an
    escape whose end cannot reach a free lane (MCP_ISSUES #100)."""
    groups = fine_pitch_groups(pads, refs, max_pitch)
    planner.via_only = {f"{r}.{n}" for r, nums in (via_only or {}).items() for n in nums}
    planner.prove_lanes = prove_lanes
    out: Dict[str, Dict[str, Any]] = {}
    for ref in sorted(groups, key=lambda r: -len(groups[r][0])):
        ic_pins, pitch = groups[ref]
        locked = sorted(p.num for p in ic_pins if p.locked_copper)
        if pins is not None and ref not in pins:
            continue
        free = [
            p
            for p in ic_pins
            if not p.locked_copper
            and (not only_bare or not p.served)
            and (pins is None or p.num in pins[ref])
        ]
        if not free:
            continue
        res = planner.plan_ic(ref, free, pitch, include_plane_pins, joint_mm)
        res.locked_pins = locked
        out[ref] = res.to_dict()
    return out
