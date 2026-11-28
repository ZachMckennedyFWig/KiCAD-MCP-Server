"""Two-corner rectangles in either spelling the tools use (MCP_ISSUES #34).

Most tools take a region as ``{x1, y1, x2, y2}``; ``query_region`` (and the
regions of ``net_report``) take ``{x0, y0, x1, y1}``. So ``x1`` meant the left
edge in one tool and the right edge in another. Every rectangle parser goes
through here and accepts both: the spelling is told apart by ``x2``/``y2``
versus ``x0``/``y0``, and a mix of the two is refused rather than guessed.
Corners may be given in any order.
"""

from typing import Any, Mapping, Optional, Tuple

Box = Tuple[float, float, float, float]

SPELLINGS = "{x1, y1, x2, y2} or {x0, y0, x1, y1} (mm, any two opposite corners)"

_NEW = ("x1", "y1", "x2", "y2")
_OLD = ("x0", "y0", "x1", "y1")


def rect_keys(value: Mapping[str, Any]) -> Optional[Tuple[str, str, str, str]]:
    """The corner keys ``value`` uses, or None when it names no rectangle.

    Raises ValueError when it mixes the two spellings.
    """
    has_new = "x2" in value or "y2" in value
    has_old = "x0" in value or "y0" in value
    if has_new and has_old:
        raise ValueError(f"rectangle mixes x0/y0 with x2/y2; use {SPELLINGS}")
    if has_new:
        return _NEW
    if has_old:
        return _OLD
    if all(k in value for k in ("x1", "y1")):
        # x1/y1 alone: the second corner is missing in either spelling.
        raise ValueError(f"rectangle has only one corner (x1, y1); use {SPELLINGS}")
    return None


def rect_from_mapping(value: Mapping[str, Any]) -> Optional[Box]:
    """``(xmin, ymin, xmax, ymax)`` in mm, or None when ``value`` names no rectangle.

    Raises ValueError for a missing corner value, a non-number or mixed spellings.
    """
    keys = rect_keys(value)
    if keys is None:
        return None
    try:
        a, b, c, d = (float(value[k]) for k in keys)
    except KeyError as exc:
        raise ValueError(f"rectangle is missing {exc.args[0]}; use {SPELLINGS}") from None
    except (TypeError, ValueError):
        raise ValueError(f"rectangle corners must be numbers in mm; use {SPELLINGS}") from None
    return (min(a, c), min(b, d), max(a, c), max(b, d))
