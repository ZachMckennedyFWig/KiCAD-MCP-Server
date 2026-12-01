"""Board outlines and cross-board (cable) nets (MCP_ISSUES #70, wishlist "crossesBoards").

A panel of several boards (main + UI joined by an FFC) has one closed Edge.Cuts outline per
board. A net with pads on two boards always keeps one "missing connection" across the gap:
the cable closes it, not copper. Routing tools must not pick that pair, and DRC summaries must
not count it as a real open. This module tells them which pairs those are.

Public API (stable; other modules build on it)::

    Outline                      one closed board outline: id, points, holes, bbox, area
    board_outlines(board, pcbnew=None) -> [Outline]
        Edge.Cuts outlines as KiCad builds them (GetBoardPolygonOutlines), ids 0..n-1 in a
        stable order (top-to-bottom, then left-to-right by bounding box).
    OutlineIndex(outlines, tol_mm=2.0)
        .for_board(board) -> OutlineIndex                       (classmethod)
        .outline_of(x, y) -> int | None   containing outline; else the nearest one within
                                          tol_mm (overhanging connectors); else None
        .multi -> bool                    two or more outlines
        .crosses(a_xy, b_xy) -> bool      both ends known and in different outlines
    pad_outline(pad, index) -> int | None
    pads_by_outline(board, net, index=None) -> {outline id | None: ["REF.PAD", ...]}
    cross_board_nets(board, index=None, board_path=None, configured=True)
        -> {net: [outline ids]}          nets with pads in two or more outlines, plus the nets
                                          the project setting names (see below)
    configured_cross_board_nets(board, board_path=None) -> ([net], [warning])
    item_outline(item, index, board=None) -> int | None      a kicad-cli DRC report item
    violation_crosses_boards(v, index, board=None, configured=()) -> bool
    split_cross_board(violations, board=None, index=None, board_path=None)
        -> (cross-board unconnected items, everything else)
    unconnected_counts(violations, board=None, index=None, board_path=None)
        -> {"unconnected", "crossesBoards", "realOpens", "crossNets"}

When a missing connection is "open by design" (``crossesBoards``):

* Geometry decides whenever the board has two or more outlines: the two ends lie in different
  outlines. A pad is placed by its position (an overhanging pad goes to the nearest outline
  within ``tol_mm``); a DRC item by its reported position, falling back to the board item it
  names (a zone that starts off the board edge is placed by its first corner inside one).
* The project setting ``crossBoardNets`` is the one ``fab_package`` already reads and saves
  (``fabPackage.crossBoardNets`` in ``<project>.kicad_mcp.json``: net names/globs, or
  connector ref groups like ``["J701", "J801"]`` meaning every net reaching two of them). It
  names cable nets for tools that split them (``cross_board_nets``). On a board with a single
  outline, where geometry cannot tell the boards apart, every unconnected DRC item of such a
  net counts as cross-board (``fab_package``'s rule); routing tools do not skip anything then.
"""

from __future__ import annotations

import importlib
import logging
import re
from typing import Any, Dict, Iterable, List, Optional, Sequence, Set, Tuple

from utils import copper_geometry as cg

logger = logging.getLogger("kicad_interface")

#: How far outside every outline a pad / item may sit and still belong to the nearest one (mm).
DEFAULT_TOLERANCE_MM = 2.0

Point = Tuple[float, float]

_NET_IN_DESC = re.compile(r"\[([^\]]*)\]")


class Outline:
    """One closed board outline (mm): outer ring, holes, bounding box."""

    def __init__(self, oid: int, points: List[Point], holes: Optional[List[List[Point]]] = None):
        self.id = oid
        self.points = points
        self.holes = holes or []
        xs = [p[0] for p in points] or [0.0]
        ys = [p[1] for p in points] or [0.0]
        self.bbox = (min(xs), min(ys), max(xs), max(ys))
        area = 0.0
        n = len(points)
        for i in range(n):
            x1, y1 = points[i]
            x2, y2 = points[(i + 1) % n]
            area += x1 * y2 - x2 * y1
        self.area = abs(area) / 2.0

    def contains(self, x: float, y: float) -> bool:
        """Inside the outer ring (holes ignored: a pad in a cut-out still is this board's)."""
        b = self.bbox
        if not (b[0] - 1e-9 <= x <= b[2] + 1e-9 and b[1] - 1e-9 <= y <= b[3] + 1e-9):
            return False
        return cg.point_in_polygon(x, y, self.points)

    def distance(self, x: float, y: float) -> float:
        return cg.poly_point_dist(x, y, self.points)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "id": self.id,
            "bbox": [round(v, 3) for v in self.bbox],
            "areaMm2": round(self.area, 1),
            "holes": len(self.holes),
        }

    def __repr__(self) -> str:
        return f"Outline({self.id}, bbox={tuple(round(v, 2) for v in self.bbox)})"


def board_outlines(board: Any, pcbnew: Any = None) -> List[Outline]:
    """The board's closed Edge.Cuts outlines, ids in a stable order (see module docstring).

    Empty when KiCad cannot build them (no or open Edge.Cuts)."""
    if pcbnew is None:  # imported here: keeps this module importable without KiCad
        pcbnew = importlib.import_module("pcbnew")
    try:
        ps = pcbnew.SHAPE_POLY_SET()
        try:
            board.GetBoardPolygonOutlines(ps, True)
        except TypeError:
            board.GetBoardPolygonOutlines(ps)
        raw = []
        for i in range(ps.OutlineCount()):
            pts = cg._poly_points(ps.COutline(i))
            holes = [cg._poly_points(ps.CHole(i, j)) for j in range(ps.HoleCount(i))]
            if len(pts) >= 3:
                raw.append((pts, holes))
    except Exception as exc:
        logger.debug(f"board outlines unavailable: {exc}")
        return []
    raw.sort(key=lambda r: (round(min(p[1] for p in r[0]), 3), round(min(p[0] for p in r[0]), 3)))
    return [Outline(i, pts, holes) for i, (pts, holes) in enumerate(raw)]


class OutlineIndex:
    """Point -> outline lookups over a board's outlines."""

    def __init__(self, outlines: Sequence[Outline], tol_mm: float = DEFAULT_TOLERANCE_MM):
        self.outlines = list(outlines)
        self.tol_mm = float(tol_mm)

    @classmethod
    def for_board(
        cls, board: Any, pcbnew: Any = None, tol_mm: float = DEFAULT_TOLERANCE_MM
    ) -> "OutlineIndex":
        return cls(board_outlines(board, pcbnew), tol_mm)

    def __len__(self) -> int:
        return len(self.outlines)

    @property
    def multi(self) -> bool:
        return len(self.outlines) >= 2

    def outline_of(self, x: float, y: float) -> Optional[int]:
        if not self.outlines:
            return None
        for o in self.outlines:
            if o.contains(x, y):
                return o.id
        best: Optional[Tuple[float, int]] = None
        for o in self.outlines:
            d = o.distance(x, y)
            if d <= self.tol_mm and (best is None or d < best[0]):
                best = (d, o.id)
        return best[1] if best else None

    def crosses(self, a: Optional[Point], b: Optional[Point]) -> bool:
        if not self.multi or a is None or b is None:
            return False
        oa, ob = self.outline_of(*a), self.outline_of(*b)
        return oa is not None and ob is not None and oa != ob

    def to_list(self) -> List[Dict[str, Any]]:
        return [o.to_dict() for o in self.outlines]


# ---------------------------------------------------------------------------
# Pads and nets
# ---------------------------------------------------------------------------


def _pad_xy(pad: Any) -> Point:
    p = pad.GetPosition()
    return (p.x / cg.NM, p.y / cg.NM)


def _pad_label(pad: Any) -> str:
    try:
        return f"{pad.GetParentFootprint().GetReference()}.{pad.GetNumber()}"
    except Exception:
        return "?"


def pad_outline(pad: Any, index: OutlineIndex) -> Optional[int]:
    """The outline a pad lies in (None when it is outside every outline)."""
    try:
        return index.outline_of(*_pad_xy(pad))
    except Exception:
        return None


def pads_by_outline(
    board: Any, net: str, index: Optional[OutlineIndex] = None
) -> Dict[Optional[int], List[str]]:
    """``{outline id | None: ["REF.PAD", ...]}`` for the pads of ``net``."""
    index = index if index is not None else OutlineIndex.for_board(board)
    out: Dict[Optional[int], List[str]] = {}
    for fp in board.GetFootprints():
        for pad in fp.Pads():
            if pad.GetNetname() != net:
                continue
            out.setdefault(pad_outline(pad, index), []).append(_pad_label(pad))
    return {k: sorted(v) for k, v in out.items()}


def configured_cross_board_nets(
    board: Any, board_path: Optional[str] = None
) -> Tuple[List[str], List[str]]:
    """(nets, warnings) named by the project's ``fabPackage.crossBoardNets`` setting (the one
    ``fab_package`` saves), resolved to the board's net names."""
    path = board_path
    if not path:
        try:
            path = board.GetFileName() or None
        except Exception:
            path = None
    if not path:
        return [], []
    try:
        from utils import mcp_project_settings

        spec = mcp_project_settings.cross_board_nets(str(path))
    except Exception:
        return [], []
    if not spec:
        return [], []
    board_fps: Dict[str, Dict[str, Any]] = {}
    all_nets: Set[str] = set()
    for fp in board.GetFootprints():
        pads = []
        for pad in fp.Pads():
            net = pad.GetNetname() or ""
            pads.append({"net": net})
            if net:
                all_nets.add(net)
        board_fps[fp.GetReference()] = {"pads": pads}
    from commands.fab_package import cross_board_nets as resolve_spec
    from utils.standards_profile import net_matches_any

    patterns, warnings = resolve_spec(spec, board_fps)
    nets = sorted(n for n in all_nets if net_matches_any(n, patterns))
    return nets, warnings


def cross_board_nets(
    board: Any,
    index: Optional[OutlineIndex] = None,
    board_path: Optional[str] = None,
    configured: bool = True,
) -> Dict[str, List[int]]:
    """``{net: [outline ids its pads lie in]}`` for every net with pads in two or more outlines,
    plus (``configured``) the nets of the project's ``crossBoardNets`` setting. Use it to split a
    cable net into one sub-net per board (``pads_by_outline`` gives the pads of each piece)."""
    index = index if index is not None else OutlineIndex.for_board(board)
    seen: Dict[str, Set[int]] = {}
    if index.multi:
        for fp in board.GetFootprints():
            for pad in fp.Pads():
                net = pad.GetNetname()
                if not net:
                    continue
                oid = pad_outline(pad, index)
                if oid is not None:
                    seen.setdefault(net, set()).add(oid)
    out = {n: sorted(ids) for n, ids in seen.items() if len(ids) >= 2}
    if configured:
        nets, _ = configured_cross_board_nets(board, board_path)
        for n in nets:
            if n not in out:
                out[n] = sorted(seen.get(n) or [])
    return dict(sorted(out.items()))


# ---------------------------------------------------------------------------
# DRC report items
# ---------------------------------------------------------------------------


def _item_xy(item: Dict[str, Any]) -> Optional[Point]:
    pos = item.get("pos")
    if isinstance(pos, dict) and "x" in pos and "y" in pos:
        try:
            return (float(pos["x"]), float(pos["y"]))
        except (TypeError, ValueError):
            return None
    return None


def _zone_outline(board: Any, uuid: str, index: OutlineIndex) -> Optional[int]:
    """The outline a zone belongs to: its first corner inside an outline."""
    try:
        for z in board.Zones():
            if z.m_Uuid.AsString() != uuid:
                continue
            outline = z.Outline()
            for i in range(outline.OutlineCount()):
                chain = outline.COutline(i)
                for k in range(chain.PointCount()):
                    p = chain.CPoint(k)
                    x, y = p.x / cg.NM, p.y / cg.NM
                    for o in index.outlines:
                        if o.contains(x, y):
                            return o.id
            return None
    except Exception:
        return None
    return None


def item_outline(item: Dict[str, Any], index: OutlineIndex, board: Any = None) -> Optional[int]:
    """The outline of one item of a kicad-cli DRC violation (``{description, uuid, pos}``)."""
    xy = _item_xy(item)
    oid = index.outline_of(*xy) if xy is not None else None
    desc = str(item.get("description", ""))
    if desc.startswith("Zone") and board is not None and item.get("uuid"):
        inside = xy is not None and any(o.contains(*xy) for o in index.outlines)
        if not inside:
            zoid = _zone_outline(board, str(item["uuid"]), index)
            if zoid is not None:
                return zoid
    return oid


def violation_nets(v: Dict[str, Any]) -> List[str]:
    nets = []
    for it in v.get("items") or []:
        m = _NET_IN_DESC.search(str(it.get("description", "")))
        if m and m.group(1) not in nets:
            nets.append(m.group(1))
    return nets


def _is_unconnected(v: Dict[str, Any]) -> bool:
    return v.get("type") == "unconnected_items" or v.get("category") == "unconnected_items"


def violation_crosses_boards(
    v: Dict[str, Any],
    index: OutlineIndex,
    board: Any = None,
    configured: Iterable[str] = (),
) -> bool:
    """Whether a DRC ``unconnected_items`` violation joins two boards (open by design)."""
    if not _is_unconnected(v):
        return False
    items = (v.get("items") or [])[:2]
    if index.multi:
        if len(items) < 2:
            return False
        oa = item_outline(items[0], index, board)
        ob = item_outline(items[1], index, board)
        return oa is not None and ob is not None and oa != ob
    conf = set(configured)
    if not conf:
        return False
    nets = violation_nets(v)
    return bool(nets) and all(n in conf for n in nets)


def split_cross_board(
    violations: Sequence[Dict[str, Any]],
    board: Any = None,
    index: Optional[OutlineIndex] = None,
    board_path: Optional[str] = None,
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """(cross-board unconnected items, all other violations). Without a board and an index
    nothing is cross-board."""
    if index is None:
        if board is None:
            return [], list(violations)
        index = OutlineIndex.for_board(board)
    configured: List[str] = []
    if not index.multi and board is not None:
        configured, _ = configured_cross_board_nets(board, board_path)
    cross, rest = [], []
    for v in violations:
        if violation_crosses_boards(v, index, board, configured):
            cross.append(v)
        else:
            rest.append(v)
    return cross, rest


def unconnected_counts(
    violations: Sequence[Dict[str, Any]],
    board: Any = None,
    index: Optional[OutlineIndex] = None,
    board_path: Optional[str] = None,
) -> Dict[str, Any]:
    """``{unconnected, crossesBoards, realOpens, crossNets}`` over a DRC violation list
    (only the ``unconnected_items`` entries count)."""
    unconnected = [v for v in violations if _is_unconnected(v)]
    cross, _ = split_cross_board(unconnected, board, index, board_path)
    nets: Dict[str, int] = {}
    for v in cross:
        for n in violation_nets(v) or ["?"]:
            nets[n] = nets.get(n, 0) + 1
    return {
        "unconnected": len(unconnected),
        "crossesBoards": len(cross),
        "realOpens": len(unconnected) - len(cross),
        "crossNets": dict(sorted(nets.items(), key=lambda kv: (-kv[1], kv[0]))),
    }


def pair_crosses(a: Any, b: Any, index: OutlineIndex) -> bool:
    """Whether two pads lie in different outlines."""
    if not index.multi:
        return False
    try:
        return index.crosses(_pad_xy(a), _pad_xy(b))
    except Exception:
        return False
