"""check_crystal: crystal / oscillator placement check (BC_Player wishlist "From BC Player
v3": the TUSB9261 crystal had XI routed 22 mm with two vias until it was turned 180).

Per crystal (``Y*`` / ``X*`` parts, a footprint named Crystal / Resonator / Oscillator,
or a value in Hz):

* its two signal nets (XI / XO), the IC pins they go to (pin names from the board pads or
  the schematic), and its ground pads (4-pad crystals have the signal pads on a
  diagonal);
* pin order vs pad order: the straight links IC pin -> crystal pad of the two nets
  cross when the crystal sits the wrong way round; every rotation of the crystal (about
  its centre) is scored, and the best one is suggested;
* routed length and vias per XI / XO net, and the load caps' distance to their pad.

Read only.
"""

from __future__ import annotations

import math
import re
from typing import Any, Dict, List, Tuple

from commands import placement_board as pb
from commands import placement_geom as pg
from utils.summarize import resolve_limit, summarize_items

Point = Tuple[float, float]
_XTAL_FP = re.compile(r"crystal|resonator|oscillator|xtal|\bxo\b|tcxo", re.I)
# a value that is a frequency ("24MHz", "32.768 kHz 12.5pF"), not "600R@100MHz"
_HZ = re.compile(r"^\s*\d+(?:\.\d+)?\s*[kMG]?Hz\b", re.I)
_NOT_XTAL = ("C", "R", "L", "FB", "D", "Q", "J", "TP", "SW", "U", "F")


def _cross(a: Point, b: Point, c: Point, d: Point) -> bool:
    def ccw(p, q, r):
        return (r[1] - p[1]) * (q[0] - p[0]) - (q[1] - p[1]) * (r[0] - p[0])

    return ccw(a, b, c) * ccw(a, b, d) < 0 and ccw(c, d, a) * ccw(c, d, b) < 0


def _dist(a: Point, b: Point) -> float:
    return math.hypot(a[0] - b[0], a[1] - b[1])


def _rot(p: Point, c: Point, deg: float) -> Point:
    a = math.radians(deg)
    co, si = math.cos(a), math.sin(a)
    x, y = p[0] - c[0], p[1] - c[1]
    return (c[0] + x * co + y * si, c[1] - x * si + y * co)


def is_crystal(part: Dict[str, Any]) -> bool:
    ref = part["ref"]
    prefix = pg.ref_prefix(ref)
    if prefix in ("Y", "X", "XTAL", "XO", "OSC"):
        return True
    if prefix in _NOT_XTAL:
        return False
    return bool(_XTAL_FP.search(part.get("fpName") or "")) or bool(
        _HZ.search(str(part.get("value") or ""))
    )


def _net_copper(board: Any) -> Dict[str, Dict[str, float]]:
    out: Dict[str, Dict[str, float]] = {}
    for item in pb.copper_items(board):
        d = out.setdefault(item["net"], {"mm": 0.0, "vias": 0})
        if item["kind"] == "via":
            d["vias"] += 1
        else:
            d["mm"] += _dist(item["a"], item["b"])
    return out


def check_crystal(board: Any, params: Dict[str, Any]) -> Dict[str, Any]:
    from commands import schematic_pin_roles as pin_roles

    parts = pb.read_parts(board, with_shape=False)
    try:
        roles_source = pin_roles.annotate_parts(parts, pb.board_file(board))
    except Exception:
        roles_source = "none"
    by_ref = {p["ref"]: p for p in parts}
    refs = params.get("refs")
    if isinstance(refs, str):
        refs = [refs]
    if refs:
        missing = [r for r in refs if r not in by_ref]
        if missing:
            return {"success": False, "message": f"Footprint(s) not found: {', '.join(missing)}"}
        xtals = [by_ref[r] for r in refs]
    else:
        xtals = [p for p in parts if is_crystal(p)]
    max_len = float(params.get("maxLengthMm", 10.0))
    max_cap = float(params.get("maxLoadCapMm", 3.0))
    want_ic = params.get("ic")
    copper = _net_copper(board)
    net_pads: Dict[str, List[Tuple[Dict[str, Any], Dict[str, Any]]]] = {}
    for p in parts:
        for pad in p["pads"]:
            if pg.is_connected_net(pad["net"]):
                net_pads.setdefault(pad["net"], []).append((p, pad))
    rows: List[Dict[str, Any]] = []
    for x in xtals:
        pads = [pad for pad in x["pads"] if pg.is_connected_net(pad["net"])]
        sig = [pad for pad in pads if not pg.is_ground(pad["net"]) and not pg.is_power(pad["net"])]
        gnd = [pad for pad in pads if pg.is_ground(pad["net"])]
        nets = list(dict.fromkeys(pad["net"] for pad in sig))
        row: Dict[str, Any] = {"ref": x["ref"], "value": x.get("value") or "", "problems": []}
        if len(nets) != 2:
            if len(nets) == 1 and len(sig) == 1:
                row["kind"] = "oscillator"
                row["nets"] = nets
            else:
                row["problems"].append(f"{len(nets)} signal net(s): not a 2-pin crystal")
            rows.append(row)
            continue
        # the IC: a part with pins on both nets (or the one asked for)
        cands: Dict[str, int] = {}
        for net in nets:
            for p, _pad in net_pads.get(net, []):
                if p["ref"] != x["ref"] and pg.ref_prefix(p["ref"]) not in ("C", "R", "L"):
                    cands[p["ref"]] = cands.get(p["ref"], 0) + 1
        ic_ref = want_ic if want_ic in by_ref else None
        if ic_ref is None:
            both = [r for r, n in cands.items() if n >= 2]
            if both:
                xc = (x["x"], x["y"])
                ic_ref = min(both, key=lambda r: _dist(xc, (by_ref[r]["x"], by_ref[r]["y"])))
        if ic_ref is None:
            row["problems"].append("no IC with pins on both crystal nets")
            rows.append(row)
            continue
        ic = by_ref[ic_ref]
        row["ic"] = ic_ref
        centre = (x["x"], x["y"])
        links: List[Tuple[str, Point, Point]] = []
        net_rows = []
        for net in nets:
            xp = [pad for pad in sig if pad["net"] == net]
            ip = [pad for pad in ic["pads"] if pad["net"] == net]
            if not ip:
                continue
            a, b = min(
                ((q, r) for q in xp for r in ip),
                key=lambda qr: _dist((qr[0]["x"], qr[0]["y"]), (qr[1]["x"], qr[1]["y"])),
            )
            links.append((net, (a["x"], a["y"]), (b["x"], b["y"])))
            cu = copper.get(net, {"mm": 0.0, "vias": 0})
            nr = {
                "net": net,
                "pin": f"{ic_ref}.{b['num']}",
                "pad": f"{x['ref']}.{a['num']}",
                "straightMm": round(_dist((a["x"], a["y"]), (b["x"], b["y"])), 2),
                "routedMm": round(cu["mm"], 2),
                "vias": int(cu["vias"]),
            }
            if b.get("pinName"):
                nr["pinName"] = b["pinName"]
            net_rows.append(nr)
            if cu["mm"] > max_len:
                row["problems"].append(f"{net} routed {cu['mm']:.1f} mm (> {max_len} mm)")
            if cu["vias"]:
                row["problems"].append(f"{net} has {cu['vias']} via(s)")
        row["nets"] = net_rows
        crossed = len(links) == 2 and _cross(links[0][1], links[0][2], links[1][1], links[1][2])
        row["crossed"] = crossed
        # every quarter turn of the crystal about its centre
        scores = []
        for k in range(4):
            deg = 90.0 * k
            segs = [(_rot(a, centre, deg), b) for _n, a, b in links]
            c = len(segs) == 2 and _cross(segs[0][0], segs[0][1], segs[1][0], segs[1][1])
            scores.append(
                {
                    "rotation": round((x["rot"] + deg) % 360.0, 1),
                    "turnBy": deg,
                    "crossed": c,
                    "linkMm": round(sum(_dist(a, b) for a, b in segs), 2),
                }
            )
        best = min(scores, key=lambda s: (s["crossed"], s["linkMm"]))
        row["rotations"] = scores
        if crossed:
            row["problems"].append(
                f"XI/XO links cross: pad order is the reverse of the pin order; turn "
                f"{x['ref']} by {best['turnBy']:.0f} (to {best['rotation']:.0f})"
            )
        elif best["turnBy"] and best["linkMm"] < scores[0]["linkMm"] - 0.3:
            row["hint"] = (
                f"turning {x['ref']} by {best['turnBy']:.0f} shortens the links "
                f"{scores[0]['linkMm']} -> {best['linkMm']} mm"
            )
        row["suggestedRotation"] = best["rotation"]
        # load caps: a cap between a crystal net and ground
        caps = []
        for net in nets:
            xp = [(pad["x"], pad["y"]) for pad in sig if pad["net"] == net]
            for p, pad in net_pads.get(net, []):
                if pg.ref_prefix(p["ref"]) != "C" or len(p["pads"]) != 2:
                    continue
                other = [q for q in p["pads"] if q is not pad]
                if not other or not pg.is_ground(other[0]["net"]):
                    continue
                d = min(_dist((pad["x"], pad["y"]), q) for q in xp)
                caps.append({"ref": p["ref"], "net": net, "distanceMm": round(d, 2)})
                if d > max_cap:
                    row["problems"].append(f"load cap {p['ref']} is {d:.1f} mm from its pad")
        row["loadCaps"] = caps
        if gnd:
            ic_gnd = [(q["x"], q["y"]) for q in ic["pads"] if pg.is_ground(q["net"])]
            if ic_gnd:
                row["gndPadToIcGndMm"] = round(
                    min(_dist((g["x"], g["y"]), q) for g in gnd for q in ic_gnd), 2
                )
        row["problemCount"] = len(row["problems"])
        rows.append(row)
    flagged = [r for r in rows if r["problems"]]
    limit = resolve_limit(params)
    msg = f"Checked {len(rows)} crystal(s): {len(flagged)} with problems"
    if flagged:
        msg += f" ({flagged[0]['ref']}: {flagged[0]['problems'][0]})"
    return {
        "success": True,
        "message": msg,
        "counts": {"checked": len(rows), "flagged": len(flagged),
                   "crossed": sum(1 for r in rows if r.get("crossed"))},  # fmt: skip
        **summarize_items(rows, limit, "crystals"),
        "pinRoles": roles_source,
    }
