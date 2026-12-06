"""Helpers of ``route_connection`` (``commands.astar_router``) added in round 5.

* ``point_seed_items``: the copper of a net under an ``{x, y}`` endpoint, so a point that lies on
  copper is the island it lies on (MCP_ISSUES #85, #119: ``from`` alone must not "route" to its
  own island; a ``why_unconnected`` gap's ends route island to island).
* ``gap_endpoints``: ``from`` / ``to`` of a ``why_unconnected`` gap object.
* ``direct_plan``: a straight link between the two ends at any angle, checked with exact
  geometry, no grid (MCP_ISSUES #89: the channel between crystal pads at 38 degrees).
* ``ring_goal_fn`` / ``start_probe``: a small flood from the start that proves "the start side
  is boxed in" in well under a second before a plane search spends its time limit
  (MCP_ISSUES #105, #125).
* The stuck detector (wishlist "Workflow speed" #7): failures per pin and session; after
  ``stuckAfter`` failures the reply names the blockers by kind and the cheapest escape.
* ``items_matching``: board items equal to rip-up records (records survive a rollback, uuids
  do not).
"""

from __future__ import annotations

import math
import time
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

try:
    import numpy as np
except ImportError:  # pragma: no cover
    np = None  # type: ignore[assignment]

from utils import copper_geometry as cg

# A point endpoint closer than this to a net's copper lies on it (mm): why_unconnected gap ends
# sit on the copper surface, rounded to 1 um.
POINT_ON_COPPER_TOL = 0.01
# start probe: the flood must get this far (mm) from the start anchors
PROBE_RADIUS = 1.2
# direct mode: anchor pairs tried (shortest first)
DIRECT_MAX_PAIRS = 400
# stuck detector: failures on one pin before the reply carries ``stuck``
STUCK_AFTER = 3


# ----------------------------------------------------------------------------- point islands


def point_seed_items(board: Any, ctx: Dict[str, Any], ep: Dict[str, Any], net: str) -> List[Any]:
    """Board items of ``net`` (pads, tracks, vias, else filled zones) whose copper contains
    the point endpoint ``ep`` (on its layer when it names one)."""
    x, y = float(ep["x"]), float(ep["y"])
    layer = ep.get("layer")
    tol = POINT_ON_COPPER_TOL
    hits_pad: Set[str] = set()
    hits_uuid: Set[str] = set()
    for s in ctx["shapes"]:
        if s.net != net or s.role not in ("pad", "track", "via"):
            continue
        if layer and layer not in s.layers:
            continue
        bx0, by0, bx1, by1 = s.bbox
        if x < bx0 - tol or x > bx1 + tol or y < by0 - tol or y > by1 + tol:
            continue
        if s.distance(x, y) > tol:
            continue
        if s.role == "pad" and s.ref:
            hits_pad.add(s.ref)
        elif s.meta.get("uuid"):
            hits_uuid.add(str(s.meta["uuid"]))
    items: List[Any] = []
    for label in sorted(hits_pad):
        ref, _, num = label.rpartition(".")
        fp = board.FindFootprintByReference(ref)
        for pad in fp.Pads() if fp is not None else []:
            if pad.GetNumber() == num and pad.GetNetname() == net:
                items.append(pad)
    if hits_uuid:
        for t in board.GetTracks():
            try:
                if t.m_Uuid.AsString() in hits_uuid:
                    items.append(t)
            except Exception:
                continue
    if items:
        return items
    # no discrete copper: a filled zone of the net under the point
    pcbnew = ctx["pcbnew"]
    cu_ids = ctx["cu_ids"]
    pos = pcbnew.VECTOR2I(pcbnew.FromMM(x), pcbnew.FromMM(y))
    for z in board.Zones():
        try:
            if z.GetIsRuleArea() or z.GetNetname() != net or not z.IsFilled():
                continue
            for L, lid in cu_ids.items():
                if layer and L != layer:
                    continue
                if z.IsOnLayer(lid) and z.HitTestFilledArea(lid, pos, pcbnew.FromMM(tol)):
                    items.append(z)
                    break
        except Exception:
            continue
    return items


def gap_endpoints(gap: Any) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    """``from`` / ``to`` point endpoints of a ``why_unconnected`` gap object
    (``{gapMm, from: {at: [x, y], layers}, to: {at, layers}, layer?, needsVia?}``)."""
    if not isinstance(gap, dict):
        raise ValueError("gap must be a why_unconnected gap object {from: {at}, to: {at}}")
    eps = []
    shared = gap.get("layer")
    if isinstance(shared, list):
        shared = shared[0] if shared else None
    for key in ("from", "to"):
        end = gap.get(key)
        at = end.get("at") if isinstance(end, dict) else None
        if not (isinstance(at, (list, tuple)) and len(at) == 2):
            raise ValueError(f"gap.{key}.at must be [x, y] (a why_unconnected gap object)")
        layers = end.get("layers") or []
        layer = shared if shared and (not layers or shared in layers) else None
        if layer is None and len(layers) == 1:
            layer = layers[0]
        ep: Dict[str, Any] = {"x": float(at[0]), "y": float(at[1])}
        if layer:
            ep["layer"] = layer
        eps.append(ep)
    return eps[0], eps[1]


# ----------------------------------------------------------------------------- direct mode


def direct_plan(
    rc: Any,
    ctx: Dict[str, Any],
    net: str,
    src: Sequence[Tuple[float, float, str]],
    dst: Sequence[Tuple[float, float, str]],
    opts: Dict[str, Any],
    extra: Sequence[cg.Shape] = (),
) -> Tuple[Optional[Any], Dict[str, Any]]:
    """A straight segment (any angle) between an anchor of each end on a shared layer, the
    shortest one that passes the exact clearance check (MCP_ISSUES #89). No grid, no via.
    Returns (plan or None, stats with the first rejection)."""
    from commands.astar_router import _Plan

    layers = set(opts["layers"])
    pairs = []
    for a in src:
        for b in dst:
            if a[2] != b[2] or a[2] not in layers:
                continue
            pairs.append((math.hypot(a[0] - b[0], a[1] - b[1]), a, b))
    pairs.sort(key=lambda t: t[0])
    stats: Dict[str, Any] = {"pairs": len(pairs), "tried": 0}
    if not pairs:
        stats["reason"] = "the two ends share no allowed copper layer (direct links need one)"
        return None, stats
    first_bad: Optional[Dict[str, Any]] = None
    for d, a, b in pairs[:DIRECT_MAX_PAIRS]:
        if opts.get("deadline") and time.time() > opts["deadline"]:
            stats["timedOut"] = True
            stats["reason"] = "time limit reached (maxSeconds)"
            return None, stats
        stats["tried"] += 1
        plan = _Plan()
        plan.points = [(a[0], a[1], a[2]), (b[0], b[1], b[2])]
        if d > 1e-6:
            plan.tracks.append((a[2], (a[0], a[1]), (b[0], b[1]), opts["width"]))
            plan.length = d
        viol = rc._check(ctx, net, plan, opts, extra)
        if not viol:
            stats["angleDeg"] = round(math.degrees(math.atan2(b[1] - a[1], b[0] - a[0])), 1)
            return plan, stats
        if first_bad is None:
            first_bad = viol[0]
    v = first_bad or {}
    stats["reason"] = (
        f"no straight link between the ends passes the exact clearance check; shortest: "
        f"{v.get('item')} at {v.get('at')} vs {v.get('obstacle')} (gap {v.get('gapMm')} < "
        f"{v.get('requiredMm')} mm)"
    )
    stats["violation"] = v
    return None, stats


# ----------------------------------------------------------------------------- start probe


def ring_goal_fn(cx: float, cy: float, radius: float, nl: int):
    """Per-layer goal mask (no via): grid points at least ``radius`` mm from (cx, cy)."""

    def fn(x0: float, y0: float, nx: int, ny: int, res: float):
        gx = x0 + np.arange(nx) * res
        gy = y0 + np.arange(ny) * res
        d = np.hypot(gx[:, None] - cx, gy[None, :] - cy)
        ring = d >= radius
        return np.broadcast_to(ring, (nl, nx, ny)).copy()

    return fn


def start_probe(
    rc: Any,
    ctx: Dict[str, Any],
    net: str,
    src: Sequence[Tuple[float, float, str]],
    a0: Tuple[float, float],
    opts: Dict[str, Any],
    extra: Sequence[cg.Shape] = (),
    channel_ends: Any = None,
    radius: float = PROBE_RADIUS,
    alt_goal: Any = None,
) -> Dict[str, Any]:
    """Can a route of the net get ``radius`` mm away from the start (either layer, vias
    allowed)? ``{boxed: bool, seconds, stats}``; ``boxed`` only when the flood was exhausted
    (never on a time limit). Runs on the finest local grid step, with the off-grid escape
    channels of the start pad, in a window of ``radius`` + 0.6 mm."""
    t0 = time.time()
    step = float(opts["gridStep"])
    if opts.get("refine", True) and step / 2 >= 0.025:
        step = step / 2
    m = radius + 0.6
    window = (a0[0] - m, a0[1] - m, a0[0] + m, a0[1] + m)
    near = [p for p in src if window[0] < p[0] < window[2] and window[1] < p[1] < window[3]]
    if not near:
        return {"boxed": False, "seconds": 0.0, "stats": {"reason": "start outside the window"}}
    o = dict(opts, gridStep=step, multiRes=False)
    o.pop("neck", None)
    if channel_ends:
        o["_channel"] = [c for c in channel_ends if c[0] == "src"]
    goal = ring_goal_fn(a0[0], a0[1], radius, len(o["layers"]))
    plan, st = rc._plan(ctx, net, near, [], o, extra, window, goal_fn=goal)
    boxed = plan is None and bool(st.get("enclosed")) and not st.get("timedOut")
    if boxed and alt_goal is not None:
        # the real target may lie inside the pocket (a plane via next to the pad)
        plan2, st2 = rc._plan(ctx, net, near, [], o, extra, window, goal_fn=alt_goal)
        if plan2 is not None or st2.get("timedOut"):
            boxed = False
    return {"boxed": boxed, "seconds": round(time.time() - t0, 3), "stats": st}


# ----------------------------------------------------------------------------- stuck detector

_STUCK: Dict[Tuple[str, str], Dict[str, Any]] = {}


def _board_key(board: Any) -> str:
    try:
        return str(board.GetFileName() or id(board))
    except Exception:
        return str(id(board))


def clear_stuck(board: Any, pins: Sequence[str]) -> None:
    key = _board_key(board)
    for pin in pins:
        _STUCK.pop((key, pin), None)


def reset_stuck() -> None:
    """Forget every recorded failure (tests; a new session)."""
    _STUCK.clear()


def record_failure(
    board: Any, pins: Sequence[str], diag: Optional[Dict[str, Any]], after: int = STUCK_AFTER
) -> Optional[Dict[str, Any]]:
    """Count a failed route_connection on each pad label in ``pins``; returns the ``stuck``
    report of the first pin that reached ``after`` failures (None before that)."""
    key = _board_key(board)
    blockers = (diag or {}).get("blockers") or {}
    report = None
    for pin in pins:
        rec = _STUCK.setdefault((key, pin), {"failures": 0, "kinds": {}, "nets": {}, "refs": {}})
        rec["failures"] += 1
        for k, n in (blockers.get("byKind") or {}).items():
            rec["kinds"][k] = rec["kinds"].get(k, 0) + int(n)
        near = blockers.get("nearStart") or blockers
        for n, c in (near.get("byNet") or {}).items():
            rec["nets"][n] = rec["nets"].get(n, 0) + int(c)
        for r, c in (near.get("byRef") or {}).items():
            rec["refs"][r] = rec["refs"].get(r, 0) + int(c)
        locked = (near.get("blockedByLocked") or blockers.get("blockedByLocked")) or {}
        if locked:
            rec["locked"] = locked
        if report is None and rec["failures"] >= after:
            report = stuck_report(pin, rec, diag)
    return report


def stuck_report(pin: str, rec: Dict[str, Any], diag: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """The blockers of a pin by kind and the cheapest escape, cheapest first."""
    kinds = rec.get("kinds") or {}
    own_ref = pin.split(".")[0]
    locked = rec.get("locked") or {}
    refs = {r: c for r, c in (rec.get("refs") or {}).items() if r not in ("track", "via")}
    other_refs = sorted((r for r in refs if r != own_ref), key=lambda r: -refs[r])
    copper_nets = sorted(
        (n for n in rec.get("nets") or {} if not n.startswith("(")),
        key=lambda n: -rec["nets"][n],
    )
    by_kind: Dict[str, Any] = {}
    if locked:
        by_kind["lockedCopper"] = {"nets": locked.get("nets", [])[:6], "items": locked.get("items")}
    if kinds.get("copper"):
        loose = [n for n in copper_nets if n not in set(locked.get("nets") or [])]
        by_kind["copper"] = {"nets": loose[:6], "cells": kinds["copper"]}
    if kinds.get("pad"):
        by_kind["pads"] = {"refs": other_refs[:6], "ownPins": refs.get(own_ref, 0)}
    for k in ("keepout", "hole", "edge"):
        if kinds.get(k):
            by_kind[k] = kinds[k]
    suggest: List[Dict[str, Any]] = []
    if locked:
        suggest.append(
            {
                "try": "unlockRadius",
                "params": {"unlockRadius": 1.5, "keepIf": "fewerUnconnected"},
                "why": f"{locked.get('items')} locked item(s) of an earlier tier "
                f"({', '.join((locked.get('nets') or [])[:3])}) wall the pin",
            }
        )
    if kinds.get("copper"):
        suggest.append(
            {
                "try": "ripCrossed",
                "params": {"ripCrossed": True},
                "why": "unlocked copper of other nets is in the way: rip exactly what a relaxed "
                "path crosses and re-route it",
            }
        )
    if other_refs:
        suggest.append(
            {
                "try": "move",
                "refs": other_refs[:3],
                "why": "pads of neighbouring parts fence the pin: move one (placement_probe / "
                "relocate) or rotate it",
            }
        )
    if refs.get(own_ref) and not other_refs and not locked:
        suggest.append(
            {
                "try": "pinSwap",
                "why": f"only {own_ref}'s own pins wall it: swap the pin (plan_pin_swaps) or use "
                "a via-in-pad / neck-down",
            }
        )
    if not suggest:
        suggest.append({"try": "direct", "why": "no blocker found: try direct:true or a via"})
    return {
        "pin": pin,
        "failures": rec["failures"],
        "blockersByKind": by_kind,
        "suggest": suggest,
    }


# ----------------------------------------------------------------------------- rip-up records


def items_matching(board: Any, records: Sequence[Dict[str, Any]]) -> List[Any]:
    """The board's tracks/arcs/vias equal (class, net, geometry) to rip-up ``records``
    (``astar_support.record_item``): a rollback re-creates items with new uuids."""
    want: Dict[Tuple, int] = {}
    for r in records:
        want[_rec_key(r)] = want.get(_rec_key(r), 0) + 1
    out: List[Any] = []
    for t in board.GetTracks():
        try:
            cls = t.GetClass()
            if cls == "PCB_VIA":
                p = t.GetPosition()
                k: Tuple = (cls, t.GetNetname(), int(p.x), int(p.y))
            else:
                a, b = t.GetStart(), t.GetEnd()
                k = (cls, t.GetNetname(), int(a.x), int(a.y), int(b.x), int(b.y), int(t.GetLayer()))
        except Exception:
            continue
        if want.get(k, 0) > 0:
            want[k] -= 1
            out.append(t)
    return out


def _rec_key(r: Dict[str, Any]) -> Tuple:
    if r["cls"] == "PCB_VIA":
        return (r["cls"], r["net"], int(r["pos"][0]), int(r["pos"][1]))
    return (
        r["cls"],
        r["net"],
        int(r["start"][0]),
        int(r["start"][1]),
        int(r["end"][0]),
        int(r["end"][1]),
        int(r["layer"]),
    )


def plane_net_names(board: Any, pcbnew: Any) -> List[str]:
    """Nets with a copper zone on an inner layer (plane nets: their drops are never ripped)."""
    out: List[str] = []
    for z in board.Zones():
        try:
            if z.GetIsRuleArea() or not z.GetNetname():
                continue
            if any(lid not in (pcbnew.F_Cu, pcbnew.B_Cu) for lid in z.GetLayerSet().CuStack()):
                if z.GetNetname() not in out:
                    out.append(z.GetNetname())
        except Exception:
            continue
    return out


def inner_plane_layer(board: Any, pcbnew: Any, net: str) -> Optional[str]:
    """The first inner copper layer holding a zone of ``net`` (None when it has none)."""
    for z in board.Zones():
        try:
            if z.GetIsRuleArea() or z.GetNetname() != net:
                continue
            for lid in z.GetLayerSet().CuStack():
                if lid not in (pcbnew.F_Cu, pcbnew.B_Cu):
                    return str(board.GetLayerName(lid))
        except Exception:
            continue
    return None
