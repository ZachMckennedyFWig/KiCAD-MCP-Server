"""Summary-first reply and board-only guards for ``sync_schematic_to_board``.

A 372-footprint sync used to answer with every pad-net change (1420 entries) and every updated
footprint: 117 KB that a ``job_status`` call could not even return (MCP_ISSUES Part 4 #1). The
reply is now counts plus the first ``limit`` items of each list (``detail="full"`` for all), with
pad mismatches split into *named* pads (a pad number the symbol has no pin for: the real problems,
listed first) and *unnamed* pads (paste apertures, thermal/NPTH pads with an empty number), which
are only counted.

``board_only_reason`` decides which footprints without a schematic symbol are never deleted by
``deleteUnusedFootprints: true`` (Part 4 #10: 23 mounting holes were deleted).
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional, Tuple

from utils.summarize import group_counts


def _attr(module: Any, name: str) -> int:
    value = getattr(module, name, 0)
    return value if isinstance(value, int) else 0


def symbol_path(fp: Any) -> str:
    try:
        path = fp.GetPath().AsString()
    except Exception:
        return ""
    return path.strip("/") if isinstance(path, str) else ""


def board_only_reason(fp: Any, pcbnew_mod: Any) -> Optional[str]:
    """Why ``fp`` is a board-only item that must not be deleted for lacking a symbol, or None.

    Board-only: the FP_BOARD_ONLY attribute, or no symbol link at all (placed by hand on the
    board: mounting holes, fiducials, logos; Part 4 #10). A footprint that still carries a
    symbol path whose symbol is gone is *not* board-only, even when its pads just lost their
    nets or it is excluded from the BOM: its symbol was deleted, so it is deleted too
    (MCP_ISSUES #54: 20 orphans were kept as "no pad with a net").
    """
    try:
        attrs = int(fp.GetAttributes())
    except Exception:
        attrs = 0
    board_only = _attr(pcbnew_mod, "FP_BOARD_ONLY")
    if board_only and attrs & board_only:
        return "board-only attribute"
    if symbol_path(fp):
        return None
    exclude_bom = _attr(pcbnew_mod, "FP_EXCLUDE_FROM_BOM")
    excluded = False
    getter = getattr(fp, "IsExcludedFromBOM", None)
    if callable(getter):
        try:
            excluded = bool(getter()) is True
        except Exception:
            excluded = False
    if excluded or (exclude_bom and attrs & exclude_bom):
        return "no symbol link, excluded from BOM (mounting hole, fiducial, logo)"
    return "no symbol link (placed on the board)"


def pad_is_unnamed(pad: Any, pcbnew_mod: Any) -> bool:
    """A pad with no number, an NPTH hole, or a pad with no copper (paste/mask aperture)."""
    try:
        if not str(pad.GetNumber()).strip():
            return True
    except Exception:
        return False
    npth = _attr(pcbnew_mod, "PAD_ATTRIB_NPTH")
    try:
        if npth and pad.GetAttribute() == npth:
            return True
    except Exception:
        pass
    try:
        layers = pad.GetLayerSet()
        if hasattr(layers, "CuStack") and len(list(layers.CuStack())) == 0:
            return True
    except Exception:
        pass
    return False


def _limited(items: List[Any], limit: Optional[int]) -> Tuple[List[Any], bool]:
    shown = items if limit is None else items[:limit]
    return shown, len(shown) < len(items)


def summarize_sync_lists(
    result: Dict[str, Any], lists: Dict[str, List[Any]], limit: Optional[int]
) -> None:
    """Put each list in ``result`` cut to ``limit``, with ``<key>_count`` and a truncation note."""
    truncated = []
    for key, items in lists.items():
        shown, cut = _limited(list(items), limit)
        result[key] = shown
        result[f"{key}_count"] = len(items)
        if cut:
            truncated.append(key)
    if truncated:
        result["truncated"] = truncated
        result["hint"] = (
            f"Lists show the first {limit} items; pass detail='full' (or a larger limit) "
            "for all of them. Counts are always complete."
        )


def sample(items: List[str], limit: Optional[int]) -> str:
    shown, cut = _limited(items, limit if limit is not None else None)
    text = ", ".join(shown)
    if cut:
        text += f", ... ({len(items) - len(shown)} more)"
    return text


def pad_change_groups(changes: List[Tuple[str, str, str, str]], top: int = 10) -> Dict[str, int]:
    """Changed pads per new net, largest first: {"GND": 52, "+3V3": 20, ...}."""
    return group_counts(changes, lambda c: c[3] or "(no net)", top)
