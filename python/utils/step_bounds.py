"""Dependency-free geometry bounds of a STEP model (MCP_ISSUES #53).

The bounding box of a model is read from the STEP text itself, without OCCT:

* every ``VERTEX_POINT`` of the B-rep (the ends of every edge), and
* every circular edge sampled along the arc it spans (a round pin or a full
  cylinder has a single seam vertex, so its vertices alone would under-state it).

Raw ``CARTESIAN_POINT`` s are *not* used: they also hold axis placements, B-spline
control points and (in assemblies) placement origins, which lie far outside the
part (one EasyEDA switch model has a "point" 400 m away).

Assemblies (``NEXT_ASSEMBLY_USAGE_OCCURRENCE`` with item transforms) are read
without their placements and flagged ``approximate``; every EasyEDA model is a
single part, so this matters only for third-party models.

Coordinates: STEP model space in mm (length units converted). The KiCad model
transform is applied by :func:`to_footprint_space`, exactly as KiCad's 3D viewer
does: ``p' = offset + Rz(-rz) Ry(-ry) Rx(-rx) (scale * p)`` in a footprint frame
with x right, **y up** and z up (the board's -y is the model's +y).
"""

from __future__ import annotations

import gzip
import math
import os
import re
import threading
from collections import OrderedDict
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

Point = Tuple[float, float, float]

_NAME = r"'(?:[^']|'')*'"
_NUM = r"[-+]?(?:\d+\.?\d*|\.\d+)(?:[Ee][-+]?\d+)?"
_CART = re.compile(r"#(\d+)\s*=\s*CARTESIAN_POINT\s*\(\s*" + _NAME + r"\s*,\s*\(([^)]*)\)")
_DIR = re.compile(r"#(\d+)\s*=\s*DIRECTION\s*\(\s*" + _NAME + r"\s*,\s*\(([^)]*)\)")
_VERTEX = re.compile(r"#(\d+)\s*=\s*VERTEX_POINT\s*\(\s*" + _NAME + r"\s*,\s*#(\d+)")
_EDGE = re.compile(
    r"=\s*EDGE_CURVE\s*\(\s*" + _NAME + r"\s*,\s*#(\d+)\s*,\s*#(\d+)\s*,\s*#(\d+)\s*,\s*\.(T|F)\."
)
_AXIS = re.compile(
    r"#(\d+)\s*=\s*AXIS2_PLACEMENT_3D\s*\(\s*" + _NAME + r"\s*,\s*#(\d+)\s*,\s*(#\d+|\$)\s*,"
    r"\s*(#\d+|\$)"
)
_CIRCLE = re.compile(
    r"#(\d+)\s*=\s*CIRCLE\s*\(\s*" + _NAME + r"\s*,\s*#(\d+)\s*,\s*(" + _NUM + r")"
)
_INCH = re.compile(r"CONVERSION_BASED_UNIT\s*\(\s*'INCH'", re.I)
_SI_LEN = re.compile(r"SI_UNIT\s*\(\s*(\.\w+\.|\$)\s*,\s*\.METRE\.\s*\)")
_SI_PREFIX = {".MILLI.": 1.0, "$": 1000.0, ".CENTI.": 10.0, ".MICRO.": 0.001, ".DECI.": 100.0}

#: Points sampled per circle (an under-estimate of at most r * (1 - cos(180/N))).
CIRCLE_SAMPLES = 16

_CACHE_SIZE = 64
_cache: "OrderedDict[Tuple[str, float, int], Dict[str, Any]]" = OrderedDict()
_lock = threading.Lock()


class StepError(ValueError):
    """The file is not a STEP model this reader can bound."""


def _floats(raw: str) -> Tuple[float, ...]:
    return tuple(float(v) for v in raw.replace(" ", "").split(",") if v)


def _unit_scale(text: str) -> float:
    if _INCH.search(text):
        return 25.4
    m = _SI_LEN.search(text)
    if m:
        return _SI_PREFIX.get(m.group(1), 1.0)
    return 1.0


def _read_text(path: str) -> str:
    with open(path, "rb") as fh:
        blob = fh.read()
    if blob[:2] == b"\x1f\x8b":  # .stpz (gzip-compressed STEP)
        blob = gzip.decompress(blob)
    if not blob.lstrip().startswith(b"ISO-10303"):
        raise StepError(f"not a STEP file: {os.path.basename(path)}")
    return blob.decode("latin-1")


def parse_step(text: str) -> Dict[str, Any]:
    """``{points, vertices, circles, unitScale, assembly}`` of a STEP text (mm)."""
    scale = _unit_scale(text)
    cart: Dict[int, Tuple[float, ...]] = {}
    for m in _CART.finditer(text):
        try:
            cart[int(m.group(1))] = _floats(m.group(2))
        except ValueError:
            continue
    points: List[Point] = []
    vertex_at: Dict[int, Tuple[float, ...]] = {}
    for m in _VERTEX.finditer(text):
        p = cart.get(int(m.group(2)))
        if p and len(p) >= 3:
            vertex_at[int(m.group(1))] = p
            points.append((p[0] * scale, p[1] * scale, p[2] * scale))
    vertices = len(points)
    circles = 0
    if "CIRCLE" in text:
        dirs: Dict[int, Tuple[float, ...]] = {}
        for m in _DIR.finditer(text):
            try:
                dirs[int(m.group(1))] = _floats(m.group(2))
            except ValueError:
                continue
        axes: Dict[int, Tuple[Any, ...]] = {}
        for m in _AXIS.finditer(text):
            axes[int(m.group(1))] = (int(m.group(2)), m.group(3), m.group(4))
        circle_def: Dict[int, Tuple[Any, ...]] = {}
        for m in _CIRCLE.finditer(text):
            ax = axes.get(int(m.group(2)))
            if ax is None:
                continue
            centre = cart.get(ax[0])
            if not centre or len(centre) < 3:
                continue
            n = dirs.get(int(ax[1][1:])) if ax[1] != "$" else None
            u = dirs.get(int(ax[2][1:])) if ax[2] != "$" else None
            circle_def[int(m.group(1))] = (centre, n, u, float(m.group(3)))
        # Only the part of a circle an edge uses: an arc's full circle may bulge far
        # outside the solid (a large fillet radius).
        for m in _EDGE.finditer(text):
            c = circle_def.get(int(m.group(3)))
            if c is None:
                continue
            a, b = vertex_at.get(int(m.group(1))), vertex_at.get(int(m.group(2)))
            if a is None or b is None:
                continue
            ring = _arc_points(c[0], c[1], c[2], c[3], a, b, m.group(4) == "T")
            points.extend((x * scale, y * scale, z * scale) for x, y, z in ring)
            circles += 1
    return {
        "points": points,
        "vertices": vertices,
        "circles": circles,
        "unitScale": scale,
        "assembly": "NEXT_ASSEMBLY_USAGE_OCCURRENCE" in text
        and "ITEM_DEFINED_TRANSFORMATION" in text,
    }


def _norm(v: Sequence[float]) -> Tuple[float, float, float]:
    length = math.sqrt(sum(c * c for c in v[:3])) or 1.0
    return (v[0] / length, v[1] / length, v[2] / length)


def _cross(a: Sequence[float], b: Sequence[float]) -> Tuple[float, float, float]:
    return (a[1] * b[2] - a[2] * b[1], a[2] * b[0] - a[0] * b[2], a[0] * b[1] - a[1] * b[0])


def _arc_points(
    centre: Sequence[float],
    normal: Optional[Sequence[float]],
    ref: Optional[Sequence[float]],
    radius: float,
    start: Sequence[float],
    end: Sequence[float],
    same_sense: bool,
) -> List[Point]:
    """Points along the arc of a circle an EDGE_CURVE runs over, from *start* to *end*
    (the whole circle when they coincide); counter-clockwise about the normal when
    *same_sense*."""
    n = _norm(normal if normal and len(normal) >= 3 else (0.0, 0.0, 1.0))
    if ref and len(ref) >= 3:
        # Make the reference direction orthogonal to the normal.
        d = sum(ref[i] * n[i] for i in range(3))
        u = _norm([ref[i] - d * n[i] for i in range(3)])
    else:
        helper = (1.0, 0.0, 0.0) if abs(n[0]) < 0.9 else (0.0, 1.0, 0.0)
        u = _norm(_cross(n, helper))
    v = _cross(n, u)

    def angle(p: Sequence[float]) -> float:
        d = [p[i] - centre[i] for i in range(3)]
        return math.atan2(sum(d[i] * v[i] for i in range(3)), sum(d[i] * u[i] for i in range(3)))

    a0, a1 = angle(start), angle(end)
    if not same_sense:
        a0, a1 = a1, a0
    sweep = (a1 - a0) % (2 * math.pi)
    if sweep < 1e-9 or math.dist(start[:3], end[:3]) < 1e-9:
        sweep = 2 * math.pi
    steps = max(1, int(math.ceil(CIRCLE_SAMPLES * sweep / (2 * math.pi))))
    out = []
    for k in range(1, steps):
        t = a0 + sweep * k / steps
        c, s = math.cos(t) * radius, math.sin(t) * radius
        out.append(tuple(centre[i] + c * u[i] + s * v[i] for i in range(3)))
    return out  # type: ignore[return-value]


def load_step(path: str) -> Dict[str, Any]:
    """:func:`parse_step` of a file, cached by (path, mtime, size)."""
    st = os.stat(path)
    key = (os.path.abspath(path), st.st_mtime, st.st_size)
    with _lock:
        hit = _cache.get(key)
        if hit is not None:
            _cache.move_to_end(key)
            return hit
    geo = parse_step(_read_text(path))
    if not geo["points"]:
        raise StepError(f"no B-rep vertices in {os.path.basename(path)}")
    with _lock:
        _cache[key] = geo
        while len(_cache) > _CACHE_SIZE:
            _cache.popitem(last=False)
    return geo


def bounds(points: Iterable[Point]) -> Tuple[float, float, float, float, float, float]:
    """(x0, y0, z0, x1, y1, z1)."""
    pts = list(points)
    if not pts:
        raise StepError("no points")
    return (
        min(p[0] for p in pts),
        min(p[1] for p in pts),
        min(p[2] for p in pts),
        max(p[0] for p in pts),
        max(p[1] for p in pts),
        max(p[2] for p in pts),
    )


def _rot_matrix(rotate: Sequence[float]) -> List[List[float]]:
    """KiCad's Rz(-rz) . Ry(-ry) . Rx(-rx) (degrees)."""
    ax, ay, az = (math.radians(-float(a)) for a in rotate[:3])

    def snap(v: float) -> float:
        return 0.0 if abs(v) < 1e-12 else v

    cx, sx = snap(math.cos(ax)), snap(math.sin(ax))
    cy, sy = snap(math.cos(ay)), snap(math.sin(ay))
    cz, sz = snap(math.cos(az)), snap(math.sin(az))
    rx = [[1, 0, 0], [0, cx, -sx], [0, sx, cx]]
    ry = [[cy, 0, sy], [0, 1, 0], [-sy, 0, cy]]
    rz = [[cz, -sz, 0], [sz, cz, 0], [0, 0, 1]]

    def mul(a: List[List[float]], b: List[List[float]]) -> List[List[float]]:
        return [[sum(a[i][k] * b[k][j] for k in range(3)) for j in range(3)] for i in range(3)]

    return mul(rz, mul(ry, rx))


def to_footprint_space(
    points: Sequence[Point],
    offset: Sequence[float] = (0.0, 0.0, 0.0),
    rotate: Sequence[float] = (0.0, 0.0, 0.0),
    scale: Sequence[float] = (1.0, 1.0, 1.0),
) -> List[Point]:
    """Model points -> footprint frame (x right, y up, z up; mm), as KiCad renders them."""
    m = _rot_matrix(rotate)
    sx, sy, sz = (float(s) for s in scale[:3])
    ox, oy, oz = (float(o) for o in offset[:3])
    out = []
    for x, y, z in points:
        x, y, z = x * sx, y * sy, z * sz
        out.append(
            (
                ox + m[0][0] * x + m[0][1] * y + m[0][2] * z,
                oy + m[1][0] * x + m[1][1] * y + m[1][2] * z,
                oz + m[2][0] * x + m[2][1] * y + m[2][2] * z,
            )
        )
    return out


# --------------------------------------------------------------------------- #
# Seating
# --------------------------------------------------------------------------- #

#: Extra radius around a hole inside which model geometry counts as a pin or peg.
HOLE_MARGIN_MM = 0.25


def _in_hole(x: float, y: float, hole: Dict[str, float]) -> bool:
    """Is (x, y) (footprint frame, y up) inside *hole* (a stadium: centre, half
    length along its angle, radius)?"""
    dx, dy = x - hole["x"], y - hole["y"]
    t = math.radians(hole.get("angle", 0.0))
    along = dx * math.cos(t) + dy * math.sin(t)
    across = -dx * math.sin(t) + dy * math.cos(t)
    half = hole.get("half", 0.0)
    along = max(0.0, abs(along) - half)
    return math.hypot(along, across) <= hole["r"] + HOLE_MARGIN_MM


def holes_of(pads: Sequence[Dict[str, Any]]) -> List[Dict[str, float]]:
    """Drilled pads (``utils.board_footprints`` pads with ``drill``) as stadiums in
    the footprint frame with y up."""
    out = []
    for p in pads:
        if p.get("type") not in ("thru_hole", "np_thru_hole"):
            continue
        d = p.get("drill") or ()
        if not d:
            continue
        w = float(d[0])
        h = float(d[1]) if len(d) > 1 else w
        # Pad angle: KiCad's pad (at x y angle) is counter-clockwise on screen
        # (y down), which is counter-clockwise in the y-up frame too after the flip.
        angle = float(p.get("angle", 0.0))
        if h > w:
            angle += 90.0
            w, h = h, w
        out.append(
            {
                "x": float(p["x"]),
                "y": -float(p["y"]),
                "r": h / 2.0,
                "half": (w - h) / 2.0,
                "angle": angle,
            }
        )
    return out


def pad_rects(pads: Sequence[Dict[str, Any]], margin: float = 0.1) -> List[Dict[str, float]]:
    """SMD pads (``utils.board_footprints`` pads with ``size``) as rotated rectangles in
    the footprint frame with y up, grown by *margin*."""
    out = []
    for p in pads:
        if p.get("type") != "smd" or not p.get("size"):
            continue
        w, h = (float(v) for v in p["size"][:2])
        out.append(
            {
                "x": float(p["x"]),
                "y": -float(p["y"]),
                "hw": w / 2.0 + margin,
                "hh": h / 2.0 + margin,
                "angle": float(p.get("angle", 0.0)),
            }
        )
    return out


def _on_pad(x: float, y: float, rect: Dict[str, float]) -> bool:
    dx, dy = x - rect["x"], y - rect["y"]
    t = math.radians(rect.get("angle", 0.0))
    along = dx * math.cos(t) + dy * math.sin(t)
    across = -dx * math.sin(t) + dy * math.cos(t)
    return abs(along) <= rect["hw"] and abs(across) <= rect["hh"]


def seat_height(
    points: Sequence[Point],
    holes: Sequence[Dict[str, float]],
    pads: Sequence[Dict[str, float]] = (),
) -> Dict[str, Any]:
    """Where a model (footprint frame) meets the board. ``{seat, by, minZ, maxZ,
    pinsBelow, bodyBelow}``; raise the model by ``-seat`` to put it on the board top.

    * ``by: "pads"``: the lowest model point over an SMD pad (*pads*, from
      :func:`pad_rects`): the terminals rest on their pads. A round jack barrel or a
      housing that overhangs the board edge may hang lower (``bodyBelow``).
    * ``by: "body"``: without SMD pads under the model, the lowest point that is not
      a pin or peg standing in a hole (*holes*, from :func:`holes_of`).
    * ``by: "all"``: everything stands in holes; the lowest point.

    Pins and pegs in holes go below the board (``pinsBelow``).
    """
    zs = [p[2] for p in points]
    body = [p for p in points if not any(_in_hole(p[0], p[1], h) for h in holes)]
    on_pads = [p[2] for p in body if any(_on_pad(p[0], p[1], r) for r in pads)]
    body_min = min((p[2] for p in body), default=None)
    if on_pads:
        seat, by = min(on_pads), "pads"
    elif body_min is not None:
        seat, by = body_min, "body"
    else:
        seat, by = min(zs), "all"
    return {
        "seat": seat,
        "by": by,
        "minZ": min(zs),
        "maxZ": max(zs),
        "pinsBelow": round(max(0.0, seat - min(zs)), 4) if holes else 0.0,
        "bodyBelow": round(max(0.0, seat - body_min), 4) if body_min is not None else 0.0,
    }
