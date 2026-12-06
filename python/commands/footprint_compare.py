"""Footprint geometry: read, compare pad by pad, and body-hugging courtyards.

Three users:

* ``compare_footprints(a, b)`` (MCP_ISSUES #135, wishlist #21/#27): two footprints, each a
  library id (``Lib:Name``), a ``.kicad_mod`` file or a board reference, compared pad by pad
  after aligning them (rotation in 90 degree steps plus the translation that best fits the
  pads). Pad offsets over ``thresholdMm`` (0.2 mm), size/drill/shape/type differences are
  flagged. EasyEDA's EC11 encoder put its mounting slots 0.75 mm too far out; DRC cannot see
  that, a pad-by-pad comparison with KiCad's stock footprint does.
* ``sync_schematic_to_board`` ``refreshFootprints`` (MCP_ISSUES #79): the board copy of a
  footprint against its library footprint in the same frame (no alignment), to tell which
  footprints changed in the library (a pad drill 0.2 -> 0.3) and to say what changed.
* ``import_lcsc_footprint`` ``courtyard: 'body'`` (wishlist #21): a courtyard polygon around
  the body outline, the pad rows and the tabs instead of one rectangle around everything.

Geometry is a plain dict (mm, footprint frame, front side, y down)::

    {"pads": [{number, type, shape, x, y, w, h, angle, drill, drillShape, side}],
     "layers": {"F.SilkS": {"count": n, "bbox": [x0, y0, x1, y1]}, ...},
     "models": [file names]}

It is read either from ``.kicad_mod`` text (no pcbnew needed) or from a pcbnew FOOTPRINT
(a board footprint is cloned and brought back to the front, rotation 0, origin 0 first).
"""

from __future__ import annotations

import logging
import math
import re
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from utils.summarize import resolve_limit

logger = logging.getLogger("kicad_interface")

#: Pad centre offset that is flagged (MCP_ISSUES #135: "flag pad offsets over about 0.2 mm").
DEFAULT_THRESHOLD_MM = 0.2
#: Size / drill differences below this are rounding, not a change.
SIZE_TOL_MM = 0.02
#: Positions closer than this are the same position (refresh mode, same frame).
SAME_POS_MM = 0.002

_PAD_TYPES = {0: "thru_hole", 1: "smd", 2: "connect", 3: "np_thru_hole"}
_PAD_SHAPES = {
    0: "circle",
    1: "rect",
    2: "oval",
    3: "trapezoid",
    4: "roundrect",
    5: "chamfered_rect",
    6: "custom",
}
#: pcbnew's UI layer names -> the file names used in .kicad_mod text.
_LAYER_ALIASES = {
    "F.Silkscreen": "F.SilkS",
    "B.Silkscreen": "B.SilkS",
    "F.Courtyard": "F.CrtYd",
    "B.Courtyard": "B.CrtYd",
    "F.Fabrication": "F.Fab",
    "B.Fabrication": "B.Fab",
    "F.Adhesive": "F.Adhes",
    "B.Adhesive": "B.Adhes",
    "User.Drawings": "Dwgs.User",
    "User.Comments": "Cmts.User",
    "User.Eco1": "Eco1.User",
    "User.Eco2": "Eco2.User",
}
#: Graphic layers whose changes are reported (copper/mask graphics are rare in footprints).
_REPORT_LAYERS = ("F.SilkS", "B.SilkS", "F.Fab", "B.Fab", "F.CrtYd", "B.CrtYd", "F.Cu", "B.Cu")


class FootprintSpecError(Exception):
    """A footprint argument could not be resolved or read."""


def _r(v: float, n: int = 4) -> float:
    out = round(float(v), n)
    return 0.0 if out == 0 else out


def _canon_layer(name: str) -> str:
    return _LAYER_ALIASES.get(name, name)


# --------------------------------------------------------------------------- #
# Reading: .kicad_mod text
# --------------------------------------------------------------------------- #


def _sx_children(node: Any, tag: str) -> List[List[Any]]:
    return [c for c in node[1:] if isinstance(c, list) and c and c[0] == tag]


def _sx_child(node: Any, tag: str) -> Optional[List[Any]]:
    found = _sx_children(node, tag)
    return found[0] if found else None


def _nums(node: Optional[List[Any]]) -> List[float]:
    out: List[float] = []
    for v in (node or [])[1:]:
        if isinstance(v, str):
            try:
                out.append(float(v))
            except ValueError:
                continue
    return out


def _rotate(x: float, y: float, deg: float) -> Tuple[float, float]:
    """KiCad's RotatePoint (y down, positive angle counter-clockwise on screen)."""
    if not deg:
        return x, y
    t = math.radians(deg)
    c, s = math.cos(t), math.sin(t)
    return x * c + y * s, -x * s + y * c


def _bbox(points: Sequence[Tuple[float, float]]) -> Optional[List[float]]:
    if not points:
        return None
    xs = [p[0] for p in points]
    ys = [p[1] for p in points]
    return [min(xs), min(ys), max(xs), max(ys)]


def _merge_bbox(a: Optional[List[float]], b: Optional[List[float]]) -> Optional[List[float]]:
    if a is None:
        return b
    if b is None:
        return a
    return [min(a[0], b[0]), min(a[1], b[1]), max(a[2], b[2]), max(a[3], b[3])]


def _graphic_points(node: List[Any]) -> List[Tuple[float, float]]:
    kind = node[0]
    if kind in ("fp_line", "fp_rect"):
        s, e = _nums(_sx_child(node, "start")), _nums(_sx_child(node, "end"))
        if len(s) >= 2 and len(e) >= 2:
            return [(s[0], s[1]), (e[0], e[1])]
    elif kind == "fp_circle":
        c, e = _nums(_sx_child(node, "center")), _nums(_sx_child(node, "end"))
        if len(c) >= 2 and len(e) >= 2:
            r = math.hypot(e[0] - c[0], e[1] - c[1])
            return [(c[0] - r, c[1] - r), (c[0] + r, c[1] + r)]
    elif kind == "fp_arc":
        pts = []
        for tag in ("start", "mid", "end"):
            v = _nums(_sx_child(node, tag))
            if len(v) >= 2:
                pts.append((v[0], v[1]))
        return pts
    elif kind == "fp_poly":
        pts_node = _sx_child(node, "pts")
        return [
            (v[0], v[1])
            for v in (_nums(xy) for xy in _sx_children(pts_node, "xy") if pts_node)
            if len(v) >= 2
        ]
    return []


def _custom_pad_extent(node: List[Any], w: float, h: float, angle: float) -> Tuple[float, float]:
    """Axis-aligned size of a custom pad (anchor + primitives), in the footprint frame."""
    pts: List[Tuple[float, float]] = [(-w / 2, -h / 2), (w / 2, h / 2)]
    prims = _sx_child(node, "primitives")
    for prim in (c for c in (prims or [])[1:] if isinstance(c, list)):
        if prim and prim[0] in ("gr_poly", "gr_line", "gr_rect", "gr_circle", "gr_arc"):
            fake = ["fp_" + prim[0][3:]] + prim[1:]
            pts += _graphic_points(fake)
    rot = [_rotate(x, y, angle) for x, y in pts]
    box = _bbox(rot) or [0, 0, 0, 0]
    return box[2] - box[0], box[3] - box[1]


def _pad_side(layers: List[str]) -> str:
    if any(name.startswith("*") for name in layers):
        return "both"
    front = any(name.startswith("F.") for name in layers)
    back = any(name.startswith("B.") for name in layers)
    return "both" if front and back else "back" if back else "front"


def geometry_from_text(text: str) -> Dict[str, Any]:
    """Geometry of the first ``(footprint ...)`` in ``.kicad_mod`` (or footprint) text."""
    from utils.kicad_netlist import parse_sexpr

    start = text.find("(footprint")
    if start < 0:
        start = text.find("(module")
    if start < 0:
        raise FootprintSpecError("no (footprint ...) in the text")
    from utils.paren_match import match_paren

    end = match_paren(text, start)
    if end < 0:
        raise FootprintSpecError("unbalanced footprint text")
    root = parse_sexpr(text[start : end + 1])
    if not isinstance(root, list):
        raise FootprintSpecError("footprint text did not parse")
    pads: List[Dict[str, Any]] = []
    for node in _sx_children(root, "pad"):
        if len(node) < 4:
            continue
        number, ptype, shape = str(node[1]), str(node[2]), str(node[3])
        at = _nums(_sx_child(node, "at"))
        size = _nums(_sx_child(node, "size"))
        x, y = (at + [0.0, 0.0])[:2]
        angle = at[2] if len(at) > 2 else 0.0
        w, h = (size + [0.0, 0.0])[:2]
        pad: Dict[str, Any] = {
            "number": number,
            "type": ptype,
            "shape": shape,
            "x": _r(x),
            "y": _r(y),
            "w": _r(w),
            "h": _r(h),
            "angle": _r(angle % 360, 3),
            "drill": None,
            "drillShape": None,
            "side": _pad_side([str(v) for v in (_sx_child(node, "layers") or [])[1:]]),
        }
        if shape == "custom":
            cw, ch = _custom_pad_extent(node, w, h, angle)
            pad["w"], pad["h"], pad["angle"] = _r(cw), _r(ch), 0.0
        drill = _sx_child(node, "drill")
        if drill is not None and ptype in ("thru_hole", "np_thru_hole"):
            oval = "oval" in drill[1:]
            vals = _nums(drill)
            if vals:
                dw = vals[0]
                dh = vals[1] if oval and len(vals) > 1 else dw
                pad["drill"] = [_r(dw), _r(dh)]
                pad["drillShape"] = "oval" if oval and abs(dw - dh) > 1e-6 else "circle"
        pads.append(pad)
    layers: Dict[str, Dict[str, Any]] = {}
    for node in list(root[1:]):  # type: ignore[assignment]
        if not (isinstance(node, list) and node and str(node[0]).startswith("fp_")):
            continue
        if node[0] == "fp_text":
            continue
        layer = _sx_child(node, "layer")
        name = _canon_layer(str(layer[1])) if layer and len(layer) > 1 else ""
        if not name:
            continue
        entry = layers.setdefault(name, {"count": 0, "bbox": None})
        entry["count"] += 1
        entry["bbox"] = _merge_bbox(entry["bbox"], _bbox(_graphic_points(node)))
    models = [
        Path(str(m[1]).replace("\\", "/")).name
        for m in _sx_children(root, "model")
        if len(m) > 1 and isinstance(m[1], str)
    ]
    for entry in layers.values():
        if entry["bbox"]:
            entry["bbox"] = [_r(v, 3) for v in entry["bbox"]]
    name = str(root[1]) if len(root) > 1 and isinstance(root[1], str) else ""
    return {"name": name, "pads": pads, "layers": layers, "models": models}


# --------------------------------------------------------------------------- #
# Reading: pcbnew
# --------------------------------------------------------------------------- #


def normalized_clone(fp: Any, pcbnew_mod: Any) -> Any:
    """A copy of ``fp`` on the front, at rotation 0 and the origin (its library frame)."""
    from utils.board_items import clone_footprint

    clone = clone_footprint(fp)
    if clone.IsFlipped():
        direction = getattr(pcbnew_mod, "FLIP_DIRECTION_TOP_BOTTOM", False)
        clone.Flip(clone.GetPosition(), direction)
    clone.SetOrientationDegrees(0)
    clone.SetPosition(pcbnew_mod.VECTOR2I(0, 0))
    return clone


def _pad_call(pad: Any, name: str, layer: Any) -> Any:
    fn = getattr(pad, name)
    try:
        return fn(layer)  # KiCad 10 padstacks: per-layer getters
    except TypeError:
        return fn()


def geometry_from_pcbnew(fp: Any, pcbnew_mod: Any, normalize: bool = True) -> Dict[str, Any]:
    """Geometry of a pcbnew FOOTPRINT; ``normalize`` brings a board copy to its library frame."""
    work = normalized_clone(fp, pcbnew_mod) if normalize else fp
    mm = 1e-6
    f_cu = getattr(pcbnew_mod, "F_Cu", 0)
    b_cu = getattr(pcbnew_mod, "B_Cu", 31)
    pads: List[Dict[str, Any]] = []
    for pad in work.Pads():
        attr = int(pad.GetAttribute())
        ptype = _PAD_TYPES.get(attr, str(attr))
        shape_id = int(_pad_call(pad, "GetShape", f_cu))
        shape = _PAD_SHAPES.get(shape_id, str(shape_id))
        size = _pad_call(pad, "GetSize", f_cu)
        pos = pad.GetPosition()
        angle = float(pad.GetOrientationDegrees()) % 360
        w, h = size.x * mm, size.y * mm
        if shape == "custom":
            box = pad.GetBoundingBox()
            w, h, angle = box.GetWidth() * mm, box.GetHeight() * mm, 0.0
        on_f, on_b = pad.IsOnLayer(f_cu), pad.IsOnLayer(b_cu)
        entry: Dict[str, Any] = {
            "number": str(pad.GetNumber()),
            "type": ptype,
            "shape": shape,
            "x": _r(pos.x * mm),
            "y": _r(pos.y * mm),
            "w": _r(w),
            "h": _r(h),
            "angle": _r(angle, 3),
            "drill": None,
            "drillShape": None,
            "side": "both" if on_f and on_b else "back" if on_b else "front",
        }
        if ptype in ("thru_hole", "np_thru_hole"):
            d = pad.GetDrillSize()
            if d.x > 0:
                entry["drill"] = [_r(d.x * mm), _r(d.y * mm)]
                entry["drillShape"] = (
                    "oval" if int(pad.GetDrillShape()) == 2 and d.x != d.y else "circle"
                )
        pads.append(entry)
    layers: Dict[str, Dict[str, Any]] = {}
    lset = getattr(pcbnew_mod, "LSET", None)
    for item in work.GraphicalItems():
        if item.GetClass() not in ("PCB_SHAPE", "FP_SHAPE"):
            continue
        layer_id = item.GetLayer()
        try:
            name = _canon_layer(str(lset.Name(layer_id))) if lset else str(item.GetLayerName())
        except Exception:
            name = _canon_layer(str(item.GetLayerName()))
        box = item.GetBoundingBox()
        half = (item.GetWidth() if hasattr(item, "GetWidth") else 0) / 2
        bb = [
            (box.GetX() + half) * mm,
            (box.GetY() + half) * mm,
            (box.GetX() + box.GetWidth() - half) * mm,
            (box.GetY() + box.GetHeight() - half) * mm,
        ]
        entry2 = layers.setdefault(name, {"count": 0, "bbox": None})
        entry2["count"] += 1
        entry2["bbox"] = _merge_bbox(entry2["bbox"], bb)
    for entry2 in layers.values():
        if entry2["bbox"]:
            entry2["bbox"] = [_r(v, 3) for v in entry2["bbox"]]
    models: List[str] = []
    try:
        for model in work.Models():
            models.append(Path(str(model.m_Filename).replace("\\", "/")).name)
    except Exception:
        pass
    try:
        name = str(fp.GetFPIDAsString())
    except Exception:
        name = ""
    return {"name": name, "pads": pads, "layers": layers, "models": models}


# --------------------------------------------------------------------------- #
# Comparison
# --------------------------------------------------------------------------- #


def _extent(pad: Dict[str, Any], extra_angle: float = 0.0) -> Tuple[float, float, float]:
    """(size along x, size along y, residual angle mod 90) of a pad turned by extra_angle."""
    angle = (pad["angle"] + extra_angle) % 180
    w, h = pad["w"], pad["h"]
    if abs(angle - 90) < 1e-3:
        return h, w, 0.0
    if angle < 1e-3 or abs(angle - 180) < 1e-3:
        return w, h, 0.0
    return w, h, round(angle, 3)


def _drill_extent(pad: Dict[str, Any], extra_angle: float = 0.0) -> Optional[Tuple[float, float]]:
    d = pad.get("drill")
    if not d:
        return None
    angle = (pad["angle"] + extra_angle) % 180
    return (d[1], d[0]) if abs(angle - 90) < 1e-3 else (d[0], d[1])


def _transform(pads: Sequence[Dict[str, Any]], rot: float, dx: float, dy: float) -> List[Any]:
    out = []
    for p in pads:
        x, y = _rotate(p["x"], p["y"], rot)
        out.append((x + dx, y + dy))
    return out


def _median(values: Sequence[float]) -> float:
    s = sorted(values)
    n = len(s)
    if not n:
        return 0.0
    return s[n // 2] if n % 2 else (s[n // 2 - 1] + s[n // 2]) / 2.0


def _pair(
    a_pads: Sequence[Dict[str, Any]],
    a_pos: Sequence[Tuple[float, float]],
    b_pads: Sequence[Dict[str, Any]],
    b_pos: Sequence[Tuple[float, float]],
    by_number: bool,
    max_free: float,
) -> Tuple[List[Tuple[int, int]], List[int], List[int]]:
    """Pairs (index in a, index in b), then unpaired a and b indices.

    by_number: pads pair within their number first (nearest first); pads left over pair by
    position within ``max_free`` (a renumbered pad).
    """
    pairs: List[Tuple[int, int]] = []
    used_a: set = set()
    used_b: set = set()

    def greedy(ia: Sequence[int], ib: Sequence[int], limit: float) -> None:
        cands = []
        for i in ia:
            for j in ib:
                d = math.hypot(a_pos[i][0] - b_pos[j][0], a_pos[i][1] - b_pos[j][1])
                if d <= limit:
                    cands.append((d, i, j))
        cands.sort()
        for _d, i, j in cands:
            if i in used_a or j in used_b:
                continue
            used_a.add(i)
            used_b.add(j)
            pairs.append((i, j))

    if by_number:
        numbers = {p["number"] for p in a_pads} & {p["number"] for p in b_pads}
        for n in sorted(numbers):
            greedy(
                [i for i, p in enumerate(a_pads) if p["number"] == n],
                [j for j, p in enumerate(b_pads) if p["number"] == n],
                math.inf,
            )
    greedy(
        [i for i in range(len(a_pads)) if i not in used_a],
        [j for j in range(len(b_pads)) if j not in used_b],
        max_free,
    )
    pairs.sort()
    return (
        pairs,
        [i for i in range(len(a_pads)) if i not in used_a],
        [j for j in range(len(b_pads)) if j not in used_b],
    )


def _pad_differences(
    a: Dict[str, Any], b: Dict[str, Any], rot: float, size_tol: float
) -> List[str]:
    out: List[str] = []
    if a["type"] != b["type"]:
        out.append(f"type {b['type']} -> {a['type']}")
    if a["shape"] != b["shape"]:
        out.append(f"shape {b['shape']} -> {a['shape']}")
    aw, ah, aa = _extent(a)
    bw, bh, ba = _extent(b, rot)
    if abs(aw - bw) > size_tol or abs(ah - bh) > size_tol:
        out.append(f"size {_r(bw, 3)}x{_r(bh, 3)} -> {_r(aw, 3)}x{_r(ah, 3)}")
    if aa != ba:
        out.append(f"angle {ba} -> {aa}")
    da, db = _drill_extent(a), _drill_extent(b, rot)
    if (da is None) != (db is None):
        out.append(f"drill {_fmt_drill(db)} -> {_fmt_drill(da)}")
    elif da and db and (abs(da[0] - db[0]) > size_tol or abs(da[1] - db[1]) > size_tol):
        out.append(f"drill {_fmt_drill(db)} -> {_fmt_drill(da)}")
    if a.get("side") != b.get("side"):
        out.append(f"side {b.get('side')} -> {a.get('side')}")
    return out


def _fmt_drill(d: Optional[Tuple[float, float]]) -> str:
    if not d:
        return "none"
    if abs(d[0] - d[1]) < 1e-6:
        return f"{_r(d[0], 3)}"
    return f"{_r(d[0], 3)}x{_r(d[1], 3)}"


def _alignment(
    a: Sequence[Dict[str, Any]], b: Sequence[Dict[str, Any]], rot: float, by_number: bool
) -> Tuple[float, float]:
    """Translation that puts b (turned by rot) onto a: median over uniquely numbered pads,
    else the pad bounding-box centres."""
    if by_number:
        a_unique = {p["number"]: p for p in a if sum(q["number"] == p["number"] for q in a) == 1}
        b_unique = {p["number"]: p for p in b if sum(q["number"] == p["number"] for q in b) == 1}
        common = [n for n in a_unique if n in b_unique and n]
        if len(common) >= 2:
            dxs, dys = [], []
            for n in common:
                bx, by = _rotate(b_unique[n]["x"], b_unique[n]["y"], rot)
                dxs.append(a_unique[n]["x"] - bx)
                dys.append(a_unique[n]["y"] - by)
            return _median(dxs), _median(dys)
    ba = _bbox([(p["x"], p["y"]) for p in a]) or [0, 0, 0, 0]
    bb = _bbox(_transform(b, rot, 0.0, 0.0)) or [0, 0, 0, 0]
    return (ba[0] + ba[2]) / 2 - (bb[0] + bb[2]) / 2, (ba[1] + ba[3]) / 2 - (bb[1] + bb[3]) / 2


def compare_geometry(
    a: Dict[str, Any],
    b: Dict[str, Any],
    *,
    align: bool = True,
    threshold: float = DEFAULT_THRESHOLD_MM,
    size_tol: float = SIZE_TOL_MM,
) -> Dict[str, Any]:
    """Compare footprint ``b`` against ``a`` (differences read "b -> a").

    ``align``: try b turned by 0/90/180/270 degrees and the best translation (pads matched by
    number when the two share numbers, else by position); otherwise compare in place (a board
    copy against its library footprint). Returns ``{alignment, pads: {...}, flagged: [...],
    pairs: [...], layers: {...}, models?, same}``.
    """
    ap, bp = a.get("pads") or [], b.get("pads") or []
    a_numbers = {p["number"] for p in ap if p["number"]}
    b_numbers = {p["number"] for p in bp if p["number"]}
    shared = a_numbers & b_numbers
    by_number = bool(shared) and len(shared) * 2 >= max(1, min(len(a_numbers), len(b_numbers)))
    candidates = [0.0, 90.0, 180.0, 270.0] if align else [0.0]
    best: Optional[Tuple[Any, ...]] = None
    for rot in candidates:
        if align:
            dx, dy = _alignment(ap, bp, rot, by_number)
        else:
            dx = dy = 0.0
        a_pos = [(p["x"], p["y"]) for p in ap]
        for _ in range(2 if align else 1):
            b_pos = _transform(bp, rot, dx, dy)
            pairs, only_a, only_b = _pair(
                ap, a_pos, bp, b_pos, by_number, max(1.0, threshold * 5) if align else 0.05
            )
            if not align or not pairs:
                break
            # refine the translation on the pairs (median: one bad pad does not drag the rest)
            dx += _median([a_pos[i][0] - b_pos[j][0] for i, j in pairs])
            dy += _median([a_pos[i][1] - b_pos[j][1] for i, j in pairs])
        b_pos = _transform(bp, rot, dx, dy)
        pairs, only_a, only_b = _pair(
            ap, a_pos, bp, b_pos, by_number, max(1.0, threshold * 5) if align else 0.05
        )
        dists = [math.hypot(a_pos[i][0] - b_pos[j][0], a_pos[i][1] - b_pos[j][1]) for i, j in pairs]
        within = sum(1 for d in dists if d <= threshold)
        score = (-within, len(only_a) + len(only_b), sum(dists))
        if best is None or score < best[0]:
            best = (score, rot, dx, dy, pairs, only_a, only_b, b_pos, a_pos, dists)
    assert best is not None
    _score, rot, dx, dy, pairs, only_a, only_b, b_pos, a_pos, dists = best

    pair_rows: List[Dict[str, Any]] = []
    flagged: List[Dict[str, Any]] = []
    max_offset = 0.0
    renumbered: List[str] = []
    for (i, j), d in zip(pairs, dists):
        pa, pb = ap[i], bp[j]
        offset = [_r(a_pos[i][0] - b_pos[j][0], 3), _r(a_pos[i][1] - b_pos[j][1], 3)]
        diffs = _pad_differences(pa, pb, rot, size_tol)
        row: Dict[str, Any] = {"pad": pa["number"], "offset": offset, "offsetMm": _r(d, 3)}
        if pb["number"] != pa["number"]:
            row["padB"] = pb["number"]
            renumbered.append(f"{pb['number']} -> {pa['number']}")
        if diffs:
            row["differences"] = diffs
        max_offset = max(max_offset, d)
        pair_rows.append(row)
        if d > (threshold if align else SAME_POS_MM) or diffs:
            flagged.append(row)
    layers: Dict[str, Any] = {}
    for name in _REPORT_LAYERS:
        la, lb = (a.get("layers") or {}).get(name), (b.get("layers") or {}).get(name)
        if not la and not lb:
            continue
        sa = _bbox_size(la.get("bbox") if la else None)
        sb = _bbox_size(lb.get("bbox") if lb else None, rot)
        entry: Dict[str, Any] = {"a": {"count": la["count"] if la else 0, "sizeMm": sa}}
        entry["b"] = {"count": lb["count"] if lb else 0, "sizeMm": sb}
        changed = entry["a"]["count"] != entry["b"]["count"] or not _same_size(sa, sb)
        if not align and la and lb and la.get("bbox") and lb.get("bbox"):
            changed = changed or any(abs(u - v) > 0.01 for u, v in zip(la["bbox"], lb["bbox"]))
        if changed:
            entry["changed"] = True
        layers[name] = entry
    models_changed = sorted(a.get("models") or []) != sorted(b.get("models") or [])
    out: Dict[str, Any] = {
        "alignment": {
            "rotation": rot,
            "shiftMm": [_r(dx, 3), _r(dy, 3)],
            "matchedBy": "number" if by_number else "position",
        },
        "pads": {
            "a": len(ap),
            "b": len(bp),
            "matched": len(pairs),
            "onlyInA": [ap[i]["number"] or "(unnamed)" for i in only_a],
            "onlyInB": [bp[j]["number"] or "(unnamed)" for j in only_b],
            "maxOffsetMm": _r(max_offset, 3),
        },
        "flagged": flagged,
        "pairs": pair_rows,
        "layers": layers,
        "thresholdMm": threshold,
    }
    if renumbered:
        out["pads"]["renumbered"] = renumbered
    if models_changed:
        out["models"] = {"a": a.get("models") or [], "b": b.get("models") or []}
    out["same"] = (
        not flagged
        and not only_a
        and not only_b
        and not any(v.get("changed") for v in layers.values())
        and not models_changed
    )
    return out


def _bbox_size(bbox: Optional[List[float]], rot: float = 0.0) -> Optional[List[float]]:
    if not bbox:
        return None
    w, h = bbox[2] - bbox[0], bbox[3] - bbox[1]
    if int(round(rot / 90.0)) % 2:
        w, h = h, w
    return [_r(w, 2), _r(h, 2)]


def _same_size(a: Optional[List[float]], b: Optional[List[float]], tol: float = 0.05) -> bool:
    if a is None or b is None:
        return a is None and b is None
    return abs(a[0] - b[0]) <= tol and abs(a[1] - b[1]) <= tol


def change_summary(cmp: Dict[str, Any], limit: int = 8) -> List[str]:
    """Readable change lines of a same-frame comparison (library -> board reads "old -> new").

    Identical changes on several pads are grouped: "drill 0.2 -> 0.3 on 4 pads (1, 2, 3, 4)".
    """
    lines: List[str] = []
    pads = cmp["pads"]
    if pads["onlyInA"]:
        lines.append(f"pads added: {', '.join(pads['onlyInA'][:10])}")
    if pads["onlyInB"]:
        lines.append(f"pads removed: {', '.join(pads['onlyInB'][:10])}")
    grouped: Dict[str, List[str]] = {}
    for row in cmp["flagged"]:
        if row["offsetMm"] > SAME_POS_MM:
            grouped.setdefault(f"moved {row['offset'][0]}, {row['offset'][1]} mm", []).append(
                row["pad"]
            )
        for diff in row.get("differences") or []:
            grouped.setdefault(diff, []).append(row["pad"])
        if row.get("padB"):
            grouped.setdefault("renumbered", []).append(f"{row['padB']}->{row['pad']}")
    for text, refs in sorted(grouped.items(), key=lambda kv: -len(kv[1])):
        shown = ", ".join(refs[:6]) + (", ..." if len(refs) > 6 else "")
        noun = "pad" if len(refs) == 1 else f"{len(refs)} pads"
        lines.append(f"{text} on {noun} ({shown})")
    for name, entry in cmp["layers"].items():
        if entry.get("changed"):
            a, b = entry["a"], entry["b"]
            if a["count"] != b["count"]:
                lines.append(f"{name}: {b['count']} -> {a['count']} shapes")
            else:
                lines.append(f"{name}: outline {b['sizeMm']} -> {a['sizeMm']} mm")
    if cmp.get("models"):
        lines.append(f"3D model {cmp['models']['b']} -> {cmp['models']['a']}")
    return lines[:limit] + ([f"... {len(lines) - limit} more"] if len(lines) > limit else [])


# --------------------------------------------------------------------------- #
# Resolving footprint arguments
# --------------------------------------------------------------------------- #


def library_file(lib_id: str, project_dir: Optional[Path]) -> Path:
    """The ``.kicad_mod`` file of ``Lib:Name`` through the fp-lib-tables."""
    from commands.library import LibraryManager

    if ":" not in lib_id:
        raise FootprintSpecError(f"'{lib_id}' is not a Library:Name footprint id")
    nick, name = lib_id.split(":", 1)
    lib = LibraryManager(project_path=project_dir).get_library_path(nick)
    if not lib:
        raise FootprintSpecError(f"library '{nick}' is not in the fp-lib-table")
    path = Path(lib) / f"{name}.kicad_mod"
    if not path.is_file():
        raise FootprintSpecError(f"footprint '{name}' not found in library '{nick}' ({lib})")
    return path


def resolve_geometry(
    spec: Any,
    project_dir: Optional[Path],
    board_provider: Optional[Callable[[], Any]] = None,
) -> Tuple[Dict[str, Any], str]:
    """(geometry, label) for a footprint argument.

    ``spec``: ``Lib:Name``; a ``.kicad_mod`` path; ``board:REF`` or a bare reference (the
    loaded board's footprint, brought back to its library frame).
    """
    if not isinstance(spec, str) or not spec.strip():
        raise FootprintSpecError("footprint argument must be a non-empty string")
    spec = spec.strip()
    if spec.lower().endswith(".kicad_mod"):
        path = Path(spec).expanduser()
        if not path.is_absolute() and project_dir is not None:
            path = project_dir / path
        if not path.is_file():
            raise FootprintSpecError(f"{path} not found")
        return geometry_from_text(path.read_text(encoding="utf-8", errors="replace")), str(path)
    ref = None
    if spec.lower().startswith("board:"):
        ref = spec.split(":", 1)[1]
    elif ":" not in spec and not re.search(r"[\\/]", spec):
        ref = spec
    if ref is not None:
        board = board_provider() if board_provider else None
        if board is None:
            raise FootprintSpecError(f"'{spec}' names a board footprint but no board is loaded")
        fp = board.FindFootprintByReference(ref)
        if fp is None:
            raise FootprintSpecError(f"footprint {ref} not on the board")
        import pcbnew

        return geometry_from_pcbnew(fp, pcbnew), f"board:{ref}"
    path = library_file(spec, project_dir)
    return geometry_from_text(path.read_text(encoding="utf-8", errors="replace")), spec


def comparison_reply(
    cmp: Dict[str, Any], label_a: str, label_b: str, limit: Optional[int]
) -> Dict[str, Any]:
    """Summary-first reply of a comparison (flagged pads up to ``limit``; pairs on detail=full)."""
    pads = cmp["pads"]
    al = cmp["alignment"]
    flagged = cmp["flagged"]
    over = [r for r in flagged if r["offsetMm"] > cmp["thresholdMm"]]
    bits = [f"{pads['matched']} of {pads['a']}/{pads['b']} pads matched by {al['matchedBy']}"]
    if al["rotation"] or any(al["shiftMm"]):
        bits.append(f"b turned {al['rotation']:g} deg and shifted {al['shiftMm']} mm to fit")
    if over:
        bits.append(
            f"{len(over)} pad(s) off by more than {cmp['thresholdMm']} mm "
            f"(max {pads['maxOffsetMm']} mm: {', '.join(r['pad'] for r in over[:6])})"
        )
    other = [r for r in flagged if r.get("differences")]
    if other:
        bits.append(f"{len(other)} pad(s) differ in size/drill/shape")
    if pads["onlyInA"] or pads["onlyInB"]:
        bits.append(f"unmatched pads: a {pads['onlyInA'][:6]}, b {pads['onlyInB'][:6]}")
    changed_layers = [n for n, e in cmp["layers"].items() if e.get("changed")]
    if changed_layers:
        bits.append(f"graphics differ on {', '.join(changed_layers)}")
    verdict = "same" if cmp["same"] else "differs"
    out: Dict[str, Any] = {
        "success": True,
        "message": f"{label_b} vs {label_a}: {verdict}; " + "; ".join(bits),
        "a": label_a,
        "b": label_b,
        "same": cmp["same"],
        "alignment": al,
        "pads": pads,
        "flaggedCount": len(flagged),
        "flagged": flagged if limit is None else flagged[:limit],
        "layers": {k: v for k, v in cmp["layers"].items() if v.get("changed")},
    }
    if cmp.get("models"):
        out["models"] = cmp["models"]
    if limit is None:
        out["pairs"] = cmp["pairs"]
    return out


def compare_footprints(
    params: Dict[str, Any], board_provider: Optional[Callable[[], Any]] = None
) -> Dict[str, Any]:
    """Tool: compare footprint ``b`` against ``a`` pad by pad (see the module docstring)."""
    a_spec, b_spec = params.get("a"), params.get("b")
    if not a_spec or not b_spec:
        return {"success": False, "message": "a and b are required (Lib:Name, .kicad_mod or REF)"}
    project = params.get("projectPath")
    project_dir: Optional[Path] = None
    if project:
        p = Path(project).expanduser()
        project_dir = p if p.is_dir() else p.parent
    elif board_provider is not None:
        board = board_provider()
        try:
            name = board.GetFileName() if board is not None else ""
        except Exception:
            name = ""
        project_dir = Path(name).parent if name else None
    try:
        threshold = float(params.get("thresholdMm", DEFAULT_THRESHOLD_MM))
        geo_a, label_a = resolve_geometry(a_spec, project_dir, board_provider)
        geo_b, label_b = resolve_geometry(b_spec, project_dir, board_provider)
    except (FootprintSpecError, OSError, ValueError) as exc:
        return {"success": False, "message": str(exc), "errorDetails": type(exc).__name__}
    cmp = compare_geometry(
        geo_a, geo_b, align=params.get("align", True) is not False, threshold=threshold
    )
    return comparison_reply(cmp, label_a, label_b, resolve_limit(params))


# --------------------------------------------------------------------------- #
# Body-hugging courtyard (wishlist #21)
# --------------------------------------------------------------------------- #


def _pad_rect(p: Dict[str, Any]) -> Tuple[float, float, float, float]:
    if p.get("polygon"):
        xs = [p["x"] + q[0] for q in p["polygon"]]
        ys = [p["y"] + q[1] for q in p["polygon"]]
        return min(xs), min(ys), max(xs), max(ys)
    w, h = p.get("w", 0.0), p.get("h", 0.0)
    rot = p.get("rot", p.get("angle", 0.0)) or 0.0
    if rot % 180 == 0:
        hw, hh = w / 2, h / 2
    elif rot % 90 == 0:
        hw, hh = h / 2, w / 2
    else:
        hw = hh = math.hypot(w, h) / 2
    return p["x"] - hw, p["y"] - hh, p["x"] + hw, p["y"] + hh


def body_courtyard(
    body: Optional[List[float]],
    pads: Sequence[Dict[str, Any]],
    holes: Sequence[Tuple[float, float, float]] = (),
    margin: float = 0.25,
    gap: float = 1.0,
) -> Optional[List[Tuple[float, float]]]:
    """Courtyard outline: union of the body box, every pad (pad rows merged across gaps up to
    ``gap`` mm) and holes, grown by ``margin``; rectilinear corners. None without shapely or
    when the parts do not join into one outline."""
    try:
        from shapely.geometry import box as sbox
        from shapely.ops import unary_union
    except ImportError:
        return None
    shapes = [sbox(*_pad_rect(p)) for p in pads]
    shapes += [sbox(x - d / 2, y - d / 2, x + d / 2, y + d / 2) for x, y, d in holes]
    if body:
        shapes.append(sbox(*body))
    if not shapes:
        return None
    joined = unary_union(shapes)
    mitre = {"join_style": 2, "cap_style": 3}
    closing = gap / 2
    for _ in range(4):
        merged = joined.buffer(closing, **mitre).buffer(-closing, **mitre)
        if merged.geom_type == "Polygon":
            joined = merged
            break
        closing *= 2
    else:
        return None
    grown = joined.buffer(margin, **mitre)
    if grown.geom_type != "Polygon":
        return None
    outline = grown.simplify(0.005)
    pts = list(outline.exterior.coords)[:-1]
    return [(round(x, 3), round(y, 3)) for x, y in pts]


def polygon_area(pts: Sequence[Tuple[float, float]]) -> float:
    a = 0.0
    for i in range(len(pts)):
        x1, y1 = pts[i]
        x2, y2 = pts[(i + 1) % len(pts)]
        a += x1 * y2 - x2 * y1
    return abs(a) / 2.0
