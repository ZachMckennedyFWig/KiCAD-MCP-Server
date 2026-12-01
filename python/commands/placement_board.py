"""Read a pcbnew board into the plain data ``placement_geom`` works on.

The only placement module that calls pcbnew getters. Coordinates in mm.
"""

import logging
from typing import Any, Dict, List, Optional, Sequence, Tuple

import pcbnew
from commands import placement_geom as pg
from utils import poly2d as g
from utils.board_side import through_pad_boxes

logger = logging.getLogger("kicad_interface")

NM = 1_000_000.0


def mm(v: float) -> float:
    return v / NM


def nm(v: float) -> int:
    return int(round(float(v) * NM))


def vec(x: float, y: float) -> Any:
    return pcbnew.VECTOR2I(nm(x), nm(y))


def copy_vec(v: Any) -> Any:
    """A detached VECTOR2I: SWIG getters may return a view into the item."""
    return pcbnew.VECTOR2I(int(v.x), int(v.y))


def xy(v: Any) -> Tuple[float, float]:
    return v.x / NM, v.y / NM


def uuid(item: Any) -> Optional[str]:
    try:
        u = item.m_Uuid.AsString()
        return u if isinstance(u, str) else None
    except Exception:
        return None


def is_back(fp: Any) -> bool:
    try:
        return fp.GetLayer() == pcbnew.B_Cu
    except Exception:
        return False


def _bbox_mm(box: Any) -> Tuple[float, float, float, float]:
    return mm(box.GetLeft()), mm(box.GetTop()), mm(box.GetRight()), mm(box.GetBottom())


def _fp_bbox(fp: Any) -> Tuple[float, float, float, float]:
    try:
        box = fp.GetBoundingBox(False)
    except TypeError:
        box = fp.GetBoundingBox()
    return _bbox_mm(box)


def pad_info(pad: Any) -> Dict[str, Any]:
    x, y = xy(pad.GetPosition())
    x0, y0, x1, y1 = _bbox_mm(pad.GetBoundingBox())
    try:
        attr = int(pad.GetAttribute())
    except Exception:
        attr = -1
    npth = getattr(pcbnew, "PAD_ATTRIB_NPTH", 3)
    return {
        "num": str(pad.GetNumber()),
        "net": pad.GetNetname() or "",
        "x": x,
        "y": y,
        "w": max(x1 - x0, 0.0),
        "h": max(y1 - y0, 0.0),
        "angle": 0.0,
        "npth": attr == npth,
        "bbox": (x0, y0, x1, y1),
        # Schematic pin electrical type / name, carried by pads of a board synced from
        # the schematic ("" otherwise; schematic_pin_roles fills them from the sheets).
        "pinType": _pad_str(pad, "GetPinType"),
        "pinName": _pad_str(pad, "GetPinFunction"),
    }


def _pad_str(pad: Any, getter: str) -> str:
    try:
        v = getattr(pad, getter)()
    except Exception:
        return ""
    return v if isinstance(v, str) else ""


def courtyard(fp: Any) -> Tuple[pg.Shape, str]:
    """The footprint's courtyard on its own side; else the other side's; else the pad
    extents (+0.25 mm); else its bounding box."""
    layers = (pcbnew.B_CrtYd, pcbnew.F_CrtYd) if is_back(fp) else (pcbnew.F_CrtYd, pcbnew.B_CrtYd)
    for layer in layers:
        try:
            polys = [o for o, _ in g.swig_poly_points(fp.GetCourtyard(layer))]
        except Exception:
            polys = []
        if polys:
            return pg.Shape(polys), "courtyard"
    boxes = []
    for pad in fp.Pads():
        try:
            boxes.append(_bbox_mm(pad.GetBoundingBox()))
        except Exception:
            pass
    if boxes:
        x0 = min(b[0] for b in boxes) - 0.25
        y0 = min(b[1] for b in boxes) - 0.25
        x1 = max(b[2] for b in boxes) + 0.25
        y1 = max(b[3] for b in boxes) + 0.25
        return pg.Shape.rect(x0, y0, x1, y1), "pads"
    return pg.Shape.rect(*_fp_bbox(fp)), "bbox"


def sheet_of(fp: Any) -> str:
    for getter in ("GetSheetname", "GetSheetfile"):
        try:
            v = getattr(fp, getter)()
            if isinstance(v, str) and v:
                return v
        except Exception:
            pass
    return ""


def sheet_path_of(fp: Any) -> str:
    """The hierarchical sheet instance of a footprint's symbol: its board path
    (``/sheet-uuid/.../symbol-uuid``) without the symbol; "" on the root sheet or for a
    footprint placed by hand (no path)."""
    try:
        path = fp.GetPath().AsString()
    except Exception:
        return ""
    if not isinstance(path, str) or "/" not in path.strip("/"):
        return ""
    return path.rstrip("/").rsplit("/", 1)[0]


def part_info(fp: Any, with_shape: bool = True) -> Dict[str, Any]:
    x, y = xy(fp.GetPosition())
    pads = [pad_info(p) for p in fp.Pads()]
    info: Dict[str, Any] = {
        "ref": fp.GetReference(),
        "value": fp.GetValue() if hasattr(fp, "GetValue") else "",
        "sheet": sheet_of(fp),
        "sheetPath": sheet_path_of(fp),
        "side": "B" if is_back(fp) else "F",
        "x": x,
        "y": y,
        "rot": float(fp.GetOrientationDegrees()),
        "locked": bool(fp.IsLocked()) if hasattr(fp, "IsLocked") else False,
        "attributes": _attributes(fp),
        "fpName": _fp_name(fp),
        "pads": pads,
        "padCount": len(pads),
        "fp": fp,
    }
    if with_shape:
        info["shape"], info["basis"] = courtyard(fp)
        info["shapes"] = {info["side"]: info["shape"]}
        other = pcbnew.F_CrtYd if info["side"] == "B" else pcbnew.B_CrtYd
        try:
            polys = [o for o, _ in g.swig_poly_points(fp.GetCourtyard(other))]
        except Exception:
            polys = []
        if polys and info["basis"] == "courtyard":
            info["shapes"]["F" if info["side"] == "B" else "B"] = pg.Shape(polys)
        else:
            # MCP_ISSUES #63: through-hole pins go through the board, so they are an
            # obstacle on the other side too (the courtyard itself is not).
            thru = through_pad_boxes(fp)
            if thru:
                info["shapes"]["F" if info["side"] == "B" else "B"] = pg.Shape(
                    [g.rect_polygon(*b) for b in thru]
                )
    return info


def _attributes(fp: Any) -> int:
    try:
        v = fp.GetAttributes()
        return int(v) if isinstance(v, int) else 0
    except Exception:
        return 0


def _fp_name(fp: Any) -> str:
    try:
        v = fp.GetFPID().GetLibItemName()
        v = str(v) if not isinstance(v, str) else v
        return v if "MagicMock" not in v else ""
    except Exception:
        return ""


def excluded_from_bom(part: Dict[str, Any]) -> bool:
    return bool(part.get("attributes", 0) & int(getattr(pcbnew, "FP_EXCLUDE_FROM_BOM", 0) or 0))


def side_shapes(part: Dict[str, Any]) -> Dict[str, "pg.Shape"]:
    """Courtyard per side (a footprint may have courtyards on both, e.g. a hotswap socket)."""
    return part.get("shapes") or {part["side"]: part["shape"]}


def read_parts(board: Any, with_shape: bool = True) -> List[Dict[str, Any]]:
    out = []
    for fp in board.GetFootprints():
        try:
            out.append(part_info(fp, with_shape))
        except Exception:
            logger.warning("could not read a footprint", exc_info=True)
    return out


def outline(board: Any) -> List[Tuple[g.Polygon, List[g.Polygon]]]:
    poly = pcbnew.SHAPE_POLY_SET()
    try:
        ok = board.GetBoardPolygonOutlines(poly, False)
    except TypeError:
        ok = board.GetBoardPolygonOutlines(poly)
    if not ok:
        return []
    try:
        return g.swig_poly_points(poly)
    except TypeError:
        return []


def outline_bbox(board: Any) -> Optional[Tuple[float, float, float, float]]:
    polys = outline(board)
    pts = [p for o, _ in polys for p in o]
    if pts:
        return g.bbox(pts)
    try:
        box = board.GetBoardEdgesBoundingBox()
        if box.GetWidth() > 0 and box.GetHeight() > 0:
            return _bbox_mm(box)
    except Exception:
        pass
    return None


def copper_items(board: Any, nets: Optional[set] = None) -> List[Dict[str, Any]]:
    """Tracks, arcs and vias as plain data (``obj`` keeps the pcbnew item)."""
    via_t = getattr(pcbnew, "PCB_VIA_T", None)
    arc_t = getattr(pcbnew, "PCB_ARC_T", None)
    out = []
    for t in board.GetTracks():
        net = t.GetNetname() or ""
        if nets is not None and net not in nets:
            continue
        kind = "via" if t.Type() == via_t else ("arc" if t.Type() == arc_t else "track")
        a, b = xy(t.GetStart()), xy(t.GetEnd())
        item = {
            "id": uuid(t) or str(id(t)),
            "kind": kind,
            "a": a,
            "b": b,
            "net": net,
            "obj": t,
        }
        if kind == "via":
            try:
                item["r"] = t.GetWidth(pcbnew.F_Cu) / NM / 2.0
            except TypeError:
                item["r"] = t.GetWidth() / NM / 2.0
            item["a"] = item["b"] = xy(t.GetPosition())
            item["layers"] = "all"
            item["width"] = 2 * item["r"]
        else:
            item["width"] = t.GetWidth() / NM
            item["layer"] = t.GetLayer()
        out.append(item)
    return out


def item_bbox(item: Dict[str, Any]) -> Tuple[float, float, float, float]:
    half = item.get("width", 0.0) / 2.0
    (ax, ay), (bx, by) = item["a"], item["b"]
    return min(ax, bx) - half, min(ay, by) - half, max(ax, bx) + half, max(ay, by) + half


def fab_geometry(fp: Any) -> Dict[str, List[Tuple[float, float]]]:
    """Points of the footprint's fab drawing, silkscreen and "PCB edge" markers."""
    back = is_back(fp)
    fab_layer = pcbnew.B_Fab if back else pcbnew.F_Fab
    silk_layer = pcbnew.B_SilkS if back else pcbnew.F_SilkS
    user_layers = {
        getattr(pcbnew, name)
        for name in ("Dwgs_User", "Cmts_User", "F_Fab", "B_Fab")
        if hasattr(pcbnew, name)
    }
    seg_t = getattr(pcbnew, "SHAPE_T_SEGMENT", None)
    out: Dict[str, List[Tuple[float, float]]] = {"fab": [], "silk": [], "edge": []}
    for item in fp.GraphicalItems():
        try:
            layer = item.GetLayer()
            cls = item.GetClass()
        except Exception:
            continue
        if "TEXT" in str(cls).upper():
            try:
                text = item.GetText()
            except Exception:
                text = ""
            if layer in user_layers and "EDGE" in str(text).upper():
                out["edge"].append(xy(item.GetPosition()))
            continue
        if layer not in (fab_layer, silk_layer):
            continue
        key = "fab" if layer == fab_layer else "silk"
        try:
            if seg_t is not None and item.GetShape() == seg_t:
                out[key] += [xy(item.GetStart()), xy(item.GetEnd())]
            else:
                x0, y0, x1, y1 = _bbox_mm(item.GetBoundingBox())
                out[key] += [(x0, y0), (x1, y1)]
        except Exception:
            continue
    return out


def find_footprints(board: Any, refs: Sequence[str]) -> Tuple[Dict[str, Any], List[str]]:
    found, missing = {}, []
    for ref in refs:
        fp = board.FindFootprintByReference(ref)
        if fp is None or not hasattr(fp, "GetReference"):
            missing.append(ref)
        else:
            found[ref] = fp
    return found, missing


def flip(fp: Any) -> None:
    direction = getattr(pcbnew, "FLIP_DIRECTION_TOP_BOTTOM", None)
    if direction is not None:
        fp.Flip(fp.GetPosition(), direction)
    else:  # pragma: no cover - KiCad < 9
        fp.Flip(fp.GetPosition(), False)


def board_file(board: Any) -> str:
    try:
        name = board.GetFileName()
        return name if isinstance(name, str) else ""
    except Exception:
        return ""
