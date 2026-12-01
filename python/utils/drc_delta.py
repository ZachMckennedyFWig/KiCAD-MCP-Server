"""DRC before/after a finishing step: which errors are new, which items they name, new opens.

The DRC-driven finishing tools (``widen_tracks {toClassWidth}``, ``fix_via_in_pad {mode:
'nudge'}``, ``repair_slivers``) change many items at once, run KiCad's DRC once on a staged copy
of the in-memory board (``utils.route_audit.drc_report_for_board``, zones refilled) and revert
only the changes a *new* error names. This module holds that bookkeeping.

Public API::

    board_violations(board, board_path=None, timeout=900) -> (violations | None, info)
        kicad-cli DRC (zones refilled) on a staged copy; violations flattened like run_drc's
        (``route_audit.report_violations``). Tests monkeypatch this function.
    key(v) -> (type, frozenset(item uuids))          identity of one violation
    errors(violations) -> [error-severity violations other than unconnected/parity]
    new_errors(before, after, types=None) -> [violations of ``after`` not in ``before``]
        (multiset difference by key; ``types`` limits the result to those violation types)
    named(violations) -> {uuid}
    real_unconnected(violations, board=None, board_path=None) -> [unconnected items that do not
        cross board outlines]
    new_open_points(before, after, board=None, board_path=None) -> [(x, y)] of new real opens
    metrics(violations, board=None, board_path=None) -> {realOpens, unconnected, crossesBoards,
        drcErrors: {type: n}, drcErrorCount}  (``utils.keep_rule`` metric names)
    parse_clearance(message) -> (required mm, actual mm) | None
    near(points, x, y, radius) -> bool

``REVERT_TYPES`` are the error types a copper change is reverted for (the lab's E17 set).
"""

from __future__ import annotations

import math
import re
from collections import Counter
from typing import Any, Dict, FrozenSet, Iterable, List, Optional, Sequence, Set, Tuple

#: Error types that revert a copper change named in them (spec 3.1).
REVERT_TYPES = (
    "clearance",
    "shorting_items",
    "tracks_crossing",
    "copper_edge_clearance",
    "hole_clearance",
    "track_dangling",
)
#: ... plus the via-specific ones a moved via can cause (spec 3.2, lab E20).
VIA_REVERT_TYPES = REVERT_TYPES + ("hole_to_hole", "via_dangling", "drilled_holes_too_close")

Key = Tuple[str, FrozenSet[str]]


def board_violations(
    board: Any, board_path: Optional[str] = None, timeout: float = 900
) -> Tuple[Optional[List[Dict[str, Any]]], Dict[str, Any]]:
    """kicad-cli DRC of the in-memory board (staged copy, zones refilled)."""
    from utils import route_audit

    report, info = route_audit.drc_report_for_board(board, board_path, timeout=timeout)
    if report is None:
        return None, info
    return route_audit.report_violations(report), info


def _is_unconnected(v: Dict[str, Any]) -> bool:
    return v.get("type") == "unconnected_items" or v.get("category") == "unconnected_items"


def key(v: Dict[str, Any]) -> Key:
    uuids = frozenset(str(it.get("uuid")) for it in (v.get("items") or []) if it.get("uuid"))
    return (str(v.get("type", "unknown")), uuids)


def errors(violations: Iterable[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Error-severity violations, without unconnected items and schematic parity."""
    return [
        v
        for v in violations
        if v.get("severity", "error") == "error"
        and not _is_unconnected(v)
        and v.get("category") != "schematic_parity"
    ]


def new_errors(
    before: Sequence[Dict[str, Any]],
    after: Sequence[Dict[str, Any]],
    types: Optional[Iterable[str]] = None,
) -> List[Dict[str, Any]]:
    """Errors of ``after`` that ``before`` did not have (multiset difference by key)."""
    left = Counter(key(v) for v in errors(before))
    wanted = set(types) if types is not None else None
    out: List[Dict[str, Any]] = []
    for v in errors(after):
        k = key(v)
        if left[k] > 0:
            left[k] -= 1
            continue
        if wanted is None or k[0] in wanted:
            out.append(v)
    return out


def named(violations: Iterable[Dict[str, Any]]) -> Set[str]:
    out: Set[str] = set()
    for v in violations:
        for it in v.get("items") or []:
            if it.get("uuid"):
                out.add(str(it["uuid"]))
    return out


def real_unconnected(
    violations: Sequence[Dict[str, Any]], board: Any = None, board_path: Optional[str] = None
) -> List[Dict[str, Any]]:
    """Unconnected items whose pads lie in one board outline (cable gaps dropped)."""
    unconnected = [v for v in violations if _is_unconnected(v)]
    if board is None or not unconnected:
        return unconnected
    try:
        from utils.board_outlines import split_cross_board

        _cross, real = split_cross_board(unconnected, board, board_path=board_path)
        return list(real)
    except Exception:
        return unconnected


def _points(v: Dict[str, Any]) -> List[Tuple[float, float]]:
    out = []
    for it in v.get("items") or []:
        pos = it.get("pos") or {}
        try:
            out.append((float(pos["x"]), float(pos["y"])))
        except (KeyError, TypeError, ValueError):
            continue
    return out


def new_open_points(
    before: Sequence[Dict[str, Any]],
    after: Sequence[Dict[str, Any]],
    board: Any = None,
    board_path: Optional[str] = None,
) -> List[Tuple[float, float]]:
    """Item positions of the real unconnected items of ``after`` not in ``before`` (by key)."""
    left = Counter(key(v) for v in real_unconnected(before, board, board_path))
    pts: List[Tuple[float, float]] = []
    for v in real_unconnected(after, board, board_path):
        k = key(v)
        if left[k] > 0:
            left[k] -= 1
            continue
        pts += _points(v)
    return pts


def metrics(
    violations: Sequence[Dict[str, Any]], board: Any = None, board_path: Optional[str] = None
) -> Dict[str, Any]:
    """Keep-rule metrics (``utils.keep_rule`` names) of one DRC result."""
    unconnected = [v for v in violations if _is_unconnected(v)]
    real = real_unconnected(violations, board, board_path)
    by_type: Dict[str, int] = {}
    for v in errors(violations):
        t = str(v.get("type", "unknown"))
        by_type[t] = by_type.get(t, 0) + 1
    return {
        "realOpens": len(real),
        "unconnected": len(unconnected),
        "crossesBoards": len(unconnected) - len(real),
        "drcErrors": dict(sorted(by_type.items(), key=lambda kv: (-kv[1], kv[0]))),
        "drcErrorCount": sum(by_type.values()),
    }


def short_metrics(m: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """The compact form a reply carries: realOpens, drcErrorCount, drcErrors."""
    if m is None:
        return None
    return {k: m.get(k) for k in ("realOpens", "drcErrorCount", "drcErrors")}


_CLEARANCE = re.compile(r"clearance\s+([0-9.]+)\s*mm;\s*actual\s+([0-9.]+)\s*mm", re.IGNORECASE)


def parse_clearance(message: str) -> Optional[Tuple[float, float]]:
    """(required, actual) mm from a DRC clearance message, e.g. ``Clearance violation
    (netclass 'Default' clearance 0.1500 mm; actual 0.1481 mm)``."""
    m = _CLEARANCE.search(str(message or ""))
    if not m:
        return None
    try:
        return float(m.group(1)), float(m.group(2))
    except ValueError:
        return None


def near(points: Iterable[Tuple[float, float]], x: float, y: float, radius: float) -> bool:
    return any(math.hypot(px - x, py - y) <= radius for px, py in points)
