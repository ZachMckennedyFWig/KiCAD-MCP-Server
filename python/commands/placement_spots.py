"""Exact spot search and spot evaluation for placement (MCP_ISSUES #96, wishlist #17 and
"Free-spot finder that knows footprint keepouts and the copper channel").

Everything is measured with the one placement model (``utils.part_geometry``):

* courtyards: the candidate's exact courtyard (at the rotation tried) against every other
  part's obstacle on that side (courtyard, or through-hole pins), with a required gap;
* the board outline: the courtyard must lie inside the board polygon;
* keep-outs: rule areas that forbid footprints (or pads, for a bare pad), plus caller
  polygons such as panel tab spans;
* copper (``avoidCopper``): the candidate's pads keep the net-class clearance from
  other-net tracks, arcs, vias and pads on their layers (a pad over another net's
  track is a short, #96).

``search`` walks a grid outward from ``near`` (nearest first) over the rotations given
and ranks the legal spots by distance, preferring spots with more copper slack (room to
route out). Nothing is written to the board.
"""

from __future__ import annotations

import math
import time
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

from utils import part_geometry as pgm

Point = Tuple[float, float]


def _norm(rot: float) -> float:
    v = round(float(rot) % 360.0, 3)
    return 0.0 if v >= 360.0 else v


class SpotContext:
    """Board-level indexes shared by every candidate of one search / probe."""

    def __init__(
        self,
        board: Any,
        exclude_refs: Iterable[str] = (),
        gap: float = 0.0,
        keepouts: Sequence[Any] = (),
        area: Optional[Any] = None,
        copper_clearance: Optional[float] = None,
        copper_layers: Optional[Iterable[str]] = None,
        copper_region: Optional[Tuple[float, float, float, float]] = None,
        copper_exclude_uuids: Iterable[str] = (),
    ):
        self.board = board
        self.exclude = set(exclude_refs)
        self.gap = max(float(gap), 0.0)
        self.parts = pgm.read_parts(board)
        self.others = [p for r, p in self.parts.items() if r not in self.exclude]
        self.trees: Dict[str, Tuple[Any, List[pgm.PartGeom]]] = {}
        for side in pgm.SIDES:
            plist = [p for p in self.others if p.obstacle(side) is not None]
            if plist:
                self.trees[side] = (
                    pgm.shapely.STRtree([p.obstacle(side) for p in plist]),
                    plist,
                )
        self.region = pgm.board_region(board)
        self.area = area
        self.rule_areas = pgm.keepout_areas(board)
        self.extra_keepouts = list(keepouts)
        self.copper_clearance = copper_clearance
        self._copper_layers = set(copper_layers) if copper_layers is not None else None
        self._copper_region = copper_region
        self._copper_exclude = set(copper_exclude_uuids)
        self._copper: Optional[pgm.CopperIndex] = None
        self._clr = None

    # -------------------------------------------------------------- copper

    def copper(self) -> pgm.CopperIndex:
        if self._copper is None:
            self._copper = pgm.CopperIndex(
                self.board,
                exclude_refs=self.exclude,
                layers=self._copper_layers,
                region=self._copper_region,
                exclude_uuids=self._copper_exclude,
            )
        return self._copper

    def clearance(self):
        if self._clr is None:
            self._clr = pgm.clearance_fn(self.board, self.copper_clearance)
        return self._clr

    # -------------------------------------------------------------- tests

    def courtyard_hits(self, part: pgm.PartGeom) -> List[str]:
        """Other parts the candidate's courtyard conflicts with (both sides)."""
        hits: List[str] = []
        for side in pgm.SIDES:
            mine = part.obstacle(side)
            entry = self.trees.get(side)
            if mine is None or entry is None:
                continue
            tree, plist = entry
            probe = mine.buffer(self.gap) if self.gap > 0 else mine
            for k in tree.query(probe):
                other = plist[int(k)]
                if other.ref in hits:
                    continue
                if pgm.conflict(mine, other.obstacle(side), self.gap) is not None:
                    hits.append(other.ref)
        return hits

    def outside(self, part: pgm.PartGeom) -> bool:
        geom = part.outline()
        if geom is None:
            return False
        if self.region is not None and not self.region.buffer(1e-4).covers(geom):
            return True
        if self.area is not None and not self.area.buffer(1e-4).covers(geom):
            return True
        return False

    def keepout_hits(self, part: pgm.PartGeom, pad_only: bool = False) -> List[str]:
        out = []
        for name, sides, geom, forbids in self.rule_areas:
            if part.side not in sides:
                continue
            if forbids.get("footprints") and not pad_only:
                c = part.courtyard.get(part.side)
                if c is not None and pgm.conflict(c, geom) is not None:
                    out.append(name)
                    continue
            if forbids.get("pads") or (pad_only and forbids.get("footprints")):
                lay = pgm.outer_layer(part.side)
                if any(
                    g.intersects(geom) for p in part.pads for k, g in p.layers.items() if k == lay
                ):
                    out.append(name)
        for i, geom in enumerate(self.extra_keepouts):
            mine = part.outline()
            if mine is not None and pgm.conflict(mine, geom) is not None:
                out.append(f"keepout {i + 1}")
        return out

    def copper_hits(self, part: pgm.PartGeom) -> Tuple[List[Dict[str, Any]], float]:
        return self.copper().pad_conflicts(part, self.clearance())

    def evaluate(
        self, part: pgm.PartGeom, avoid_copper: bool = True, pad_only: bool = False
    ) -> Dict[str, Any]:
        """Every problem of the part at its (virtual) pose."""
        res: Dict[str, Any] = {
            "courtyard": self.courtyard_hits(part),
            "outsideBoard": self.outside(part),
            "keepouts": self.keepout_hits(part, pad_only),
        }
        if avoid_copper:
            hits, slack = self.copper_hits(part)
            res["copper"] = hits
            res["slackMm"] = round(min(slack, 9.0), 3)
        res["ok"] = not (
            res["courtyard"] or res["outsideBoard"] or res["keepouts"] or res.get("copper")
        )
        return res


def rect_part(
    width: float, height: float, side: str, net: str = "", x: float = 0.0, y: float = 0.0
) -> pgm.PartGeom:
    """A bare W x H pad (test pad, fiducial, keep-clear area) as a part at (x, y)."""
    g = pgm.box(x - width / 2.0, y - height / 2.0, x + width / 2.0, y + height / 2.0)
    part = pgm.PartGeom("<new>", side, x, y, 0.0)
    part.courtyard = {side: g}
    part.basis = "rect"
    part.pads = [pgm.PadGeom("1", net, {pgm.outer_layer(side): g}, False, x, y)]
    return part


def footprint_part(board: Any, ref: str, side: Optional[str] = None) -> pgm.PartGeom:
    """The model of footprint ``ref`` (with pads), flipped to ``side`` if asked."""
    fp = board.FindFootprintByReference(ref)
    if fp is None:
        raise ValueError(f"footprint {ref} not found")
    cu = pgm.copper_layer_ids(board)
    if side and side != pgm.fp_side(fp):
        pos = fp.GetPosition()
        with pgm.posed(fp, pos.x / pgm.NM, pos.y / pgm.NM, None, side):
            return pgm.read_part(fp, pads=True, with_body=True, cu=cu)
    return pgm.read_part(fp, pads=True, with_body=True, cu=cu)


def resolve_point(board: Any, spec: Any) -> Tuple[Point, str]:
    """``"U601.38"`` (a pad), ``"U601"`` (a part), ``{ref, pad}``, ``{x, y}`` or ``[x, y]``
    -> ((x, y), label)."""
    if isinstance(spec, dict) and (spec.get("ref") or spec.get("reference")):
        ref = spec.get("ref") or spec.get("reference")
        spec = f"{ref}.{spec['pad']}" if spec.get("pad") is not None else str(ref)
    if isinstance(spec, str):
        ref, _, pad = spec.partition(".")
        fp = board.FindFootprintByReference(ref)
        if fp is None:
            # a reference that itself contains a dot is rare; try the whole string
            fp = board.FindFootprintByReference(spec)
            if fp is None:
                raise ValueError(f"footprint {ref} not found")
            pad = ""
        if pad:
            for p in fp.Pads():
                if str(p.GetNumber()) == pad:
                    q = p.GetPosition()
                    return (q.x / pgm.NM, q.y / pgm.NM), spec
            raise ValueError(f"{ref} has no pad {pad}")
        q = fp.GetPosition()
        return (q.x / pgm.NM, q.y / pgm.NM), ref
    if isinstance(spec, dict) and "x" in spec and "y" in spec:
        return (float(spec["x"]), float(spec["y"])), f"({spec['x']}, {spec['y']})"
    if isinstance(spec, (list, tuple)) and len(spec) >= 2:
        return (float(spec[0]), float(spec[1])), f"({spec[0]}, {spec[1]})"
    raise ValueError(f"cannot read a point from {spec!r}")


def search(
    ctx: SpotContext,
    base: pgm.PartGeom,
    near: Point,
    *,
    radius: float,
    step: float,
    rotations: Sequence[float],
    avoid_copper: bool,
    count: int = 5,
    spread: float = 0.0,
    max_seconds: float = 20.0,
    pad_only: bool = False,
    anchor: Optional[Point] = None,
    within: Optional[float] = None,
) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
    """Legal spots for ``base`` near ``near``: [{x, y, rotation, distanceMm, slackMm?}].

    The part's origin walks the grid; ``anchor`` (a point of the part, e.g. one pad,
    in board coordinates at the base pose) is what is measured against ``near`` instead
    of the origin. ``within``: keep only spots whose anchor is within this distance of
    ``near``."""
    t0 = time.time()
    poses: List[Tuple[float, pgm.PartGeom, Point]] = []
    for rot in dict.fromkeys(_norm(r) for r in rotations):
        posed = base.moved(base.x, base.y, rot)
        off = (0.0, 0.0)
        if anchor is not None:
            a = math.radians(rot - base.rot)
            c, s = math.cos(a), math.sin(a)
            lx, ly = anchor[0] - base.x, anchor[1] - base.y
            off = (lx * c + ly * s, -lx * s + ly * c)
        poses.append((rot, posed, off))
    stats: Dict[str, Any] = {
        "tried": 0,
        "courtyard": 0,
        "outsideBoard": 0,
        "keepouts": 0,
        "copper": 0,
    }
    found: List[Dict[str, Any]] = []
    stop = None
    want = max(count * 6, count + 10)
    for dx, dy, _d in pgm.iter_spiral(step, radius):
        if len(found) >= want:
            break
        if time.time() - t0 > max_seconds:
            stop = "time"
            break
        for rot, posed, off in poses:
            # the anchor lands on near + (dx, dy)
            x = near[0] + dx - off[0]
            y = near[1] + dy - off[1]
            ax, ay = x + off[0], y + off[1]
            dist = math.hypot(ax - near[0], ay - near[1])
            if within is not None and dist > within + 1e-9:
                continue
            cand = posed.moved(x, y)
            stats["tried"] += 1
            if ctx.courtyard_hits(cand):
                stats["courtyard"] += 1
                continue
            if ctx.outside(cand):
                stats["outsideBoard"] += 1
                continue
            if ctx.keepout_hits(cand, pad_only):
                stats["keepouts"] += 1
                continue
            spot: Dict[str, Any] = {
                "x": round(x, 4),
                "y": round(y, 4),
                "rotation": rot,
                "side": "bottom" if base.side == "B" else "top",
                "distanceMm": round(dist, 3),
            }
            if avoid_copper:
                hits, slack = ctx.copper_hits(cand)
                if hits:
                    stats["copper"] += 1
                    continue
                spot["slackMm"] = round(min(slack, 9.0), 3)
            found.append(spot)
    if avoid_copper:
        found.sort(key=lambda f: f["distanceMm"] - 0.5 * min(f.get("slackMm", 0.0), 0.3))
    if spread > 0:
        kept: List[Dict[str, Any]] = []
        for spot in found:
            if all(
                math.hypot(spot["x"] - o["x"], spot["y"] - o["y"]) >= spread
                or spot["rotation"] != o["rotation"]
                for o in kept
            ):
                kept.append(spot)
        found = kept
    stats["seconds"] = round(time.time() - t0, 2)
    if stop:
        stats["stoppedBy"] = stop
    return found[:count], stats
