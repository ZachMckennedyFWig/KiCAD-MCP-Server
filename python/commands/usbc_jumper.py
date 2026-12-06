"""USB-C B-row jumpers for ``route_diff_pair {usbCJumper}`` (MCP_ISSUES #109).

A USB-C receptacle repeats D+ and D- on its A and B rows (A6/B6, A7/B7), and the board must
join each pair. Routed freely, a jumper can wrap round a neighbouring pin (on BC v3gg2 the
B6 -> A6 jumper ran east past A5 and sealed CC1 and its ESD diode). The rule here:

* A and B pins with no other connector pad between them are joined by one straight track on
  the pad layer;
* otherwise the B pin drops to the other outer layer through a via straight out of its pad
  (along the escape direction, away from the footprint origin), runs straight across on the
  other layer and comes back up through a via directly in front of its A-row partner, which
  takes a short stub. Nothing crosses another pin's escape on the pad layer. When the
  outward side is taken (the other data pair's jumper of a 0.5 mm row), the vias go on the
  inward side, under the receptacle body (``side: "in"``).

Each jumper is checked with the router's exact clearance check (earlier jumpers of the call
are obstacles); the first legal standoff of a few is used.
"""

from __future__ import annotations

import math
import re
from typing import Any, Dict, List, Sequence, Tuple

from utils import copper_geometry as cg

_PIN = re.compile(r"^([AB])(\d+)$")
STANDOFF_STEPS = (0.0, 0.2, 0.4, 0.6, 0.9)


def _xy(item: Any) -> Tuple[float, float]:
    p = item.GetPosition()
    return cg.mm(p.x), cg.mm(p.y)


def plan_usbc_jumpers(
    rc: Any, ctx: Dict[str, Any], ref: str, nets: Sequence[str], params: Dict[str, Any]
) -> Tuple[List[Tuple[str, Any, Dict[str, Any]]], List[Dict[str, Any]]]:
    """``(planned [(net, plan, opts)], rows)``. Raises ValueError when ``ref`` is missing."""
    from commands.astar_router import _Plan
    from commands.route_nets import _plan_shapes

    board = rc.board
    fp = board.FindFootprintByReference(str(ref))
    if fp is None:
        raise ValueError(f"usbCJumper: footprint {ref} not found")
    import pcbnew

    fx, fy = _xy(fp)
    pads = list(fp.Pads())
    cu = ctx["cu"]
    planned: List[Tuple[str, Any, Dict[str, Any]]] = []
    extra: List[cg.Shape] = []
    rows: List[Dict[str, Any]] = []
    for net in nets:
        mine = [p for p in pads if p.GetNetname() == net and _PIN.match(p.GetNumber() or "")]
        a = [p for p in mine if p.GetNumber().startswith("A")]
        b = [p for p in mine if p.GetNumber().startswith("B")]
        if len(a) != 1 or len(b) != 1:
            rows.append(
                {
                    "net": net,
                    "status": "skipped",
                    "reason": f"{ref} has {len(a)} A-row and {len(b)} B-row pad(s) on {net}",
                }
            )
            continue
        pa, pb = a[0], b[0]
        label = f"{ref}.{pb.GetNumber()} -> {ref}.{pa.GetNumber()}"
        layer = "F.Cu" if pa.IsOnLayer(pcbnew.F_Cu) else "B.Cu"
        if layer not in cu:
            layer = cu[0]
        other = cu[-1] if layer == cu[0] else cu[0]
        opts = rc._options(ctx, net, {k: params[k] for k in ("via", "width") if k in params})
        _anchors, ids = rc._items_group(ctx, [pb], net, cu)
        if pa.m_Uuid.AsString() in ids:
            rows.append({"net": net, "jumper": label, "status": "alreadyConnected"})
            continue
        ax, ay = _xy(pa)
        bx, by = _xy(pb)
        dist = math.hypot(ax - bx, ay - by) or 1e-9
        ux, uy = (ax - bx) / dist, (ay - by) / dist
        between = []
        for q in pads:
            if q is pa or q is pb:
                continue
            qx, qy = _xy(q)
            t = (qx - bx) * ux + (qy - by) * uy
            off = abs(-(qx - bx) * uy + (qy - by) * ux)
            if 0 < t < dist and off < 0.6:
                between.append(q.GetNumber())
        w = opts["width"]
        candidates: List[Any] = []
        if not between:
            plan = _Plan()
            plan.points = [(bx, by, layer), (ax, ay, layer)]
            plan.tracks = [(layer, (bx, by), (ax, ay), w)]
            plan.length = dist
            candidates.append(("direct", plan))
        else:
            nx, ny = -uy, ux
            if (bx - fx) * nx + (by - fy) * ny < 0:
                nx, ny = -nx, -ny
            bb = pb.GetBoundingBox()
            ext = abs(nx) * cg.mm(bb.GetWidth()) / 2 + abs(ny) * cg.mm(bb.GetHeight()) / 2
            clr = ctx["rules"].for_net(net)["clearance"]
            base = ext + clr + opts["viaSize"] / 2 + 0.05
            for side, sgn in (("out", 1.0), ("in", -1.0)):
                for step in STANDOFF_STEPS:
                    d = sgn * (base + step)
                    vb = (bx + nx * d, by + ny * d)
                    va = (ax + nx * d, ay + ny * d)
                    plan = _Plan()
                    plan.points = [
                        (bx, by, layer),
                        (vb[0], vb[1], layer),
                        (vb[0], vb[1], other),
                        (va[0], va[1], other),
                        (va[0], va[1], layer),
                        (ax, ay, layer),
                    ]
                    plan.tracks = [
                        (layer, (bx, by), vb, w),
                        (other, vb, va, w),
                        (layer, va, (ax, ay), w),
                    ]
                    plan.vias = [vb, va]
                    plan.length = 2 * abs(d) + dist
                    candidates.append((side, plan))
        row: Dict[str, Any] = {"net": net, "jumper": label}
        if between:
            row["across"] = between[:8]
        last = None
        for kind, plan in candidates:
            bad = rc._check(ctx, net, plan, opts, extra)
            if not bad:
                planned.append((net, plan, opts))
                extra += _plan_shapes(
                    net, plan, {"viaSize": opts["viaSize"], "viaDrill": opts["viaDrill"]}, cu
                )
                row.update(
                    {
                        "status": "planned",
                        "kind": "direct" if kind == "direct" else "via",
                        **({"side": kind} if kind != "direct" else {}),
                        "vias": [[round(v, 4) for v in xy] for xy in plan.vias],
                        "lengthMm": round(plan.length, 3),
                    }
                )
                break
            last = bad[0]
        else:
            row["status"] = "failed"
            if last is not None:
                row["violation"] = {
                    k: last[k]
                    for k in ("obstacle", "layer", "at", "gapMm", "requiredMm")
                    if k in last
                }
        rows.append(row)
    return planned, rows
