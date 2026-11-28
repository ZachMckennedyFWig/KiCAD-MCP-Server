"""Guards for the track clean-up tools (``dedupe_tracks``, ``widen_tracks``; MCP_ISSUES #44).

Both tools keep clearance to other-net copper, yet a wider track next to a fine-pitch pin can
still cost a connection: the zone fill must keep clearance to the wider copper and loses the
thermal spoke that was the pin's only link to its pour (U201.19 GND on an LQFP-100 lost its
F.Cu pour when the +3V3A_MCU segments beside it went from 0.2 to 0.3 mm).

``FinePitchGuard``
    The pads of fine-pitch footprints (smallest pad-to-pad centre distance below
    ``finePitchMm``, default 0.8 mm) and a distance around them (``skipNearFinePitchMm``;
    default the project's neck-down ``withinMm`` for the segment's net class, else 1.2 mm;
    0 turns the guard off). Within it ``widen_tracks`` leaves a segment as it is and
    ``dedupe_tracks`` makes no merged segment wider than the narrowest fragment it covers.

``keep_if_no_new_unconnected``
    ``keepIf: "noNewUnconnected"``: try the width changes on the board, refill the copper
    zones next to them in memory and compare each affected net's pad clusters with the board
    before (both measured on fresh fills). Changes that split a cluster are reverted: first
    those within 2 mm of a newly unconnected pad, then within 5 mm, then all of them. The
    measurement is the routers' ``keepIf`` one (``RouterCommands._pad_clusters`` and
    ``keep_decision``); the refill is the in-memory ``ZONE_FILLER`` the finishing tools use,
    with ``finishing_geom.snapshot_fills`` / ``restore_fills`` to put the fills back when
    nothing is kept or on a dry run.
"""

from __future__ import annotations

import logging
import math
from typing import Any, Dict, Iterable, List, Optional, Sequence, Set, Tuple

from utils import copper_geometry as cg
from utils import mcp_project_settings

logger = logging.getLogger("kicad_interface")

Point = Tuple[float, float]

DEFAULT_FINE_PITCH_MM = 0.8
DEFAULT_NEAR_FINE_PITCH_MM = 1.2
KEEP_IF_MODES = ("noNewUnconnected", "none")
# revert rounds around each newly unconnected pad (mm from its centre); then everything
REVERT_RADII_MM = (2.0, 5.0)
# a zone is refilled when its bounding box comes this close to a changed segment (mm)
ZONE_MARGIN_MM = 1.0


def _num(params: Dict[str, Any], key: str) -> Optional[float]:
    val = params.get(key)
    if val is None:
        return None
    if isinstance(val, bool) or not isinstance(val, (int, float)) or not math.isfinite(val):
        raise ValueError(f"{key} must be a number of mm")
    if val < 0:
        raise ValueError(f"{key} must be >= 0 (0 turns the guard off)")
    return float(val)


def keep_if_mode(params: Dict[str, Any]) -> Optional[str]:
    """The validated keepIf mode: given, else "noNewUnconnected" unless dryRun; None = off."""
    mode = params.get("keepIf")
    if mode is None:
        return None if params.get("dryRun") else "noNewUnconnected"
    if mode not in KEEP_IF_MODES:
        raise ValueError(f'keepIf must be "noNewUnconnected" or "none" (got {mode!r})')
    return None if mode == "none" else str(mode)


# ---------------------------------------------------------------- fine-pitch guard


def footprint_pitch(centres: Sequence[Point]) -> Optional[float]:
    """Smallest distance between two distinct pad centres (None for fewer than two)."""
    best = math.inf
    for i, (x, y) in enumerate(centres):
        for x2, y2 in centres[i + 1 :]:
            d = math.hypot(x - x2, y - y2)
            if 1e-3 < d < best:
                best = d
    return best if math.isfinite(best) else None


class FinePitchGuard:
    """Where a track must not get wider: near the pads of fine-pitch footprints."""

    def __init__(
        self,
        board: Any,
        pcbnew: Any,
        cu_names: Dict[int, str],
        pitch_mm: float,
        within_mm: Optional[float],
        rules: Any = None,
    ) -> None:
        self.pitch_mm = pitch_mm
        self.within_param = within_mm
        self.rules = rules
        self.footprints = 0
        shapes: List[cg.Shape] = []
        for fp in board.GetFootprints():
            pads = list(fp.Pads())
            if len(pads) < 2:
                continue
            centres = [(cg.mm(p.GetPosition().x), cg.mm(p.GetPosition().y)) for p in pads]
            pitch = footprint_pitch(centres)
            if pitch is None or pitch >= pitch_mm - 1e-9:
                continue
            self.footprints += 1
            for pad in pads:
                try:
                    shapes += [
                        s for s in cg.pad_shapes(board, pad, pcbnew, cu_names) if s.role == "pad"
                    ]
                except Exception as exc:  # an odd pad: skip it, keep the rest
                    logger.debug(f"fine-pitch guard skipped a pad: {exc}")
        self.index = cg.SpatialIndex(shapes)
        self.max_within = within_mm if within_mm is not None else DEFAULT_NEAR_FINE_PITCH_MM
        self.project_within: Dict[str, float] = {}
        if within_mm is None:
            try:
                path = board.GetFileName()
            except Exception:
                path = None
            if path:
                for cls, spec in mcp_project_settings.neck_down(str(path)).items():
                    try:
                        w = float(spec.get("withinMm", 1.0))
                    except (AttributeError, TypeError, ValueError):
                        continue
                    if w > 0 and math.isfinite(w):
                        self.project_within[str(cls)] = w
                        self.max_within = max(self.max_within, w)

    @property
    def active(self) -> bool:
        return bool(self.index.shapes) and self.max_within > 0

    def within_for(self, net: str) -> float:
        """The guard distance for a segment of ``net`` (mm)."""
        if self.within_param is not None:
            return self.within_param
        if self.project_within and self.rules is not None:
            try:
                cls = self.rules.class_of(net)
            except Exception:
                cls = None
            if cls in self.project_within:
                return self.project_within[cls]
        return DEFAULT_NEAR_FINE_PITCH_MM

    def near(self, a: Point, b: Point, layer: str, net: str) -> Optional[str]:
        """The fine-pitch pad (``REF.PAD``) within the guard distance of segment a-b, or None."""
        r = self.within_for(net)
        if r <= 0 or not self.index.shapes:
            return None
        x0, y0 = min(a[0], b[0]) - r, min(a[1], b[1]) - r
        x1, y1 = max(a[0], b[0]) + r, max(a[1], b[1]) + r
        best: Optional[Tuple[float, str]] = None
        for s in self.index.query(x0, y0, x1, y1):
            if layer not in s.layers:
                continue
            d = s.segment_distance(a, b)
            if d <= r + 1e-9 and (best is None or d < best[0]):
                best = (d, s.ref or "")
        return best[1] if best else None

    def describe(self) -> Dict[str, Any]:
        out: Dict[str, Any] = {
            "finePitchMm": self.pitch_mm,
            "withinMm": (
                self.within_param if self.within_param is not None else DEFAULT_NEAR_FINE_PITCH_MM
            ),
            "finePitchFootprints": self.footprints,
        }
        if self.within_param is None and self.project_within:
            out["withinMmByClass"] = dict(self.project_within)
        return out


def fine_pitch_guard(
    board: Any, pcbnew: Any, cu_names: Dict[int, str], params: Dict[str, Any], rules: Any
) -> Optional[FinePitchGuard]:
    """The guard for ``params`` (skipNearFinePitchMm / finePitchMm), None when turned off."""
    within = _num(params, "skipNearFinePitchMm")
    pitch = _num(params, "finePitchMm")
    if within == 0 or pitch == 0:
        return None
    guard = FinePitchGuard(
        board,
        pcbnew,
        cu_names,
        DEFAULT_FINE_PITCH_MM if pitch is None else pitch,
        within,
        rules,
    )
    return guard


# ---------------------------------------------------------------- keepIf trial


def _pad_label(pad: Any) -> str:
    try:
        return f"{pad.GetParentFootprint().GetReference()}.{pad.GetNumber()}"
    except Exception:
        return "pad"


def _seg_bbox(c: Dict[str, Any], margin: float) -> Tuple[float, float, float, float]:
    (ax, ay), (bx, by) = c["a"], c["b"]
    return (min(ax, bx) - margin, min(ay, by) - margin, max(ax, bx) + margin, max(ay, by) + margin)


def affected_zones(board: Any, changes: Sequence[Dict[str, Any]]) -> List[Any]:
    """Copper zones on a changed segment's layer whose bounding box comes near it."""
    out: List[Any] = []
    for z in board.Zones():
        try:
            if z.GetIsRuleArea():
                continue
            bb = z.GetBoundingBox()
            zb = (
                cg.mm(bb.GetLeft()),
                cg.mm(bb.GetTop()),
                cg.mm(bb.GetRight()),
                cg.mm(bb.GetBottom()),
            )
            lset = z.GetLayerSet()
        except Exception:
            continue
        for c in changes:
            try:
                if not lset.Contains(c["layerId"]):
                    continue
            except Exception:
                continue
            x0, y0, x1, y1 = _seg_bbox(c, max(c["new"], c["old"]) / 2 + ZONE_MARGIN_MM)
            if x0 <= zb[2] and zb[0] <= x1 and y0 <= zb[3] and zb[1] <= y1:
                out.append(z)
                break
    return out


def _refill(board: Any, pcbnew: Any, zones: Sequence[Any]) -> None:
    pcbnew.ZONE_FILLER(board).Fill(list(zones))
    board.BuildConnectivity()


def _clusters(board: Any, nets: Sequence[str]) -> Dict[str, Any]:
    """Per net: pad uuid -> cluster id, pad info, and the unconnected count (clusters - 1)."""
    from commands.astar_router import RouterCommands

    rc = RouterCommands(board)
    out: Dict[str, Any] = {}
    for net in nets:
        pads, clusters = rc._pad_clusters(net)
        where: Dict[str, int] = {}
        info: Dict[str, Tuple[str, Point]] = {}
        for cid, members in enumerate(clusters):
            for p in members:
                uid = p.m_Uuid.AsString()
                where[uid] = cid
                pos = p.GetPosition()
                info[uid] = (_pad_label(p), (cg.mm(pos.x), cg.mm(pos.y)))
        out[net] = {"where": where, "info": info, "unconnected": max(0, len(clusters) - 1)}
    return out


def newly_unconnected(
    before: Dict[str, Any], after: Dict[str, Any]
) -> List[Tuple[str, str, Point]]:
    """Pads (net, label, position) cut off from pads they were connected to before.

    For every cluster of the board before, its pads are grouped by their cluster after;
    the largest group keeps the connection, the pads of the other groups lost it.
    """
    lost: List[Tuple[str, str, Point]] = []
    for net, b in before.items():
        a = after.get(net) or {"where": {}, "info": {}}
        groups: Dict[int, Dict[Any, List[str]]] = {}
        for uid, cid in b["where"].items():
            groups.setdefault(cid, {}).setdefault(a["where"].get(uid), []).append(uid)
        for split in groups.values():
            if len(split) < 2:
                continue
            keep = max(split, key=lambda k: (len(split[k]), k is not None))
            for k, uids in split.items():
                if k == keep:
                    continue
                for uid in uids:
                    label, pos = b["info"][uid]
                    lost.append((net, label, pos))
    return lost


def _metrics(m: Dict[str, Any]) -> Dict[str, Dict[str, float]]:
    return {n: {"unconnected": v["unconnected"], "lengthMm": 0.0} for n, v in m.items()}


def keep_if_no_new_unconnected(
    board: Any,
    pcbnew: Any,
    changes: Sequence[Dict[str, Any]],
    keep: bool,
) -> Tuple[Set[Any], Dict[str, Any]]:
    """Try ``changes`` (width edits) and revert the groups that cost a connection.

    ``changes``: [{"item", "a", "b", "layerId", "net", "old" (mm), "new" (mm),
    "oldNm" (int), "group"}]. On return the board holds the kept changes when ``keep``
    (fills of the affected zones refreshed), else no change at all (fills restored).
    Returns (reverted group ids, report).
    """
    from commands.astar_router import keep_decision
    from commands.finishing_geom import restore_fills, snapshot_fills

    report: Dict[str, Any] = {"mode": "noNewUnconnected"}
    groups = {c["group"] for c in changes}
    zones = affected_zones(board, changes) if changes else []
    if not zones:
        report.update(
            {"checked": False, "reason": "no copper zone near the changed segments", "kept": True}
        )
        return set(), report

    def set_width(c: Dict[str, Any], new: bool) -> None:
        if new:
            c["item"].SetWidth(pcbnew.FromMM(c["new"]))
        else:
            c["item"].SetWidth(int(c["oldNm"]))

    nets = sorted({z.GetNetname() for z in zones if z.GetNetname()} | {c["net"] for c in changes})
    snap = snapshot_fills(board)
    reverted: Set[Any] = set()
    try:
        _refill(board, pcbnew, zones)
        before = _clusters(board, nets)
        for c in changes:
            set_width(c, True)
        _refill(board, pcbnew, zones)
        after = _clusters(board, nets)
        first_lost = newly_unconnected(before, after)
        lost = first_lost
        radius_used: Optional[float] = None
        for radius in REVERT_RADII_MM:
            if not lost:
                break
            hit = segments_near(
                [c for c in changes if c["group"] not in reverted], [p for *_, p in lost], radius
            )
            if not hit:
                continue
            reverted |= hit
            radius_used = radius
            for c in changes:
                if c["group"] in hit:
                    set_width(c, False)
            _refill(board, pcbnew, zones)
            after = _clusters(board, nets)
            lost = newly_unconnected(before, after)
        reverted_all = False
        if lost:
            reverted_all = True
            reverted = set(groups)
            for c in changes:
                set_width(c, False)
            _refill(board, pcbnew, zones)
            after = _clusters(board, nets)
            lost = newly_unconnected(before, after)
        kept_any, decision = keep_decision("noNewUnconnected", _metrics(before), _metrics(after))
        report.update(
            {
                "checked": True,
                "zonesRefilled": len(zones),
                "nets": nets[:10],
                "before": decision["before"]["unconnected"],
                "after": decision["after"]["unconnected"],
                "kept": len(reverted) < len(groups) and kept_any,
                "reverted": len(reverted),
            }
        )
        if first_lost:
            report["newlyUnconnected"] = [f"{label} ({net})" for net, label, _ in first_lost[:10]]
            report["revertRadiusMm"] = radius_used
        if reverted_all:
            report["revertedAll"] = True
            report["reason"] = (
                "reverting the changes near the newly unconnected pads was not enough; "
                "all changes were reverted"
            )
        if lost:  # the board itself does not reproduce its connectivity (should not happen)
            report["stillUnconnected"] = [f"{label} ({net})" for net, label, _ in lost[:10]]
    except Exception:
        for c in changes:
            try:
                set_width(c, False)
            except Exception:
                pass
        restore_fills(snap)
        _rebuild(board)
        raise
    nothing_kept = len(reverted) >= len(groups)
    if not keep or nothing_kept:
        for c in changes:
            set_width(c, False)
        restore_fills(snap)
        _rebuild(board)
    return reverted, report


def _rebuild(board: Any) -> None:
    try:
        board.BuildConnectivity()
    except Exception:
        pass


def segments_near(
    changes: Iterable[Dict[str, Any]], points: Sequence[Point], radius: float
) -> Set[Any]:
    """Groups of the changes whose segment passes within ``radius`` of any point."""
    return {
        c["group"]
        for c in changes
        if any(cg.seg_point_dist(p[0], p[1], *c["a"], *c["b"]) <= radius for p in points)
    }
