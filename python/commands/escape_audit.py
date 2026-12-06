"""Escape audit (MCP_WISHLIST "router speed plan" #8, MCP_ISSUES #100).

Answers, in seconds and before any routing time is spent, "can every pin of every fine-pitch
IC get out, and if not, which part is in the way?"  Two checks per IC:

1. Pin reachability.  For every pin that still needs copper (no same-net copper on it), the
   free centre-line space on the pin's layer (region = IC pad box + ``radius``, minus every
   other-net pad / track / via inflated by clearance + width/2) is split into connected
   pieces.  The pin is

   * ``out``   if its piece reaches the region edge (or a same-net pad of another part),
   * ``via``   if its piece holds a legal via site (via disk clear on both outer layers, not in
     a pad) whose piece on the other outer layer reaches the edge,
   * ``boxed`` otherwise, with the items that wall its piece (``blockers``).

2. Side capacity.  Pins are grouped by package side.  For cut lines parallel to the side at a
   few distances beyond the pad tips, the free centre-line length on the pin layer and the
   other outer layer gives how many tracks can still cross (``floor(len / pitch) + 1`` per
   free piece, pitch = width + clearance).  ``demand`` = the side's bare pins whose net has no
   other pad before that cut.  ``short`` marks cuts where demand > capacity; the cut's
   ``blockers`` name what eats the length (pads by part, copper by net).

Read-only: nothing is written.  Pure geometry on ``BoardModel`` records (shapely).
"""

from __future__ import annotations

import math
from collections import defaultdict
from typing import Any, Dict, Iterable, List, Optional, Sequence, Set, Tuple

from shapely.geometry import LineString, Point, box
from shapely.ops import unary_union

from commands.escape_planner import fine_pitch_groups

OUTER = ("F.Cu", "B.Cu")
SIDE_NAMES = {(0, -1): "N", (0, 1): "S", (1, 0): "E", (-1, 0): "W"}


def _pieces(g: Any) -> List[Any]:
    if g is None or g.is_empty:
        return []
    if hasattr(g, "geoms"):
        return [p for p in g.geoms if p.area > 1e-9 or p.length > 1e-9]
    return [g]


class _Obstacles:
    """Every pad / track / via that touches the audit region, per outer layer."""

    def __init__(self, pads: Sequence[Any], copper: Sequence[Any], region: Any) -> None:
        minx, miny, maxx, maxy = region.bounds
        self.items: Dict[str, List[Tuple[Any, str, str, bool]]] = {L: [] for L in OUTER}

        def near(g: Any) -> bool:
            a, b, c, d = g.bounds
            return not (c < minx - 1 or a > maxx + 1 or d < miny - 1 or b > maxy + 1)

        for p in pads:
            if p.geom is None or not near(p.geom):
                continue
            for L in OUTER:
                if L in p.layers:
                    self.items[L].append((p.geom, p.net, f"{p.ref}.{p.num}", True))
        for c in copper:
            if c.geom is None or not near(c.geom):
                continue
            for L in OUTER:
                if L in c.layers:
                    tag = f"{c.kind}:{c.net or '-'}{' (locked)' if c.locked else ''}"
                    self.items[L].append((c.geom, c.net, tag, False))
        self._cache: Dict[Tuple[str, str, float, str], Any] = {}

    def blocked(self, layer: str, net: str, inflate: float, mode: str = "net") -> Any:
        """Union of the layer's items not of ``net`` (mode 'net') or not of any net in the
        ``|``-joined set (mode 'set'), each inflated by ``inflate``."""
        key = (layer, net, round(inflate, 4), mode)
        if key not in self._cache:
            skip = set(net.split("|")) if mode == "set" else {net}
            geoms = [
                g.buffer(inflate, 8) for g, n, _, _ in self.items[layer] if not (n and n in skip)
            ]
            self._cache[key] = unary_union(geoms) if geoms else None
        return self._cache[key]

    def touching(
        self, layer: str, net: str, inflate: float, shape: Any, skip_ref: str = ""
    ) -> List[str]:
        """Labels of the items (not of ``net``) whose inflated body touches ``shape``; pads of
        ``skip_ref`` are counted as one 'own pins' entry."""
        out: Dict[str, int] = {}
        own = 0
        probe = shape.buffer(0.02)
        for g, n, label, is_pad in self.items[layer]:
            if n and n == net:
                continue
            if not g.buffer(inflate, 8).intersects(probe):
                continue
            if is_pad and skip_ref and label.split(".")[0] == skip_ref:
                own += 1
                continue
            key = label.split(".")[0] if is_pad else label
            out[key] = out.get(key, 0) + 1
        res = sorted(out, key=lambda k: -out[k])
        if own:
            res.append(f"{skip_ref} own pins x{own}")
        return res


def _verdict(walls: Sequence[str], ref: str) -> str:
    """What has to change to free a boxed pin, from the kinds of its walls."""
    locked = [w for w in walls if w.endswith("(locked)")]
    loose = [w for w in walls if w.startswith(("track:", "via:")) and not w.endswith("(locked)")]
    parts = [
        w for w in walls if not w.startswith(("track:", "via:")) and not w.startswith(ref + " own")
    ]
    if locked:
        nets = sorted({w.split(":", 1)[1].replace(" (locked)", "") for w in locked})
        return "locked copper of an earlier tier: " + ", ".join(nets)
    if loose:
        return "rip neighbours (unlocked copper only)"
    if parts:
        return "placement: move " + ", ".join(parts[:3])
    return "package pitch: needs a via-in-pad or a neck-down"


def _side_of(esc: Tuple[float, float]) -> Tuple[int, int]:
    ex, ey = esc
    if abs(ex) >= abs(ey):
        return (1 if ex > 0 else -1, 0)
    return (0, 1 if ey > 0 else -1)


def audit_ic(
    ref: str,
    ic_pins: Sequence[Any],
    all_pads: Sequence[Any],
    copper: Sequence[Any],
    outline: Any,
    plane_nets: Set[str],
    radius: float = 3.0,
    cuts: Sequence[float] = (0.5, 1.0, 2.0, 3.0),
    edge_clearance: float = 0.3,
    only_bare: bool = True,
    max_blockers: int = 6,
    small_parts: bool = True,
) -> Dict[str, Any]:
    """Reachability and side capacity of one IC or fine-pitch connector (module docstring).
    ``small_parts``: also audit the pads of parts with at most 3 pads inside the region
    (``neighbour: true`` rows, counted in ``neighbours``)."""
    net_pads: Dict[str, List[Any]] = defaultdict(list)
    for q in all_pads:
        if q.net:
            net_pads[q.net].append(q)

    def model_net_pads(net: str) -> List[Any]:
        return net_pads.get(net, [])

    pad_box = unary_union([p.geom for p in ic_pins]).bounds
    region = box(*pad_box).buffer(radius, join_style=2)
    if outline is not None:
        try:
            region = region.intersection(outline.buffer(-edge_clearance))
        except Exception:
            pass
    goal = box(*pad_box).buffer(radius, join_style=2).exterior
    obs = _Obstacles(all_pads, copper, region)
    # same-net pads of other parts (local targets: a decap, a resistor next to the pin)
    other_pads: Dict[str, List[Any]] = defaultdict(list)
    for p in all_pads:
        if p.ref != ref and p.net:
            other_pads[p.net].append(p)

    def needs(p: Any) -> bool:
        if not p.used or (only_bare and (p.served or p.locked_copper)):
            return False
        if p.net in plane_nets:
            return False  # plane pins drop a via; plan_escapes handles them
        return bool(other_pads.get(p.net))

    pins = [p for p in ic_pins if needs(p)]
    # small parts (<= 3 pads: ESD diodes, decaps, series resistors) with a pad in the region:
    # a pin's escape can seal them in (wishlist "router speed plan" #14, MCP_ISSUES #109)
    by_ref: Dict[str, List[Any]] = defaultdict(list)
    for q in all_pads:
        by_ref[q.ref].append(q)
    small: List[Any] = []
    if small_parts:
        for r2, qs in sorted(by_ref.items()):
            if r2 == ref or len(qs) > 3:
                continue
            for q in qs:
                if q.geom is None or not q.geom.intersects(region):
                    continue
                if not q.used or (only_bare and (q.served or q.locked_copper)):
                    continue
                if q.net in plane_nets:
                    continue
                if any(o.ref != q.ref for o in model_net_pads(q.net)):
                    small.append(q)

    res_pins: List[Dict[str, Any]] = []
    counts = {"out": 0, "via": 0, "boxed": 0}
    near_counts = {"out": 0, "via": 0, "boxed": 0}
    for p in pins + small:
        own = p.ref
        L = p.layer if p.layer in OUTER else "F.Cu"
        O = "B.Cu" if L == "F.Cu" else "F.Cu"
        w, clr = p.width, p.clearance
        inflate = clr + w / 2
        start = Point(p.x, p.y)
        blk = obs.blocked(L, p.net, inflate)
        free = region.difference(blk) if blk is not None else region
        comp = next((c for c in _pieces(free) if c.distance(start) < 1e-6), None)
        status, exit_w, note = "boxed", 0.0, ""
        if comp is not None:
            exit_w = comp.intersection(goal).length if comp.intersects(goal) else 0.0
            local = any(
                comp.distance(Point(q.x, q.y)) < 1e-6 for q in model_net_pads(p.net) if q.ref != own
            )
            if exit_w >= 0.01:
                status = "out"
            elif local:
                status, note = "out", "local target"
            else:
                vi = p.via / 2 + clr
                bf, bo = obs.blocked(L, p.net, vi), obs.blocked(O, p.net, vi)
                sites = comp
                for b in (bf, bo):
                    if b is not None:
                        sites = sites.difference(b)
                pads_here = [q.geom for q in ic_pins if q.geom is not None]
                if pads_here:
                    sites = sites.difference(unary_union(pads_here).buffer(p.via / 2 - 0.01))
                if not sites.is_empty and sites.area > 1e-6:
                    blo = obs.blocked(O, p.net, inflate)
                    free_o = region.difference(blo) if blo is not None else region
                    for c in _pieces(free_o):
                        if (
                            c.intersects(sites)
                            and c.intersects(goal)
                            and c.intersection(goal).length >= 0.01
                        ):
                            status = "via"
                            break
                    if status != "via":
                        note = "via sites exist but the other layer is boxed too"
                else:
                    note = "no legal via site in reach"
        (counts if own == ref else near_counts)[status] += 1
        row: Dict[str, Any] = {"pin": f"{own}.{p.num}", "net": p.net, "status": status}
        if own != ref:
            row["neighbour"] = True
        if status == "out" and exit_w:
            row["exitMm"] = round(exit_w, 2)
        if note:
            row["note"] = note
        if status == "boxed":
            shape = comp if comp is not None else start.buffer(0.05)
            walls = obs.touching(L, p.net, inflate, shape, skip_ref=own)
            row["blockers"] = walls[:max_blockers]
            row["pocketMm2"] = round(comp.area, 2) if comp is not None else 0.0
            row["fix"] = _verdict(walls, own)
        res_pins.append(row)

    # ---- side capacity
    by_side: Dict[Tuple[int, int], List[Any]] = defaultdict(list)
    for p in ic_pins:
        if p.esc is not None:
            by_side[_side_of(p.esc)].append(p)
    want = {p.label for p in pins}
    sides: List[Dict[str, Any]] = []
    for s, sp in sorted(by_side.items(), key=lambda kv: SIDE_NAMES.get(kv[0], "?")):
        e = s
        t = (-e[1], e[0])
        tip = max((p.x * e[0] + p.y * e[1]) + (p.w if e[0] else p.h) / 2 for p in sp)
        tang = [p.x * t[0] + p.y * t[1] for p in sp]
        tmin, tmax = min(tang), max(tang)
        dem_pins = [p for p in sp if p.label in want]
        if not dem_pins:
            continue
        w = min(p.width for p in dem_pins)
        clr = max(p.clearance for p in dem_pins)
        inflate = clr + w / 2
        nets = "|".join(sorted({p.net for p in dem_pins}))
        cut_rows = []
        for d in cuts:
            if d > radius + 1e-6:
                continue
            a = (e[0] * (tip + d) + t[0] * (tmin - d), e[1] * (tip + d) + t[1] * (tmin - d))
            b = (e[0] * (tip + d) + t[0] * (tmax + d), e[1] * (tip + d) + t[1] * (tmax + d))
            line = LineString([a, b])
            if outline is not None:
                line = line.intersection(outline.buffer(-edge_clearance))

            def beyond(q: Any) -> bool:
                return (q.x * e[0] + q.y * e[1]) - tip > d

            demand = sum(1 for p in dem_pins if all(beyond(q) for q in other_pads[p.net]))
            caps, blockers = {}, {}
            for L in OUTER:
                blk = obs.blocked(L, nets, inflate, mode="set")
                free = line.difference(blk) if blk is not None else line
                caps[L] = sum(
                    int(seg.length // (w + clr)) + 1 for seg in _pieces(free) if seg.length > 1e-6
                )
                if blk is not None:
                    occ: Dict[str, float] = defaultdict(float)
                    for g, n, label, is_pad in obs.items[L]:
                        if n and n in nets.split("|"):
                            continue
                        hit = line.intersection(g.buffer(inflate, 8))
                        if hit.length > 1e-6:
                            key = label.split(".")[0] if is_pad else label
                            occ[key] += hit.length
                    blockers[L] = [
                        f"{k} {v:.1f}mm"
                        for k, v in sorted(occ.items(), key=lambda kv: -kv[1])[:max_blockers]
                    ]
            row = {
                "d": d,
                "lenMm": round(line.length, 1),
                "demand": demand,
                "cap": {L.split(".")[0]: caps[L] for L in OUTER},
            }
            pin_layer = dem_pins[0].layer if dem_pins[0].layer in OUTER else "F.Cu"
            if demand > caps[pin_layer]:
                row["short"] = demand > sum(caps.values()) and "both layers" or "pin layer"
                row["blockers"] = {L.split(".")[0]: blockers.get(L, []) for L in OUTER}
            cut_rows.append(row)
        sides.append(
            {
                "side": SIDE_NAMES.get(s, str(s)),
                "pins": len(sp),
                "bare": len(dem_pins),
                "cuts": cut_rows,
                "short": any("short" in r for r in cut_rows),
            }
        )
    return {
        "pins": len(ic_pins),
        "audited": len(pins),
        **counts,
        **({"neighbours": dict(near_counts, pads=len(small))} if small else {}),
        "boxedPins": [r for r in res_pins if r["status"] == "boxed"],
        "viaOnly": [r["pin"] for r in res_pins if r["status"] == "via" and not r.get("neighbour")],
        "sides": sides,
        "_rows": res_pins,
    }


def audit_escapes(
    model: Any,
    refs: Optional[Sequence[str]] = None,
    max_pitch: float = 0.66,
    radius: float = 3.0,
    cuts: Sequence[float] = (0.5, 1.0, 2.0, 3.0),
    only_bare: bool = True,
    small_parts: bool = True,
) -> Dict[str, Dict[str, Any]]:
    """Audit every fine-pitch IC and fine-pitch connector (any part with >= 6 escapable SMD
    pads at <= ``max_pitch``: a USB-C receptacle's 0.5 mm row is one, MCP_ISSUES #109)."""
    groups = fine_pitch_groups(model.pads, refs, max_pitch)
    plane = model.plane_nets()
    # plane pins: a zone of the net on an inner layer
    inner_plane = {
        n for n, regs in model.plane_regions.items() if any(L not in OUTER for L, _ in regs)
    }
    out: Dict[str, Dict[str, Any]] = {}
    for ref in sorted(groups, key=lambda r: -len(groups[r][0])):
        ic_pins, _pitch = groups[ref]
        out[ref] = audit_ic(
            ref,
            ic_pins,
            model.pads,
            model.copper,
            model.outline,
            inner_plane or plane,
            radius=radius,
            cuts=cuts,
            edge_clearance=float(getattr(model.rules, "edge_clearance", 0.3) or 0.3),
            only_bare=only_bare,
            small_parts=small_parts,
        )
    return out
