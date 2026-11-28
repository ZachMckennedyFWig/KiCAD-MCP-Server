"""Read-only pin audits for dense parts (MCP_WISHLIST "escape audit", "decap orientation").

``escape_audit``
    For every power/GND pin of a fine-pitch part: is there still a way out? A pin has
    an escape when it is already connected (a same-net track or via touches it, or the
    pad touches a filled same-net pour on its own layer: covered, or joined by thermal
    spokes across the relief gap), when a straight corridor leads outward from
    it (along the pad's long axis, away from the part centre), when a corridor inward
    under the body ends in a legal via spot, or when an adjacent same-net pin of the
    same part has one of those. Pins without any are reported as ``boxed`` with the
    nets (and items) whose copper blocks the corridors: run it before autorouting and
    after each routing pass.

``check_decap_orientation``
    For every pair of adjacent IC pins on two different nets that a nearby 2-pin
    capacitor connects (VDD/VSS pairs, oscillator/ground pairs), flags the caps whose
    pads are swapped relative to the pins, i.e. where pin A's net sits on the cap pad
    nearer pin B. Rotating such a cap by 180 degrees untangles the links.

Clearances come from the project's net classes (``utils.copper_geometry.Rules``).
"""

from __future__ import annotations

import math
import re
from collections import Counter
from typing import Any, Dict, List, Optional, Sequence, Tuple

from utils.summarize import group_counts, resolve_limit, summarize_items

from utils import copper_geometry as cg

_GROUND_RE = re.compile(r"^(A|D|P|SH|CHASSIS)?GND\w*$|^VSS\w*$|^GND", re.IGNORECASE)
_SUPPLY_RE = re.compile(r"^\+|VDD|VCC|^VBUS|^VBAT|^VIN$|^VIO|^VSYS|^V\d|^\d+V\d*", re.IGNORECASE)
_NOT_SUPPLY_RE = re.compile(
    r"SENSE|_EN$|^EN_|_EN_|FLT|FAULT|_PG$|PGOOD|DET|_DIV$|_FB$|_SW$|_LX$|_DP$|_DM$",
    re.IGNORECASE,
)


def is_power_net(name: str) -> bool:
    leaf = name.rsplit("/", 1)[-1]
    if _GROUND_RE.search(leaf):
        return True
    return bool(_SUPPLY_RE.search(leaf)) and not _NOT_SUPPLY_RE.search(leaf)


def default_power_nets(board: Any) -> List[str]:
    """Ground/supply-named nets plus every net that owns a copper zone."""
    names = {str(n) for n in board.GetNetsByName().keys() if str(n)}
    out = {n for n in names if is_power_net(n)}
    for z in board.Zones():
        try:
            if not z.GetIsRuleArea() and z.GetNetname():
                out.add(z.GetNetname())
        except Exception:
            continue
    return sorted(n for n in out if not n.lower().startswith("unconnected-"))


def _copper_pads(fp: Any, pcbnew: Any) -> List[Any]:
    npth = getattr(pcbnew, "PAD_ATTRIB_NPTH", -1)
    return [p for p in fp.Pads() if p.GetAttribute() != npth]


def _centre(p: Any) -> Tuple[float, float]:
    v = p.GetPosition()
    return cg.mm(v.x), cg.mm(v.y)


def _nearest(centres: Sequence[Tuple[float, float]]) -> List[float]:
    out = []
    for i, (x, y) in enumerate(centres):
        best = 99.0
        for j, (u, v) in enumerate(centres):
            if i != j:
                d = math.hypot(u - x, v - y)
                if d > 1e-3:
                    best = min(best, d)
        out.append(best)
    return out


class _UnionFind:
    def __init__(self, n: int) -> None:
        self.p = list(range(n))

    def find(self, i: int) -> int:
        while self.p[i] != i:
            self.p[i] = self.p[self.p[i]]
            i = self.p[i]
        return i

    def union(self, a: int, b: int) -> None:
        self.p[self.find(a)] = self.find(b)


def outline_samples(
    s: cg.Shape, eps: float = 0.02, step: float = 0.05
) -> List[Tuple[float, float]]:
    """Points just outside a pad shape's edge (``eps`` mm out, about ``step`` apart).

    A thermal-relief pad sits in a hole of its zone's fill; the spokes cross the gap and
    meet the pad edge, so a fill that touches the pad contains some of these points while
    the pad centre lies in the hole.
    """
    g0 = s.geom
    out: List[Tuple[float, float]] = []

    def ring(cx: float, cy: float, r: float, a0: float = 0.0, a1: float = 2 * math.pi):
        n = max(8, int(math.ceil(abs(a1 - a0) * r / step)))
        for k in range(n + 1):
            a = a0 + (a1 - a0) * k / n
            out.append((cx + r * math.cos(a), cy + r * math.sin(a)))

    def walk(a: Tuple[float, float], b: Tuple[float, float]):
        n = max(1, int(math.ceil(math.hypot(b[0] - a[0], b[1] - a[1]) / step)))
        for k in range(n + 1):
            t = k / n
            out.append((a[0] + (b[0] - a[0]) * t, a[1] + (b[1] - a[1]) * t))

    if s.kind == "circle":
        ring(g0[0], g0[1], g0[2] + eps)
    elif s.kind == "rect":
        x0, y0, x1, y1 = g0[0] - eps, g0[1] - eps, g0[2] + eps, g0[3] + eps
        for a, b in (
            ((x0, y0), (x1, y0)),
            ((x1, y0), (x1, y1)),
            ((x1, y1), (x0, y1)),
            ((x0, y1), (x0, y0)),
        ):
            walk(a, b)
    elif s.kind == "capsule":
        ax, ay, bx, by, r = g0
        r += eps
        ang = math.atan2(by - ay, bx - ax)
        nx, ny = -math.sin(ang), math.cos(ang)
        walk((ax + nx * r, ay + ny * r), (bx + nx * r, by + ny * r))
        walk((ax - nx * r, ay - ny * r), (bx - nx * r, by - ny * r))
        ring(bx, by, r, ang - math.pi / 2, ang + math.pi / 2)
        ring(ax, ay, r, ang + math.pi / 2, ang + 3 * math.pi / 2)
    else:
        pts = list(g0[0])
        cx = sum(p[0] for p in pts) / len(pts)
        cy = sum(p[1] for p in pts) / len(pts)
        grown = []
        for px, py in pts:
            d = math.hypot(px - cx, py - cy) or 1.0
            grown.append((px + (px - cx) / d * eps, py + (py - cy) / d * eps))
        for i in range(len(grown)):
            walk(grown[i], grown[(i + 1) % len(grown)])
    return out


def _describe(s: cg.Shape) -> str:
    if s.role == "pad":
        return f"{s.ref} ({s.net or 'no net'})"
    if s.role == "keepout":
        return "rule area"
    return f"{s.role} {s.net or 'no net'}"


# ---------------------------------------------------------------- escape_audit


def escape_audit(board: Any, params: Dict[str, Any]) -> Dict[str, Any]:
    import pcbnew

    # Imported here: commands.board_repair imports this module.
    from commands.board_repair import (
        board_holes,
        expand_nets,
        pad_copper_layer,
        pad_label,
        zone_regions,
    )

    refs = params.get("refs")
    if isinstance(refs, str):
        refs = [refs]
    refs = set(refs or [])
    if params.get("nets"):
        nets, err = expand_nets(board, params["nets"])
        if err:
            raise ValueError(err)
    else:
        nets = default_power_nets(board)
    net_set = set(nets)
    pitch_max = float(params.get("pitchMaxMm", 0.65))
    length = float(params.get("escapeLengthMm", 1.0))
    if length <= 0:
        raise ValueError("escapeLengthMm must be > 0")
    width_override = params.get("widthMm")
    include_ok = bool(params.get("includeOk", False))
    limit = resolve_limit(params)
    if refs:
        missing = [r for r in refs if board.FindFootprintByReference(r) is None]
        if missing:
            raise ValueError(f"footprints not found: {sorted(missing)}")

    shapes, cu_names = cg.collect_copper(board, pcbnew)
    cu = list(cu_names.values())
    index = cg.SpatialIndex(shapes + cg.keepout_shapes(board, pcbnew, cu_names))
    rules = cg.Rules(board)
    holes = board_holes(board)
    pours = zone_regions(board, nets, cu_names)

    def blockers(net: str, layer: str, a, b, hw: float) -> List[cg.Shape]:
        x0, y0 = min(a[0], b[0]) - 1.5, min(a[1], b[1]) - 1.5
        x1, y1 = max(a[0], b[0]) + 1.5, max(a[1], b[1]) + 1.5
        out = []
        for s in index.query(x0, y0, x1, y1):
            if layer not in s.layers:
                continue
            if s.role == "keepout":
                if s.meta.get("noTracks") and s.segment_distance(a, b) < hw:
                    out.append(s)
                continue
            if s.net == net and s.role != "hole":
                continue
            need = rules.hole_clearance if s.role == "hole" else rules.clearance(net, s.net)
            if s.segment_distance(a, b) - hw < need - 1e-6:
                out.append(s)
        return out

    def via_blockers(net: str, x: float, y: float, vr: float, drill: float) -> List[Any]:
        out: List[Any] = []
        for hx, hy, hr in holes:
            if abs(hx - x) < 2 and abs(hy - y) < 2:
                if math.hypot(hx - x, hy - y) - hr - drill / 2 < rules.hole_to_hole - 1e-6:
                    out.append("hole")
        reach = vr + 1.0
        for s in index.query(x - reach, y - reach, x + reach, y + reach):
            if s.role == "keepout":
                if s.meta.get("noVias") and s.distance(x, y) < vr:
                    out.append(s)
                continue
            if not s.layers or (s.net == net and s.role != "hole"):
                continue
            need = rules.hole_clearance if s.role == "hole" else rules.clearance(net, s.net)
            if s.distance(x, y) - vr < need - 1e-6:
                out.append(s)
        return out

    def touches_pour(net: str, layer: str, x: float, y: float, shapes: List[cg.Shape]) -> bool:
        """The pad's centre is in a filled same-net zone on its layer, or the fill meets
        the pad's edge (thermal spokes): either way the pad is connected (#32)."""
        regions = [zr for zr in pours.get(net, []) if zr.layer == layer and zr.filled]
        if not regions:
            return False
        if any(zr.contains(x, y) for zr in regions):
            return True
        for s in shapes:
            for px, py in outline_samples(s):
                if any(zr.contains(px, py) for zr in regions):
                    return True
        return False

    smd = {getattr(pcbnew, "PAD_ATTRIB_SMD", -1), getattr(pcbnew, "PAD_ATTRIB_CONN", -2)}
    pins: List[Dict[str, Any]] = []
    parts = 0
    for fp in board.GetFootprints():
        ref = fp.GetReference()
        if refs and ref not in refs:
            continue
        pads = _copper_pads(fp, pcbnew)
        if len(pads) < 2:
            continue
        centres = [_centre(p) for p in pads]
        nearest = _nearest(centres)
        pitch = min(nearest)
        if not refs and pitch >= pitch_max:
            continue
        idx = [i for i, p in enumerate(pads) if p.GetNetname() in net_set]
        if not idx:
            continue
        parts += 1
        xs = [c[0] for c in centres]
        ys = [c[1] for c in centres]
        fcx, fcy = (min(xs) + max(xs)) / 2, (min(ys) + max(ys)) / 2
        found: Dict[int, Dict[str, Any]] = {}
        for i in idx:
            pad = pads[i]
            net = pad.GetNetname()
            label = pad_label(pad)
            x, y = centres[i]
            row: Dict[str, Any] = {"pin": label, "net": net, "escapes": []}
            found[i] = row
            if pad.GetAttribute() not in smd:
                row["escapes"].append("throughHole")
                continue
            layer = pad_copper_layer(pad, cu_names)
            if layer is None:
                continue
            bb = pad.GetBoundingBox()
            w, h = cg.mm(bb.GetWidth()), cg.mm(bb.GetHeight())
            own = [
                s
                for s in index.query(x - 0.01, y - 0.01, x + 0.01, y + 0.01)
                if s.role == "pad" and s.ref == label and layer in s.layers
            ]
            for s in index.query(x - w, y - h, x + w, y + h):
                if s.net != net or s.role not in ("track", "via") or layer not in s.layers:
                    continue
                g0 = s.geom
                if s.kind == "capsule":
                    touch = any(
                        o.segment_distance((g0[0], g0[1]), (g0[2], g0[3])) <= g0[4] + 1e-4
                        for o in own
                    )
                else:
                    touch = any(o.distance(g0[0], g0[1]) <= g0[2] + 1e-4 for o in own)
                if touch:
                    row["escapes"].append("connected")
                    break
            own_shapes = own or [
                cg.Shape(
                    "rect",
                    (
                        cg.mm(bb.GetLeft()),
                        cg.mm(bb.GetTop()),
                        cg.mm(bb.GetRight()),
                        cg.mm(bb.GetBottom()),
                    ),
                    [layer],
                )
            ]
            if touches_pour(net, layer, x, y, own_shapes):
                row["escapes"].append("pour")
            dx, dy = x - fcx, y - fcy
            if w > 1.2 * h:
                ux, uy = (math.copysign(1.0, dx) if abs(dx) > 1e-6 else 1.0), 0.0
            elif h > 1.2 * w:
                ux, uy = 0.0, (math.copysign(1.0, dy) if abs(dy) > 1e-6 else 1.0)
            elif abs(dx) >= abs(dy):
                ux, uy = (math.copysign(1.0, dx) if abs(dx) > 1e-6 else 1.0), 0.0
            else:
                ux, uy = 0.0, math.copysign(1.0, dy)
            half = (w if ux else h) / 2
            nr = rules.for_net(net)
            width = float(width_override or min(nr["track_width"], min(w, h)))
            hw = width / 2
            out_end = (x + ux * (half + length), y + uy * (half + length))
            blk_out = blockers(net, layer, (x, y), out_end, hw)
            if not blk_out:
                row["escapes"].append("outward")
            vr, vdrill = nr["via_diameter"] / 2, nr["via_drill"]
            blk_in: List[Any] = []
            d = half + vr + 0.05
            inward_ok = False
            while d <= half + length + 1e-9:
                vx, vy = x - ux * d, y - uy * d
                b1 = blockers(net, layer, (x, y), (vx, vy), hw)
                b2 = via_blockers(net, vx, vy, vr, vdrill) if not b1 else []
                if not b1 and not b2:
                    inward_ok = True
                    break
                if not blk_in:
                    blk_in = b1 + b2
                d += 0.1
            if inward_ok:
                row["escapes"].append("inward")
            row["_blockers"] = [b for b in blk_out + blk_in if isinstance(b, cg.Shape)]
            row["direction"] = [ux, uy]

        # Adjacent same-net pins share their escapes.
        uf = _UnionFind(len(pads))
        for a in idx:
            for b in idx:
                if a < b and pads[a].GetNetname() == pads[b].GetNetname():
                    ca, cb = centres[a], centres[b]
                    if math.hypot(ca[0] - cb[0], ca[1] - cb[1]) <= 1.6 * pitch + 1e-6:
                        uf.union(a, b)
        groups: Dict[int, List[int]] = {}
        for i in idx:
            groups.setdefault(uf.find(i), []).append(i)
        for members in groups.values():
            free = [m for m in members if found[m]["escapes"]]
            for m in members:
                row = found[m]
                if row["escapes"]:
                    row["ok"] = True
                elif free:
                    row["ok"] = True
                    row["escapes"] = ["viaNeighbour:" + found[free[0]]["pin"]]
                else:
                    row["ok"] = False
                pins.append(row)

    boxed: List[Dict[str, Any]] = []
    blocking = Counter()
    for row in pins:
        blks = row.pop("_blockers", [])
        row.pop("direction", None)
        if row["ok"]:
            continue
        nets_here = Counter(
            s.net or ("rule area" if s.role == "keepout" else "no net") for s in blks
        )
        blocking.update(set(nets_here))
        descr = []
        for s in blks:
            dsc = _describe(s)
            if dsc not in descr:
                descr.append(dsc)
        boxed.append(
            {
                "pin": row["pin"],
                "net": row["net"],
                "boxedBy": [n for n, _ in nets_here.most_common()],
                "blockers": descr[:6],
            }
        )
    ok_rows = [r for r in pins if r["ok"]]
    result: Dict[str, Any] = {
        "success": True,
        "message": (
            f"Checked {len(pins)} power/GND pin(s) on {parts} part(s): {len(boxed)} boxed in"
            + (
                " ("
                + ", ".join(f"{b['pin']} boxed by {', '.join(b['boxedBy'][:3])}" for b in boxed[:3])
                + ")"
                if boxed
                else ""
            )
        ),
        "counts": {"parts": parts, "pins": len(pins), "ok": len(ok_rows), "boxed": len(boxed)},
        "byEscape": group_counts(ok_rows, lambda r: r["escapes"][0].split(":")[0]),
        "blockingNets": dict(blocking.most_common(limit)),
        **summarize_items(boxed, limit, "boxed"),
        "netsChecked": len(nets),
    }
    if include_ok:
        result.update(
            summarize_items(
                [{"pin": r["pin"], "net": r["net"], "escapes": r["escapes"]} for r in ok_rows],
                limit,
                "ok",
            )
        )
    if not parts:
        result["hint"] = (
            f"no part with a pin pitch under {pitch_max} mm has a pin on the checked nets; "
            "pass refs to audit specific parts, or raise pitchMaxMm"
        )
    return result


# ---------------------------------------------------------------- decap orientation


def check_decap_orientation(board: Any, params: Dict[str, Any]) -> Dict[str, Any]:
    import pcbnew
    from commands.board_repair import pad_label

    refs = params.get("refs")
    if isinstance(refs, str):
        refs = [refs]
    refs = set(refs or [])
    cap_prefixes = [str(p) for p in (params.get("capPrefixes") or ["C"])]
    max_d = float(params.get("maxDistanceMm", 4.0))
    tol = float(params.get("toleranceMm", 0.05))
    min_align = float(params.get("minAlignment", 0.5))
    all_pairs = bool(params.get("allPairs", False))
    min_pins = int(params.get("minPins", 4))
    include_ok = bool(params.get("includeOk", False))
    limit = resolve_limit(params)
    if refs:
        missing = [r for r in refs if board.FindFootprintByReference(r) is None]
        if missing:
            raise ValueError(f"footprints not found: {sorted(missing)}")

    def is_cap(ref: str) -> bool:
        return any(re.match(rf"^{re.escape(px)}\d", ref) for px in cap_prefixes)

    caps: Dict[frozenset, List[Tuple[Any, Dict[str, Dict[str, Any]]]]] = {}
    for fp in board.GetFootprints():
        ref = fp.GetReference()
        if not is_cap(ref):
            continue
        pads = [p for p in _copper_pads(fp, pcbnew) if p.GetNetname()]
        if len(pads) != 2 or pads[0].GetNetname() == pads[1].GetNetname():
            continue
        key = frozenset(p.GetNetname() for p in pads)
        by_net = {p.GetNetname(): _centre(p) for p in pads}
        nums = {p.GetNetname(): str(p.GetNumber()) for p in pads}
        caps.setdefault(key, []).append((fp, {"pos": by_net, "num": nums}))

    best: Dict[str, Dict[str, Any]] = {}
    for fp in board.GetFootprints():
        ref = fp.GetReference()
        if is_cap(ref) or (refs and ref not in refs):
            continue
        pads = [p for p in _copper_pads(fp, pcbnew) if p.GetNetname()]
        if len(pads) < min_pins:
            continue
        centres = [_centre(p) for p in pads]
        pitch = min(_nearest(centres))
        for i, a in enumerate(pads):
            for j in range(i + 1, len(pads)):
                b = pads[j]
                na, nb = a.GetNetname(), b.GetNetname()
                if na == nb or "unconnected-" in na.lower() or "unconnected-" in nb.lower():
                    continue
                if not all_pairs and not (is_power_net(na) or is_power_net(nb)):
                    continue  # decoupling serves a supply/ground pin pair
                pa, pb = centres[i], centres[j]
                if math.hypot(pa[0] - pb[0], pa[1] - pb[1]) > 1.6 * pitch + 1e-6:
                    continue
                mid = ((pa[0] + pb[0]) / 2, (pa[1] + pb[1]) / 2)
                for cap, info in caps.get(frozenset((na, nb)), []):
                    c = cap.GetPosition()
                    d = math.hypot(cg.mm(c.x) - mid[0], cg.mm(c.y) - mid[1])
                    if d > max_d:
                        continue
                    cref = cap.GetReference()
                    if cref in best and best[cref]["_d"] <= d:
                        continue
                    ca, cb = info["pos"][na], info["pos"][nb]
                    straight = math.dist(ca, pa) + math.dist(cb, pb)
                    crossed = math.dist(ca, pb) + math.dist(cb, pa)
                    # Alignment of the cap's A->B pad axis with the pins' A->B axis: -1 is
                    # a cap lying along the pin row the wrong way round; near 0 the cap is
                    # across the row and its orientation hardly matters.
                    va = (cb[0] - ca[0], cb[1] - ca[1])
                    vp = (pb[0] - pa[0], pb[1] - pa[1])
                    norm = math.hypot(*va) * math.hypot(*vp)
                    align = (va[0] * vp[0] + va[1] * vp[1]) / norm if norm else 0.0
                    best[cref] = {
                        "_d": d,
                        "cap": cref,
                        "ic": ref,
                        "pins": [f"{pad_label(a)} ({na})", f"{pad_label(b)} ({nb})"],
                        "capPads": [
                            f"{cref}.{info['num'][na]} ({na})",
                            f"{cref}.{info['num'][nb]} ({nb})",
                        ],
                        "distanceMm": round(d, 3),
                        "straightMm": round(straight, 3),
                        "crossedMm": round(crossed, 3),
                        "alignment": round(align, 2),
                        "swapped": straight > crossed + tol and align <= -min_align,
                    }

    rows = sorted(best.values(), key=lambda r: (not r["swapped"], r["cap"]))
    for r in rows:
        r.pop("_d", None)
        if r["swapped"]:
            r["fix"] = (
                f"rotate {r['cap']} by 180 degrees (saves {round(r['straightMm'] - r['crossedMm'], 3)} mm of crossing links)"
            )
    swapped = [r for r in rows if r["swapped"]]
    result: Dict[str, Any] = {
        "success": True,
        "message": (
            f"Checked {len(rows)} cap(s) next to an IC pin pair: {len(swapped)} swapped"
            + (" (" + ", ".join(r["cap"] for r in swapped[:5]) + ")" if swapped else "")
        ),
        "counts": {"checked": len(rows), "swapped": len(swapped)},
        **summarize_items(swapped, limit, "swapped"),
    }
    if include_ok:
        result.update(summarize_items([r for r in rows if not r["swapped"]], limit, "ok"))
    return result
