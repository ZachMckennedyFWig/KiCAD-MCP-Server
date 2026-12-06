"""Panel builder for mixed designs and the panel tab finder (BC_Player wishlist).

``panelize`` merges several board files into one panel file: each board is rotated about
its outline's bbox centre and moved so that the rotated bbox's top-left corner lands on
``(x, y)``. Nets that collide with an earlier board's net names are renamed with a prefix
(two boards' GNDs are different nets on a panel), footprints/tracks/zones/drawings are
copied, the outlines (+ optional rails) are united with mouse-bite tabs into one Edge.Cuts
contour, and NPTH mouse-bite holes, fiducials and tooling holes are added. The first
board's project (stackup, rules, net classes) is the panel's; net classes and .kicad_dru
rules of the other boards are merged in.

``find_panel_tabs`` lists the spans along a seam where a tab fits: both board edges
present, and clear of every courtyard and of copper within the mouse-bite hole clearance
on both sides (the original BC_Player tab spots hit RV803's dial overhang, J401, three
mounting holes and an edge-hugging trace).

Ported from BC_Player ``tools/panelize.py`` (that script panelized one combined design
file with hard-coded tab spots).
"""

import fnmatch
import json
import logging
import math
import os
import re
import shutil
import tempfile
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

import pcbnew
from commands import placement_board as pb
from commands import placement_geom as pg
from utils import poly2d as g
from utils.summarize import resolve_limit, summarize_items

logger = logging.getLogger("kicad_interface")

EDGE_TOL = 0.02


def _fail(message: str, details: Any = None) -> Dict[str, Any]:
    out: Dict[str, Any] = {"success": False, "message": message}
    if details is not None:
        out["errorDetails"] = details
    return out


def _r(v: float, n: int = 3) -> float:
    return round(float(v), n)


# --------------------------------------------------------------------------- #
# Text helpers
# --------------------------------------------------------------------------- #


def top_level_spans(text: str) -> List[Tuple[int, int]]:
    """Spans of the root node's direct children ``(...)`` in a KiCad s-expression."""
    spans, depth, start, i, n = [], 0, -1, 0, len(text)
    in_str = False
    while i < n:
        c = text[i]
        if in_str:
            if c == "\\":
                i += 2
                continue
            if c == '"':
                in_str = False
        elif c == '"':
            in_str = True
        elif c == "(":
            depth += 1
            if depth == 2:
                start = i
        elif c == ")":
            if depth == 2 and start >= 0:
                spans.append((start, i + 1))
                start = -1
            depth -= 1
        i += 1
    return spans


def strip_edge_cuts(text: str) -> Tuple[str, int]:
    """Remove board-level Edge.Cuts graphics by text (``BOARD.Remove`` breaks later SWIG
    wrapping in KiCad 10). Returns (text, removed count)."""
    out, last, removed = [], 0, 0
    for a, b in top_level_spans(text):
        chunk = text[a:b]
        if chunk.startswith("(gr_") and '(layer "Edge.Cuts")' in chunk:
            cut = a
            while cut > last and text[cut - 1] in " \t":
                cut -= 1
            if cut > last and text[cut - 1] == "\n":
                cut -= 1
            out.append(text[last:cut])
            last = b
            removed += 1
    out.append(text[last:])
    return "".join(out), removed


def merge_dru(texts: List[str]) -> str:
    """One .kicad_dru from several: the first file's version line, every distinct rule once."""
    rules, seen = [], set()
    version = "(version 1)"
    for t in texts:
        for a, b in _root_children(t):
            chunk = t[a:b]
            if chunk.startswith("(version"):
                version = version if rules or seen else chunk
                continue
            key = " ".join(chunk.split())
            if key not in seen:
                seen.add(key)
                rules.append(chunk)
    return version + "\n" + "\n".join(rules) + ("\n" if rules else "")


def _root_children(text: str) -> List[Tuple[int, int]]:
    """Top-level ``(...)`` nodes of a file that has no single root (a .kicad_dru)."""
    spans, depth, start, in_str, i = [], 0, -1, False, 0
    while i < len(text):
        c = text[i]
        if in_str:
            if c == "\\":
                i += 2
                continue
            in_str = c != '"'
        elif c == '"':
            in_str = True
        elif c == "#" and depth == 0:
            j = text.find("\n", i)
            i = len(text) if j < 0 else j
            continue
        elif c == "(":
            if depth == 0:
                start = i
            depth += 1
        elif c == ")":
            depth -= 1
            if depth == 0 and start >= 0:
                spans.append((start, i + 1))
        i += 1
    return spans


# --------------------------------------------------------------------------- #
# Seams and tab analysis (pure)
# --------------------------------------------------------------------------- #


def seams_between(
    pieces: List[g.Polygon], max_gap: float = 10.0, min_len: float = 1.0
) -> List[Dict[str, Any]]:
    """Axis-aligned gaps between piece bboxes that face each other."""
    boxes = [g.bbox(p) for p in pieces]
    seams = []
    for i, a in enumerate(boxes):
        for j, b in enumerate(boxes):
            if i == j:
                continue
            gap = b[1] - a[3]
            if 0 < gap <= max_gap:
                s0, s1 = max(a[0], b[0]), min(a[2], b[2])
                if s1 - s0 >= min_len:
                    seams.append({"axis": "h", "c0": a[3], "c1": b[1], "s0": s0, "s1": s1,
                                  "pieces": [i, j]})  # fmt: skip
            gap = b[0] - a[2]
            if 0 < gap <= max_gap:
                s0, s1 = max(a[1], b[1]), min(a[3], b[3])
                if s1 - s0 >= min_len:
                    seams.append({"axis": "v", "c0": a[2], "c1": b[0], "s0": s0, "s1": s1,
                                  "pieces": [i, j]})  # fmt: skip
    return seams


def seam_from_line(
    line: Dict[str, Any], pieces: List[g.Polygon], gap: Optional[float], max_gap: float = 10.0
) -> Dict[str, Any]:
    """``{x1, y1, x2, y2}`` (a line in the gap) -> seam with the facing edges found in the
    piece outlines (or ``line +- gap/2``)."""
    x1, y1, x2, y2 = (float(line[k]) for k in ("x1", "y1", "x2", "y2"))
    if abs(y1 - y2) <= EDGE_TOL:
        axis, at, s0, s1 = "h", (y1 + y2) / 2, min(x1, x2), max(x1, x2)
    elif abs(x1 - x2) <= EDGE_TOL:
        axis, at, s0, s1 = "v", (x1 + x2) / 2, min(y1, y2), max(y1, y2)
    else:
        raise ValueError("seam must be horizontal or vertical")
    below, above = None, None
    for poly in pieces:
        n = len(poly)
        for k in range(n):
            p, q = poly[k], poly[(k + 1) % n]
            if axis == "h":
                if abs(p[1] - q[1]) > EDGE_TOL or min(p[0], q[0]) >= s1 or max(p[0], q[0]) <= s0:
                    continue
                c = p[1]
            else:
                if abs(p[0] - q[0]) > EDGE_TOL or min(p[1], q[1]) >= s1 or max(p[1], q[1]) <= s0:
                    continue
                c = p[0]
            if at - max_gap <= c <= at + EDGE_TOL and (below is None or c > below):
                below = c
            if at - EDGE_TOL <= c <= at + max_gap and (above is None or c < above):
                above = c
    if below is None or above is None or above - below <= EDGE_TOL:
        if gap is None:
            raise ValueError("no board edges found on both sides of the seam; pass gapMm")
        below, above = at - gap / 2, at + gap / 2
    return {"axis": axis, "c0": below, "c1": above, "s0": s0, "s1": s1}


def _material_slice(contours: List[Tuple[g.Polygon, List[g.Polygon]]], axis: str, at: float):
    """Intervals of a horizontal (axis h: the line y = at) or vertical line that lie inside
    the board material (even-odd over every outline and hole)."""
    xs = []
    for o, hs in contours:
        for poly in [o] + list(hs):
            n = len(poly)
            for k in range(n):
                p, q = poly[k], poly[(k + 1) % n]
                if axis == "h":
                    (a, ca), (b, cb) = (p[0], p[1]), (q[0], q[1])
                else:
                    (a, ca), (b, cb) = (p[1], p[0]), (q[1], q[0])
                if (ca <= at) != (cb <= at):
                    xs.append(a + (at - ca) * (b - a) / (cb - ca))
    xs.sort()
    return [(xs[i], xs[i + 1]) for i in range(0, len(xs) - 1, 2) if xs[i + 1] - xs[i] > EDGE_TOL]


def _inside_material(contours, pt: Tuple[float, float]) -> bool:
    return any(
        g.point_in_polygon(pt, o) and not any(g.point_in_polygon(pt, h) for h in hs)
        for o, hs in contours
    )


def _facing_edges(contours, probe: float = 0.05) -> List[Tuple[str, float, float, float, int]]:
    """Axis-aligned outline edges with the side the board material is on:
    ``(axis, coordinate, lo, hi, side)``; side -1 = material at the smaller coordinate
    (the bottom/right edge of a board facing +y/+x), +1 = at the larger."""
    out = []
    for o, hs in contours:
        for poly in [o] + list(hs):
            n = len(poly)
            for k in range(n):
                p, q = poly[k], poly[(k + 1) % n]
                if abs(p[1] - q[1]) <= EDGE_TOL and abs(p[0] - q[0]) > EDGE_TOL:
                    axis, c, lo, hi = "h", (p[1] + q[1]) / 2, min(p[0], q[0]), max(p[0], q[0])
                    mid = (lo + hi) / 2
                    neg = _inside_material(contours, (mid, c - probe))
                    pos = _inside_material(contours, (mid, c + probe))
                elif abs(p[0] - q[0]) <= EDGE_TOL and abs(p[1] - q[1]) > EDGE_TOL:
                    axis, c, lo, hi = "v", (p[0] + q[0]) / 2, min(p[1], q[1]), max(p[1], q[1])
                    mid = (lo + hi) / 2
                    neg = _inside_material(contours, (c - probe, mid))
                    pos = _inside_material(contours, (c + probe, mid))
                else:
                    continue
                if neg != pos:
                    out.append((axis, c, lo, hi, -1 if neg else 1))
    return out


def seams_in_outline(
    contours: List[Tuple[g.Polygon, List[g.Polygon]]], max_gap: float = 10.0, min_len: float = 1.0
) -> List[Dict[str, Any]]:
    """Seams of a panel whose boards may already be joined into one Edge.Cuts contour.

    A seam is a pair of parallel outline edges that face each other across an empty gap
    of at most ``max_gap`` (a board's bottom edge and the next board's top edge), found
    in the contour itself rather than between separate outlines, so tabs that join the
    boards do not hide it. The existing tabs (material across the gap's centre line
    between the edge pieces) are listed in ``bridges``.
    """
    groups: Dict[Tuple[str, int, float], List[pg.Interval]] = {}
    for axis, c, lo, hi, side in _facing_edges(contours):
        key = (axis, side, round(c, 2))
        groups.setdefault(key, []).append((lo, hi))
    seams = []
    for (axis, side, c0), lows in sorted(groups.items()):
        if side != -1:
            continue
        lows = pg.merge_intervals(lows)
        highs = sorted(
            (c1, pg.merge_intervals(iv))
            for (ax, sd, c1), iv in groups.items()
            if ax == axis and sd == 1 and EDGE_TOL < c1 - c0 <= max_gap + EDGE_TOL
        )
        claimed: List[pg.Interval] = []  # x ranges already paired with a nearer edge
        for c1, his in highs:
            overlap = pg.subtract_intervals(pg.intersect_intervals(lows, his), claimed)
            mid = (c0 + c1) / 2
            gaps = []
            for a, b in overlap:
                m = (a + b) / 2
                pt = (m, mid) if axis == "h" else (mid, m)
                if not _inside_material(contours, pt):
                    gaps.append((a, b))
            if not gaps or sum(b - a for a, b in gaps) < min_len:
                continue
            claimed += gaps
            seam: Dict[str, Any] = {
                "axis": axis,
                "c0": c0,
                "c1": c1,
                "s0": min(a for a, _ in gaps),
                "s1": max(b for _, b in gaps),
            }
            seam["bridges"] = seam_bridges(seam, contours)
            seams.append(seam)
    # The slot between two neighbouring tabs of a seam looks like a short seam across it
    # (the tabs' facing sides); it is part of that seam's gap, not a seam of its own.
    t = EDGE_TOL * 5
    return [
        s
        for s in seams
        if not any(
            o["axis"] != s["axis"]
            and o["c0"] - t <= s["s0"]
            and s["s1"] <= o["c1"] + t
            and o["s0"] - t <= s["c0"]
            and s["c1"] <= o["s1"] + t
            for o in seams
        )
    ]


def seam_bridges(seam: Dict[str, Any], contours) -> List[pg.Interval]:
    """Existing tabs across a seam: material on the gap's centre line within the span."""
    mid = (seam["c0"] + seam["c1"]) / 2
    return [
        (max(a, seam["s0"]), min(b, seam["s1"]))
        for a, b in _material_slice(contours, seam["axis"], mid)
        if b > seam["s0"] + EDGE_TOL and a < seam["s1"] - EDGE_TOL
    ]


def edge_intervals(seam: Dict[str, Any], pieces: List[g.Polygon], which: str) -> List[pg.Interval]:
    c = seam[which]
    out = []
    for poly in pieces:
        n = len(poly)
        for k in range(n):
            p, q = poly[k], poly[(k + 1) % n]
            if seam["axis"] == "h":
                if abs(p[1] - c) <= EDGE_TOL and abs(q[1] - c) <= EDGE_TOL:
                    out.append((min(p[0], q[0]), max(p[0], q[0])))
            elif abs(p[0] - c) <= EDGE_TOL and abs(q[0] - c) <= EDGE_TOL:
                out.append((min(p[1], q[1]), max(p[1], q[1])))
    return pg.merge_intervals(out)


def seam_blockers(
    seam: Dict[str, Any],
    obstacles: List[Dict[str, Any]],
    courtyard_clr: float,
    copper_depth: float,
    copper_clr: float,
) -> List[Dict[str, Any]]:
    """Obstacles (``{label, kind: courtyard|copper|hole, bbox}``) near the seam, projected
    onto the seam axis."""
    out = []
    h = seam["axis"] == "h"
    for ob in obstacles:
        x0, y0, x1, y1 = ob["bbox"]
        across = (y0, y1) if h else (x0, x1)
        along = (x0, x1) if h else (y0, y1)
        if ob["kind"] == "copper":
            depth, lateral = copper_depth, copper_clr
        else:
            depth, lateral = courtyard_clr, courtyard_clr
        if across[1] < seam["c0"] - depth or across[0] > seam["c1"] + depth:
            continue
        if along[1] < seam["s0"] - lateral or along[0] > seam["s1"] + lateral:
            continue
        out.append(
            {
                "label": ob["label"],
                "kind": ob["kind"],
                "interval": (along[0] - lateral, along[1] + lateral),
                **{k: ob[k] for k in ("uuid", "net", "at") if ob.get(k)},
            }
        )
    return out


def analyze_seam(
    seam: Dict[str, Any],
    pieces: List[g.Polygon],
    obstacles: List[Dict[str, Any]],
    opts: Dict[str, Any],
) -> Dict[str, Any]:
    """Free spans and suggested tabs along one seam.

    Obstacles flagged ``ignored`` (copper of ``ignoreNets``) do not block; the ones a
    suggested tab would hit are listed in ``wouldRemove``. The seam's ``bridges`` (tabs a
    joined panel already has) count as edge on both sides and are reported in
    ``existingTabs`` with what blocks them.
    """
    tab_w = opts["tabWidthMm"]
    hole_d = opts["holeDiameterMm"]
    args = (
        opts["courtyardClearanceMm"],
        hole_d + opts["copperClearanceMm"],
        opts["copperClearanceMm"],
    )
    blockers = seam_blockers(seam, [o for o in obstacles if not o.get("ignored")], *args)
    ignored = seam_blockers(seam, [o for o in obstacles if o.get("ignored")], *args)
    bridges = list(seam.get("bridges") or [])
    res = pg.free_spans(
        (seam["s0"], seam["s1"]),
        pg.merge_intervals(edge_intervals(seam, pieces, "c0") + bridges),
        pg.merge_intervals(edge_intervals(seam, pieces, "c1") + bridges),
        blockers,
        tab_w,
    )
    length = seam["s1"] - seam["s0"]
    count = opts.get("tabsPerSeam") or max(2, int(math.ceil(length / opts["tabSpacingMm"])))
    tabs = pg.pick_tabs(res["spans"], tab_w, int(count), (seam["s0"], seam["s1"]))
    grouped: Dict[str, List[pg.Interval]] = {}
    for b in blockers:
        grouped.setdefault(b["label"], []).append(b["interval"])
    blk = sorted(
        (
            {"item": k, "fromMm": _r(a, 2), "toMm": _r(z, 2)}
            for k, ivs in grouped.items()
            for a, z in pg.merge_intervals(ivs)
        ),
        key=lambda e: (e["fromMm"], e["item"]),
    )
    out = {
        "seam": {
            "axis": "horizontal" if seam["axis"] == "h" else "vertical",
            "edges": [_r(seam["c0"]), _r(seam["c1"])],
            "span": [_r(seam["s0"]), _r(seam["s1"])],
        },
        "spans": [
            {"fromMm": _r(a, 2), "toMm": _r(b, 2), "lengthMm": _r(b - a, 2)}
            for a, b in res["spans"]
        ],
        "tabs": tabs,
        "tabsWanted": int(count),
        "blockers": blk,
        "edgeCoverageMm": _r(sum(b - a for a, b in res["edgeSpans"]), 2),
    }
    if bridges:
        existing = []
        for a, b in bridges:
            hit = sorted(
                {x["label"] for x in blockers if x["interval"][0] < b and x["interval"][1] > a}
            )
            existing.append(
                {
                    "fromMm": _r(a, 2),
                    "toMm": _r(b, 2),
                    "centreMm": _r((a + b) / 2, 2),
                    "widthMm": _r(b - a, 2),
                    "clear": not hit,
                    **({"blockedBy": hit} if hit else {}),
                }
            )
        out["existingTabs"] = existing
    if ignored:
        out["wouldRemove"] = would_remove(ignored, tabs, tab_w)
        out["_ignored"] = ignored
    return out


def would_remove(
    ignored: List[Dict[str, Any]], tabs: List[float], tab_w: float
) -> List[Dict[str, Any]]:
    """The ignored (ignoreNets) items a tab at each of *tabs* would hit."""
    half = tab_w / 2
    remove: Dict[str, Dict[str, Any]] = {}
    for b in ignored:
        near = [t for t in tabs if b["interval"][0] < t + half and b["interval"][1] > t - half]
        if not near:
            continue
        key = b.get("uuid") or b["label"]
        entry = remove.setdefault(
            key,
            {
                "item": b["label"],
                **({"uuid": b["uuid"]} if b.get("uuid") else {}),
                **({"net": b["net"]} if b.get("net") else {}),
                **({"at": b["at"]} if b.get("at") else {}),
                "tabs": [],
            },
        )
        entry["tabs"] = sorted(set(entry["tabs"]) | set(near))
    return sorted(remove.values(), key=lambda e: (e["tabs"][0], e["item"]))


MOUSE_BITE_NAMES = ("mousebite", "mouse_bite", "mouse-bite", "mouse bite")


def is_mouse_bite(part: Dict[str, Any]) -> bool:
    """A panel's own mouse-bite footprint: an MB* reference, a MouseBite footprint name,
    or a courtyard-less, BOM-excluded footprint of nothing but small NPTH holes."""
    if pg.ref_prefix(part["ref"]) == "MB":
        return True
    name = (part.get("fpName") or "").lower()
    if any(k in name for k in MOUSE_BITE_NAMES):
        return True
    pads = part["pads"]
    return (
        len(pads) >= 2
        and all(p["npth"] and max(p["w"], p["h"]) <= 1.0 for p in pads)
        and part.get("basis") != "courtyard"
        and pb.excluded_from_bom(part)
    )


def net_ignored(net: str, patterns: List[str]) -> bool:
    """``net`` matches one of ``patterns`` (exact, leaf name, fnmatch wildcards), also with
    the ``B<n>_`` prefix panelize gives a later board's colliding nets."""
    if not net or not patterns:
        return False
    names = {net, net.rsplit("/", 1)[-1]}
    m = re.match(r"^B\d+_(.+)$", net)
    if m:
        names |= {m.group(1), m.group(1).rsplit("/", 1)[-1]}
    return any(fnmatch.fnmatchcase(n, p) for n in names for p in patterns)


def board_obstacles(
    board: Any, ignore_nets: Optional[List[str]] = None, stats: Optional[Dict[str, int]] = None
) -> List[Dict[str, Any]]:
    """Courtyards, pads and tracks/vias as tab obstacles. The panel's own mouse-bite
    footprints are skipped (they sit in the tabs); tracks and vias of ``ignore_nets`` are
    kept but flagged ``ignored`` (they can be removed; pads cannot)."""
    obs = []
    skipped = 0
    for p in pb.read_parts(board):
        if is_mouse_bite(p):
            skipped += 1
            continue
        obs.append({"label": f"{p['ref']} courtyard", "kind": "courtyard", "bbox": p["shape"].bbox})
        for pad in p["pads"]:
            kind = "hole" if pad["npth"] else "copper"
            obs.append({"label": f"{p['ref']}.{pad['num']}", "kind": kind, "bbox": pad["bbox"]})
    for it in pb.copper_items(board):
        ob: Dict[str, Any] = {
            "label": f"{it['kind']} {it['net'] or '(no net)'}",
            "kind": "copper",
            "bbox": pb.item_bbox(it),
        }
        if ignore_nets and net_ignored(it["net"], ignore_nets):
            ob.update(
                ignored=True,
                uuid=pb.uuid(it["obj"]),
                net=it["net"],
                at=[_r(it["a"][0]), _r(it["a"][1])],
            )
        obs.append(ob)
    if stats is not None:
        stats["mouseBitesIgnored"] = skipped
    return obs


def tab_opts(spec: Dict[str, Any]) -> Dict[str, Any]:
    spec = spec or {}
    return {
        "tabWidthMm": float(spec.get("tabWidthMm", 4.0)),
        "holeDiameterMm": float(spec.get("holeDiameterMm", 0.5)),
        "holePitchMm": float(spec.get("holePitchMm", 0.8)),
        "holeOffsetMm": float(spec.get("holeOffsetMm", 0.1)),
        "courtyardClearanceMm": float(spec.get("courtyardClearanceMm", 0.5)),
        "copperClearanceMm": float(spec.get("copperClearanceMm", 0.5)),
        "tabSpacingMm": float(spec.get("tabSpacingMm", 50.0)),
        "tabsPerSeam": spec.get("tabsPerSeam"),
        "maxSeamGapMm": float(spec.get("maxSeamGapMm", 10.0)),
    }


def hole_positions(
    seam: Dict[str, Any], centre: float, opts: Dict[str, Any]
) -> List[Tuple[float, float]]:
    w, d, pitch = opts["tabWidthMm"], opts["holeDiameterMm"], opts["holePitchMm"]
    n = max(1, int(math.floor((w - d - 0.5) / pitch)) + 1)
    start = centre - (n - 1) * pitch / 2
    off = opts["holeOffsetMm"]
    rows = [seam["c0"] + off, seam["c1"] - off]
    out = []
    for k in range(n):
        s = start + k * pitch
        for c in rows:
            out.append((s, c) if seam["axis"] == "h" else (c, s))
    return out


# --------------------------------------------------------------------------- #
# pcbnew builders
# --------------------------------------------------------------------------- #


def _dup(item: Any) -> Any:
    try:
        d = item.Duplicate(False)
    except TypeError:
        d = item.Duplicate()
    return d.Cast() if hasattr(d, "Cast") else d


def _transform(item: Any, angle: float, centre: Tuple[float, float], d: Tuple[float, float]):
    if angle:
        item.Rotate(pb.vec(*centre), pcbnew.EDA_ANGLE(angle, pcbnew.DEGREES_T))
    if d != (0.0, 0.0):
        item.Move(pb.vec(*d))


def _npth_footprint(board, ref, value, holes, diameter, fpid=("Panel", "MouseBite")):
    fp = pcbnew.FOOTPRINT(board)
    fp.SetReference(ref)
    fp.SetValue(value)
    fp.SetFPID(pcbnew.LIB_ID(*fpid))
    cx = sum(h[0] for h in holes) / len(holes)
    cy = sum(h[1] for h in holes) / len(holes)
    fp.SetPosition(pb.vec(cx, cy))
    mask = pcbnew.LSET()
    mask.AddLayer(pcbnew.F_Mask)
    mask.AddLayer(pcbnew.B_Mask)
    for x, y in holes:
        pad = pcbnew.PAD(fp)
        pad.SetNumber("")
        pad.SetShape(pcbnew.PAD_SHAPE_CIRCLE)
        pad.SetAttribute(pcbnew.PAD_ATTRIB_NPTH)
        pad.SetSize(pb.vec(diameter, diameter))
        pad.SetDrillSize(pb.vec(diameter, diameter))
        pad.SetLayerSet(mask)
        fp.Add(pad)
        pad.SetPosition(pb.vec(x, y))
    _board_only(fp)
    board.Add(fp)
    return fp


def _board_only(fp) -> None:
    attrs = 0
    for name in ("FP_EXCLUDE_FROM_BOM", "FP_EXCLUDE_FROM_POS_FILES", "FP_BOARD_ONLY"):
        attrs |= int(getattr(pcbnew, name, 0))
    try:
        fp.SetAttributes(attrs)
    except Exception:
        pass


def _fiducial(board, ref, x, y, copper_d, mask_d, back=False):
    fp = pcbnew.FOOTPRINT(board)
    fp.SetReference(ref)
    fp.SetValue("Fiducial")
    fp.SetFPID(pcbnew.LIB_ID("Panel", f"Fiducial_{copper_d:g}mm_Mask{mask_d:g}mm"))
    fp.SetPosition(pb.vec(x, y))
    cu, msk = (pcbnew.B_Cu, pcbnew.B_Mask) if back else (pcbnew.F_Cu, pcbnew.F_Mask)
    pad = pcbnew.PAD(fp)
    pad.SetNumber("1")
    pad.SetShape(pcbnew.PAD_SHAPE_CIRCLE)
    pad.SetAttribute(pcbnew.PAD_ATTRIB_SMD)
    pad.SetSize(pb.vec(copper_d, copper_d))
    ls = pcbnew.LSET()
    ls.AddLayer(cu)
    ls.AddLayer(msk)
    pad.SetLayerSet(ls)
    fp.Add(pad)
    pad.SetPosition(pb.vec(x, y))
    ap = pcbnew.PAD(fp)  # mask-only aperture pad: the clear ring around the fiducial
    ap.SetNumber("")
    ap.SetShape(pcbnew.PAD_SHAPE_CIRCLE)
    ap.SetAttribute(pcbnew.PAD_ATTRIB_SMD)
    ap.SetSize(pb.vec(mask_d, mask_d))
    ls2 = pcbnew.LSET()
    ls2.AddLayer(msk)
    ap.SetLayerSet(ls2)
    fp.Add(ap)
    ap.SetPosition(pb.vec(x, y))
    _board_only(fp)
    board.Add(fp)
    return fp


def _poly_set(polys: List[g.Polygon]) -> Any:
    ps = pcbnew.SHAPE_POLY_SET()
    for poly in polys:
        ps.NewOutline()
        for x, y in poly:
            ps.Append(pb.nm(x), pb.nm(y))
    return ps


def _union(polys: List[g.Polygon]) -> List[Tuple[g.Polygon, List[g.Polygon]]]:
    acc = None
    for poly in polys:
        ps = _poly_set([poly])
        if acc is None:
            acc = ps
            continue
        try:
            acc.BooleanAdd(ps)
        except TypeError:
            acc.BooleanAdd(ps, pcbnew.SHAPE_POLY_SET.PM_FAST)
    return g.swig_poly_points(acc) if acc is not None else []


def _draw_outline(board, contours) -> int:
    n = 0
    for outline, holes in contours:
        for poly in [outline] + holes:
            for k in range(len(poly)):
                a, b = poly[k], poly[(k + 1) % len(poly)]
                if math.hypot(b[0] - a[0], b[1] - a[1]) < 1e-6:
                    continue
                s = pcbnew.PCB_SHAPE(board)
                s.SetShape(pcbnew.SHAPE_T_SEGMENT)
                s.SetStart(pb.vec(*a))
                s.SetEnd(pb.vec(*b))
                s.SetLayer(pcbnew.Edge_Cuts)
                s.SetWidth(pb.nm(0.1))
                board.Add(s)
                n += 1
    return n


def _nets_by_name(board) -> Dict[str, Any]:
    out = {}
    try:
        for name, net in board.GetNetsByName().items():
            out[str(name)] = net
    except Exception:
        for net in board.GetNetInfo().NetsByNetcode().values():
            out[net.GetNetname()] = net
    return out


class _Placement:
    def __init__(self, spec: Dict[str, Any], index: int):
        self.path = str(spec["path"])
        self.spec = spec
        self.index = index
        self.angle = float(spec.get("rotation", 0.0) or 0.0)
        self.centre = (0.0, 0.0)
        self.d = (0.0, 0.0)
        self.outline: List[Tuple[g.Polygon, List[g.Polygon]]] = []

    def tf(self, p):
        return pg.transform_point(p, self.angle, self.centre, self.d)

    def polys(self):
        return [([self.tf(p) for p in o], [[self.tf(p) for p in h] for h in hs])
                for o, hs in self.outline]  # fmt: skip


def build_panel(params: Dict[str, Any], output: str, with_tabs: bool = True) -> Dict[str, Any]:
    """Build the panel and save it to ``output``. Returns a summary (no pcbnew objects)."""
    specs = params.get("boards") or []
    if not isinstance(specs, list) or not specs:
        raise ValueError("boards must be a non-empty list of {path, x, y, rotation}")
    placements = []
    for i, s in enumerate(specs):
        if not isinstance(s, dict) or not s.get("path"):
            raise ValueError(f"boards[{i}] needs a path")
        if not os.path.isfile(s["path"]):
            raise ValueError(f"boards[{i}]: {s['path']} not found")
        if os.path.abspath(s["path"]) == os.path.abspath(output):
            raise ValueError("output must not be one of the input boards")
        placements.append(_Placement(s, i))
    opts = tab_opts(params.get("mouseBites") or {})
    spacing = float(params.get("spacingMm", 2.0))
    warnings: List[str] = []

    # 1. outlines and transforms
    sources = []
    prev_box = None
    for pl in placements:
        src = pcbnew.LoadBoard(pl.path)
        sources.append(src)
        pl.outline = pb.outline(src)
        if not pl.outline:
            raise ValueError(f"{pl.path} has no closed Edge.Cuts outline")
        box = g.bbox([p for o, _ in pl.outline for p in o])
        pl.centre = ((box[0] + box[2]) / 2, (box[1] + box[3]) / 2)
        rb = g.bbox([g.rotate(p, pl.angle, pl.centre) for o, _ in pl.outline for p in o])
        if "x" in pl.spec and "y" in pl.spec:
            tx, ty = float(pl.spec["x"]), float(pl.spec["y"])
        elif prev_box is None:
            tx, ty = rb[0], rb[1]
        else:
            tx, ty = prev_box[0], prev_box[3] + spacing
        pl.d = (tx - rb[0], ty - rb[1])
        prev_box = g.bbox([p for o, _ in pl.polys() for p in o])

    # 2. base = first board without its Edge.Cuts, with its project files
    out_path = Path(output)
    stem = out_path.with_suffix("")
    first = Path(placements[0].path)
    text, _ = strip_edge_cuts(first.read_text(encoding="utf-8"))
    out_path.write_text(text, encoding="utf-8", newline="\n")
    if first.with_suffix(".kicad_pro").is_file():
        shutil.copyfile(first.with_suffix(".kicad_pro"), str(stem) + ".kicad_pro")
    base = pcbnew.LoadBoard(str(out_path))
    board_of: Dict[str, int] = {}
    pl0 = placements[0]
    for fp in base.GetFootprints():
        _transform(fp, pl0.angle, pl0.centre, pl0.d)
    for t in base.GetTracks():
        _transform(t, pl0.angle, pl0.centre, pl0.d)
    for z in base.Zones():
        _transform(z, pl0.angle, pl0.centre, pl0.d)
    for d in base.GetDrawings():
        _transform(d, pl0.angle, pl0.centre, pl0.d)
    ref_prefix0 = pl0.spec.get("refPrefix")
    if ref_prefix0:
        for fp in base.GetFootprints():
            fp.SetReference(ref_prefix0 + fp.GetReference())

    # 3. the other boards
    rename_nets = params.get("renameCollidingNets", True)
    renamed: Dict[str, int] = {}
    net_classes: Dict[str, str] = {}
    for name, net in _nets_by_name(sources[0]).items():
        try:
            net_classes[name] = net.GetNetClassName()
        except Exception:
            pass
    counts = {"footprints": 0, "tracks": 0, "zones": 0, "drawings": 0}
    for pl, src in zip(placements[1:], sources[1:]):
        existing = _nets_by_name(base)
        prefix = pl.spec.get("netPrefix") or f"B{pl.index + 1}_"
        net_map: Dict[str, Any] = {}
        n_renamed = 0
        for name, net in _nets_by_name(src).items():
            if not name:
                net_map[name] = existing.get("")
                continue
            new = name
            if name in existing and rename_nets:
                new = prefix + name.lstrip("/")
                n_renamed += 1
            target = existing.get(new)
            if target is None:
                target = pcbnew.NETINFO_ITEM(base, new)
                base.Add(target)
                existing[new] = target
            net_map[name] = target
            try:
                net_classes[new] = net.GetNetClassName()
            except Exception:
                pass
        renamed[pl.path] = n_renamed
        rp = pl.spec.get("refPrefix")
        for fp in src.GetFootprints():
            d = _dup(fp)
            for pad in d.Pads():
                tgt = net_map.get(pad.GetNetname())
                if tgt is not None:
                    pad.SetNet(tgt)
            if rp:
                d.SetReference(rp + d.GetReference())
            _transform(d, pl.angle, pl.centre, pl.d)
            base.Add(d)
            board_of[pb.uuid(d) or str(id(d))] = pl.index
            counts["footprints"] += 1
        for t in src.GetTracks():
            d = _dup(t)
            tgt = net_map.get(t.GetNetname())
            if tgt is not None:
                d.SetNet(tgt)
            _transform(d, pl.angle, pl.centre, pl.d)
            base.Add(d)
            counts["tracks"] += 1
        for z in src.Zones():
            d = _dup(z)
            if not z.GetIsRuleArea():
                tgt = net_map.get(z.GetNetname())
                if tgt is not None:
                    d.SetNet(tgt)
            _transform(d, pl.angle, pl.centre, pl.d)
            base.Add(d)
            counts["zones"] += 1
        for dr in src.GetDrawings():
            if dr.GetLayer() == pcbnew.Edge_Cuts:
                continue
            d = _dup(dr)
            _transform(d, pl.angle, pl.centre, pl.d)
            base.Add(d)
            counts["drawings"] += 1

    # 4. pieces: boards + rails
    pieces: List[g.Polygon] = []
    holes_all: List[g.Polygon] = []
    for pl in placements:
        for o, hs in pl.polys():
            pieces.append(o)
            holes_all += hs
    box = g.bbox([p for poly in pieces for p in poly])
    rails = params.get("rails") or {}
    rail_pieces, rail_rects = [], {}
    if rails:
        w = float(rails.get("widthMm", 5.0))
        gap = float(rails.get("gapMm", 0.0))
        edges = [e.lower() for e in rails.get("edges", ["top", "bottom"])]
        bad = [e for e in edges if e not in ("top", "bottom", "left", "right")]
        if bad:
            raise ValueError(f"rails.edges: unknown edge(s) {bad}")
        lx = box[0] - (w + gap if "left" in edges else 0)
        hx = box[2] + (w + gap if "right" in edges else 0)
        for e in edges:
            if e == "top":
                r = (lx, box[1] - gap - w, hx, box[1] - gap)
            elif e == "bottom":
                r = (lx, box[3] + gap, hx, box[3] + gap + w)
            elif e == "left":
                r = (box[0] - gap - w, box[1], box[0] - gap, box[3])
            else:
                r = (box[2] + gap, box[1], box[2] + gap + w, box[3])
            rail_rects[e] = r
            rail_pieces.append(g.rect_polygon(*r))
    all_pieces = pieces + rail_pieces

    # 5. seams and tabs
    seam_spec = (params.get("mouseBites") or {}).get("seams", "auto")
    seam_source = "given"
    if seam_spec == "auto" or seam_spec is None:
        # The facing outline edges, as find_panel_tabs finds them (MCP_ISSUES #133): a
        # part of one board that sticks out past its bbox no longer hides the real seam.
        piece_contours = [poly for pl in placements for poly in pl.polys()] + [
            (r, []) for r in rail_pieces
        ]
        seams = seams_between_pieces(piece_contours, opts["maxSeamGapMm"], opts["tabWidthMm"])
        seam_source = "outline"
        if not seams:
            seams = seams_between(all_pieces, opts["maxSeamGapMm"], opts["tabWidthMm"])
            seam_source = "outlineBoxes"
    else:
        seams = [seam_from_line(s, all_pieces, s.get("gapMm")) for s in seam_spec]
    ignore_nets = _net_list(params.get("ignoreNets"))
    obstacles = board_obstacles(base, ignore_nets)
    explicit = (params.get("mouseBites") or {}).get("tabs")
    seam_reports, tab_polys, hole_groups = [], [], []
    for k, seam in enumerate(seams):
        rep = analyze_seam(seam, all_pieces, obstacles, opts)
        if isinstance(explicit, list):
            pos = [t for t in explicit if isinstance(t, dict) and int(t.get("seam", 0)) == k]
            if pos:
                rep["tabs"] = sorted(float(v) for v in pos[0].get("at", []))
                rep["tabsSource"] = "explicit"
                if rep.get("_ignored"):
                    rep["wouldRemove"] = would_remove(
                        rep["_ignored"], rep["tabs"], opts["tabWidthMm"]
                    )
        rep.pop("_ignored", None)
        if with_tabs and not rep["tabs"]:
            warnings.append(
                f"seam {k} ({rep['seam']['axis']} at {rep['seam']['edges']}): no clear spot "
                f"for a {opts['tabWidthMm']} mm tab; the pieces on both sides are not joined"
            )
        elif with_tabs and len(rep["tabs"]) < rep["tabsWanted"]:
            warnings.append(f"seam {k}: only {len(rep['tabs'])} of {rep['tabsWanted']} tabs fit")
        for t in rep["tabs"] if with_tabs else []:
            half = opts["tabWidthMm"] / 2
            lo, hi = seam["c0"] - 0.01, seam["c1"] + 0.01
            tab_polys.append(
                g.rect_polygon(t - half, lo, t + half, hi)
                if seam["axis"] == "h"
                else g.rect_polygon(lo, t - half, hi, t + half)
            )
            hole_groups.append(hole_positions(seam, t, opts))
        seam_reports.append(rep)

    # 5b. ignoreNets: remove the tracks/vias of those nets that the chosen tabs hit (#133)
    removed_items: List[Dict[str, Any]] = []
    if ignore_nets and with_tabs:
        removed_items = _remove_for_tabs(base, seam_reports)
        if removed_items:
            warnings.append(
                f"removed {len(removed_items)} {'/'.join(ignore_nets)} track/via item(s) in the "
                "tab zones (ignoreNets); refill zones and run DRC on the panel"
            )

    # 6. outline
    contours = _union(all_pieces + tab_polys)
    for h in holes_all:
        contours.append((h, []))
    edge_segments = _draw_outline(base, contours)

    # 7. holes, fiducials, tooling holes
    for n, holes in enumerate(hole_groups, start=1):
        _npth_footprint(base, f"MB{n}", "MouseBite", holes, opts["holeDiameterMm"])
    fid = params.get("fiducials") or {}
    fid_pos = []
    if fid:
        cd, md = float(fid.get("diameterMm", 1.0)), float(fid.get("maskDiameterMm", 2.0))
        if isinstance(fid.get("positions"), list):
            fid_pos = [g.parse_point(p) for p in fid["positions"]]
        elif rail_rects:
            fid_pos = _rail_points(rail_rects, int(fid.get("count", 3)), 10.0)
        else:
            warnings.append("fiducials: no rails and no positions given; none added")
        for n, (x, y) in enumerate(fid_pos, start=1):
            _fiducial(base, f"FID{n}", x, y, cd, md)
            if fid.get("bothSides"):
                _fiducial(base, f"FID{n}B", x, y, cd, md, back=True)
    tool = params.get("toolingHoles") or {}
    tool_pos = []
    if tool:
        dia = float(tool.get("diameterMm", 1.152))
        if isinstance(tool.get("positions"), list):
            tool_pos = [g.parse_point(p) for p in tool["positions"]]
        elif rail_rects:
            tool_pos = _rail_points(rail_rects, int(tool.get("count", 4)), 5.0)
        else:
            warnings.append("toolingHoles: no rails and no positions given; none added")
        for n, (x, y) in enumerate(tool_pos, start=1):
            _npth_footprint(base, f"TH{n}", "ToolingHole", [(x, y)], dia, ("Panel", "ToolingHole"))

    cross = cross_board_overlaps(base, board_of)
    if cross:
        warnings.append(
            f"{len(cross)} courtyard overlap(s) between different boards (e.g. "
            f"{', '.join('/'.join(c) for c in cross[:3])}): an overhanging part reaches over "
            "the other board; fit it after depanelling or space the boards"
        )
    refs = [fp.GetReference() for fp in base.GetFootprints()]
    dups = sorted({r for r in refs if refs.count(r) > 1})
    if dups:
        warnings.append(
            f"{len(dups)} duplicate reference(s) across boards (e.g. {', '.join(dups[:5])}); "
            "pass refPrefix per board if the assembler needs unique refs"
        )
    pcbnew.SaveBoard(str(out_path), base)
    _merge_project_files(placements, stem, net_classes)
    pbox = g.bbox([p for o, _ in contours for p in o])
    return {
        "output": str(out_path),
        "panelSizeMm": [_r(pbox[2] - pbox[0], 2), _r(pbox[3] - pbox[1], 2)],
        "panelBBox": [_r(v, 3) for v in pbox],
        "boards": [
            {
                "path": pl.path,
                "rotation": pl.angle,
                "bbox": [_r(v, 3) for v in g.bbox([p for o, _ in pl.polys() for p in o])],
                "netsRenamed": renamed.get(pl.path, 0),
            }
            for pl in placements
        ],
        "copied": counts,
        "seams": seam_reports,
        "tabs": len(hole_groups),
        "mouseBiteHoles": sum(len(h) for h in hole_groups),
        "fiducials": len(fid_pos) * (2 if fid.get("bothSides") else 1) if fid else 0,
        "toolingHoles": len(tool_pos),
        "rails": sorted(rail_rects),
        "edgeSegments": edge_segments,
        "duplicateRefs": len(dups),
        "crossBoardOverlaps": [list(c) for c in cross[:20]],
        "seamSource": seam_source,
        "removedForTabs": removed_items,
        "warnings": warnings,
    }


def _net_list(raw: Any) -> List[str]:
    if isinstance(raw, str):
        return [s.strip() for s in raw.split(",") if s.strip()]
    return [str(n) for n in raw or [] if str(n).strip()]


def seams_between_pieces(
    contours: List[Tuple[g.Polygon, List[g.Polygon]]], max_gap: float, min_len: float
) -> List[Dict[str, Any]]:
    """Seams between *different* pieces from their facing outline edges (``seams_in_outline``).

    A notch of one board facing itself is not a seam, and a new panel has no tabs yet
    (material across a gap is a part of a board, not a bridge)."""
    out = []
    for seam in seams_in_outline(contours, max_gap, min_len):
        if not _joins_two_pieces(seam, contours):
            continue
        seam["bridges"] = []
        out.append(seam)
    return out


def _joins_two_pieces(seam: Dict[str, Any], contours, probe: float = 0.05) -> bool:
    def piece_at(pt) -> Optional[int]:
        for i, (o, hs) in enumerate(contours):
            if g.point_in_polygon(pt, o) and not any(g.point_in_polygon(pt, h) for h in hs):
                return i
        return None

    n = 12
    for k in range(n + 1):
        s = seam["s0"] + (seam["s1"] - seam["s0"]) * k / n
        if seam["axis"] == "h":
            a, b = piece_at((s, seam["c0"] - probe)), piece_at((s, seam["c1"] + probe))
        else:
            a, b = piece_at((seam["c0"] - probe, s)), piece_at((seam["c1"] + probe, s))
        if a is not None and b is not None and a != b:
            return True
    return False


def _remove_for_tabs(board: Any, seam_reports: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Delete the ignoreNets tracks/vias the chosen tabs hit (``wouldRemove`` of each seam)."""
    from utils.board_items import delete_board_item

    wanted: Dict[str, Dict[str, Any]] = {}
    for rep in seam_reports:
        tabs = set(rep.get("tabs") or [])
        for item in rep.get("wouldRemove") or []:
            if item.get("uuid") and tabs & set(item.get("tabs") or []):
                wanted[item["uuid"]] = item
    if not wanted:
        return []
    victims = [t for t in board.GetTracks() if pb.uuid(t) in wanted]
    removed: List[Dict[str, Any]] = []
    for t in victims:
        info = wanted[pb.uuid(t)]
        delete_board_item(board, t)
        removed.append({k: info[k] for k in ("item", "net", "at") if k in info})
    return removed


def cross_board_overlaps(board: Any, board_of: Dict[str, int]) -> List[Tuple[str, str]]:
    """Courtyard overlaps between footprints that came from different boards
    (footprints not in ``board_of`` belong to board 0; panel features are ignored)."""
    parts = []
    for fp in board.GetFootprints():
        ref = fp.GetReference()
        if pg.ref_prefix(ref) in ("MB", "FID", "TH"):
            continue
        info = pb.part_info(fp)
        info["board"] = board_of.get(pb.uuid(fp) or "", 0)
        parts.append(info)
    out = set()
    for side in "FB":
        idx = pg.SpatialIndex()
        for i, p in enumerate(parts):
            sh = pb.side_shapes(p).get(side)
            if sh is not None:
                idx.add(i, sh)
        for i, p in enumerate(parts):
            sh = pb.side_shapes(p).get(side)
            if sh is None:
                continue
            for j in idx.hits(sh, 0.0, ignore=[i]):
                if parts[j]["board"] != p["board"]:
                    out.add(tuple(sorted((p["ref"], parts[j]["ref"]))))
    return sorted(out)


def _rail_points(rails: Dict[str, Tuple], count: int, inset: float) -> List[Tuple[float, float]]:
    """Points on the rails' centre lines, ``inset`` from their ends: corners first, asymmetric
    for three (so a rotated panel cannot be mistaken for the right one)."""
    pts = []
    for e in ("top", "bottom", "left", "right"):
        if e not in rails:
            continue
        x0, y0, x1, y1 = rails[e]
        if e in ("top", "bottom"):
            cy = (y0 + y1) / 2
            pts.append([(x0 + inset, cy), (x1 - inset, cy)])
        else:
            cx = (x0 + x1) / 2
            pts.append([(cx, y0 + inset), (cx, y1 - inset)])
    order = []
    for pair in pts:
        order.append(pair[0])
    for pair in pts:
        order.append(pair[1])
    return [(_r(x), _r(y)) for x, y in order[:count]]


def _merge_project_files(placements, stem: Path, net_classes: Dict[str, str]) -> None:
    pro = Path(str(stem) + ".kicad_pro")
    if pro.is_file():
        try:
            data = json.loads(pro.read_text(encoding="utf-8"))
            ns = data.setdefault("net_settings", {})
            classes = ns.setdefault("classes", [])
            names = {c.get("name") for c in classes}
            for pl in placements[1:]:
                other = Path(pl.path).with_suffix(".kicad_pro")
                if not other.is_file():
                    continue
                od = json.loads(other.read_text(encoding="utf-8"))
                for c in (od.get("net_settings") or {}).get("classes", []):
                    if c.get("name") not in names:
                        classes.append(c)
                        names.add(c.get("name"))
            assign = ns.get("netclass_assignments") or {}
            for net, cls in net_classes.items():
                if net and cls and cls != "Default" and net not in assign:
                    assign[net] = [cls]
            ns["netclass_assignments"] = assign
            # the copied exclusions refer to the first board's positions only
            ds = (data.get("board") or {}).get("design_settings") or {}
            if ds.get("drc_exclusions"):
                ds["drc_exclusions"] = []
            pro.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8", newline="\n")
        except (OSError, ValueError):
            logger.warning("panel project merge failed", exc_info=True)
    dru_texts = []
    for pl in placements:
        p = Path(pl.path).with_suffix(".kicad_dru")
        if p.is_file():
            dru_texts.append(p.read_text(encoding="utf-8"))
    if dru_texts:
        Path(str(stem) + ".kicad_dru").write_text(
            merge_dru(dru_texts), encoding="utf-8", newline="\n"
        )


# --------------------------------------------------------------------------- #
# Commands
# --------------------------------------------------------------------------- #


# --------------------------------------------------------------------------- #
# Split mode and provenance (MCP_ISSUES #133, #139)
# --------------------------------------------------------------------------- #

#: Key of a panel's provenance in ``<panel>.kicad_mcp.json`` (read by fab_package,
#: order_check, rebuild_panel and the sync tools).
PANEL_KEY = "panel"
PANEL_RECIPE_KEYS = (
    "boards",
    "split",
    "spacingMm",
    "rails",
    "mouseBites",
    "fiducials",
    "toolingHoles",
    "ignoreNets",
    "renameCollidingNets",
)


def _item_xy(item: Any) -> Optional[Tuple[float, float]]:
    try:
        if hasattr(item, "GetStart") and hasattr(item, "GetEnd") and not hasattr(item, "Pads"):
            s, e = item.GetStart(), item.GetEnd()
            return ((s.x + e.x) / 2e6, (s.y + e.y) / 2e6)
        p = item.GetPosition()
        return (p.x / 1e6, p.y / 1e6)
    except Exception:
        return None


def _zone_xy(zone: Any, index: Any) -> Optional[Tuple[float, float]]:
    try:
        outline = zone.Outline()
        pts = [(outline.CVertex(i).x / 1e6, outline.CVertex(i).y / 1e6)
               for i in range(outline.TotalVertices())]  # fmt: skip
    except Exception:
        return None
    for pt in pts:
        if index.outline_of(*pt) is not None:
            return pt
    if pts:
        return (sum(p[0] for p in pts) / len(pts), sum(p[1] for p in pts) / len(pts))
    return None


def split_board(
    source: str, out_dir: str, names: Optional[List[str]] = None, overwrite: bool = False
) -> Dict[str, Any]:
    """Write one board file per closed Edge.Cuts outline of *source* (MCP_ISSUES #133).

    Outlines are numbered top-to-bottom, then left-to-right (``utils.board_outlines``).
    Each copy keeps the footprints, tracks, vias, zones and drawings that lie in its outline
    (an item just outside goes to the nearest outline within 2 mm); the other boards' items
    are deleted. The .kicad_pro / .kicad_dru are copied next to each piece."""
    from utils.board_items import delete_board_item
    from utils.board_outlines import OutlineIndex

    src = Path(source)
    board = pcbnew.LoadBoard(str(src))
    index = OutlineIndex.for_board(board, pcbnew)
    n = len(index)
    if n < 2:
        raise ValueError(f"{src.name} has {n} closed outline(s): nothing to split")
    names = list(names or [])
    if names and len(names) != n:
        raise ValueError(f"split.names has {len(names)} name(s) for {n} outlines")
    os.makedirs(out_dir, exist_ok=True)
    pieces = []
    for k in range(n):
        name = names[k] if names else f"{src.stem}_{k + 1}"
        out = Path(out_dir) / f"{name}.kicad_pcb"
        if out.resolve() == src.resolve():
            raise ValueError("split output would overwrite the source board")
        if out.exists() and not overwrite:
            raise ValueError(f"{out} exists; pass overwrite: true to replace it")
        copy = pcbnew.LoadBoard(str(src))
        doomed = []
        unassigned = 0
        groups = [
            list(copy.GetFootprints()),
            list(copy.GetTracks()),
            list(copy.GetDrawings()),
        ]
        for group in groups:
            for item in group:
                xy = _item_xy(item)
                oid = index.outline_of(*xy) if xy else None
                if oid is None:
                    unassigned += 1
                if oid != k:
                    doomed.append(item)
        for zone in list(copy.Zones()):
            xy = _zone_xy(zone, index)
            if (index.outline_of(*xy) if xy else None) != k:
                doomed.append(zone)
        kept_fps = sum(1 for f in copy.GetFootprints()) - sum(
            1 for d in doomed if hasattr(d, "Pads")
        )
        for item in doomed:
            delete_board_item(copy, item)
        pcbnew.SaveBoard(str(out), copy)
        for ext in (".kicad_pro", ".kicad_dru"):
            side = src.with_suffix(ext)
            if side.is_file():
                shutil.copyfile(side, out.with_suffix(ext))
        o = index.outlines[k]
        pieces.append(
            {
                "outline": k,
                "path": str(out),
                "footprints": kept_fps,
                "bbox": [_r(v) for v in o.bbox],
                "unassignedItems": unassigned,
            }
        )
    return {"source": str(src), "pieces": pieces}


def _resolve_split(params: Dict[str, Any], output: Optional[str]) -> Dict[str, Any]:
    """Run the split of ``params.split`` and point ``boards`` at the pieces."""
    split = params.get("split")
    if isinstance(split, str):
        split = {"source": split}
    if not isinstance(split, dict) or not split.get("source"):
        raise ValueError("split must be {source, outputDir?, names?}")
    source = str(split["source"])
    if not os.path.isfile(source):
        raise ValueError(f"split.source {source} not found")
    out_dir = split.get("outputDir") or (
        os.path.dirname(os.path.abspath(output)) if output else os.path.dirname(source)
    )
    res = split_board(source, str(out_dir), split.get("names"), bool(params.get("overwrite")))
    by_key: Dict[Any, Dict[str, Any]] = {}
    names = split.get("names") or []
    for piece in res["pieces"]:
        by_key[piece["outline"]] = piece
        if names:
            by_key[names[piece["outline"]]] = piece
    boards = params.get("boards")
    if not boards:
        boards = [{"outline": p["outline"]} for p in res["pieces"]]
    new_boards = []
    for i, spec in enumerate(boards):
        spec = dict(spec)
        if not spec.get("path"):
            key = spec.get("outline", i)
            piece = by_key.get(key)
            if piece is None:
                raise ValueError(f"boards[{i}].outline {key!r} is not a split piece")
            spec["path"] = piece["path"]
            spec["_splitOutline"] = piece["outline"]
        new_boards.append(spec)
    return {"split": res, "boards": new_boards}


def record_provenance(
    output: str, params: Dict[str, Any], boards: List[Dict[str, Any]], split: Optional[Dict]
) -> Optional[str]:
    """Write the panel's sources, their hashes and signatures, and the recipe into
    ``<panel>.kicad_mcp.json`` under ``panel`` (MCP_ISSUES #139)."""
    import time as _time

    from utils import mcp_project_settings
    from utils.board_signature import board_signature, file_sha256

    panel_dir = os.path.dirname(os.path.abspath(output))
    sources = []
    seen = set()

    def entry(path: str, **extra: Any) -> Dict[str, Any]:
        text = Path(path).read_text(encoding="utf-8", errors="replace")
        return {
            "path": os.path.abspath(path),
            "relPath": os.path.relpath(os.path.abspath(path), panel_dir),
            "sha256": file_sha256(path),
            "signature": board_signature(text),
            **extra,
        }

    if split:
        src = split["source"]
        sources.append(entry(src, role="design", splitInto=len(split["pieces"])))
        seen.add(os.path.abspath(src))
    for i, spec in enumerate(boards):
        path = os.path.abspath(spec["path"])
        if path in seen:
            continue
        seen.add(path)
        if "_splitOutline" in spec:
            sources.append(
                {
                    "path": path,
                    "relPath": os.path.relpath(path, panel_dir),
                    "sha256": file_sha256(path),
                    "role": "split piece",
                    "outline": spec["_splitOutline"],
                    "board": i,
                }
            )
        else:
            sources.append(entry(path, role="board", board=i))
    recipe = {k: params[k] for k in PANEL_RECIPE_KEYS if params.get(k) is not None}
    if split and not params.get("boards"):
        recipe.pop("boards", None)
    record = {
        "version": 1,
        "created": _time.strftime("%Y-%m-%dT%H:%M:%S"),
        "output": os.path.abspath(output),
        "sources": sources,
        "recipe": recipe,
    }
    try:
        return mcp_project_settings.update(output, PANEL_KEY, record)
    except OSError:
        logger.warning("could not write the panel provenance", exc_info=True)
        return None


def panel_staleness(board_path: str, limit: int = 10) -> Optional[Dict[str, Any]]:
    """Compare a panel's recorded sources with the files now (MCP_ISSUES #139).

    None when the board has no panel record; else ``{stale, sources: [{path, role, status:
    same|changed|missing, diff?}], message}``. A design board that changed is diffed
    (fields, parts, copper per net) against its signature at panelize time."""
    from utils import mcp_project_settings
    from utils.board_signature import board_signature, diff_signatures, file_sha256

    rec = mcp_project_settings.load(board_path).get(PANEL_KEY)
    if not isinstance(rec, dict) or not rec.get("sources"):
        return None
    panel_dir = os.path.dirname(os.path.abspath(board_path))
    out = []
    for src in rec["sources"]:
        path = src.get("path") or ""
        if not os.path.isfile(path) and src.get("relPath"):
            alt = os.path.normpath(os.path.join(panel_dir, src["relPath"]))
            if os.path.isfile(alt):
                path = alt
        item: Dict[str, Any] = {"path": path, "role": src.get("role", "board")}
        if not os.path.isfile(path):
            item["status"] = "missing"
        elif file_sha256(path) == src.get("sha256"):
            item["status"] = "same"
        else:
            item["status"] = "changed"
            if src.get("signature"):
                text = Path(path).read_text(encoding="utf-8", errors="replace")
                item["diff"] = diff_signatures(src["signature"], board_signature(text), limit)
                if not item["diff"]["changed"]:
                    item["status"] = "changed (no part or copper change)"
        out.append(item)
    stale = [s for s in out if s["status"] in ("changed", "missing")]
    # A split piece is rewritten by every rebuild: only its design source decides.
    if any(s["role"] == "design" for s in out):
        stale = [s for s in stale if s["role"] != "split piece"]
    msg = "panel matches its sources"
    if stale:
        parts = []
        for s in stale[:3]:
            what = s["diff"]["summary"] if s.get("diff") else s["status"]
            parts.append(f"{os.path.basename(s['path'])}: {what}")
        msg = (
            f"Panel is stale: {len(stale)} source(s) changed since panelize "
            f"({rec.get('created')}): " + "; ".join(parts) + ". Run rebuild_panel."
        )
    return {"stale": bool(stale), "created": rec.get("created"), "sources": out, "message": msg}


class PanelCommands:
    def __init__(self, board_provider: Callable[[], Any]):
        self._board = board_provider

    def panelize(self, params: Dict[str, Any]) -> Dict[str, Any]:
        output = params.get("output")
        split_only = bool(params.get("splitOnly"))
        if not split_only:
            if not output or not str(output).endswith(".kicad_pcb"):
                return _fail("output must be a .kicad_pcb path")
            if os.path.exists(output) and not params.get("overwrite"):
                return _fail(f"{output} exists; pass overwrite: true to replace it")
            if not os.path.isdir(os.path.dirname(os.path.abspath(output))):
                return _fail(f"The folder of {output} does not exist")
        split_res = None
        build_params = dict(params)
        try:
            if params.get("split"):
                resolved = _resolve_split(params, output)
                split_res = resolved["split"]
                build_params["boards"] = resolved["boards"]
                if split_only:
                    return {
                        "success": True,
                        "message": f"Split {os.path.basename(split_res['source'])} into "
                        f"{len(split_res['pieces'])} board file(s)",
                        **split_res,
                    }
            elif split_only:
                return _fail("splitOnly needs split {source}")
            rep = build_panel(build_params, str(output))
        except ValueError as exc:
            return _fail(str(exc))
        except Exception as exc:
            logger.error("panelize failed", exc_info=True)
            return _fail(f"panelize failed: {exc}")
        limit = resolve_limit(params, 5)
        seams = rep.pop("seams")
        for s in seams:
            s.update(summarize_items(s.pop("blockers"), limit, "blockers"))
            if "wouldRemove" in s:
                s.update(summarize_items(s.pop("wouldRemove"), limit, "wouldRemove"))
        rep["seams"] = seams
        rep.update(summarize_items(rep.pop("removedForTabs"), limit, "removedForTabs"))
        if split_res:
            rep["split"] = split_res
        rep["provenanceFile"] = record_provenance(
            str(output), params, build_params["boards"], split_res
        )
        joined = rep["tabs"] > 0 or not seams
        return {
            "success": True,
            "message": f"Panel {rep['panelSizeMm'][0]} x {rep['panelSizeMm'][1]} mm written to "
            f"{rep['output']}: {len(rep['boards'])} board(s), {rep['tabs']} tab(s), "
            f"{rep['mouseBiteHoles']} mouse-bite hole(s)"
            + (f"; {len(rep['warnings'])} warning(s)" if rep["warnings"] else "")
            + ("" if joined else "; THE BOARDS ARE NOT JOINED (no tab fits)")
            + ". Refill zones and run DRC on the panel before ordering.",
            **rep,
        }

    def rebuild_panel(self, params: Dict[str, Any]) -> Dict[str, Any]:
        """Replay a panel's saved recipe (see the module-level ``rebuild_panel``)."""
        return rebuild_panel(params)

    def find_panel_tabs(self, params: Dict[str, Any]) -> Dict[str, Any]:
        try:
            opts = tab_opts(params)
        except (TypeError, ValueError) as exc:
            return _fail(f"Bad parameter: {exc}")
        tmpdir = None
        try:
            if params.get("boards"):
                tmpdir = tempfile.mkdtemp(prefix="kicad_mcp_panel_")
                out = os.path.join(tmpdir, "panel.kicad_pcb")
                build_panel(dict(params, mouseBites={"seams": []}), out, with_tabs=False)
                board = pcbnew.LoadBoard(out)
            elif params.get("panelPath"):
                board = pcbnew.LoadBoard(str(params["panelPath"]))
            else:
                board = self._board()
                if not board:
                    return _fail("No board is loaded; pass boards or panelPath")
            contours = pb.outline(board)
            outers = [o for o, _ in contours]
            # Edges include the holes: on a joined panel the slot between two tabs is a
            # hole of the contour, and its long sides are the boards' facing edges.
            pieces = outers + [h for _, hs in contours for h in hs]
            if params.get("seam"):
                seam = seam_from_line(params["seam"], pieces, params.get("gapMm"))
                seam["bridges"] = seam_bridges(seam, contours)
                seams, source = [seam], "given"
            else:
                seams = seams_in_outline(contours, opts["maxSeamGapMm"], opts["tabWidthMm"])
                source = "outline"
                if not seams:
                    seams = seams_between(outers, opts["maxSeamGapMm"], opts["tabWidthMm"])
                    source = "outlineBoxes"
                if not seams:
                    return _fail(
                        "No seam found: no facing outline edges at most "
                        f"{opts['maxSeamGapMm']} mm apart; pass seam {{x1,y1,x2,y2}}"
                    )
            ignore = params.get("ignoreNets") or []
            if isinstance(ignore, str):
                ignore = [s.strip() for s in ignore.split(",") if s.strip()]
            stats: Dict[str, int] = {}
            obstacles = board_obstacles(board, [str(n) for n in ignore], stats)
            limit = resolve_limit(params)
            reports = []
            for seam in seams:
                rep = analyze_seam(seam, pieces, obstacles, opts)
                rep.pop("_ignored", None)
                rep.update(summarize_items(rep.pop("blockers"), limit, "blockers"))
                if "wouldRemove" in rep:
                    rep.update(summarize_items(rep.pop("wouldRemove"), limit, "wouldRemove"))
                reports.append(rep)
        except ValueError as exc:
            return _fail(str(exc))
        finally:
            if tmpdir:
                shutil.rmtree(tmpdir, ignore_errors=True)
        total = sum(len(r["spans"]) for r in reports)
        existing = [t for r in reports for t in r.get("existingTabs", [])]
        remove = sum(r.get("wouldRemoveCount", 0) for r in reports)
        msg = (
            f"{len(reports)} seam(s): {total} span(s) where a {opts['tabWidthMm']} mm tab fits; "
            "suggested tab centres in each seam's 'tabs'"
        )
        if existing:
            clear = sum(1 for t in existing if t["clear"])
            msg += f"; {len(existing)} existing tab(s), {clear} clear"
        if ignore:
            msg += (
                f"; {remove} {'/'.join(ignore)} track/via item(s) to remove for the suggested tabs"
            )
        reply: Dict[str, Any] = {
            "success": True,
            "message": msg,
            "seamSource": source,
            "seams": reports,
        }
        if stats.get("mouseBitesIgnored"):
            reply["mouseBitesIgnored"] = stats["mouseBitesIgnored"]
        return reply


def rebuild_panel(params: Dict[str, Any]) -> Dict[str, Any]:
    """Replay a panel's saved recipe (``<panel>.kicad_mcp.json`` ``panel``, #139).

    File based (needs no loaded board): the route entry of ``rebuild_panel``."""
    from utils import mcp_project_settings

    panel = params.get("boardPath") or params.get("panelPath")
    if not panel or not os.path.isfile(str(panel)):
        return _fail("boardPath must name an existing panel .kicad_pcb")
    rec = mcp_project_settings.load(str(panel)).get(PANEL_KEY)
    if not isinstance(rec, dict) or not isinstance(rec.get("recipe"), dict):
        return _fail(
            f"{os.path.basename(str(panel))} has no panel recipe in its .kicad_mcp.json "
            "(it was not written by panelize, or by a version before MCP_ISSUES #139)"
        )
    before = panel_staleness(str(panel))
    recipe = dict(rec["recipe"])
    if params.get("dryRun"):
        return {
            "success": True,
            "dryRun": True,
            "message": "Would rebuild "
            + os.path.basename(str(panel))
            + (": " + before["message"] if before else ""),
            "recipe": recipe,
            "staleness": before,
        }
    recipe.update(output=str(panel), overwrite=True)
    if "limit" in params:
        recipe["limit"] = params["limit"]
    res = PanelCommands(lambda: None).panelize(recipe)
    if res.get("success"):
        res["message"] = "Rebuilt: " + res["message"]
        res["wasStale"] = bool(before and before.get("stale"))
    return res
