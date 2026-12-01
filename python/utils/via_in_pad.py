"""Vias inside SMD pads (MCP_ISSUES #48): one detector shared by every tool that reports them.

A via whose drill sits in an SMD pad wicks solder away from the joint at reflow unless the
fab fills and caps it (JLC charges extra for that on multilayer boards). DRC does not flag a
same-net via in a pad, so a board can pass every check with dozens of them (93 on BC_Player,
72 with the whole drill inside a 0402/0603/SOIC pad, left by Freerouting, fan-out and rip-up
passes).

Each via is classified against the SMD pads (and ``PAD_ATTRIB_CONN`` edge-connector pads) on
the copper layers it spans:

* ``drillInside`` -- the whole drill circle lies inside the pad copper;
* ``touching``    -- the via's copper overlaps the pad, but the drill is not wholly inside.

``sameNet`` says whether via and pad share a net. An other-net via in a pad is a short (or a
clearance error) that DRC already reports as ``shorting_items`` / ``clearance``; it is listed
here too, but ``fix_via_in_pad`` leaves it alone.

Exposed / thermal pads are skipped by default (thermal vias in them are intended), with
``include_exposed`` to keep them. A pad counts as exposed when

1. KiCad marks it a heatsink pad (``PAD_PROP_HEATSINK``, the pad's "Fabrication property"), or
2. its number is named like one (``EP``, ``EPAD``, ``PAD``, ``TAB``, ``SLUG``, ``THERMAL``,
   ``PowerPAD``, ``GND_PAD``, optionally followed by digits), or
3. its footprint has at least 3 copper SMD pads, and the pad is at least
   :data:`EXPOSED_AREA_RATIO` times the median pad area of that footprint and at least half the
   area of its largest pad (a QFN/QFP exposed pad, a SOT-223/DPAK tab, a PowerPAK drain).
   Two-pad parts (0402 ... 1206, SOD, SMA) never have an exposed pad by this rule.

Geometry is exact: 0/90-degree rect, oval and circle pads analytically; rounded-rect,
chamfered, custom, trapezoid and rotated pads through KiCad's effective polygon (error inside,
:func:`exact_pad_shapes`), so a via beside a rounded corner is not flagged. A via counts as
touching only when its copper overlaps the pad by more than 1 um.
"""

from __future__ import annotations

import fnmatch
import importlib
import math
import re
import statistics
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple, Union

from utils import copper_geometry as cg

# A pad at least this many times the footprint's median pad area is an exposed pad (rule 3).
EXPOSED_AREA_RATIO = 4.0
# ... and at least this fraction of the footprint's largest pad (so a medium pad next to a big
# exposed pad is not swept in).
EXPOSED_OF_LARGEST = 0.5
# Fewest copper SMD pads for the size rule (two-pad parts have no exposed pad).
EXPOSED_MIN_PADS = 3
_EXPOSED_NAME = re.compile(
    r"^(EP|EPAD|E_PAD|PAD|TAB|SLUG|THERMAL|THERMAL_PAD|POWERPAD|GND_?PAD|HS|HEATSINK)\d*$",
    re.IGNORECASE,
)
_EPS = 1e-6
#: Overlap (mm) a via's copper must exceed to count as touching a pad (polygon round-off).
TOUCH_TOL_MM = 0.001

CLASSES = ("drillInside", "touching")
OTHER_NET_NOTE = (
    "otherNet vias overlap a pad of another net: that is a short (or clearance error) DRC "
    "already reports as shorting_items/clearance; fix_via_in_pad leaves them alone"
)


# ---------------------------------------------------------------------------
# Pure geometry / heuristics (unit-testable without pcbnew)
# ---------------------------------------------------------------------------


def inside_depth(shape: cg.Shape, x: float, y: float) -> float:
    """How deep (x, y) lies inside ``shape``'s area: the distance to its boundary when
    inside, minus the distance to it when outside (so a circle of radius r centred at the
    point fits wholly inside exactly when the depth is >= r)."""
    g = shape.geom
    if shape.kind == "circle":
        return g[2] - math.hypot(x - g[0], y - g[1])
    if shape.kind == "rect":
        if g[0] <= x <= g[2] and g[1] <= y <= g[3]:
            return min(x - g[0], g[2] - x, y - g[1], g[3] - y)
        return -shape.distance(x, y)
    if shape.kind == "capsule":
        return g[4] - cg.seg_point_dist(x, y, g[0], g[1], g[2], g[3])
    pts = g[0]
    n = len(pts)
    edge = min(
        cg.seg_point_dist(x, y, pts[i][0], pts[i][1], pts[(i + 1) % n][0], pts[(i + 1) % n][1])
        for i in range(n)
    )
    return edge if cg.point_in_polygon(x, y, pts) else -edge


def classify(shape: cg.Shape, x: float, y: float, via_size: float, drill: float) -> Optional[str]:
    """``drillInside`` / ``touching`` / None for a via at (x, y) against one pad shape. The
    via's copper must overlap the pad by more than :data:`TOUCH_TOL_MM` to count."""
    if shape.distance(x, y) >= via_size / 2 - TOUCH_TOL_MM:
        return None
    if inside_depth(shape, x, y) >= drill / 2 - _EPS:
        return "drillInside"
    return "touching"


def exposed_pad_reasons(pads: Sequence[Dict[str, Any]]) -> Dict[int, str]:
    """Indices of a footprint's exposed/thermal pads, with the rule that matched.

    ``pads``: one entry per copper SMD pad, ``{"number", "area", "heatsink": bool}``.
    """
    out: Dict[int, str] = {}
    for i, p in enumerate(pads):
        if p.get("heatsink"):
            out[i] = "heatsink pad property"
        elif _EXPOSED_NAME.match(str(p.get("number") or "")):
            out[i] = "named like an exposed pad"
    areas = [float(p.get("area") or 0.0) for p in pads]
    if len(areas) >= EXPOSED_MIN_PADS:
        median = statistics.median(areas)
        largest = max(areas)
        if median > 0:
            for i, a in enumerate(areas):
                if i in out:
                    continue
                if a >= EXPOSED_AREA_RATIO * median and a >= EXPOSED_OF_LARGEST * largest:
                    out[i] = f"{a / median:.0f}x the footprint's median pad area"
    return out


def _matches(value: str, patterns: Optional[Sequence[str]]) -> bool:
    return not patterns or any(fnmatch.fnmatchcase(value, str(p)) for p in patterns)


def _patterns(raw: Any) -> Optional[List[str]]:
    if raw is None or raw == []:
        return None
    if isinstance(raw, str):
        return [raw]
    return [str(r) for r in raw]


# ---------------------------------------------------------------------------
# Reading a pcbnew board
# ---------------------------------------------------------------------------


def _pad_area(pad: Any, lid: int) -> float:
    try:
        size = pad.GetSize(lid)
    except TypeError:
        size = pad.GetSize()
    return cg.mm(size.x) * cg.mm(size.y)


def _is_heatsink(pad: Any, pcbnew: Any) -> bool:
    prop = getattr(pcbnew, "PAD_PROP_HEATSINK", None)
    if prop is None:
        return False
    try:
        return pad.GetProperty() == prop
    except Exception:
        return False


def _footprint_name(fp: Any) -> str:
    try:
        return str(fp.GetFPID().GetLibItemName())
    except Exception:
        return ""


def _rounded_shape_ids(pcbnew: Any) -> set:
    """Pad shapes whose copper is not its bounding rectangle (rounded / chamfered / custom /
    trapezoid): copper_geometry takes 0/90-degree roundrects as their rectangle, which is fine
    for an obstacle but flags vias near a rounded corner as touching the pad."""
    names = (
        "PAD_SHAPE_ROUNDRECT",
        "PAD_SHAPE_CHAMFERED_RECT",
        "PAD_SHAPE_CUSTOM",
        "PAD_SHAPE_TRAPEZOID",
    )
    return {getattr(pcbnew, n) for n in names if hasattr(pcbnew, n)}


def exact_pad_shapes(board: Any, pad: Any, pcbnew: Any, cu_names: Dict[int, str]) -> List[cg.Shape]:
    """``copper_geometry.pad_shapes`` with KiCad's exact copper outline (``GetEffectivePolygon``,
    error inside) for rounded-rect, chamfered, custom and trapezoid pads. Rect, oval and circle
    pads at 0/90 degrees are already exact there."""
    shapes = cg.pad_shapes(board, pad, pcbnew, cu_names)
    special = _rounded_shape_ids(pcbnew)
    if not special:
        return shapes
    ids = {name: lid for lid, name in cu_names.items()}
    out: List[cg.Shape] = []
    for s in shapes:
        lid = next((ids[n] for n in sorted(s.layers) if n in ids), None)
        if s.kind == "poly" or lid is None:
            out.append(s)
            continue
        try:
            try:
                kind = pad.GetShape(lid)
            except TypeError:
                kind = pad.GetShape()
            if kind not in special:
                out.append(s)
                continue
            poly = pad.GetEffectivePolygon(lid, getattr(pcbnew, "ERROR_INSIDE", 0))
            parts = []
            for i in range(poly.OutlineCount()):
                ch = poly.COutline(i)
                pts = tuple(
                    (cg.mm(ch.CPoint(k).x), cg.mm(ch.CPoint(k).y)) for k in range(ch.PointCount())
                )
                if len(pts) >= 3:
                    parts.append(
                        cg.Shape("poly", (pts,), s.layers, s.net, s.role, s.ref, meta=dict(s.meta))
                    )
            out.extend(parts or [s])
        except Exception:
            out.append(s)
    return out


def collect_pads(board: Any, pcbnew: Any, cu_names: Dict[int, str]) -> List[Dict[str, Any]]:
    """Every copper SMD/connector pad: shapes per layer group, net, footprint and the
    exposed-pad verdict (``exposed``: the reason, or None)."""
    smd_attrs = {
        a
        for a in (getattr(pcbnew, "PAD_ATTRIB_SMD", None), getattr(pcbnew, "PAD_ATTRIB_CONN", None))
        if a is not None
    }
    out: List[Dict[str, Any]] = []
    for fp in board.GetFootprints():
        ref = fp.GetReference()
        name = _footprint_name(fp)
        fp_pads: List[Dict[str, Any]] = []
        for pad in fp.Pads():
            try:
                if pad.GetAttribute() not in smd_attrs:
                    continue
            except Exception:
                continue
            lids = [lid for lid in cu_names if pad.IsOnLayer(lid)]
            if not lids:
                continue  # paste/mask-only aperture pads
            shapes = exact_pad_shapes(board, pad, pcbnew, cu_names)
            if not shapes:
                continue
            fp_pads.append(
                {
                    "ref": ref,
                    "number": str(pad.GetNumber()),
                    "label": f"{ref}.{pad.GetNumber()}",
                    "net": pad.GetNetname() or "",
                    "footprint": name,
                    "shapes": shapes,
                    "area": _pad_area(pad, lids[0]),
                    "heatsink": _is_heatsink(pad, pcbnew),
                    "exposed": None,
                }
            )
        for i, why in exposed_pad_reasons(fp_pads).items():
            fp_pads[i]["exposed"] = why
        out.extend(fp_pads)
    return out


def collect_vias(board: Any, pcbnew: Any, cu_names: Dict[int, str]) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    for t in board.GetTracks():
        if t.GetClass() != "PCB_VIA":
            continue
        pos = t.GetPosition()
        try:
            size = cg.mm(t.GetWidth(pcbnew.F_Cu))
        except TypeError:
            size = cg.mm(t.GetWidth())
        layers = {name for lid, name in cu_names.items() if t.IsOnLayer(lid)} or set(
            cu_names.values()
        )
        try:
            uuid = t.m_Uuid.AsString()
        except Exception:
            uuid = ""
        out.append(
            {
                "uuid": uuid,
                "x": cg.mm(pos.x),
                "y": cg.mm(pos.y),
                "size": size,
                "drill": cg.mm(t.GetDrillValue()),
                "net": t.GetNetname() or "",
                "layers": layers,
                "locked": bool(t.IsLocked()),
            }
        )
    return out


def find_hits(
    vias: Sequence[Dict[str, Any]],
    pads: Sequence[Dict[str, Any]],
    include_exposed: bool = False,
) -> Tuple[List[Dict[str, Any]], int]:
    """(one row per via/pad pair that overlaps, exposed-pad pairs skipped).

    Rows: ``{via, x, y, size, drill, net, locked, pad, ref, number, padNet, footprint,
    layer, class, sameNet, exposed}``; ``class`` is the worst over the pad's layers.
    """
    shapes: List[cg.Shape] = []
    owner: List[int] = []
    for i, p in enumerate(pads):
        for s in p["shapes"]:
            shapes.append(s)
            owner.append(i)
    index = cg.SpatialIndex(shapes)
    pos_of = {id(s): k for k, s in enumerate(shapes)}
    rows: List[Dict[str, Any]] = []
    skipped = 0
    for v in vias:
        x, y, r = v["x"], v["y"], v["size"] / 2
        best: Dict[int, Tuple[str, str]] = {}
        for s in index.query(x - r, y - r, x + r, y + r):
            common = sorted(s.layers & v["layers"])
            if not common:
                continue
            cls = classify(s, x, y, v["size"], v["drill"])
            if cls is None:
                continue
            pi = owner[pos_of[id(s)]]
            prev = best.get(pi)
            if prev is None or (prev[0] == "touching" and cls == "drillInside"):
                best[pi] = (cls, common[0])
        for pi, (cls, layer) in best.items():
            p = pads[pi]
            if p["exposed"] and not include_exposed:
                skipped += 1
                continue
            rows.append(
                {
                    "via": v["uuid"],
                    "x": round(x, 4),
                    "y": round(y, 4),
                    "size": round(v["size"], 4),
                    "drill": round(v["drill"], 4),
                    "net": v["net"],
                    "locked": v["locked"],
                    "pad": p["label"],
                    "ref": p["ref"],
                    "number": p["number"],
                    "padNet": p["net"],
                    "footprint": p["footprint"],
                    "layer": layer,
                    "class": cls,
                    "sameNet": bool(v["net"]) and v["net"] == p["net"],
                    "exposed": p["exposed"],
                }
            )
    rows.sort(key=lambda h: (CLASSES.index(h["class"]), not h["sameNet"], h["pad"], h["via"]))
    return rows, skipped


def scan_board(
    board: Any,
    include_exposed: bool = False,
    refs: Any = None,
    nets: Any = None,
    region: Optional[Tuple[float, float, float, float]] = None,
    pcbnew: Any = None,
) -> Dict[str, Any]:
    """Vias in SMD pads of a pcbnew board: ``{hits, vias, exposedSkipped}``.

    ``refs`` / ``nets`` are names or globs (a hit matches on the pad's footprint / the via's
    net); ``region`` is ``(xmin, ymin, xmax, ymax)`` mm on the via position.
    """
    if pcbnew is None:  # imported here: keeps this module importable without KiCad
        pcbnew = importlib.import_module("pcbnew")
    cu_names = {lid: board.GetLayerName(lid) for lid in board.GetEnabledLayers().CuStack()}
    vias = collect_vias(board, pcbnew, cu_names)
    if region is not None:
        vias = [
            v for v in vias if region[0] <= v["x"] <= region[2] and region[1] <= v["y"] <= region[3]
        ]
    net_pats = _patterns(nets)
    if net_pats:
        vias = [v for v in vias if _matches(v["net"], net_pats)]
    pads = collect_pads(board, pcbnew, cu_names)
    ref_pats = _patterns(refs)
    if ref_pats:
        pads = [p for p in pads if _matches(p["ref"], ref_pats)]
    hits, skipped = find_hits(vias, pads, include_exposed)
    return {
        "hits": hits,
        "vias": len(vias),
        "exposedSkipped": skipped,
        "copperLayers": len(cu_names),
    }


# ---------------------------------------------------------------------------
# Summaries
# ---------------------------------------------------------------------------


def by_via(hits: Iterable[Dict[str, Any]]) -> Dict[str, List[Dict[str, Any]]]:
    """Hits grouped per via uuid (worst class first, as ``find_hits`` sorts them)."""
    out: Dict[str, List[Dict[str, Any]]] = {}
    for h in hits:
        out.setdefault(h["via"], []).append(h)
    return out


def via_class(rows: Sequence[Dict[str, Any]]) -> Tuple[str, bool]:
    """(worst class, sameNet) of one via over all the pads it overlaps: a via is
    ``drillInside`` when its drill is inside any pad, and same-net only when every pad it
    overlaps is on its net."""
    cls = "drillInside" if any(r["class"] == "drillInside" for r in rows) else "touching"
    return cls, all(r["sameNet"] for r in rows)


def counts(hits: Sequence[Dict[str, Any]], exposed_skipped: int = 0) -> Dict[str, int]:
    """Per-via counts: ``{flagged, drillInside, touching, sameNet, otherNet, exposedSkipped}``."""
    out = {"flagged": 0, "drillInside": 0, "touching": 0, "sameNet": 0, "otherNet": 0}
    for rows in by_via(hits).values():
        cls, same = via_class(rows)
        out["flagged"] += 1
        out[cls] += 1
        out["sameNet" if same else "otherNet"] += 1
    out["exposedSkipped"] = exposed_skipped
    return out


def item_row(h: Dict[str, Any]) -> Dict[str, Any]:
    """Compact list row: via uuid prefix, pad, net, class, position."""
    row: Dict[str, Any] = {
        "via": h["via"][:8],
        "pad": h["pad"],
        "net": h["net"],
        "class": h["class"],
        "at": [h["x"], h["y"]],
        "drill": h["drill"],
        "footprint": h["footprint"],
    }
    if not h["sameNet"]:
        row["padNet"] = h["padNet"]
    if h.get("exposed"):
        row["exposedPad"] = h["exposed"]
    return row


def summary(scan: Dict[str, Any]) -> Dict[str, Any]:
    """The short form run_drc / fab_package carry: per-via counts and a hint."""
    c = counts(scan["hits"], scan.get("exposedSkipped", 0))
    out: Dict[str, Any] = dict(c)
    if c["flagged"]:
        out["hint"] = (
            "via_in_pad lists them; fix_via_in_pad moves the same-net ones out of the pads"
            + ("; " + OTHER_NET_NOTE if c["otherNet"] else "")
        )
    return out


def warning_text(c: Dict[str, Any]) -> Optional[str]:
    """One-line warning for fab_package, or None when nothing is flagged."""
    if not c.get("flagged"):
        return None
    parts = [f"{c['drillInside']} with the drill inside the pad"]
    if c.get("touching"):
        parts.append(f"{c['touching']} touching one")
    text = (
        f"{c['flagged']} via(s) in SMD pads ({', '.join(parts)}): unfilled, they wick solder "
        "away from the joint at reflow, and fabs charge for via-in-pad filling (JLC: epoxy "
        "fill + cap). Run via_in_pad to list them and fix_via_in_pad to move them out."
    )
    if c.get("otherNet"):
        text += f" {c['otherNet']} overlap a pad of another net (a short DRC reports)."
    return text


#: JLC's name for the via-in-pad process (MCP_ISSUES #48, wishlist "fab-options note").
POFV_OPTION = "Via Covering: Epoxy Filled & Capped (POFV, plated over filled via)"


def pofv_cost_note(copper_layers: Optional[int]) -> str:
    """What filling and capping the leftover vias costs at JLC, by layer count.

    Kept qualitative on purpose: prices change, and the order page shows the figure.
    """
    if copper_layers is not None and copper_layers >= 6:
        return (
            "JLCPCB includes POFV on 6+ layer boards at no extra charge: select it on the "
            "order page (check the quote)."
        )
    if copper_layers == 4:
        return (
            "On 4-layer boards JLCPCB charges extra for epoxy filling and capping (shown on "
            "the order page, and it adds build time); moving the vias out with "
            "fix_via_in_pad avoids the charge."
        )
    return (
        "On 1-2 layer boards JLCPCB may not offer filled & capped vias, or prices them as an "
        "extra (check the order page); moving the vias out with fix_via_in_pad is the "
        "usual fix."
    )


def fab_option(
    c: Union[int, Dict[str, Any]],
    copper_layers: Optional[int] = None,
    hits: Sequence[Dict[str, Any]] = (),
    limit: int = 10,
) -> Optional[Dict[str, Any]]:
    """The POFV fab-option note for via-in-pad leftovers (wishlist), or None when none.

    ``{option, vias, drillInside, touching, cost, leftovers[{via, pad, net, class}],
    alternative}``: the vias a fab would have to fill and cap (same-net ones; an
    other-net via is a short to fix, not to fill).
    """
    if not isinstance(c, dict):  # a bare count of same-net leftovers (fix_via_in_pad)
        c = {"sameNet": int(c)}
    rows = [h for h in hits if h.get("sameNet")]
    same = int(c.get("sameNet", 0))
    if not same:
        return None
    seen: set = set()
    leftovers = []
    for h in rows:
        if h["via"] in seen:
            continue
        seen.add(h["via"])
        leftovers.append(
            {"via": h["via"][:8], "pad": h["pad"], "net": h["net"], "class": h["class"]}
        )
    out: Dict[str, Any] = {
        "option": POFV_OPTION,
        "vias": same,
        "copperLayers": copper_layers,
        "cost": pofv_cost_note(copper_layers),
        "note": (
            "Order POFV so these joints do not lose solder down the drill; it is a per-board "
            "surcharge and can add lead time, so move the vias out (fix_via_in_pad "
            "{mode:'auto'}) where the layout allows and accept POFV only for the rest"
        ),
        "alternative": (
            "fix_via_in_pad (dryRun first) moves same-net vias out of the pads; order POFV "
            "only for the ones that must stay (thermal or fine-pitch escapes)"
        ),
    }
    if leftovers:
        out["leftovers"] = leftovers[:limit]
        if len(leftovers) > limit:
            out["leftoversCount"] = len(leftovers)
    return out


def scan_board_file(path: str, include_exposed: bool = False) -> Dict[str, Any]:
    """``scan_board`` on a board file (loaded fresh with pcbnew.LoadBoard)."""
    import pcbnew

    board = pcbnew.LoadBoard(str(path))
    if board is None or not hasattr(board, "GetFootprints"):
        raise RuntimeError("pcbnew.LoadBoard returned an unusable object")
    return scan_board(board, include_exposed=include_exposed, pcbnew=pcbnew)
