"""Which side of the board a footprint occupies (MCP_ISSUES #63).

Courtyard / body / pad overlap checks compare two footprints only when they sit on the
same side. A through-hole part is the exception: its pins (PTH and NPTH holes) go through
the board, so they count on both sides -- a bottom part may not sit over a top
connector's pins, and vice versa.
"""

from typing import Any, List, Tuple

BBox = Tuple[float, float, float, float]

_NM = 1_000_000.0


def fp_side(fp: Any) -> str:
    """``"B"`` for a footprint on the bottom side, else ``"F"``."""
    import pcbnew

    try:
        layer = fp.GetLayer()
        b_cu = getattr(pcbnew, "B_Cu", None)
        if isinstance(layer, int) and isinstance(b_cu, int):
            return "B" if layer == b_cu else "F"
    except Exception:
        pass
    try:
        flipped = fp.IsFlipped()
        if isinstance(flipped, bool):
            return "B" if flipped else "F"
    except Exception:
        pass
    return "F"


def _attr(name: str, default: int) -> int:
    import pcbnew

    v = getattr(pcbnew, name, default)
    return v if isinstance(v, int) else default


def is_through_pad(pad: Any) -> bool:
    """A plated or non-plated through-hole pad (it occupies both sides)."""
    try:
        attr = pad.GetAttribute()
    except Exception:
        return False
    if not isinstance(attr, int):
        return False
    return attr in (_attr("PAD_ATTRIB_PTH", 0), _attr("PAD_ATTRIB_NPTH", 3))


def through_pad_boxes(fp: Any) -> List[BBox]:
    """Bounding boxes (mm) of the footprint's through-hole pads."""
    out: List[BBox] = []
    try:
        pads = list(fp.Pads())
    except Exception:
        return out
    for pad in pads:
        if not is_through_pad(pad):
            continue
        try:
            b = pad.GetBoundingBox()
            box = (b.GetLeft(), b.GetTop(), b.GetRight(), b.GetBottom())
        except Exception:
            continue
        if all(isinstance(v, (int, float)) for v in box):
            out.append(tuple(v / _NM for v in box))  # type: ignore[arg-type]
    return out


def box_overlap(a: BBox, b: BBox, margin: float = 0.0) -> bool:
    """Interiors of two boxes overlap (or come closer than ``margin``)."""
    return (
        a[0] < b[2] + margin
        and b[0] < a[2] + margin
        and a[1] < b[3] + margin
        and b[1] < a[3] + margin
    )
