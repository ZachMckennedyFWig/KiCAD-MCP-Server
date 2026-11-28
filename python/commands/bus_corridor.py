"""``route_bus`` mode "corridor": a bus laid out in lanes inside a corridor band.

For matrix / display buses (LED 7-segment modules sharing segment lines)
both Freerouting and the A* router fail, while a scripted layout solves them
in one pass (BC_Player ``tools/display_bus.py``):

- every bus net gets one lane: a line parallel to the corridor's long axis,
  lanes ``pitch`` apart and centred in the corridor;
- every pin of the net drops perpendicular onto its lane with a stub on
  ``stubLayer`` and, when the trunk is on another layer, a via at the lane;
- the net's trunk runs along its lane on ``layer`` between its outermost
  stubs.

Lanes are assigned so nets whose pins are mostly on one side of the corridor
get the lanes on that side (fewer stub crossings), or in the given ``order``
(first net = lane at the low-x / low-y side). Everything is checked with the
router's exact clearance check against the board and the other bus nets,
then written all-or-nothing.
"""

from __future__ import annotations

import math
import time
from typing import Any, Dict, List, Optional, Tuple

from commands.astar_support import resolve_layer
from utils import copper_geometry as cg


def _fail(message: str, details: str = "", **extra: Any) -> Dict[str, Any]:
    out: Dict[str, Any] = {"success": False, "message": message}
    if details:
        out["errorDetails"] = details
    out.update(extra)
    return out


def corridor_box(spec: Any) -> Tuple[Tuple[float, float, float, float], Optional[List]]:
    """(bbox, polygon or None) of a corridor {x1,y1,x2,y2} or {polygon:[{x,y}...]}."""
    if not isinstance(spec, dict):
        raise ValueError("corridor must be {x1, y1, x2, y2} or {polygon: [{x, y}, ...]}")
    if spec.get("polygon"):
        pts = [(float(p["x"]), float(p["y"])) for p in spec["polygon"]]
        if len(pts) < 3:
            raise ValueError("corridor polygon needs at least 3 points")
        xs, ys = [p[0] for p in pts], [p[1] for p in pts]
        return (min(xs), min(ys), max(xs), max(ys)), pts
    try:
        x1, y1, x2, y2 = (float(spec[k]) for k in ("x1", "y1", "x2", "y2"))
    except (KeyError, TypeError, ValueError) as exc:
        raise ValueError("corridor must be {x1, y1, x2, y2} or {polygon: [...]}") from exc
    return (min(x1, x2), min(y1, y2), max(x1, x2), max(y1, y2)), None


def assign_lanes(
    box: Tuple[float, float, float, float],
    pins_by_net: Dict[str, List[Tuple[float, float]]],
    pitch: float,
    order: Optional[List[str]] = None,
) -> Tuple[str, Dict[str, float]]:
    """(axis 'x'|'y', {net: lane coordinate across the corridor}). Pure."""
    x0, y0, x1, y1 = box
    axis = "x" if (x1 - x0) >= (y1 - y0) else "y"
    centre = (y0 + y1) / 2 if axis == "x" else (x0 + x1) / 2
    nets = list(pins_by_net)
    if order:
        if sorted(order) != sorted(nets):
            raise ValueError(f"order must list exactly the bus nets {nets}")
        ranked = list(order)
    else:

        def side(net: str) -> float:
            pts = pins_by_net[net]
            across = [p[1] if axis == "x" else p[0] for p in pts]
            return sum(across) / len(across)

        ranked = sorted(nets, key=lambda n: (side(n), n))
    n = len(ranked)
    lanes = {net: centre + (k - (n - 1) / 2.0) * pitch for k, net in enumerate(ranked)}
    return axis, lanes


def plan_net(
    axis: str,
    lane: float,
    pins: List[Tuple[float, float]],
    width: float,
    stub_layer: str,
    layer: str,
):
    """A _Plan for one bus net: stubs to the lane (+ vias) and the trunk along it."""
    from commands.astar_router import _Plan

    plan = _Plan()

    def add(lay: str, a: Tuple[float, float], b: Tuple[float, float]) -> None:
        if math.hypot(b[0] - a[0], b[1] - a[1]) < 1e-6:
            return
        a = (round(a[0], 4), round(a[1], 4))
        b = (round(b[0], 4), round(b[1], 4))
        plan.tracks.append((lay, a, b, width))
        plan.length += math.hypot(b[0] - a[0], b[1] - a[1])

    feet = []
    for px, py in pins:
        foot = (px, lane) if axis == "x" else (lane, py)
        add(stub_layer, (px, py), foot)
        if stub_layer != layer:
            plan.vias.append((round(foot[0], 4), round(foot[1], 4)))
        feet.append(foot)
    key = 0 if axis == "x" else 1
    feet.sort(key=lambda f: f[key])
    if len(feet) >= 2:
        add(layer, feet[0], feet[-1])
    plan.points = [(f[0], f[1], layer) for f in feet]
    return plan


def route_corridor_bus(rc: Any, params: Dict[str, Any]) -> Dict[str, Any]:
    board = rc.board
    t0 = time.time()
    try:
        box, poly = corridor_box(params.get("corridor"))
        ctx = rc._context()
        aliases = ctx["aliases"]
        layer = resolve_layer(aliases, params.get("layer") or ctx["cu"][0])
        stub_layer = resolve_layer(aliases, params.get("stubLayer") or params.get("layer") or layer)
        if layer is None or stub_layer is None:
            raise ValueError(f"unknown layer/stubLayer; board has {ctx['cu']}")
        conns = params.get("connections") or []
        pins_by_net: Dict[str, List[Tuple[float, float]]] = {}
        labels: Dict[str, List[str]] = {}
        opts_by_net: Dict[str, Dict[str, Any]] = {}
        for i, c in enumerate(conns):
            net = c.get("net")
            if net in pins_by_net:
                raise ValueError(f"connections[{i}]: net {net} listed twice")
            o = rc._options(
                ctx, net, {k: v for k, v in {**params, **c}.items() if k != "layersAllowed"}
            )
            opts_by_net[net] = o
            pads = []
            if c.get("pins"):
                for spec in c["pins"]:
                    ep = cg.parse_point(spec, board)
                    if ep["kind"] != "pad":
                        raise ValueError(f"{net}: pins must be {{ref, pad}}")
                    if ep["pad"].GetNetname() != net:
                        raise ValueError(f"{ep['label']} is not on net {net}")
                    pads.append(ep["pad"])
            else:
                axis_x = (box[2] - box[0]) >= (box[3] - box[1])
                lo, hi = (box[0], box[2]) if axis_x else (box[1], box[3])
                for fp in board.GetFootprints():
                    for p in fp.Pads():
                        if p.GetNetname() != net:
                            continue
                        v = cg.mm(p.GetPosition().x if axis_x else p.GetPosition().y)
                        if lo - 0.01 <= v <= hi + 0.01:
                            pads.append(p)
            if len(pads) < 2:
                raise ValueError(f"{net}: fewer than two pins along the corridor")
            lid = ctx["cu_ids"][stub_layer]
            off = [
                f"{p.GetParentFootprint().GetReference()}.{p.GetNumber()}"
                for p in pads
                if not p.IsOnLayer(lid)
            ]
            if off:
                raise ValueError(f"{net}: pins {off[:5]} have no copper on stubLayer {stub_layer}")
            pins_by_net[net] = [(cg.mm(p.GetPosition().x), cg.mm(p.GetPosition().y)) for p in pads]
            labels[net] = [f"{p.GetParentFootprint().GetReference()}.{p.GetNumber()}" for p in pads]
        if len(pins_by_net) < 1:
            raise ValueError("connections must list at least one net")
        rules = ctx["rules"]
        nets = list(pins_by_net)
        w_max = max(o["width"] for o in opts_by_net.values())
        clr = max(
            (
                float(params["clearance"])
                if params.get("clearance") is not None
                else float(rules.clearance(a, b))
            )
            for a in nets
            for b in nets
        )
        min_pitch = w_max + clr
        pitch = params.get("pitch")
        pitch = float(pitch) if pitch else math.ceil(min_pitch / 0.05 - 1e-9) * 0.05
        if pitch < min_pitch - 1e-9:
            raise ValueError(f"pitch {pitch} mm is below width + clearance ({min_pitch:.3f} mm)")
        axis, lanes = assign_lanes(box, pins_by_net, pitch, params.get("order"))
        span = (box[3] - box[1]) if axis == "x" else (box[2] - box[0])
        need = (len(nets) - 1) * pitch + w_max
        if need > span + 1e-9:
            raise ValueError(
                f"{len(nets)} lanes at {pitch} mm need {need:.2f} mm; the corridor is "
                f"{span:.2f} mm wide"
            )
    except ValueError as exc:
        return _fail("Invalid route_bus corridor request", str(exc))

    plans = {
        net: plan_net(
            axis, lanes[net], pins_by_net[net], opts_by_net[net]["width"], stub_layer, layer
        )
        for net in nets
    }
    if poly is not None:
        for net, plan in plans.items():
            for lay, a, b, _w in plan.tracks:
                if lay != layer:
                    continue
                for k in range(11):
                    x = a[0] + (b[0] - a[0]) * k / 10
                    y = a[1] + (b[1] - a[1]) * k / 10
                    if not cg.point_in_polygon(x, y, poly):
                        return _fail(
                            "Invalid route_bus corridor request",
                            f"the trunk of {net} leaves the corridor polygon at ({x:.2f}, {y:.2f})",
                        )
    rows = []
    violations = []
    for net in nets:
        others = []
        for other in nets:
            if other == net:
                continue
            op = plans[other]
            for lay, a, b, w in op.tracks:
                others.append(cg.Shape("capsule", (a[0], a[1], b[0], b[1], w / 2), [lay], other))
            for x, y in op.vias:
                others.append(
                    cg.Shape(
                        "circle", (x, y, opts_by_net[other]["viaSize"] / 2), ctx["cu"], other, "via"
                    )
                )
        bad = rc._check(ctx, net, plans[net], opts_by_net[net], others)
        violations += [dict(v, net=net) for v in bad]
        rows.append(
            {
                "net": net,
                "laneMm": round(lanes[net], 4),
                "pins": len(pins_by_net[net]),
                "lengthMm": round(plans[net].length, 3),
                "vias": len(plans[net].vias),
                "violations": len(bad),
            }
        )
    if violations:
        first = violations[0]
        return _fail(
            f"The corridor bus fails the exact clearance check ({len(violations)} violations); "
            "nothing was written",
            f"first: {first['net']} {first['item']} at {first['at']} vs {first['obstacle']} "
            f"(gap {first['gapMm']} < {first['requiredMm']} mm). Try another order, pitch, corridor "
            "or stubLayer",
            results=rows,
            violations=violations[:5],
            seconds=round(time.time() - t0, 3),
        )
    dry = bool(params.get("dryRun", False))
    locked = bool(params.get("locked", False))
    if not dry:
        written: List[Any] = []
        try:
            for net in nets:
                written += rc._write(net, plans[net], opts_by_net[net], locked)
        except Exception as exc:
            rc._delete(written)
            return _fail("Writing the bus failed; the board is unchanged", str(exc))
    lengths = {r["net"]: r["lengthMm"] for r in rows}
    return {
        "success": True,
        "message": (
            f"{'Planned' if dry else 'Routed'} {len(nets)} bus nets in a corridor on {layer} "
            f"(stubs on {stub_layer}) at {pitch} mm pitch"
        ),
        "mode": "corridor",
        "modeUsed": "corridor",
        "layer": layer,
        "stubLayer": stub_layer,
        "pitch": round(pitch, 4),
        "axis": axis,
        "order": sorted(nets, key=lambda n: lanes[n]),
        "results": rows,
        "lengths": lengths,
        "segments": sum(len(p.tracks) for p in plans.values()),
        "vias": sum(len(p.vias) for p in plans.values()),
        "written": not dry,
        "dryRun": dry,
        "locked": locked,
        "seconds": round(time.time() - t0, 3),
    }
