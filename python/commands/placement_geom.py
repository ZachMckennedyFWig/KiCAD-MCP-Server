"""Pure placement geometry (mm) for the placement tools.

Nothing here touches pcbnew: the board is read into plain data first
(``placement_board.py``), so every algorithm below is testable with the stubbed
pcbnew and runs on ordinary Python numbers.

* ``Shape`` / ``SpatialIndex``      -- courtyards as polygons with a bbox fast path
* ``spiral_offsets``                -- grid offsets ordered by distance (nearest first)
* ``nearest_free_rect``             -- free-space query (W x H clear of courtyards)
* support inference / audit         -- which passive serves which IC pin, and how far it is
* ``infer_facing``                  -- which way a connector's mouth / actuator faces
* interval helpers + ``free_spans`` -- panel tab finder along a seam
* ``copper_groups``                 -- which tracks/vias travel with a footprint group
"""

import math
import re
from functools import lru_cache
from typing import Any, Dict, Iterable, Iterator, List, Optional, Sequence, Tuple

from utils import poly2d as g

Point = Tuple[float, float]
BBox = Tuple[float, float, float, float]
Interval = Tuple[float, float]

TOL = 1e-4

# --------------------------------------------------------------------------- #
# Shapes
# --------------------------------------------------------------------------- #


def _is_axis_rect(poly: Sequence[Point]) -> bool:
    if len(poly) != 4:
        return False
    xs = {round(p[0], 6) for p in poly}
    ys = {round(p[1], 6) for p in poly}
    return len(xs) == 2 and len(ys) == 2


class Shape:
    """One or more polygons (a courtyard) with a cached bbox."""

    __slots__ = ("polys", "bbox", "is_rect")

    def __init__(self, polys: Sequence[Sequence[Point]]):
        self.polys = [list(p) for p in polys if len(p) >= 3]
        pts = [p for poly in self.polys for p in poly]
        self.bbox: BBox = g.bbox(pts) if pts else (0.0, 0.0, 0.0, 0.0)
        self.is_rect = len(self.polys) == 1 and _is_axis_rect(self.polys[0])

    @classmethod
    def rect(cls, x0: float, y0: float, x1: float, y1: float) -> "Shape":
        return cls([g.rect_polygon(x0, y0, x1, y1)])

    def translated(self, dx: float, dy: float) -> "Shape":
        return Shape([[(x + dx, y + dy) for x, y in poly] for poly in self.polys])

    def rotated(self, degrees: float, origin: Point = (0.0, 0.0)) -> "Shape":
        if not degrees:
            return Shape(self.polys)
        return Shape([[g.rotate(p, degrees, origin) for p in poly] for poly in self.polys])

    @property
    def area(self) -> float:
        return sum(g.area(p) for p in self.polys)

    def overlaps(self, other: "Shape", margin: float = 0.0) -> bool:
        """Interiors overlap (margin <= 0; touching is fine) or come closer than ``margin``."""
        a, b = self.bbox, other.bbox
        m = max(margin, 0.0)
        if a[0] >= b[2] + m - TOL or b[0] >= a[2] + m - TOL:
            return False
        if a[1] >= b[3] + m - TOL or b[1] >= a[3] + m - TOL:
            return False
        if self.is_rect and other.is_rect:
            return True
        if self.is_rect or other.is_rect:
            rect, poly_shape = (self, other) if self.is_rect else (other, self)
            r = rect.bbox
            if margin > 0:
                r = (r[0] - margin, r[1] - margin, r[2] + margin, r[3] + margin)
            return any(rect_meets_polygon(r, q, margin <= 0) for q in poly_shape.polys)
        for p in self.polys:
            for q in other.polys:
                if margin > 0:
                    if g.polygons_intersect(p, q, margin - TOL):
                        return True
                elif g.polygons_overlap_strictly(p, q):
                    return True
        return False

    def inside(self, area: Sequence[Sequence[Point]]) -> bool:
        """Every polygon lies inside one of the ``area`` polygons."""
        return all(any(_poly_inside(p, a) for a in area) for p in self.polys)


_AREA_CACHE: Dict[int, Tuple[BBox, bool]] = {}


def _area_info(area: Sequence[Point]) -> Tuple[BBox, bool]:
    key = id(area)
    hit = _AREA_CACHE.get(key)
    if hit is None or len(_AREA_CACHE) > 256:
        if len(_AREA_CACHE) > 256:
            _AREA_CACHE.clear()
        hit = (g.bbox(area), _is_axis_rect(area))
        _AREA_CACHE[key] = hit
    return hit


def _poly_inside(p: Sequence[Point], area: Sequence[Point]) -> bool:
    abox, arect = _area_info(area)
    pb = g.bbox(p)
    if (
        pb[0] < abox[0] - TOL
        or pb[1] < abox[1] - TOL
        or pb[2] > abox[2] + TOL
        or pb[3] > abox[3] + TOL
    ):
        return False
    if arect:
        return True
    return g.polygon_inside(p, area)


def _seg_meets_rect(a: Point, b: Point, r: BBox, strict: bool) -> bool:
    """Liang-Barsky: does segment ab pass through the rectangle (its interior if strict)?"""
    t0, t1 = 0.0, 1.0
    dx, dy = b[0] - a[0], b[1] - a[1]
    e = TOL if strict else -TOL
    for p, q in ((-dx, a[0] - (r[0] + e)), (dx, (r[2] - e) - a[0]),
                 (-dy, a[1] - (r[1] + e)), (dy, (r[3] - e) - a[1])):  # fmt: skip
        if abs(p) < 1e-12:
            if q < 0:
                return False
            continue
        t = q / p
        if p < 0:
            if t > t1:
                return False
            t0 = max(t0, t)
        else:
            if t < t0:
                return False
            t1 = min(t1, t)
    return t1 - t0 > (1e-9 if strict else -1e-12)


def rect_meets_polygon(r: BBox, poly: Sequence[Point], strict: bool = True) -> bool:
    """Rectangle vs simple polygon: interiors overlap (strict) or they touch."""
    n = len(poly)
    for k in range(n):
        if _seg_meets_rect(poly[k], poly[(k + 1) % n], r, strict):
            return True
    c = ((r[0] + r[2]) / 2, (r[1] + r[3]) / 2)
    return g.point_in_polygon(c, poly)


class SpatialIndex:
    """Uniform-grid index of shapes keyed by an id (a reference)."""

    def __init__(self, cell: float = 5.0):
        self.cell = cell
        self.cells: Dict[Tuple[int, int], set] = {}
        self.shapes: Dict[Any, Shape] = {}

    def _keys(self, box: BBox) -> Iterable[Tuple[int, int]]:
        c = self.cell
        for i in range(int(math.floor(box[0] / c)), int(math.floor(box[2] / c)) + 1):
            for j in range(int(math.floor(box[1] / c)), int(math.floor(box[3] / c)) + 1):
                yield i, j

    def add(self, key: Any, shape: Shape) -> None:
        self.remove(key)
        self.shapes[key] = shape
        for k in self._keys(shape.bbox):
            self.cells.setdefault(k, set()).add(key)

    def remove(self, key: Any) -> None:
        shape = self.shapes.pop(key, None)
        if shape is None:
            return
        for k in self._keys(shape.bbox):
            bucket = self.cells.get(k)
            if bucket:
                bucket.discard(key)

    def query(self, box: BBox, margin: float = 0.0) -> set:
        box = (box[0] - margin, box[1] - margin, box[2] + margin, box[3] + margin)
        out: set = set()
        for k in self._keys(box):
            out |= self.cells.get(k, set())
        return out

    def any_hit(self, shape: Shape, margin: float = 0.0, ignore: Iterable[Any] = ()) -> bool:
        ignore = set(ignore)
        return any(
            key not in ignore and shape.overlaps(self.shapes[key], margin)
            for key in self.query(shape.bbox, margin)
        )

    def hits(self, shape: Shape, margin: float = 0.0, ignore: Iterable[Any] = ()) -> List[Any]:
        ignore = set(ignore)
        return sorted(
            (
                key
                for key in self.query(shape.bbox, margin)
                if key not in ignore and shape.overlaps(self.shapes[key], margin)
            ),
            key=str,
        )


# --------------------------------------------------------------------------- #
# Spiral search
# --------------------------------------------------------------------------- #


def spiral_iter(step: float, max_radius: float) -> Iterator[Point]:
    """Grid offsets within ``max_radius``, nearest first (ties broken by angle).

    Generated lazily in rings one grid step wide, so a search that succeeds early
    never pays for the whole disc."""
    step = max(float(step), 0.01)
    nb = int(math.ceil(max_radius / step))
    r2max = (max_radius / step) ** 2 + 1e-9
    for b in range(nb + 1):
        lo2, hi2 = b * b, (b + 1) * (b + 1)
        ring = []
        for i in range(-(b + 1), b + 2):
            rem_lo, rem_hi = lo2 - i * i, hi2 - i * i
            if rem_hi <= 0:
                continue
            jmin = 0 if rem_lo <= 0 else math.isqrt(rem_lo - 1) + 1
            jmax = math.isqrt(rem_hi - 1)
            for j in range(jmin, jmax + 1):
                for jj in (j, -j) if j else (0,):
                    d2 = i * i + jj * jj
                    if d2 <= r2max:
                        ring.append((d2, math.atan2(jj, i), i, jj))
        ring.sort()
        for _, _, i, j in ring:
            yield (i * step, j * step)


@lru_cache(maxsize=16)
def spiral_offsets(step: float, max_radius: float) -> Tuple[Point, ...]:
    """``spiral_iter`` as a cached tuple, for small radii searched many times."""
    return tuple(spiral_iter(step, max_radius))


def snap(v: float, grid: float) -> float:
    return round(round(v / grid) * grid, 6) if grid > 0 else v


def in_area(shape: Shape, area: Optional[Sequence[Sequence[Point]]]) -> bool:
    return True if not area else shape.inside(area)


def _slice_intervals(poly: Sequence[Point], y: float) -> List[Interval]:
    """Inside intervals of a polygon on the horizontal line ``y`` (even-odd)."""
    xs = []
    n = len(poly)
    for k in range(n):
        (x1, y1), (x2, y2) = poly[k], poly[(k + 1) % n]
        if (y1 > y) != (y2 > y):
            xs.append(x1 + (y - y1) * (x2 - x1) / (y2 - y1))
    xs.sort()
    return [(xs[i], xs[i + 1]) for i in range(0, len(xs) - 1, 2)]


def _area_rows(
    area: Sequence[Sequence[Point]], y0: float, y1: float, half_w: float
) -> List[Interval]:
    """Centre x-ranges where a [x-half_w, x+half_w] x [y0, y1] rectangle lies inside one
    of the ``area`` polygons: the inside intervals at the band's ends and at every
    vertex level within it, intersected, then shrunk by half the width."""
    out: List[Interval] = []
    for poly in area:
        levels = {y0 + TOL, y1 - TOL}
        for _, vy in poly:
            if y0 < vy < y1:
                levels.add(vy - TOL)
                levels.add(vy + TOL)
        cur: Optional[List[Interval]] = None
        for y in sorted(levels):
            sl = _slice_intervals(poly, y)
            cur = sl if cur is None else intersect_intervals(cur, sl)
            if not cur:
                break
        for a, b in cur or []:
            if b - a >= 2 * half_w - TOL:
                out.append((a + half_w, b - half_w))
    return merge_intervals(out)


def nearest_free_rect(
    width: float,
    height: float,
    near: Point,
    index: SpatialIndex,
    area: Optional[Sequence[Sequence[Point]]],
    clearance: float = 0.0,
    step: float = 0.25,
    max_radius: float = 50.0,
    allow_rotate: bool = True,
    count: int = 1,
) -> List[Dict[str, Any]]:
    """Centres of W x H rectangles clear of every indexed shape by ``clearance``,
    inside ``area`` (polygons; ``None`` = anywhere), nearest to ``near`` first.

    The centres that are free form a raster (one byte per grid cell; obstacles are
    blocked by their bbox grown by the clearance and half the rectangle, the area by
    exact slice intervals); the nearest free cell is then found row by row with
    ``bytes.find``. With ``count`` > 1 the later results do not overlap the earlier ones.
    """
    step = max(float(step), 0.01)
    sizes = [(width, height, False)]
    if allow_rotate and abs(width - height) > TOL:
        sizes.append((height, width, True))
    found: List[Dict[str, Any]] = []
    extra = SpatialIndex()
    for _ in range(max(1, count)):
        best = None
        for w, h, rotated in sizes:
            hit = _nearest_cell(w, h, near, index, extra, area, clearance, step, max_radius)
            if hit and (best is None or hit[0] < best[0]):
                best = (hit[0], hit[1], hit[2], w, h, rotated)
        if best is None:
            break
        d, cx, cy, w, h, rotated = best
        rect = Shape.rect(cx - w / 2, cy - h / 2, cx + w / 2, cy + h / 2)
        extra.add(len(found), rect)
        found.append(
            {
                "x": round(cx, 4),
                "y": round(cy, 4),
                "rotated": rotated,
                "bbox": [round(v, 4) for v in rect.bbox],
                "distanceMm": round(d, 3),
            }
        )
    return found


def _nearest_cell(w, h, near, index, extra, area, clearance, step, max_radius):
    hw, hh = w / 2.0, h / 2.0
    bx0, by0 = near[0] - max_radius, near[1] - max_radius
    bx1, by1 = near[0] + max_radius, near[1] + max_radius
    if area:
        ab = g.bbox([p for poly in area for p in poly])
        bx0, by0 = max(bx0, ab[0] + hw), max(by0, ab[1] + hh)
        bx1, by1 = min(bx1, ab[2] - hw), min(by1, ab[3] - hh)
    if bx1 < bx0 - TOL or by1 < by0 - TOL:
        return None
    gx0 = math.ceil((bx0 - TOL) / step) * step
    gy0 = math.ceil((by0 - TOL) / step) * step
    nx = int(math.floor((bx1 - gx0 + TOL) / step)) + 1
    ny = int(math.floor((by1 - gy0 + TOL) / step)) + 1
    if nx <= 0 or ny <= 0:
        return None
    rows = [bytearray(nx) for _ in range(ny)]

    def block(x_lo: float, x_hi: float, y_lo: float, y_hi: float) -> None:
        """Block the centres strictly inside (x_lo, x_hi) x (y_lo, y_hi)."""
        i0 = max(0, int(math.floor((x_lo - gx0) / step + TOL)) + 1)
        i1 = min(nx - 1, int(math.ceil((x_hi - gx0) / step - TOL)) - 1)
        j0 = max(0, int(math.floor((y_lo - gy0) / step + TOL)) + 1)
        j1 = min(ny - 1, int(math.ceil((y_hi - gy0) / step - TOL)) - 1)
        if i1 < i0 or j1 < j0:
            return
        fill = b"\x01" * (i1 - i0 + 1)
        for j in range(j0, j1 + 1):
            rows[j][i0 : i1 + 1] = fill

    region = (gx0 - hw - clearance, gy0 - hh - clearance,
              gx0 + nx * step + hw + clearance, gy0 + ny * step + hh + clearance)  # fmt: skip
    for idx in (index, extra):
        for key in idx.query(region):
            b = idx.shapes[key].bbox
            block(b[0] - clearance - hw, b[2] + clearance + hw,
                  b[1] - clearance - hh, b[3] + clearance + hh)  # fmt: skip
    if area:
        for j in range(ny):
            cy = gy0 + j * step
            allowed = _area_rows(area, cy - hh, cy + hh, hw)
            row = rows[j]
            prev = 0
            for a, b in allowed:
                ia = max(0, int(math.ceil((a - gx0) / step - TOL)))
                ib = min(nx - 1, int(math.floor((b - gx0) / step + TOL)))
                if ia > prev:
                    row[prev:ia] = b"\x01" * (ia - prev)
                prev = max(prev, ib + 1)
            if prev < nx:
                row[prev:nx] = b"\x01" * (nx - prev)
    ci = (near[0] - gx0) / step
    cj = (near[1] - gy0) / step
    best = None
    for j in range(ny):
        dy = (j - cj) * step
        if best is not None and abs(dy) >= best[0]:
            continue
        row = rows[j]
        start = min(max(int(round(ci)), 0), nx - 1)
        cands = []
        k = row.find(0, start)
        if k >= 0:
            cands.append(k)
        k = row.rfind(0, 0, start)
        if k >= 0:
            cands.append(k)
        for i in cands:
            d = math.hypot((i - ci) * step, dy)
            if d <= max_radius + TOL and (best is None or d < best[0]):
                best = (d, gx0 + i * step, gy0 + j * step)
    return best


# --------------------------------------------------------------------------- #
# Nets and parts
# --------------------------------------------------------------------------- #

_GROUND_RE = re.compile(r"(^|[^A-Z])(A|D|P|S|HP_|CHASSIS)?GND([^A-Z]|$)|^VSS[A-Z]?$|^0V$")
_POWER_RE = re.compile(
    r"^[+-]\d|^[+-]?V(CC|DD|BAT|BUS|IN|SYS|IO|REF|EE|PP|LED|MOT|OUT)|^\+|"
    r"^(SYS|VBAT|PWR)|\d+V\d*($|_)|^V\d"
)
_PREFIX_RE = re.compile(r"^([A-Za-z_#]+)")
MECH_PAD_NAMES = {"", "SH", "MP", "EP", "PAD", "MH", "SHIELD", "S1", "S2", "S3", "S4"}
DEFAULT_IC_PREFIXES = ("U", "IC")
NON_IC_PREFIXES = {
    "J", "P", "CN", "X", "SW", "S", "H", "MH", "TP", "K", "BT", "LS", "MK", "RV", "Y",
    "D", "LED", "Q", "F", "FB", "L", "R", "C", "JP", "DS", "NT", "M", "FID",
}  # fmt: skip
DEFAULT_SUPPORT_PREFIXES = ("C", "R", "L", "FB")


def net_leaf(net: str) -> str:
    return (net or "").rsplit("/", 1)[-1].upper()


def is_ground(net: str, extra: Iterable[str] = ()) -> bool:
    if not net:
        return False
    if net in set(extra):
        return True
    return bool(_GROUND_RE.search(net_leaf(net)))


def is_power(net: str) -> bool:
    return bool(net) and not is_ground(net) and bool(_POWER_RE.search(net_leaf(net)))


def ref_prefix(ref: str) -> str:
    m = _PREFIX_RE.match(ref or "")
    return m.group(1).upper() if m else ""


def is_connected_net(net: str) -> bool:
    return bool(net) and not net.lower().startswith(("unconnected-", "net-(unconnected"))


def is_ic(part: Dict[str, Any], ic_prefixes: Sequence[str] = DEFAULT_IC_PREFIXES) -> bool:
    prefix = ref_prefix(part["ref"])
    if prefix in {p.upper() for p in ic_prefixes}:
        return True
    return part.get("padCount", len(part.get("pads", []))) >= 8 and prefix not in NON_IC_PREFIXES


def sheet_key(part: Optional[Dict[str, Any]]) -> str:
    """The schematic sheet instance of a part: its hierarchical sheet path when the board
    carries one (two instances of one sheet file differ), else its sheet name/file."""
    part = part or {}
    return part.get("sheetPath") or part.get("sheet") or ""


def _dist(a: Point, b: Point) -> float:
    return math.hypot(a[0] - b[0], a[1] - b[1])


def support_links(
    parts: Sequence[Dict[str, Any]],
    ic_prefixes: Sequence[str] = DEFAULT_IC_PREFIXES,
    support_prefixes: Sequence[str] = DEFAULT_SUPPORT_PREFIXES,
    ground_nets: Iterable[str] = (),
) -> List[Dict[str, Any]]:
    """Which IC (and IC net) each 2-pad support part serves.

    ``parts``: ``[{ref, sheet, pads: [{num, net, x, y}], ...}]``. Returns one link per
    support part: ``{ref, kind, net, nets, candidates: [ic refs], pads: {net: (x, y)}}``
    where ``kind`` is ``decoupling`` (capacitor, one pad on ground, the other on an IC
    net that is private to one IC, or a power net of an IC on the same schematic sheet),
    ``flying`` (capacitor, both nets on the same IC: charge pump / bootstrap) or ``local``
    (any support part on a net that only reaches this part and one IC). Parts that match
    none (filters on signal nets, pull-ups shared with a connector, ...) are not linked.
    """
    ground_nets = set(ground_nets)
    sup = {p.upper() for p in support_prefixes}
    ics = [p for p in parts if is_ic(p, ic_prefixes)]
    ic_nets: Dict[str, Dict[str, List[Point]]] = {}
    for ic in ics:
        pin_nets: Dict[str, List[Point]] = {}
        for pad in ic["pads"]:
            if is_connected_net(pad["net"]):
                pin_nets.setdefault(pad["net"], []).append((pad["x"], pad["y"]))
        ic_nets[ic["ref"]] = pin_nets
    net_owners: Dict[str, set] = {}
    for p in parts:
        for pad in p["pads"]:
            if pad["net"]:
                net_owners.setdefault(pad["net"], set()).add(p["ref"])
    sheet_of = {p["ref"]: sheet_key(p) for p in parts}

    def private(net: str, ref: str, ic: str) -> bool:
        """The net reaches only this part and that IC."""
        return net_owners.get(net, set()) <= {ref, ic}

    links = []
    for part in parts:
        ref = part["ref"]
        if ref_prefix(ref) not in sup or ref in ic_nets:
            continue
        pads = [p for p in part["pads"] if is_connected_net(p["net"])]
        nets = sorted({p["net"] for p in pads})
        if len(part["pads"]) != 2 or not nets:
            continue
        pad_xy = {}
        for p in pads:
            pad_xy.setdefault(p["net"], (p["x"], p["y"]))
        grounded = [n for n in nets if is_ground(n, ground_nets)]
        live = [n for n in nets if n not in grounded]
        if not live:
            continue
        sheet = sheet_of.get(ref)
        is_cap = ref_prefix(ref) == "C"
        kind, net, cands = None, None, []
        if is_cap and grounded and len(live) == 1:
            n = live[0]
            cands = [ic for ic, ns in ic_nets.items() if n in ns]
            priv = [ic for ic in cands if private(n, ref, ic)]
            same = [ic for ic in cands if sheet_of.get(ic) == sheet]
            # A cap from GND to a signal net is a filter, not a decap; a rail decap
            # belongs to an IC of its own schematic sheet.
            if priv:
                kind, net, cands = "decoupling", n, priv
            elif is_power(n) and same:
                kind, net, cands = "decoupling", n, same
        elif is_cap and len(live) == 2:
            cands = [ic for ic, ns in ic_nets.items() if live[0] in ns and live[1] in ns]
            if cands:
                kind, net = "flying", live[0]
        if kind is None:
            for n in live:
                c = [ic for ic, ns in ic_nets.items() if n in ns]
                if len(c) == 1 and private(n, ref, c[0]):
                    kind, net, cands = "local", n, c
                    break
        if kind is None:
            continue
        same_sheet = [c for c in cands if sheet_of.get(c) == sheet]
        links.append(
            {
                "ref": ref,
                "kind": kind,
                "net": net,
                "nets": live if kind == "flying" else [net],
                "candidates": same_sheet or cands,
                "sameSheet": bool(same_sheet),
                "pads": pad_xy,
            }
        )
    return links


# Pin roles: which IC pins are supply inputs. ``pinType`` (KiCad pin electrical type, from
# the board pad or the schematic symbol) wins; else the pin name; else nothing is known.
_POWER_PIN_NAME_RE = re.compile(
    r"^(?:[ADPLH]|IO|CORE|PLL|USB|RTC|CP)?V(?:CC|DD|IN|IO|BAT|BUS|SYS|SUP|S(?![A-Z])|\+)", re.I
)
_PIN_TYPE_UNKNOWN = ("", "unspecified", None)


def pin_role_rank(pad: Dict[str, Any]) -> int:
    """0: typed power_in; 1: untyped, supply-like name (VCC/VDD/VIN/AVDD/VBAT...);
    2: nothing known; 3: typed or named as something else (a strap, an output...)."""
    ptype = pad.get("pinType")
    name = (pad.get("pinName") or "").strip()
    if ptype == "power_in":
        return 0
    if ptype not in _PIN_TYPE_UNKNOWN:
        return 3
    if name and name != "~":
        return 1 if _POWER_PIN_NAME_RE.match(name.lstrip("~{")) else 3
    return 2


def pin_role_source(pads: Iterable[Dict[str, Any]]) -> str:
    """Where the pin roles of these pads come from: pinType, pinName or none."""
    pads = list(pads)
    if any(p.get("pinType") not in _PIN_TYPE_UNKNOWN for p in pads):
        return "pinType"
    if any((p.get("pinName") or "").strip() not in ("", "~") for p in pads):
        return "pinName"
    return "none"


def is_power_pin(pad: Dict[str, Any], ground_nets: Iterable[str] = ()) -> bool:
    """A supply input on a non-ground net: typed power_in, or (no type) a supply-like pin
    name, or (no type, no name) a power-like net name."""
    net = pad.get("net") or ""
    if not is_connected_net(net) or is_ground(net, ground_nets):
        return False
    rank = pin_role_rank(pad)
    return rank in (0, 1) or (rank == 2 and is_power(net))


def supply_pins(ic: Dict[str, Any], net: str) -> List[Dict[str, Any]]:
    """The IC's pins on ``net`` that a decap on that net serves: the supply pins (by type,
    else by name) when any is known, else every pin on the net. On a TCA9555 with VCC
    (pin 24) and the A0 strap (pin 21) on +3V3 this is pin 24 only."""
    pins = [p for p in ic["pads"] if p["net"] == net]
    if not pins:
        return []
    best = min(pin_role_rank(p) for p in pins)
    if best <= 1:
        return [p for p in pins if pin_role_rank(p) == best]
    return pins


def _ref_number(ref: str) -> Optional[int]:
    m = re.search(r"(\d+)$", ref or "")
    return int(m.group(1)) if m else None


def reference_affinity(cap_ref: str, ic: Dict[str, Any], cap_sheet: str) -> Tuple:
    """Sort key (lower = more likely the designer's pairing) from the schematic numbering:
    same sheet, same reference block (C125 and U104 are both 1xx), closest number."""
    cn, inum = _ref_number(cap_ref), _ref_number(ic["ref"])
    same_sheet = 0 if sheet_key(ic) == (cap_sheet or "") else 1
    if cn is None or inum is None:
        return (same_sheet, 1, float("inf"))
    block = 100 if max(cn, inum) >= 100 else 10
    return (same_sheet, 0 if cn // block == inum // block else 1, abs(cn - inum))


# Pins that drive a rail (a regulator output, a switch node): caps on such a net may be
# the source's output caps, so the numbering of the net's caps proves nothing.
_SOURCE_PIN_NAME_RE = re.compile(r"^(?:V_?OUT|VO|OUT|LX|SW)\d*$", re.I)
NUMBERING_BASIS = "numbering"


def _is_source_pin(pad: Dict[str, Any]) -> bool:
    ptype = pad.get("pinType")
    if ptype == "power_out":
        return True
    name = (pad.get("pinName") or "").strip().lstrip("~{").rstrip("}")
    return ptype in _PIN_TYPE_UNKNOWN and bool(_SOURCE_PIN_NAME_RE.match(name))


def _split_by_gaps(nums: Sequence[int], k: int) -> Optional[List[List[int]]]:
    """Split sorted reference numbers into ``k`` runs at the ``k - 1`` largest gaps, when
    that split is unambiguous: every cut gap at least 3 and at least twice every other gap
    (C528 C529 | C534 C535; not C1 C2 C4, not C1..C6 evenly spaced)."""
    n = len(nums)
    if k < 2 or n < k:
        return None
    gaps = sorted(((nums[i + 1] - nums[i], i) for i in range(n - 1)), key=lambda g: -g[0])
    cut, rest = gaps[: k - 1], gaps[k - 1 :]
    low = min(g for g, _ in cut)
    high = max([g for g, _ in rest] or [1])
    if low < 3 or low < 2 * high:
        return None
    out, start = [], 0
    for _, i in sorted(cut, key=lambda g: g[1]):
        out.append(list(nums[start : i + 1]))
        start = i + 1
    out.append(list(nums[start:]))
    return out


def _span(refs: Sequence[str]) -> str:
    return refs[0] if len(refs) == 1 else f"{refs[0]}..{refs[-1]}"


def numbering_intent(
    links: Sequence[Dict[str, Any]], parts_by_ref: Dict[str, Dict[str, Any]]
) -> Dict[str, Dict[str, Any]]:
    """Decaps whose IC the schematic numbering names unambiguously: ``{cap: {ic, evidence}}``.

    Per supply net and schematic sheet instance, the shared-rail decaps (one pad on
    ground, several same-sheet ICs on the net) and the ICs the net supplies are compared
    by reference number:

    * exactly one of the ICs shares the caps' hundreds block (per-sheet numbering: C125
      and U104 are 1xx, U201 is not) -> that IC;
    * otherwise the caps of the block split at clear gaps into as many runs as there
      are ICs, matched in order (+VA caps C528 C529 | C534 C535 with U504, U505: C534 is
      U505's although its number is about as close to U504's).

    Nothing is inferred on a net that an IC on the sheet drives (power_out / VOUT pin:
    the caps may be its output caps), for an IC that only has a strap on the net, or when
    the numbers are ambiguous. ``run`` lists the caps numbered for the same IC.
    """
    groups: Dict[Tuple[str, str], List[Dict[str, Any]]] = {}
    for link in links:
        if link["kind"] != "decoupling" or not link.get("sameSheet"):
            continue
        if _ref_number(link["ref"]) is None or link["ref"] not in parts_by_ref:
            continue
        if len([c for c in link["candidates"] if c in parts_by_ref]) < 2:
            continue
        groups.setdefault((link["net"], sheet_key(parts_by_ref[link["ref"]])), []).append(link)
    out: Dict[str, Dict[str, Any]] = {}
    for (net, _sheet), group in groups.items():
        ics = sorted({c for link in group for c in link["candidates"] if c in parts_by_ref})
        supplied: List[str] = []
        source = False
        for ic in ics:
            pins = [p for p in parts_by_ref[ic]["pads"] if p["net"] == net]
            if any(_is_source_pin(p) for p in pins):
                source = True
                break
            if pins and min(pin_role_rank(p) for p in pins) < 3:
                supplied.append(ic)
        if source or len(supplied) < 2 or any(_ref_number(ic) is None for ic in supplied):
            continue
        supplied.sort(key=lambda r: (_ref_number(r) or 0, r))
        sheet_name = (parts_by_ref[group[0]["ref"]].get("sheet") or "").strip() or "root"
        caps = sorted((_ref_number(link["ref"]) or 0, link["ref"]) for link in group)
        by_block: Dict[Optional[int], List[Tuple[int, str]]] = {}
        for num, ref in caps:
            by_block.setdefault(num // 100 if num >= 100 else None, []).append((num, ref))
        for block, members in by_block.items():
            if block is None:
                pool = supplied
            else:
                pool = [ic for ic in supplied if (_ref_number(ic) or 0) // 100 == block]
                if len(pool) == 1:
                    run = [r for _, r in members]
                    for ref in run:
                        out[ref] = {
                            "ic": pool[0],
                            "run": run,
                            "evidence": f"of the ICs on {net} on sheet {sheet_name} "
                            f"({', '.join(supplied)}) only {pool[0]} is numbered {block}xx "
                            f"like {ref}",
                        }
                    continue
                if not pool:
                    continue  # numbered apart from every IC on the net: no evidence
            runs = _split_by_gaps([n for n, _ in members], len(pool))
            if runs is None:
                continue
            ref_of = {n: r for n, r in members}
            names = [[ref_of[n] for n in run] for run in runs]
            text = " | ".join(_span(r) for r in names)
            for ic, run in zip(pool, names):
                for ref in run:
                    out[ref] = {
                        "ic": ic,
                        "run": run,
                        "evidence": f"the {net} caps on sheet {sheet_name} are numbered in "
                        f"{len(pool)} runs ({text}) matching {', '.join(pool)} in order; "
                        f"{ref} is in {ic}'s run",
                    }
    return out


def assign_owners(
    links: Sequence[Dict[str, Any]],
    parts_by_ref: Dict[str, Dict[str, Any]],
    max_decap_mm: float,
    max_local_mm: Optional[float] = None,
    respect_current: bool = True,
    owner_radius_mm: Optional[float] = None,
    by_numbering: bool = True,
) -> Dict[str, Dict[str, Any]]:
    """Which candidate IC each support part serves: ``{ref: {ic, basis}}``.

    0. ``numbering`` (``by_numbering``): the schematic numbering names the IC without
       ambiguity (``numbering_intent``). This is the only rule that may take a cap away
       from the IC it sits next to (C534 meant for U505 but placed at U504); the owner
       then carries the ``evidence``;
    1. ``withinLimit``: the nearest IC whose supply pin on the net is already within the
       limit of the part (a cap the designer put next to an IC is that IC's cap, whatever
       its size or sheet; another IC never takes it);
    2. ``nearest`` (``respect_current``): the nearest IC within ``owner_radius_mm``
       (default 3 x the limit) -- where the part sits at call time;
    3. ``reference``: the schematic numbering (same sheet, same 1xx block, nearest number:
       C125 -> U104 rather than U103), then the larger part.
    A part with one candidate is that IC's (``only``).
    """
    max_local_mm = max_local_mm if max_local_mm is not None else 2.0 * max_decap_mm
    intent = numbering_intent(links, parts_by_ref) if by_numbering else {}
    by_link = {lk["ref"]: lk for lk in links}

    def run_in_place(known: Dict[str, Any], limit: float) -> bool:
        """A cap numbered for the same IC already sits within the limit of it."""
        for r in known["run"]:
            lk = by_link.get(r)
            m = measure_link(lk, parts_by_ref, known["ic"]) if lk else None
            if m is not None and m["distanceMm"] <= limit:
                return True
        return False

    out: Dict[str, Dict[str, Any]] = {}
    for link in links:
        cands = [c for c in link["candidates"] if c in parts_by_ref]
        if not cands:
            continue
        if len(cands) == 1:
            out[link["ref"]] = {"ic": cands[0], "basis": "only"}
            continue
        limit = max_local_mm if link["kind"] == "local" else max_decap_mm
        radius = owner_radius_mm if owner_radius_mm is not None else 3.0 * limit
        dists = []
        for c in cands:
            m = measure_link(link, parts_by_ref, c)
            if m is not None:
                dists.append((m["distanceMm"], c))
        dists.sort()
        known = intent.get(link["ref"])
        if known and known["ic"] in cands:
            held = bool(dists) and dists[0][0] <= limit and dists[0][1] != known["ic"]
            # Taking a cap from the IC it sits at needs the whole run misplaced: when
            # another cap numbered for the IC is in place, this one is likely shared bulk
            # (C503 at the ferrite bead next to U502 while C504 serves U501).
            if not held or not run_in_place(known, limit):
                out[link["ref"]] = {
                    "ic": known["ic"],
                    "basis": NUMBERING_BASIS,
                    "evidence": known["evidence"],
                }
                continue
        if dists and dists[0][0] <= limit:
            out[link["ref"]] = {"ic": dists[0][1], "basis": "withinLimit"}
            continue
        if respect_current and dists and dists[0][0] <= radius:
            out[link["ref"]] = {"ic": dists[0][1], "basis": "nearest"}
            continue
        part = parts_by_ref.get(link["ref"]) or {}
        sheet = sheet_key(part)
        best = min(
            cands,
            key=lambda c: (
                reference_affinity(link["ref"], parts_by_ref[c], sheet),
                -parts_by_ref[c].get("padCount", len(parts_by_ref[c].get("pads", []))),
                c,
            ),
        )
        out[link["ref"]] = {"ic": best, "basis": "reference"}
    return out


def held_by_other(
    link: Dict[str, Any],
    parts_by_ref: Dict[str, Dict[str, Any]],
    ic_ref: str,
    limit: float,
) -> Optional[Dict[str, Any]]:
    """Another candidate IC whose supply pin on the net is already within ``limit`` of the
    part (the part is that IC's decap), or None."""
    best = None
    for c in link["candidates"]:
        if c == ic_ref or c not in parts_by_ref:
            continue
        m = measure_link(link, parts_by_ref, c)
        if m is not None and m["distanceMm"] <= limit:
            if best is None or m["distanceMm"] < best["distanceMm"]:
                best = m
    return best


def link_pins(link: Dict[str, Any], ic: Dict[str, Any], net: str) -> List[Dict[str, Any]]:
    """IC pins a support part's leg on ``net`` is measured to: the supply pins for a
    decap (not an address strap tied to the same rail), every pin on the net otherwise."""
    if link["kind"] == "decoupling" and net == link["net"]:
        return supply_pins(ic, net)
    return [p for p in ic["pads"] if p["net"] == net]


def measure_link(
    link: Dict[str, Any], parts_by_ref: Dict[str, Dict[str, Any]], ic_ref: Optional[str] = None
) -> Optional[Dict[str, Any]]:
    """Distance from the part's pad(s) to the nearest pin of the IC on the same net
    (for a decap: the nearest supply pin, see ``supply_pins``).

    For a flying cap both legs count (the worse one is reported). With ``ic_ref``
    only that IC is measured; otherwise the nearest candidate IC wins.
    """
    best = None
    for ic in [ic_ref] if ic_ref else link["candidates"]:
        icp = parts_by_ref.get(ic)
        if not icp:
            continue
        worst = None
        for net in link["nets"]:
            src = link["pads"].get(net)
            pins = link_pins(link, icp, net)
            if src is None or not pins:
                worst = None
                break
            d, pin = min((_dist(src, (p["x"], p["y"])), p["num"]) for p in pins)
            if worst is None or d > worst[0]:
                worst = (d, pin, net)
        if worst is None:
            continue
        if best is None or worst[0] < best["distanceMm"]:
            best = {
                "part": link["ref"],
                "ic": ic,
                "net": worst[2],
                "pin": worst[1],
                "kind": link["kind"],
                "distanceMm": round(worst[0], 3),
            }
    return best


def audit_support(
    parts: Sequence[Dict[str, Any]],
    max_decap_mm: float,
    max_local_mm: Optional[float] = None,
    refs: Optional[Iterable[str]] = None,
    kinds: Iterable[str] = ("decoupling", "flying", "local"),
    links: Optional[List[Dict[str, Any]]] = None,
    owners: Optional[Dict[str, Dict[str, Any]]] = None,
    respect_current: bool = True,
    owner_radius_mm: Optional[float] = None,
    by_numbering: bool = True,
    **link_opts: Any,
) -> Dict[str, Any]:
    """Support parts farther than the limit from the IC pin they serve.

    Each part is measured to its owner IC (``assign_owners`` on ``parts`` unless
    ``owners`` is given, e.g. the owners at the start of a placement run). ``refs`` limits
    the audit to those support parts or to the support parts those ICs own.
    """
    if links is None:
        links = support_links(parts, **link_opts)
    by_ref = {p["ref"]: p for p in parts}
    max_local_mm = max_local_mm if max_local_mm is not None else 2.0 * max_decap_mm
    if owners is None:
        owners = assign_owners(
            links, by_ref, max_decap_mm, max_local_mm, respect_current, owner_radius_mm,
            by_numbering,
        )  # fmt: skip
    kinds = set(kinds)
    wanted = set(refs) if refs else None
    checked, too_far = [], []
    for link in links:
        if link["kind"] not in kinds:
            continue
        owner = owners.get(link["ref"])
        if wanted is not None and link["ref"] not in wanted:
            if owner is None or owner["ic"] not in wanted:
                continue
        m = measure_link(link, by_ref, owner["ic"] if owner else None)
        if m is None:
            continue
        if owner:
            m["ownerBasis"] = owner["basis"]
            if owner.get("evidence"):
                m["ownerEvidence"] = owner["evidence"]
        checked.append(m)
        limit = max_local_mm if link["kind"] == "local" else max_decap_mm
        if m["distanceMm"] > limit:
            too_far.append(dict(m, limitMm=limit))
    too_far.sort(key=lambda m: -m["distanceMm"])
    return {"checked": checked, "tooFar": too_far}


def decap_coverage(
    parts: Sequence[Dict[str, Any]],
    ic_prefixes: Sequence[str] = DEFAULT_IC_PREFIXES,
    cap_prefixes: Sequence[str] = ("C",),
    ground_nets: Iterable[str] = (),
    refs: Optional[Iterable[str]] = None,
) -> List[Dict[str, Any]]:
    """For every IC supply pin (``is_power_pin``), the nearest capacitor on the same net
    (one pad on the net, the other on ground) and its distance; worst first, pins with
    no cap on their net at all before the rest.

    ``refs`` limits the rows to those ICs. ``capNearerTo`` names another IC whose supply
    pin on the net is nearer to that cap: a pin whose only cap sits in another IC's
    cluster (C809 for U804, 46 mm away) shows up here, while a per-cap audit is content.
    """
    ground_nets = tuple(ground_nets)
    cap_pre = {p.upper() for p in cap_prefixes}
    caps_by_net: Dict[str, List[Tuple[str, Point]]] = {}
    for p in parts:
        if ref_prefix(p["ref"]) not in cap_pre or len(p["pads"]) != 2:
            continue
        nets = [pad["net"] for pad in p["pads"]]
        if not all(is_connected_net(n) for n in nets):
            continue
        grounded = [n for n in nets if is_ground(n, ground_nets)]
        if len(grounded) != 1:
            continue
        for pad in p["pads"]:
            if pad["net"] != grounded[0]:
                caps_by_net.setdefault(pad["net"], []).append((p["ref"], (pad["x"], pad["y"])))
    wanted = set(refs) if refs else None
    pins_by_net: Dict[str, List[Tuple[str, Point]]] = {}
    todo = []
    for ic in parts:
        if not is_ic(ic, ic_prefixes):
            continue
        for pad in ic["pads"]:
            if not is_power_pin(pad, ground_nets):
                continue
            pins_by_net.setdefault(pad["net"], []).append((ic["ref"], (pad["x"], pad["y"])))
            if wanted is None or ic["ref"] in wanted:
                todo.append((ic, pad))
    rows = []
    for ic, pad in todo:
        net, at = pad["net"], (pad["x"], pad["y"])
        row: Dict[str, Any] = {"ic": ic["ref"], "pin": pad["num"]}
        if pad.get("pinName"):
            row["pinName"] = pad["pinName"]
        row.update(net=net, cap=None, distanceMm=None)
        caps = caps_by_net.get(net, [])
        if caps:
            d, cap, cxy = min((_dist(at, c[1]), c[0], c[1]) for c in caps)
            row["cap"], row["distanceMm"] = cap, round(d, 3)
            others = [(_dist(cxy, q), r) for r, q in pins_by_net.get(net, []) if r != ic["ref"]]
            if others:
                od, oref = min(others)
                if od + 1e-6 < d:
                    row["capNearerTo"] = oref
                    row["capToThatIcMm"] = round(od, 3)
        rows.append(row)
    rows.sort(
        key=lambda r: (
            r["distanceMm"] is not None,
            -(r["distanceMm"] or 0.0),
            r["ic"],
            _natural_key(r["pin"]),
        )
    )
    return rows


# --------------------------------------------------------------------------- #
# Support-part placement rules (spec 4.3, MCP_ISSUES #65; BC_Player_v2 place_v2.py)
# --------------------------------------------------------------------------- #

EXPOSED_PAD_MM = 1.2  # a pad wider and taller than this is an exposed / thermal pad
_CAP_UNITS = {"p": 1e-12, "n": 1e-9, "u": 1e-6, "\u00b5": 1e-6, "m": 1e-3, "f": 1.0}


def capacitance_f(value: str) -> Optional[float]:
    """``100n`` / ``0.1uF`` / ``4u7`` / ``22pF`` -> farads (None when unreadable)."""
    v = re.split(r"[\s/_,]", (value or "").strip().lower())[0].replace("f", "")
    m = re.match(r"^(\d+(?:\.\d+)?)([pnu\u00b5m]?)(\d*)$", v)
    if not m:
        return None
    num = m.group(1) + ("." + m.group(3) if m.group(3) else "")
    try:
        return float(num) * (_CAP_UNITS.get(m.group(2), 1.0) if m.group(2) else 1.0)
    except ValueError:
        return None


def support_order_class(part: Dict[str, Any], kind: str) -> int:
    """Placement order of a support part (lower first), after BC_Player_v2 place_v2.py:
    0 small decaps (<= 220 nF, one pad on ground), 1 flying / bootstrap caps (part of
    the hot loop, before the bulk caps take their spot), 2 other decaps, 3 crystals /
    resonators, 4 crystal load caps (pF caps), 5 other caps, 6 the rest.
    A part whose owner is another support part goes after that part (see
    ``order_support_parts``)."""
    ref = part.get("ref", "")
    prefix = ref_prefix(ref)
    value = str(part.get("value") or "")
    cap = capacitance_f(value) if prefix == "C" else None
    if kind == "decoupling":
        return 0 if cap is not None and cap <= 220e-9 else 2
    if kind == "flying":
        return 1
    if prefix in ("Y", "X", "XTAL") or re.search(r"\d\s*[kM]Hz", value, re.I):
        return 3
    if prefix == "C":
        return 4 if cap is not None and cap <= 100e-12 else 5
    return 6


def order_support_parts(
    refs: Sequence[str], keys: Dict[str, Tuple], owners: Dict[str, str]
) -> List[str]:
    """``refs`` sorted by ``keys`` with every part after its support-part owner
    (``owners``: ref -> owner ref; owners outside ``refs`` are ignored)."""
    pending = sorted(refs, key=lambda r: keys[r])
    inside = set(refs)
    done: set = set()
    out: List[str] = []
    while pending:
        ready = [r for r in pending if owners.get(r) not in inside or owners.get(r) in done]
        if not ready:  # an ownership cycle: keep the sort order
            ready = pending[:1]
        for r in ready:
            pending.remove(r)
            out.append(r)
            done.add(r)
    return out


def links_cross(segs: Sequence[Tuple[Point, Point]]) -> bool:
    """Two pad -> pin links that cross each other (a "swapped" 2-pad part)."""
    if len(segs) != 2:
        return False
    (a, b), (c, d) = segs

    def ccw(p: Point, q: Point, r: Point) -> float:
        return (r[1] - p[1]) * (q[0] - p[0]) - (q[1] - p[1]) * (r[0] - p[0])

    return ccw(a, b, c) * ccw(a, b, d) < 0 and ccw(c, d, a) * ccw(c, d, b) < 0


def links_length(segs: Sequence[Tuple[Point, Point]]) -> float:
    return sum(_dist(a, b) for a, b in segs)


def _is_exposed(pad: Dict[str, Any], centre: Point) -> bool:
    if pad.get("w", 0.0) > EXPOSED_PAD_MM and pad.get("h", 0.0) > EXPOSED_PAD_MM:
        return True
    b = pad.get("bbox")
    return bool(b) and b[0] <= centre[0] <= b[2] and b[1] <= centre[1] <= b[3]


def rim_pads(part: Dict[str, Any]) -> List[Dict[str, Any]]:
    """The part's numbered pads without its exposed / thermal pads."""
    centre = (part["x"], part["y"])
    return [p for p in part["pads"] if p.get("num") and not _is_exposed(p, centre)]


def pad_pitch(part: Dict[str, Any]) -> float:
    """Smallest centre distance between two rim pads (inf for fewer than two)."""
    pts = [(p["x"], p["y"]) for p in rim_pads(part)]
    best = math.inf
    for i, a in enumerate(pts):
        for b in pts[i + 1 :]:
            d = _dist(a, b)
            if 1e-6 < d < best:
                best = d
    return best


def neighbour_pins(
    owner: Dict[str, Any], at: Point, reach: Optional[float] = None
) -> Dict[str, List[Point]]:
    """Rim pins of ``owner`` near the pin at ``at``, by net: within 1.3 mm on a part with
    more than 8 pads (fine pitch), else 3 mm (``reach`` overrides)."""
    if reach is None:
        reach = 1.3 if len(owner["pads"]) > 8 else 3.0
    out: Dict[str, List[Point]] = {}
    for p in rim_pads(owner):
        if is_connected_net(p["net"]) and _dist((p["x"], p["y"]), at) <= reach + 1e-9:
            out.setdefault(p["net"], []).append((p["x"], p["y"]))
    return out


def escape_lanes(
    parts: Sequence[Dict[str, Any]],
    lane_mm: float = 1.2,
    pitch_max: float = 0.65,
    min_pads: int = 8,
    skip: Iterable[str] = (),
) -> List[Dict[str, Any]]:
    """A strip ``lane_mm`` deep in front of every rim pin of each fine-pitch part (pin
    pitch <= ``pitch_max``, at least ``min_pads`` pads), pointing away from the part's
    centre: ``[{ref, pin, net, side, box}]``. Only a part with a pad on the pin's net
    may sit in it (a decap in front of its own supply pin); anything else would box the
    pin in (MCP_ISSUES #65: C116 in front of VIN pin 9)."""
    skip = set(skip)
    out: List[Dict[str, Any]] = []
    for part in parts:
        if part["ref"] in skip or len(part["pads"]) < min_pads:
            continue
        if pad_pitch(part) > pitch_max + 1e-6:
            continue
        cx, cy = part["x"], part["y"]
        for p in rim_pads(part):
            net = p["net"]
            if not is_connected_net(net):
                continue
            x0, y0, x1, y1 = p["bbox"]
            dx, dy = (x0 + x1) / 2 - cx, (y0 + y1) / 2 - cy
            if abs(dx) >= abs(dy):
                box = (x1, y0 - 0.05, x1 + lane_mm, y1 + 0.05) if dx > 0 else (
                    x0 - lane_mm, y0 - 0.05, x0, y1 + 0.05)  # fmt: skip
            else:
                box = (x0 - 0.05, y1, x1 + 0.05, y1 + lane_mm) if dy > 0 else (
                    x0 - 0.05, y0 - lane_mm, x1 + 0.05, y0)  # fmt: skip
            out.append(
                {"ref": part["ref"], "pin": p["num"], "net": net, "side": part["side"],
                 "box": box}
            )  # fmt: skip
    return out


class LaneIndex:
    """Escape lanes of one board side; ``blocking(shape, nets)`` lists the lanes a
    courtyard would enter that belong to pins on none of ``nets``."""

    def __init__(self, lanes: Sequence[Dict[str, Any]]):
        self.lanes = list(lanes)
        self.index = SpatialIndex(cell=2.0)
        for k, lane in enumerate(self.lanes):
            self.index.add(k, Shape.rect(*lane["box"]))

    def __len__(self) -> int:
        return len(self.lanes)

    def blocking(self, shape: Shape, nets: Iterable[str]) -> List[Dict[str, Any]]:
        nets = set(nets)
        return [self.lanes[k] for k in self.index.hits(shape) if self.lanes[k]["net"] not in nets]


def _natural_key(s: str) -> List[Any]:
    return [int(t) if t.isdigit() else t for t in re.split(r"(\d+)", s or "")]


# --------------------------------------------------------------------------- #
# Orientation
# --------------------------------------------------------------------------- #

DIRECTIONS = {0: "right", 90: "up", 180: "left", 270: "down"}


def direction_name(angle: float) -> str:
    a = int(round((angle % 360) / 90.0)) * 90 % 360
    return DIRECTIONS[a]


def infer_facing(
    signal_pads: Sequence[Point],
    body: Sequence[Point],
    edge_markers: Sequence[Point] = (),
) -> Optional[Dict[str, Any]]:
    """Facing direction of a connector/switch in its local frame (rotation removed).

    Local frame: +x right, +y down (KiCad screen). Angles: 0 right, 90 up, 180 left,
    270 down. Evidence order: a "PCB edge" marker drawn in the footprint, then the
    side where the body (F.Fab outline, else courtyard) reaches farthest beyond the
    signal pads (the plug mouth / actuator / cable entry sticks out there).
    """
    if not signal_pads or not body:
        return None
    px0, py0, px1, py1 = g.bbox(signal_pads)
    if edge_markers:
        mx = sum(p[0] for p in edge_markers) / len(edge_markers)
        my = sum(p[1] for p in edge_markers) / len(edge_markers)
        cx, cy = (px0 + px1) / 2, (py0 + py1) / 2
        dx, dy = mx - cx, my - cy
        if abs(dx) > TOL or abs(dy) > TOL:
            angle = (math.degrees(math.atan2(-dy, dx)) + 360) % 360
            angle = int(round(angle / 90.0)) * 90 % 360
            return {"angle": angle, "confidence": "high", "evidence": "PCB-edge marker"}
    bx0, by0, bx1, by1 = g.bbox(body)
    ext = {0: bx1 - px1, 90: py0 - by0, 180: px0 - bx0, 270: by1 - py1}
    ranked = sorted(ext.items(), key=lambda kv: -kv[1])
    (best, e1), (_, e2) = ranked[0], ranked[1]
    if e1 <= TOL:
        return None
    if e1 >= 2 * max(e2, 0) + 1.0:
        conf = "high"
    elif e1 - max(e2, 0) >= 0.5:
        conf = "medium"
    else:
        conf = "low"
    return {
        "angle": best,
        "confidence": conf,
        "evidence": f"body reaches {e1:.2f} mm past the signal pads on that side "
        f"(next side {max(e2, 0):.2f} mm)",
        "extensionMm": {DIRECTIONS[k]: round(v, 3) for k, v in ext.items()},
    }


DIR_VECTORS = {"right": (1.0, 0.0), "up": (0.0, -1.0), "left": (-1.0, 0.0), "down": (0.0, 1.0)}


def edge_distance_toward(
    box: BBox, direction: str, outlines: Sequence[Sequence[Point]]
) -> Optional[float]:
    """Distance from the side of ``box`` that faces ``direction`` to the board edge in
    that direction (ray from the side's midpoint). Negative = the box overhangs the edge
    by that much. None when the ray meets no outline."""
    x0, y0, x1, y1 = box
    origin = {
        "right": (x1, (y0 + y1) / 2),
        "left": (x0, (y0 + y1) / 2),
        "up": ((x0 + x1) / 2, y0),
        "down": ((x0 + x1) / 2, y1),
    }[direction]
    dx, dy = DIR_VECTORS[direction]
    ts = []
    for poly in outlines:
        n = len(poly)
        for k in range(n):
            (ax, ay), (bx, by) = poly[k], poly[(k + 1) % n]
            ex, ey = bx - ax, by - ay
            den = dx * ey - dy * ex
            if abs(den) < 1e-12:
                continue
            t = ((ax - origin[0]) * ey - (ay - origin[1]) * ex) / den
            u = ((ax - origin[0]) * dy - (ay - origin[1]) * dx) / den
            if -1e-9 <= u <= 1 + 1e-9:
                ts.append(t)
    if not ts:
        return None
    inside = any(g.point_in_polygon(origin, poly) for poly in outlines)
    ahead = [t for t in ts if t >= -1e-9]
    behind = [t for t in ts if t < 1e-9]
    if inside and ahead:
        return min(ahead)
    if not inside and behind:
        return max(behind)
    return None


def board_region(outlines: Sequence[Sequence[Point]], holes: Sequence[Sequence[Point]] = ()) -> Any:
    """The board as one shapely geometry (outer contours minus holes), or None when
    shapely is unavailable or there is no outline."""
    try:
        from shapely.geometry import Polygon  # type: ignore[import-untyped]
        from shapely.ops import unary_union  # type: ignore[import-untyped]
    except Exception:  # pragma: no cover - shapely is a server dependency
        return None
    polys = [Polygon(o).buffer(0) for o in outlines if len(o) >= 3]
    if not polys:
        return None
    region = unary_union(polys)
    cut = [Polygon(h).buffer(0) for h in holes if len(h) >= 3]
    if cut:
        region = region.difference(unary_union(cut))
    return region


def outside_region(shape: Shape, region: Any, sample: float = 0.25) -> Tuple[float, float]:
    """How much of ``shape`` lies outside the board ``region`` (``board_region``):
    ``(depth, area)`` -- the farthest point of the outside part from the board and its
    area (MCP_ISSUES #55: a part in a board notch overhangs by the notch depth, not by
    the distance its bounding box reaches across the board)."""
    from shapely.geometry import Point as SPoint  # type: ignore[import-untyped]
    from shapely.geometry import Polygon  # type: ignore[import-untyped]
    from shapely.ops import unary_union  # type: ignore[import-untyped]

    mine = unary_union([Polygon(p).buffer(0) for p in shape.polys if len(p) >= 3])
    out = mine.difference(region)
    if out.is_empty or out.area < 1e-6:
        return 0.0, 0.0
    depth = 0.0
    geoms = getattr(out, "geoms", [out])
    for geo in geoms:
        if geo.geom_type != "Polygon":
            continue
        ring = list(geo.exterior.coords)
        pts: List[Point] = []
        for a, b in zip(ring, ring[1:]):
            pts += g.sample_segment(a, b, sample)
        for pt in pts:
            depth = max(depth, region.distance(SPoint(pt)))
    return depth, out.area


# --------------------------------------------------------------------------- #
# Intervals and panel tabs
# --------------------------------------------------------------------------- #


def merge_intervals(items: Iterable[Interval]) -> List[Interval]:
    out: List[List[float]] = []
    for a, b in sorted((min(a, b), max(a, b)) for a, b in items):
        if out and a <= out[-1][1] + TOL:
            out[-1][1] = max(out[-1][1], b)
        else:
            out.append([a, b])
    return [(a, b) for a, b in out]


def subtract_intervals(base: Iterable[Interval], cuts: Iterable[Interval]) -> List[Interval]:
    cuts = merge_intervals(cuts)
    out = []
    for a, b in merge_intervals(base):
        cur = a
        for c, d in cuts:
            if d <= cur or c >= b:
                continue
            if c > cur:
                out.append((cur, c))
            cur = max(cur, d)
        if cur < b:
            out.append((cur, b))
    return [(a, b) for a, b in out if b - a > TOL]


def intersect_intervals(a: Iterable[Interval], b: Iterable[Interval]) -> List[Interval]:
    a, b = merge_intervals(a), merge_intervals(b)
    out = []
    for x0, x1 in a:
        for y0, y1 in b:
            lo, hi = max(x0, y0), min(x1, y1)
            if hi - lo > TOL:
                out.append((lo, hi))
    return out


def free_spans(
    span: Interval,
    edges_a: Sequence[Interval],
    edges_b: Sequence[Interval],
    blockers: Sequence[Dict[str, Any]],
    min_length: float,
) -> Dict[str, Any]:
    """Seam positions where a tab fits: both board edges present, no blocker.

    ``blockers``: ``[{"label", "interval": (a, b)}]`` along the seam.
    """
    base = intersect_intervals(intersect_intervals([span], edges_a), edges_b)
    free = subtract_intervals(base, [b["interval"] for b in blockers])
    spans = [(a, b) for a, b in free if b - a >= min_length - TOL]
    return {"edgeSpans": base, "free": free, "spans": spans}


def pick_tabs(
    spans: Sequence[Interval],
    tab_width: float,
    count: int,
    span: Interval,
    min_gap: Optional[float] = None,
) -> List[float]:
    """Tab centres spread along ``span``: each target (evenly spaced) snaps to the
    nearest feasible centre at least ``min_gap`` (default one tab width) clear of an
    earlier tab."""
    half = tab_width / 2.0
    pitch = tab_width + (tab_width if min_gap is None else min_gap)
    feasible = [(a + half, b - half) for a, b in spans if b - a >= tab_width - TOL]
    if not feasible or count <= 0:
        return []
    chosen: List[float] = []
    length = span[1] - span[0]
    for i in range(count):
        target = span[0] + (i + 0.5) * length / count
        best = None
        for lo, hi in feasible:
            for c in sorted({min(max(target, lo), hi), lo, hi}):
                if any(abs(c - o) < pitch - TOL for o in chosen):
                    continue
                d = abs(c - target)
                if best is None or d < best[0]:
                    best = (d, c)
        if best is None:
            # Try any free slot left inside the feasible ranges.
            for lo, hi in feasible:
                c = lo
                while c <= hi + TOL:
                    if all(abs(c - o) >= pitch - TOL for o in chosen):
                        best = (0, c)
                        break
                    c += tab_width / 4
                if best:
                    break
        if best is None:
            break
        chosen.append(round(best[1], 4))
    return sorted(chosen)


# --------------------------------------------------------------------------- #
# Copper that travels with a footprint group
# --------------------------------------------------------------------------- #


class _DSU:
    def __init__(self, n: int):
        self.p = list(range(n))

    def find(self, i: int) -> int:
        while self.p[i] != i:
            self.p[i] = self.p[self.p[i]]
            i = self.p[i]
        return i

    def union(self, a: int, b: int) -> None:
        ra, rb = self.find(a), self.find(b)
        if ra != rb:
            self.p[max(ra, rb)] = min(ra, rb)


def pad_hit(pad: Dict[str, Any], pt: Point, tol: float = 0.01) -> bool:
    """Point on a pad: rotated-rectangle test (circles use the half size as radius)."""
    dx, dy = pt[0] - pad["x"], pt[1] - pad["y"]
    lx, ly = g.rotate((dx, dy), -pad.get("angle", 0.0))
    hw, hh = pad.get("w", 0.0) / 2 + tol, pad.get("h", 0.0) / 2 + tol
    return abs(lx) <= hw and abs(ly) <= hh


def copper_groups(
    items: Sequence[Dict[str, Any]],
    group_pads: Sequence[Dict[str, Any]],
    other_pads: Sequence[Dict[str, Any]],
    tol: float = 0.01,
) -> Dict[str, Any]:
    """Split copper into what moves with a footprint group.

    ``items``: ``[{id, kind: track|arc|via, a: (x, y), b: (x, y), net, r?}]`` (a via has
    a == b and a radius ``r``). Items are connected when an endpoint of one lies on the
    other's endpoint or inside a via. A connected cluster that touches a group pad and
    no other pad is ``carried`` whole; in a cluster that also reaches a foreign pad only
    the track ends lying on group pads are ``dragged`` (``[(id, "a"|"b")]``).
    """
    n = len(items)
    dsu = _DSU(n)
    buckets: Dict[Tuple[str, int, int], List[int]] = {}
    cell = 0.5

    def key(net: str, p: Point) -> Tuple[str, int, int]:
        return net, int(math.floor(p[0] / cell)), int(math.floor(p[1] / cell))

    ends: List[Tuple[int, Point, str]] = []
    for i, it in enumerate(items):
        pts = [it["a"]] if it["kind"] == "via" else [it["a"], it["b"]]
        for p in pts:
            ends.append((i, p, it["net"]))
            buckets.setdefault(key(it["net"], p), []).append(len(ends) - 1)
    for e_idx, (i, p, net) in enumerate(ends):
        kx, ky = key(net, p)[1:]
        for ddx in (-1, 0, 1):
            for ddy in (-1, 0, 1):
                for o_idx in buckets.get((net, kx + ddx, ky + ddy), ()):
                    j, q, _ = ends[o_idx]
                    if j == i:
                        continue
                    r = max(items[j].get("r", 0.0) if items[j]["kind"] == "via" else 0.0, tol)
                    r = max(r, items[i].get("r", 0.0) if items[i]["kind"] == "via" else 0.0)
                    if _dist(p, q) <= r + tol:
                        dsu.union(i, j)
    touches_group: Dict[int, bool] = {}
    touches_other: Dict[int, bool] = {}
    end_on_group: List[Tuple[int, str]] = []

    def hits(pads: Sequence[Dict[str, Any]], net: str, p: Point) -> bool:
        return any(pd["net"] == net and pad_hit(pd, p, tol) for pd in pads)

    for i, it in enumerate(items):
        root = dsu.find(i)
        pts = [("a", it["a"])] if it["kind"] == "via" else [("a", it["a"]), ("b", it["b"])]
        for name, p in pts:
            if hits(group_pads, it["net"], p):
                touches_group[root] = True
                if it["kind"] != "via":
                    end_on_group.append((i, name))
            if hits(other_pads, it["net"], p):
                touches_other[root] = True
    carried, dragged = [], []
    for i, it in enumerate(items):
        root = dsu.find(i)
        if touches_group.get(root) and not touches_other.get(root):
            carried.append(it["id"])
    carried_set = set(carried)
    for i, end in end_on_group:
        if items[i]["id"] not in carried_set:
            dragged.append((items[i]["id"], end))
    return {"carried": carried, "dragged": dragged}


def transform_point(p: Point, rotate_deg: float, about: Point, d: Point) -> Point:
    q = g.rotate(p, rotate_deg, about) if rotate_deg else p
    return q[0] + d[0], q[1] + d[1]
