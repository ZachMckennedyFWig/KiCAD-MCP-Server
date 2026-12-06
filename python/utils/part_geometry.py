"""One courtyard / body / pad model for every placement check (MCP_ISSUES #91, #92, #124,
#134, #63, #96).

``move_components`` (dry run or not), ``check_courtyard_overlaps`` (also with virtual
``positions``), ``check_placement_clearance``, ``find_free_space``, ``place_power_stage``
and the what-if tools (``placement_probe``, ``relocate_part``, ``nudge``) all read a
footprint through ``read_part`` and compare parts through ``overlaps`` / ``conflict``, so
they cannot disagree any more (#91: a dry run said "no overlap", the check then said 0.04
mm; #134: bounding boxes reported 37 false "body overlaps").

The model, in mm, exact polygons (shapely):

* **courtyard per side**: ``FOOTPRINT.GetCourtyard(F_CrtYd / B_CrtYd)``, the polygon KiCad's
  DRC tests, built from the outline's points (no line width: upstream's
  ``chain.BBox(-chain.Width())`` semantics, MCP_ISSUES #406). A footprint without any
  courtyard falls back to its bounding box (basis ``"bbox"``) on its own side.
* **through-hole pins count on both sides** (#63): on a side where the part has no
  courtyard, its obstacle is the union of its through-hole pads (if any).
* **body**: the closed F.Fab / B.Fab outline (rect, polygon, circle, or segments and arcs
  that close a loop), else the hull of the fab drawing, else the courtyard, else the pads
  (``body_basis`` says which).
* **pads**: ``PAD.TransformShapeToPolygon`` per copper layer (rotated pads, round rects and
  custom shapes exact).

Overlap rule: two obstacles conflict when their interiors overlap by more than
``AREA_EPS`` (touching outlines do not, as in KiCad's courtyard test), or, with ``gap`` >
0, when they come closer than ``gap``.

A virtual pose is the geometry read at the current pose, turned about the anchor by the
rotation change (KiCad turns counter-clockwise on screen, y down) and translated: the same
numbers a real ``SetPosition`` / ``SetOrientation`` produces (``tests/test_part_geometry_real``
checks that). A side change needs a real flip (``posed``).
"""

from __future__ import annotations

import math
from contextlib import contextmanager
from typing import Any, Dict, Iterable, Iterator, List, Optional, Sequence, Tuple

NM = 1_000_000.0
AREA_EPS = 1e-5  # mm2 (nm rounding of a rotated outline stays below this)
SIDES = ("F", "B")

try:  # optional dependency (utils/optional_deps.py)
    import shapely  # type: ignore[import-untyped]
    from shapely import affinity  # type: ignore[import-untyped]
    from shapely.geometry import LineString, Point, Polygon, box  # type: ignore[import-untyped]
    from shapely.ops import polygonize, unary_union  # type: ignore[import-untyped]

    HAVE_SHAPELY = True
except ImportError:  # pragma: no cover - shapely is a dependency of the fork
    HAVE_SHAPELY = False


def available() -> bool:
    return HAVE_SHAPELY


# --------------------------------------------------------------------------- readers


def _num(v: Any) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def _chain_points(chain: Any) -> Optional[List[Tuple[float, float]]]:
    try:
        n = chain.PointCount()
    except Exception:
        return None
    if not isinstance(n, int):
        return None
    pts = []
    for i in range(n):
        p = chain.CPoint(i)
        if not (_num(p.x) and _num(p.y)):
            return None
        pts.append((p.x / NM, p.y / NM))
    return pts


def _chain_box(chain: Any) -> Optional[Any]:
    """The outline's box without its line width (mocked footprints only give BBox)."""
    try:
        try:
            b = chain.BBox(-chain.Width())
        except TypeError:
            b = chain.BBox()
        vals = (b.GetLeft(), b.GetTop(), b.GetRight(), b.GetBottom())
    except Exception:
        return None
    if not all(_num(v) for v in vals):
        return None
    x0, y0, x1, y1 = (v / NM for v in vals)
    return box(x0, y0, x1, y1)


def poly_set_geom(ps: Any) -> Optional[Any]:
    """A SHAPE_POLY_SET (outlines with holes) as one shapely geometry, or None."""
    if ps is None:
        return None
    try:
        count = ps.OutlineCount()
    except Exception:
        return None
    if not isinstance(count, int) or count <= 0:
        return None
    parts = []
    for i in range(count):
        outline = None
        try:
            outline = _chain_points(ps.COutline(i))
        except Exception:
            outline = None
        if outline is not None and len(outline) >= 3:
            holes = []
            try:
                nh = ps.HoleCount(i)
                for h in range(nh if isinstance(nh, int) else 0):
                    hp = _chain_points(ps.CHole(i, h))
                    if hp and len(hp) >= 3:
                        holes.append(hp)
            except Exception:
                pass
            poly = Polygon(outline, holes)
            if not poly.is_valid:
                poly = poly.buffer(0)
            parts.append(poly)
            continue
        try:
            b = _chain_box(ps.Outline(i))
        except Exception:
            b = None
        if b is not None:
            parts.append(b)
    if not parts:
        return None
    return parts[0] if len(parts) == 1 else unary_union(parts)


def _layers():
    import pcbnew

    return pcbnew


def courtyards(fp: Any) -> Dict[str, Any]:
    """``{"F": geom, "B": geom}`` for the courtyard layers the footprint draws on: its
    own side's, and the opposite side's only when it has drawings on that layer."""
    pcbnew = _layers()
    out: Dict[str, Any] = {}
    own = fp_side(fp)
    for side, name in (("F", "F_CrtYd"), ("B", "B_CrtYd")):
        layer = getattr(pcbnew, name, None)
        if layer is None:
            continue
        if side != own and not _draws_on(fp, layer):
            continue
        try:
            geom = poly_set_geom(fp.GetCourtyard(layer))
        except Exception:
            geom = None
        if geom is not None and not geom.is_empty:
            out[side] = geom
    return out


def _draws_on(fp: Any, layer: int) -> bool:
    try:
        return any(item.GetLayer() == layer for item in fp.GraphicalItems())
    except Exception:
        return False


def fp_side(fp: Any) -> str:
    from utils.board_side import fp_side as side_of

    return side_of(fp)


def _fp_box(fp: Any) -> Optional[Any]:
    try:
        try:
            b = fp.GetBoundingBox(False)
        except TypeError:
            b = fp.GetBoundingBox()
        vals = (b.GetLeft(), b.GetTop(), b.GetRight(), b.GetBottom())
    except Exception:
        return None
    if not all(_num(v) for v in vals):
        return None
    x0, y0, x1, y1 = (v / NM for v in vals)
    return box(x0, y0, x1, y1)


def pad_geom(pad: Any, layer: int) -> Optional[Any]:
    """The pad's copper on ``layer`` (exact polygon; bbox when the reader fails)."""
    pcbnew = _layers()
    try:
        ps = pcbnew.SHAPE_POLY_SET()
        pad.TransformShapeToPolygon(
            ps, layer, 0, int(pcbnew.FromMM(0.005)), getattr(pcbnew, "ERROR_INSIDE", 0)
        )
        g = poly_set_geom(ps)
        if g is not None and not g.is_empty:
            return g
    except Exception:
        pass
    try:
        b = pad.GetBoundingBox()
        vals = (b.GetLeft(), b.GetTop(), b.GetRight(), b.GetBottom())
        if all(_num(v) for v in vals):
            x0, y0, x1, y1 = (v / NM for v in vals)
            return box(x0, y0, x1, y1)
    except Exception:
        pass
    return None


def copper_layer_ids(board: Any) -> Dict[int, str]:
    try:
        return {lid: board.GetLayerName(lid) for lid in board.GetEnabledLayers().CuStack()}
    except Exception:
        pcbnew = _layers()
        return {pcbnew.F_Cu: "F.Cu", pcbnew.B_Cu: "B.Cu"}


class PadGeom:
    __slots__ = ("num", "net", "layers", "through", "x", "y")

    def __init__(self, num: str, net: str, layers: Dict[str, Any], through: bool, x, y):
        self.num = num
        self.net = net
        self.layers = layers  # layer name -> geometry
        self.through = through
        self.x = x
        self.y = y


def _pads(fp: Any, cu: Dict[int, str]) -> List[PadGeom]:
    from utils.board_side import is_through_pad

    out: List[PadGeom] = []
    for pad in fp.Pads():
        try:
            through = is_through_pad(pad)
            layers: Dict[str, Any] = {}
            for lid, name in cu.items():
                try:
                    on = pad.IsOnLayer(lid)
                except Exception:
                    on = False
                if on is not True:
                    continue
                g = pad_geom(pad, lid)
                if g is not None:
                    layers[name] = g
            p = pad.GetPosition()
            out.append(
                PadGeom(
                    str(pad.GetNumber()),
                    pad.GetNetname() or "",
                    layers,
                    through,
                    p.x / NM,
                    p.y / NM,
                )
            )
        except Exception:
            continue
    return out


def _through_union(fp: Any) -> Optional[Any]:
    """Through-hole pads as one obstacle (their pad copper on the outer layers)."""
    from utils.board_side import is_through_pad, through_pad_boxes

    pcbnew = _layers()
    geoms = []
    try:
        pads = list(fp.Pads())
    except Exception:
        pads = []
    for pad in pads:
        if not is_through_pad(pad):
            continue
        for lid in (pcbnew.F_Cu, pcbnew.B_Cu):
            g = pad_geom(pad, lid)
            if g is not None:
                geoms.append(g)
    if not geoms:
        geoms = [box(*b) for b in through_pad_boxes(fp)]
    return unary_union(geoms) if geoms else None


# ------------------------------------------------------------------------ fab body


def _shape_points(item: Any, pcbnew: Any) -> Tuple[List[Any], List[Any], List[Tuple]]:
    """(closed polygons, open line strings, every point) of one drawing."""
    closed: List[Any] = []
    lines: List[Any] = []
    pts: List[Tuple[float, float]] = []
    shape = item.GetShape()

    def xy(v):
        return (v.x / NM, v.y / NM)

    if shape == getattr(pcbnew, "SHAPE_T_SEGMENT", -1):
        a, b = xy(item.GetStart()), xy(item.GetEnd())
        if a != b:
            lines.append(LineString([a, b]))
        pts += [a, b]
    elif shape == getattr(pcbnew, "SHAPE_T_ARC", -1):
        a, m, b = xy(item.GetStart()), xy(item.GetArcMid()), xy(item.GetEnd())
        c = xy(item.GetCenter())
        r = math.hypot(a[0] - c[0], a[1] - c[1])
        a0 = math.atan2(a[1] - c[1], a[0] - c[0])
        am = math.atan2(m[1] - c[1], m[0] - c[0])
        a1 = math.atan2(b[1] - c[1], b[0] - c[0])
        sweep = (a1 - a0) % (2 * math.pi)
        if (am - a0) % (2 * math.pi) > sweep:  # the mid point is on the other way round
            sweep -= 2 * math.pi
        n = max(4, int(abs(sweep) * r / 0.1))
        arc = [
            (c[0] + r * math.cos(a0 + sweep * k / n), c[1] + r * math.sin(a0 + sweep * k / n))
            for k in range(n + 1)
        ]
        lines.append(LineString(arc))
        pts += arc
    elif shape == getattr(pcbnew, "SHAPE_T_CIRCLE", -1):
        c = xy(item.GetCenter())
        r = item.GetRadius() / NM
        closed.append(Point(c).buffer(r, 32))
        pts += [(c[0] - r, c[1] - r), (c[0] + r, c[1] + r)]
    elif shape in (getattr(pcbnew, "SHAPE_T_RECT", -1), getattr(pcbnew, "SHAPE_T_RECTANGLE", -2)):
        corners = [xy(v) for v in item.GetRectCorners()]
        if len(corners) >= 3:
            closed.append(Polygon(corners))
            pts += corners
    elif shape == getattr(pcbnew, "SHAPE_T_POLY", -1):
        g = poly_set_geom(item.GetPolyShape())
        if g is not None:
            closed.append(g)
            pts += list(g.envelope.exterior.coords) if hasattr(g.envelope, "exterior") else []
    else:
        try:
            b = item.GetBoundingBox()
            pts += [(b.GetLeft() / NM, b.GetTop() / NM), (b.GetRight() / NM, b.GetBottom() / NM)]
        except Exception:
            pass
    return closed, lines, pts


def body(fp: Any, side: Optional[str] = None) -> Tuple[Optional[Any], str]:
    """(body outline, basis): the closed fab outline of the footprint's side."""
    pcbnew = _layers()
    side = side or fp_side(fp)
    layer = pcbnew.B_Fab if side == "B" else pcbnew.F_Fab
    name = "B.Fab" if side == "B" else "F.Fab"
    closed: List[Any] = []
    lines: List[Any] = []
    pts: List[Tuple[float, float]] = []
    try:
        items = list(fp.GraphicalItems())
    except Exception:
        items = []
    for it in items:
        try:
            if it.GetLayer() != layer or "TEXT" in str(it.GetClass()).upper():
                continue
            c, ln, p = _shape_points(it, pcbnew)
        except Exception:
            continue
        closed += c
        lines += ln
        pts += p
    faces = list(polygonize(unary_union(lines))) if lines else []
    regions = [g for g in closed + faces if not g.is_empty and g.area > AREA_EPS]
    if regions:
        return unary_union(regions), name
    if len(pts) >= 3:
        hull = shapely.MultiPoint(pts).convex_hull
        if hull.area > AREA_EPS:
            return hull, f"{name} hull"
    return None, ""


# ------------------------------------------------------------------------ the part


class PartGeom:
    """A footprint as the placement model sees it (mm, shapely)."""

    __slots__ = (
        "ref", "side", "x", "y", "rot", "courtyard", "basis", "through", "pads", "body",
        "body_basis", "locked",
    )  # fmt: skip

    def __init__(self, ref: str, side: str, x: float, y: float, rot: float):
        self.ref = ref
        self.side = side
        self.x, self.y, self.rot = x, y, rot
        self.courtyard: Dict[str, Any] = {}
        self.basis = "courtyard"
        self.through: Optional[Any] = None
        self.pads: List[PadGeom] = []
        self.body: Optional[Any] = None
        self.body_basis = ""
        self.locked = False

    # -------------------------------------------------------------- queries

    def obstacle(self, side: str) -> Optional[Any]:
        """What the part occupies on ``side``: its courtyard there, else its
        through-hole pins (#63)."""
        g = self.courtyard.get(side)
        if g is not None:
            return g
        return self.through

    def outline(self) -> Optional[Any]:
        """Every courtyard of the part (for boundary / board-edge checks)."""
        geoms = list(self.courtyard.values())
        if not geoms:
            return None
        return geoms[0] if len(geoms) == 1 else unary_union(geoms)

    def body_or_courtyard(self) -> Tuple[Optional[Any], str]:
        if self.body is not None:
            return self.body, self.body_basis
        g = self.courtyard.get(self.side)
        if g is not None:
            return g, "courtyard" if self.basis == "courtyard" else self.basis
        pads = [geo for p in self.pads for geo in p.layers.values()]
        if pads:
            return unary_union(pads).convex_hull, "pads"
        return None, ""

    def pad_layers(self) -> List[str]:
        return sorted({name for p in self.pads for name in p.layers})

    # ------------------------------------------------------------ transform

    def moved(self, x: float, y: float, rot: Optional[float] = None) -> "PartGeom":
        """The part at another (x, y[, rot]) on the same side, exactly as KiCad moves it."""
        delta = 0.0 if rot is None else float(rot) - self.rot
        dx, dy = float(x) - self.x, float(y) - self.y
        quiet = abs(delta) < 1e-9 and abs(dx) < 1e-12 and abs(dy) < 1e-12
        origin = (self.x, self.y)

        def tf(g: Any) -> Any:
            if g is None or quiet:
                return g
            if abs(delta) > 1e-9:
                g = affinity.rotate(g, -delta, origin=origin)
            return affinity.translate(g, dx, dy)

        def tp(px: float, py: float) -> Tuple[float, float]:
            if abs(delta) > 1e-9:
                a = math.radians(delta)
                c, s = math.cos(a), math.sin(a)
                lx, ly = px - self.x, py - self.y
                px, py = self.x + lx * c + ly * s, self.y - lx * s + ly * c
            return px + dx, py + dy

        out = PartGeom(self.ref, self.side, float(x), float(y), self.rot + delta)
        out.courtyard = {s: tf(g) for s, g in self.courtyard.items()}
        out.basis = self.basis
        out.through = tf(self.through)
        out.body = tf(self.body)
        out.body_basis = self.body_basis
        out.locked = self.locked
        out.pads = [
            PadGeom(p.num, p.net, {k: tf(v) for k, v in p.layers.items()}, p.through, *tp(p.x, p.y))
            for p in self.pads
        ]
        return out


def read_part(
    fp: Any, pads: bool = False, with_body: bool = False, cu: Optional[Dict[int, str]] = None
) -> PartGeom:
    """The model of one footprint at its current pose."""
    pos = fp.GetPosition()
    x = pos.x / NM if _num(pos.x) else 0.0
    y = pos.y / NM if _num(pos.y) else 0.0
    try:
        rot = float(fp.GetOrientationDegrees())
    except Exception:
        rot = 0.0
    part = PartGeom(fp.GetReference(), fp_side(fp), x, y, rot)
    try:
        part.locked = bool(fp.IsLocked()) is True
    except Exception:
        part.locked = False
    part.courtyard = courtyards(fp)
    if not part.courtyard:
        fb = _fp_box(fp)
        if fb is not None:
            part.courtyard = {part.side: fb}
            part.basis = "bbox"
        else:
            part.basis = "none"
    try:
        part.through = _through_union(fp)
    except Exception:
        part.through = None
    if pads:
        if cu is None:
            try:
                cu = copper_layer_ids(fp.GetBoard())
            except Exception:
                cu = None
        if not isinstance(cu, dict):
            pcbnew = _layers()
            cu = {pcbnew.F_Cu: "F.Cu", pcbnew.B_Cu: "B.Cu"}
        part.pads = _pads(fp, cu)
    if with_body:
        part.body, part.body_basis = body(fp, part.side)
    return part


def read_parts(
    board: Any,
    refs: Optional[Iterable[str]] = None,
    pads: bool = False,
    with_body: bool = False,
) -> Dict[str, PartGeom]:
    want = set(refs) if refs is not None else None
    cu = copper_layer_ids(board) if pads else None
    out: Dict[str, PartGeom] = {}
    for fp in board.GetFootprints():
        try:
            ref = fp.GetReference()
            if want is not None and ref not in want:
                continue
            out[ref] = read_part(fp, pads=pads, with_body=with_body, cu=cu)
        except Exception:
            continue
    return out


@contextmanager
def posed(fp: Any, x: float, y: float, rot: Optional[float] = None, side: Optional[str] = None):
    """Put a footprint at a pose for the duration of the block (a real move, restored)."""
    pcbnew = _layers()
    pos0 = pcbnew.VECTOR2I(int(fp.GetPosition().x), int(fp.GetPosition().y))
    rot0 = fp.GetOrientationDegrees()
    side0 = fp_side(fp)
    try:
        if side and side != side0:
            flip(fp)
        fp.SetPosition(pcbnew.VECTOR2I(int(round(x * NM)), int(round(y * NM))))
        if rot is not None:
            fp.SetOrientationDegrees(float(rot))
        yield fp
    finally:
        if fp_side(fp) != side0:
            flip(fp)
        fp.SetPosition(pos0)
        fp.SetOrientationDegrees(rot0)


def flip(fp: Any) -> None:
    pcbnew = _layers()
    direction = getattr(pcbnew, "FLIP_DIRECTION_TOP_BOTTOM", None)
    if direction is not None:
        fp.Flip(fp.GetPosition(), direction)
    else:  # pragma: no cover - KiCad < 9
        fp.Flip(fp.GetPosition(), False)


# ------------------------------------------------------------------------ comparisons


def conflict(a: Any, b: Any, gap: float = 0.0) -> Optional[Any]:
    """The conflict region of two obstacles, or None.

    gap <= 0: interiors overlap by more than AREA_EPS (touching is fine). gap > 0: they
    come closer than ``gap``; the region is where both, grown by gap / 2, meet."""
    if a is None or b is None:
        return None
    if gap > 0:
        if a.distance(b) >= gap - 1e-9:
            return None
        region = a.buffer(gap / 2.0, join_style=2).intersection(b.buffer(gap / 2.0, join_style=2))
        return region if not region.is_empty else a.intersection(b).envelope
    if not a.intersects(b):
        return None
    inter = a.intersection(b)
    if inter.is_empty or inter.area <= AREA_EPS:
        return None
    return inter


def region_info(region: Any) -> Dict[str, Any]:
    x0, y0, x1, y1 = region.bounds
    return {
        "overlap_x_mm": round(x1 - x0, 3),
        "overlap_y_mm": round(y1 - y0, 3),
        "overlap_area_mm2": round(region.area, 4),
        "bbox": {
            "x1": round(x0, 3),
            "y1": round(y0, 3),
            "x2": round(x1, 3),
            "y2": round(y1, 3),
            "unit": "mm",
        },
    }


def pair_conflict(a: PartGeom, b: PartGeom, gap: float = 0.0) -> Optional[Tuple[str, Any, bool]]:
    """(side, region, throughHole) of the largest conflict of two parts, or None."""
    best = None
    for side in SIDES:
        ga, gb = a.obstacle(side), b.obstacle(side)
        region = conflict(ga, gb, gap)
        if region is None:
            continue
        thru = side not in a.courtyard or side not in b.courtyard
        if best is None or region.area > best[1].area:
            best = (side, region, thru)
    return best


def overlaps(
    parts: Sequence[PartGeom],
    gap: float = 0.0,
    report: Optional[Iterable[str]] = None,
) -> List[Dict[str, Any]]:
    """Every conflicting pair (a < b by reference); with ``report`` only the pairs that
    involve one of those refs (every other part still counts as an obstacle, #92)."""
    want = set(report) if report is not None else None
    out: List[Dict[str, Any]] = []
    by_side: Dict[str, Tuple[List[PartGeom], List[Any]]] = {s: ([], []) for s in SIDES}
    for p in parts:
        for s in SIDES:
            g = p.obstacle(s)
            if g is not None:
                by_side[s][0].append(p)
                by_side[s][1].append(g.buffer(gap / 2.0, join_style=2) if gap > 0 else g)
    seen: set = set()
    for s in SIDES:
        plist, geoms = by_side[s]
        if not plist:
            continue
        tree = shapely.STRtree(geoms)
        for i, p in enumerate(plist):
            if want is not None and p.ref not in want:
                continue
            for j in tree.query(geoms[i]):
                j = int(j)
                if j == i:
                    continue
                q = plist[j]
                if want is not None and q.ref in want and q.ref < p.ref:
                    continue  # reported from q's side
                key = tuple(sorted((p.ref, q.ref)))
                if key in seen:
                    continue
                hit = pair_conflict(p, q, gap)
                if hit is None:
                    continue
                seen.add(key)
                side, region, thru = hit
                a, b = key
                entry = {"a": a, "b": b, "side": side, **region_info(region)}
                if thru:
                    entry["throughHole"] = True
                out.append(entry)
    out.sort(key=lambda e: (e["a"], e["b"]))
    return out


def conflicts_of(
    part: PartGeom, others: Sequence[PartGeom], gap: float = 0.0
) -> List[Tuple[str, str, Any]]:
    """(other ref, side, region) for each part ``part`` conflicts with."""
    out = []
    for o in others:
        if o.ref == part.ref:
            continue
        hit = pair_conflict(part, o, gap)
        if hit is not None:
            out.append((o.ref, hit[0], hit[1]))
    return out


# ------------------------------------------------------------------------ copper


class CopperIndex:
    """Board copper (tracks, arcs, vias, pads) per copper layer, as shapely geometry.

    ``items[i] = {"kind", "net", "layer", "geom", "uuid", "ref"?, "locked"?}``. Pads of
    ``exclude_refs`` are left out (the part being placed), and tracks / vias whose uuid
    is in ``exclude_uuids`` (e.g. its own stubs, which a move rips)."""

    def __init__(
        self,
        board: Any,
        exclude_refs: Iterable[str] = (),
        layers: Optional[Iterable[str]] = None,
        region: Optional[Tuple[float, float, float, float]] = None,
        pads: bool = True,
        exclude_uuids: Iterable[str] = (),
    ):
        pcbnew = _layers()
        skip_uuids = set(exclude_uuids)
        cu = copper_layer_ids(board)
        want_layers = set(layers) if layers is not None else set(cu.values())
        skip = set(exclude_refs)
        self.items: List[Dict[str, Any]] = []
        via_t = getattr(pcbnew, "PCB_VIA_T", None)
        arc_t = getattr(pcbnew, "PCB_ARC_T", None)

        def near(g: Any) -> bool:
            if region is None:
                return True
            b = g.bounds
            return not (
                b[2] < region[0] or b[0] > region[2] or b[3] < region[1] or b[1] > region[3]
            )

        for t in board.GetTracks():
            try:
                net = t.GetNetname() or ""
                uid = t.m_Uuid.AsString()
                if uid in skip_uuids:
                    continue
                locked = bool(t.IsLocked())
                kind = t.Type()
                if kind == via_t:
                    p = t.GetPosition()
                    try:
                        w = t.GetWidth(pcbnew.F_Cu) / NM
                    except TypeError:
                        w = t.GetWidth() / NM
                    g = Point(p.x / NM, p.y / NM).buffer(w / 2.0, 16)
                    if not near(g):
                        continue
                    for lid, name in cu.items():
                        if name in want_layers and t.IsOnLayer(lid):
                            self.items.append(
                                {"kind": "via", "net": net, "layer": name, "geom": g,
                                 "uuid": uid, "locked": locked}
                            )  # fmt: skip
                    continue
                name = cu.get(t.GetLayer()) or ""
                if not name or name not in want_layers:
                    continue
                w = t.GetWidth() / NM
                a, b = t.GetStart(), t.GetEnd()
                pts = [(a.x / NM, a.y / NM)]
                if kind == arc_t:
                    m = t.GetMid()
                    pts.append((m.x / NM, m.y / NM))
                pts.append((b.x / NM, b.y / NM))
                line = LineString(pts) if pts[0] != pts[-1] or len(pts) > 2 else Point(pts[0])
                g = line.buffer(w / 2.0, 12)
                if not near(g):
                    continue
                self.items.append(
                    {"kind": "arc" if kind == arc_t else "track", "net": net, "layer": name,
                     "geom": g, "uuid": uid, "locked": locked}
                )  # fmt: skip
            except Exception:
                continue
        if pads:
            for fp in board.GetFootprints():
                ref = fp.GetReference()
                if ref in skip:
                    continue
                for pad in fp.Pads():
                    for lid, name in cu.items():
                        if name not in want_layers:
                            continue
                        try:
                            if pad.IsOnLayer(lid) is not True:
                                continue
                        except Exception:
                            continue
                        g = pad_geom(pad, lid)
                        if g is None or not near(g):
                            continue
                        self.items.append(
                            {"kind": "pad", "net": pad.GetNetname() or "", "layer": name,
                             "geom": g, "uuid": "", "ref": f"{ref}.{pad.GetNumber()}"}
                        )  # fmt: skip
        self._trees: Dict[str, Tuple[Any, List[int]]] = {}
        by_layer: Dict[str, List[int]] = {}
        for i, it in enumerate(self.items):
            by_layer.setdefault(it["layer"], []).append(i)
        for name, ids in by_layer.items():
            self._trees[name] = (shapely.STRtree([self.items[i]["geom"] for i in ids]), ids)

    def near(self, geom: Any, layer: str, distance: float) -> List[Dict[str, Any]]:
        entry = self._trees.get(layer)
        if entry is None:
            return []
        tree, ids = entry
        idx = tree.query(geom.buffer(max(distance, 0.0)) if distance > 0 else geom)
        return [self.items[ids[int(k)]] for k in idx]

    def pad_conflicts(
        self, part: PartGeom, clearance: Any, layers: Optional[Iterable[str]] = None
    ) -> Tuple[List[Dict[str, Any]], float]:
        """Other-net copper closer to the part's pads than the clearance, and the
        smallest margin (distance - clearance; capped at 9 mm). ``clearance`` is a
        number or a callable (net_a, net_b) -> mm."""
        want = set(layers) if layers is not None else None
        hits: List[Dict[str, Any]] = []
        slack = 9.0
        cmax = clearance if not callable(clearance) else 0.5
        for pad in part.pads:
            for layer, g in pad.layers.items():
                if want is not None and layer not in want:
                    continue
                for it in self.near(g, layer, cmax + 1.0):
                    if pad.net and it["net"] == pad.net:
                        continue
                    c = clearance(pad.net, it["net"]) if callable(clearance) else clearance
                    d = g.distance(it["geom"])
                    slack = min(slack, d - c)
                    if d < c - 1e-6:
                        hits.append(
                            {
                                "pad": f"{part.ref}.{pad.num}",
                                "net": pad.net,
                                "layer": layer,
                                "with": it.get("ref") or it["kind"],
                                "withNet": it["net"],
                                "gapMm": round(d, 3),
                                **({"short": True} if d <= 1e-6 else {}),
                                **({"uuid": it["uuid"]} if it.get("uuid") else {}),
                            }
                        )
        return hits, slack


def clearance_fn(board: Any, default: Optional[float] = None):
    """(net_a, net_b) -> clearance in mm from the project's net classes (or ``default``)."""
    if default is not None:
        d = float(default)
        return lambda a, b: d
    try:
        from utils.copper_geometry import Rules

        rules = Rules(board)
        return rules.clearance
    except Exception:
        return lambda a, b: 0.2


def default_clearance(board: Any) -> float:
    try:
        from utils.copper_geometry import Rules

        return float(Rules(board).default["clearance"])
    except Exception:
        return 0.2


def board_region(board: Any) -> Optional[Any]:
    """The board outline (holes cut out) as one geometry, or None."""
    pcbnew = _layers()
    try:
        ps = pcbnew.SHAPE_POLY_SET()
        try:
            ok = board.GetBoardPolygonOutlines(ps, False)
        except TypeError:
            ok = board.GetBoardPolygonOutlines(ps)
        if not ok:
            return None
        return poly_set_geom(ps)
    except Exception:
        return None


def keepout_areas(board: Any) -> List[Tuple[str, set, Any, Dict[str, bool]]]:
    """Rule areas (board and footprint zones): (name, side set, geom, forbids)."""
    pcbnew = _layers()
    out = []
    zones = []
    try:
        zones = list(board.Zones())
    except Exception:
        pass
    for fp in board.GetFootprints():
        try:
            zones += list(fp.Zones())
        except Exception:
            continue
    for z in zones:
        try:
            if not z.GetIsRuleArea():
                continue
            forbids = {
                "footprints": bool(z.GetDoNotAllowFootprints()),
                "pads": bool(z.GetDoNotAllowPads()),
                "tracks": bool(z.GetDoNotAllowTracks()),
                "vias": bool(z.GetDoNotAllowVias()),
            }
            sides = {s for s, lid in (("F", pcbnew.F_Cu), ("B", pcbnew.B_Cu)) if z.IsOnLayer(lid)}
            g = poly_set_geom(z.Outline())
            if g is not None:
                out.append((z.GetZoneName() or "rule area", sides, g, forbids))
        except Exception:
            continue
    return out


def outer_layer(side: str) -> str:
    return "B.Cu" if side == "B" else "F.Cu"


def iter_spiral(step: float, radius: float) -> Iterator[Tuple[float, float, float]]:
    """(dx, dy, distance) on a square grid within ``radius``, nearest first."""
    n = int(math.floor(radius / step + 1e-9))
    cells = []
    for i in range(-n, n + 1):
        for j in range(-n, n + 1):
            d = math.hypot(i * step, j * step)
            if d <= radius + 1e-9:
                cells.append((d, i * step, j * step))
    cells.sort()
    for d, dx, dy in cells:
        yield dx, dy, d
