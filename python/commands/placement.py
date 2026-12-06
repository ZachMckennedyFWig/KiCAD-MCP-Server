"""Placement tools (BC_Player wishlist #5, #8 and the Placement section).

* ``transform_group``         -- rotate/move footprints together with their fan-out copper
* ``place_supporting_parts``  -- put passives next to the IC pin they serve
* ``resolve_overlaps``        -- push overlapping parts to the nearest free spot
* ``check_support_proximity`` -- decaps / charge-pump caps / support parts too far away
* ``find_free_space``         -- nearest W x H spot clear of courtyards
* ``footprint_orientation``   -- which way a connector's mouth / actuator faces
* ``check_mechanical``        -- edge-distance rules and intentional overhangs

The bulk tools end with a support-proximity audit, so a part pushed away from its IC
shows up in the same reply. Every list in a reply is summary-first (counts plus the
first ``limit`` items; ``detail: "full"`` for everything).
"""

import fnmatch
import logging
import math
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

import pcbnew
from commands import placement_board as pb
from commands import placement_geom as pg
from commands import schematic_pin_roles as pin_roles
from utils import mcp_project_settings
from utils import poly2d as g
from utils.summarize import group_counts, resolve_limit, summarize_items

logger = logging.getLogger("kicad_interface")

DEFAULT_DECAP_MM = 4.0
CRYSTAL_CLASS = 3  # pg.support_order_class of a crystal / resonator
EDGES = ("left", "right", "top", "bottom", "nearest")


def _fail(message: str, details: Any = None) -> Dict[str, Any]:
    out: Dict[str, Any] = {"success": False, "message": message}
    if details is not None:
        out["errorDetails"] = details
    return out


def _r(v: float, n: int = 3) -> float:
    return round(float(v), n)


def _float(params: Dict[str, Any], key: str, default: float) -> float:
    v = params.get(key)
    return default if v is None else float(v)


def _num(params: Dict[str, Any], key: str, default: Optional[float]) -> Optional[float]:
    v = params.get(key)
    if v is None:
        return default
    return float(v)


def match_refs(patterns: Any, refs: Sequence[str]) -> Tuple[List[str], List[str]]:
    """``["U1", "C1*"]`` (fnmatch wildcards) -> (matched refs in board order, unmatched patterns)."""
    if isinstance(patterns, str):
        patterns = [p.strip() for p in patterns.split(",") if p.strip()]
    out, missing = [], []
    seen = set()
    for pat in patterns or []:
        pat = str(pat)
        hits = (
            [r for r in refs if fnmatch.fnmatchcase(r, pat)]
            if any(c in pat for c in "*?[")
            else ([pat] if pat in refs else [])
        )
        if not hits:
            missing.append(pat)
        for r in hits:
            if r not in seen:
                seen.add(r)
                out.append(r)
    return out, missing


def parse_region(value: Any) -> Optional[g.Polygon]:
    return None if value is None else g.parse_polygon(value)


def mechanical_rules(board_file: str) -> List[Dict[str, Any]]:
    data = mcp_project_settings.load(board_file).get("mechanical") or {}
    rules = data.get("rules") if isinstance(data, dict) else data
    return rules if isinstance(rules, list) else []


def overhang_allowed(board_file: str, refs: Sequence[str]) -> set:
    """Refs that the project's ``mechanical`` rules allow to overhang the board edge."""
    out: set = set()
    for rule in mechanical_rules(board_file):
        if isinstance(rule, dict) and rule.get("allowOverhang"):
            out |= set(match_refs(rule.get("refs"), refs)[0])
    return out


def overhang(shape: pg.Shape, outlines: List[g.Polygon], region: Any = None) -> float:
    """How far a courtyard sticks out of the board (0 when inside): the depth of the part
    outside the board polygon (``region``, from ``pg.board_region``; MCP_ISSUES #55),
    else the old ray-cast from the courtyard bbox."""
    if not outlines or shape.inside(outlines):
        return 0.0
    if region is None:
        region = pg.board_region(outlines)
    if region is not None:
        return max(1e-3, pg.outside_region(shape, region)[0])
    rays = [pg.edge_distance_toward(shape.bbox, d, outlines) for d in pg.DIR_VECTORS]
    return max([1e-3] + [-v for v in rays if v is not None])


class CopperIndex:
    """Other-net copper (tracks, vias, pads) a moved part's pads must not land on."""

    def __init__(self, board: Any, parts: Sequence[Dict[str, Any]], clearance: float):
        self.clearance = clearance
        self.items: List[Tuple] = []
        self.index = pg.SpatialIndex(cell=2.0)
        for it in pb.copper_items(board):
            geo = ("via", it["a"], it["width"] / 2) if it["kind"] == "via" else (
                "seg", it["a"], it["b"], it["width"] / 2)  # fmt: skip
            self._add(it["net"], None, geo, pb.item_bbox(it))
        for p in parts:
            for pad in p["pads"]:
                if pad["net"]:
                    self._add(pad["net"], p["ref"], ("rect", pad["bbox"]), pad["bbox"])

    def _add(self, net, owner, geo, box) -> None:
        self.index.add(len(self.items), pg.Shape.rect(*box))
        self.items.append((net, owner, geo, box))

    def conflicts(self, part: Dict[str, Any], dx: float, dy: float) -> set:
        """Ids of other-net copper items the part's pads would touch (within clearance)."""
        c = self.clearance
        out: set = set()
        for pad in part["pads"]:
            b = pad["bbox"]
            box = (b[0] + dx, b[1] + dy, b[2] + dx, b[3] + dy)
            poly = g.rect_polygon(*box)
            for k in self.index.query(box, c + 0.5):
                net, owner, geo, ibox = self.items[k]
                if owner == part["ref"] or (net and net == pad["net"]):
                    continue
                if not g.bbox_overlap(box, ibox, c):
                    continue
                if geo[0] == "rect":
                    hit = g.bbox_overlap(box, geo[1], c - 1e-6)
                elif geo[0] == "via":
                    px = min(max(geo[1][0], box[0]), box[2])
                    py = min(max(geo[1][1], box[1]), box[3])
                    hit = math.hypot(px - geo[1][0], py - geo[1][1]) < geo[2] + c
                else:
                    hit = g.segment_touches_polygon(geo[1], geo[2], poly, geo[3] + c - 1e-6)
                if hit:
                    out.add(k)
        return out


class PlacementCommands:
    def __init__(self, board_provider: Callable[[], Any]):
        self._board = board_provider
        self._pin_source = "none"

    # ------------------------------------------------------------ helpers

    @property
    def board(self) -> Any:
        return self._board()

    def _no_board(self) -> Optional[Dict[str, Any]]:
        if not self.board:
            return _fail("No board is loaded", "Open a board first (open_project / open_board)")
        return None

    def _area(
        self, params: Dict[str, Any], key: str = "zone"
    ) -> Tuple[Optional[List[g.Polygon]], Optional[str]]:
        """A zone polygon/box from params, else the board outline (outer contours)."""
        if params.get(key) is not None:
            try:
                return [g.parse_polygon(params[key])], None
            except ValueError as exc:
                return None, f"{key}: {exc}"
        outlines = [o for o, _ in pb.outline(self.board)]
        return (outlines or None), None

    @staticmethod
    def _index(parts: Sequence[Dict[str, Any]], side: Optional[str] = None) -> pg.SpatialIndex:
        idx = pg.SpatialIndex()
        for p in parts:
            shape = pb.side_shapes(p).get(side or p["side"])
            if shape is not None:
                idx.add(p["ref"], shape)
        return idx

    @staticmethod
    def _audit_opts(params: Dict[str, Any]) -> Dict[str, Any]:
        opts: Dict[str, Any] = {}
        if params.get("icPrefixes"):
            opts["ic_prefixes"] = tuple(params["icPrefixes"])
        if params.get("supportPrefixes"):
            opts["support_prefixes"] = tuple(params["supportPrefixes"])
        if params.get("groundNets"):
            opts["ground_nets"] = tuple(params["groundNets"])
        return opts

    def _read_parts(self, params: Dict[str, Any], with_shape: bool = True) -> List[Dict[str, Any]]:
        """The board's parts with pad pin types / names (board pads, else the schematic)."""
        parts = pb.read_parts(self.board, with_shape=with_shape)
        self._pin_source = "none"
        if params.get("useSchematic", True):
            try:
                self._pin_source = pin_roles.annotate_parts(parts, pb.board_file(self.board))
            except Exception:
                logger.warning("pin roles unavailable", exc_info=True)
        return parts

    @staticmethod
    def _copy_pin_roles(src: Dict[str, Dict[str, Any]], parts: List[Dict[str, Any]]) -> None:
        """Carry the pin types / names read at the start of a run onto a fresh read."""
        for p in parts:
            old = {pad["num"]: pad for pad in (src.get(p["ref"]) or {}).get("pads", [])}
            for pad in p["pads"]:
                o = old.get(pad["num"])
                if o is not None:
                    pad["pinType"] = o.get("pinType", "")
                    pad["pinName"] = o.get("pinName", "")

    @staticmethod
    def _owner_opts(params: Dict[str, Any]) -> Dict[str, Any]:
        return {
            "respect_current": bool(params.get("respectCurrentOwner", True)),
            "owner_radius_mm": _num(params, "ownerRadiusMm", None),
            "by_numbering": bool(params.get("ownerByNumbering", True)),
        }

    def _owners(
        self, params: Dict[str, Any], links: List[Dict[str, Any]], by_ref: Dict[str, Any]
    ) -> Dict[str, Dict[str, Any]]:
        max_decap = _float(params, "maxDecapDistanceMm", DEFAULT_DECAP_MM)
        max_local = _num(params, "maxSupportDistanceMm", None)
        return pg.assign_owners(links, by_ref, max_decap, max_local, **self._owner_opts(params))

    def _audit(
        self,
        params: Dict[str, Any],
        parts: Sequence[Dict[str, Any]],
        refs: Optional[Sequence[str]] = None,
        limit: Optional[int] = 10,
        owners: Optional[Dict[str, Dict[str, Any]]] = None,
        kinds: Optional[Sequence[str]] = None,
        raw: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """The support-proximity audit; ``raw`` (a dict) receives the full ``tooFar`` list
        and the links, for suggested moves."""
        max_decap = _float(params, "maxDecapDistanceMm", DEFAULT_DECAP_MM)
        max_local = _num(params, "maxSupportDistanceMm", None)
        kinds = kinds or params.get("kinds") or ("decoupling", "flying")
        links = pg.support_links(parts, **self._audit_opts(params))
        res = pg.audit_support(
            parts, max_decap, max_local, refs, kinds, links=links, owners=owners,
            **self._owner_opts(params),
        )  # fmt: skip
        far = res["tooFar"]
        if raw is not None:
            raw.update(tooFar=far, links={lk["ref"]: lk for lk in links})
        out = {
            "checked": len(res["checked"]),
            "maxDecapDistanceMm": max_decap,
            "maxSupportDistanceMm": max_local if max_local is not None else 2 * max_decap,
            "tooFarByIc": group_counts(far, lambda m: m["ic"]),
        }
        out.update(summarize_items(far, limit, "tooFar"))
        return out

    @staticmethod
    def _suggested_moves(
        far: Sequence[Dict[str, Any]],
        links: Dict[str, Dict[str, Any]],
        by_ref: Dict[str, Dict[str, Any]],
    ) -> List[Dict[str, Any]]:
        """One move per too-far support part: the part, the IC pin it is meant for (its
        owner, see assign_owners), where it sits now and why that IC."""
        out = []
        for m in far:
            link = links.get(m["part"])
            entry: Dict[str, Any] = {
                "cap": m["part"],
                "kind": m.get("kind"),
                "intendedIc": m["ic"],
                "pin": m["pin"],
                "net": m["net"],
                "currentDistanceMm": m["distanceMm"],
            }
            near = pg.measure_link(link, by_ref) if link else None
            if near and near["ic"] != m["ic"]:
                entry["nearestIcNow"] = near["ic"]
                entry["nearestIcNowMm"] = near["distanceMm"]
            basis = m.get("ownerBasis")
            if basis == pg.NUMBERING_BASIS:
                reason = f"schematic numbering: {m.get('ownerEvidence')}"
            elif basis == "only":
                reason = f"{m['ic']} is the only IC on {m['net']} it can serve"
            elif basis == "nearest":
                reason = f"{m['ic']} is the nearest IC on {m['net']} now (respectCurrentOwner)"
            elif basis == "reference":
                reason = (
                    f"no IC within reach and no unambiguous numbering: closest reference "
                    f"number on the same sheet ({m['ic']})"
                )
            else:
                reason = f"served IC: {m['ic']}"
            if entry.get("nearestIcNow"):
                reason += f"; it sits {entry['nearestIcNowMm']} mm from {entry['nearestIcNow']}"
            entry["reason"] = reason
            out.append(entry)
        return out

    @staticmethod
    def _place_calls(moves: Sequence[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """Ready place_supporting_parts params per IC for the suggested moves."""
        calls: Dict[str, List[str]] = {}
        for mv in moves:
            calls.setdefault(mv["intendedIc"], [])
            if mv["cap"] not in calls[mv["intendedIc"]]:
                calls[mv["intendedIc"]].append(mv["cap"])
        return [
            {"ic": ic, "refs": sorted(refs, key=_natural)}
            for ic, refs in sorted(calls.items(), key=lambda kv: _natural(kv[0]))
        ]

    @staticmethod
    def _dangling_ends(board: Any, old_pads: List[Tuple[str, float, float]]) -> int:
        """Track ends still sitting where a moved part's pads used to be."""
        if not old_pads:
            return 0
        by_net: Dict[str, List[Tuple[float, float]]] = {}
        for net, x, y in old_pads:
            if net:
                by_net.setdefault(net, []).append((x, y))
        n = 0
        for item in pb.copper_items(board, set(by_net)):
            if item["kind"] == "via":
                continue
            for p in (item["a"], item["b"]):
                if any(math.hypot(p[0] - x, p[1] - y) < 0.01 for x, y in by_net[item["net"]]):
                    n += 1
        return n

    # ================================================================ check_support_proximity

    def check_support_proximity(self, params: Dict[str, Any]) -> Dict[str, Any]:
        """List (part, IC, net, distance) of support parts too far from their IC pin."""
        err = self._no_board()
        if err:
            return err
        parts = self._read_parts(params, with_shape=False)
        refs = None
        if params.get("refs"):
            refs, missing = match_refs(params["refs"], [p["ref"] for p in parts])
            if missing:
                return _fail(f"Footprint(s) not found: {', '.join(missing)}")
        limit = resolve_limit(params)
        raw: Dict[str, Any] = {}
        try:
            audit = self._audit(params, parts, refs, limit, raw=raw)
        except (TypeError, ValueError) as exc:
            return _fail(f"Bad parameter: {exc}")
        n = audit["tooFarCount"]
        out: Dict[str, Any] = {
            "success": True,
            "message": (
                f"{n} of {audit['checked']} support part(s) are farther than the limit "
                f"from the IC pin they serve"
                if n
                else f"All {audit['checked']} support part(s) are within the limit"
            ),
            **audit,
            "pinRoles": self._pin_source,
        }
        moves = self._suggested_moves(raw["tooFar"], raw["links"], {p["ref"]: p for p in parts})
        if moves:
            elsewhere = sum(1 for mv in moves if mv.get("nearestIcNow"))
            if elsewhere:
                out["message"] += f"; {elsewhere} sit(s) at another IC (see suggestedMoves)"
            out.update(summarize_items(moves, limit, "suggestedMoves"))
            out["placeSupportingParts"] = self._place_calls(moves)
        return out

    # ================================================================ decap_coverage

    def decap_coverage(self, params: Dict[str, Any]) -> Dict[str, Any]:
        """Per IC supply pin: the nearest same-net capacitor and its distance, worst first."""
        err = self._no_board()
        if err:
            return err
        parts = self._read_parts(params, with_shape=False)
        refs = None
        if params.get("refs"):
            refs, missing = match_refs(params["refs"], [p["ref"] for p in parts])
            if missing:
                return _fail(f"Footprint(s) not found: {', '.join(missing)}")
        try:
            limit_mm = _float(params, "maxDecapDistanceMm", DEFAULT_DECAP_MM)
            opts: Dict[str, Any] = {}
            if params.get("icPrefixes"):
                opts["ic_prefixes"] = tuple(params["icPrefixes"])
            if params.get("capPrefixes"):
                opts["cap_prefixes"] = tuple(params["capPrefixes"])
            if params.get("groundNets"):
                opts["ground_nets"] = tuple(params["groundNets"])
            rows = pg.decap_coverage(parts, refs=refs, **opts)
        except (TypeError, ValueError) as exc:
            return _fail(f"Bad parameter: {exc}")
        uncovered = [r for r in rows if r["distanceMm"] is None or r["distanceMm"] > limit_mm]
        moves = self._coverage_moves(params, parts, uncovered)
        n_pins = len(rows)
        if params.get("onlyUncovered"):
            rows = uncovered
        notes = []
        no_cap = sum(1 for r in uncovered if r["cap"] is None)
        borrowed = sum(1 for r in uncovered if r.get("capNearerTo"))
        if no_cap:
            notes.append(f"{no_cap} with no capacitor on their net")
        if borrowed:
            notes.append(f"{borrowed} whose nearest cap sits nearer another IC")
        if moves:
            notes.append(
                f"{len(moves)} cap(s) meant for these pins sit elsewhere: see suggestedMoves"
            )
        if uncovered:
            msg = f"{len(uncovered)} supply pin(s) have no same-net capacitor within {limit_mm} mm"
            msg += f" ({'; '.join(notes)})" if notes else ""
        else:
            msg = f"Every supply pin has a same-net capacitor within {limit_mm} mm"
        out: Dict[str, Any] = {
            "success": True,
            "message": msg,
            "maxDecapDistanceMm": limit_mm,
            "supplyPins": n_pins,
            "uncoveredCount": len(uncovered),
            "uncoveredByIc": group_counts(uncovered, lambda r: r["ic"]),
            "pinRoles": self._pin_source,
        }
        out.update(summarize_items(rows, resolve_limit(params), "pins"))
        if moves:
            out.update(summarize_items(moves, resolve_limit(params), "suggestedMoves"))
            out["placeSupportingParts"] = self._place_calls(moves)
        if self._pin_source == "none":
            out["hint"] = (
                "No pin types or names on the board pads and no schematic found next to the "
                "board: supply pins were guessed from power-like net names"
            )
        return out

    def _coverage_moves(
        self,
        params: Dict[str, Any],
        parts: Sequence[Dict[str, Any]],
        uncovered: List[Dict[str, Any]],
    ) -> List[Dict[str, Any]]:
        """Decaps whose owner IC (assign_owners: schematic numbering, ...) is an uncovered
        pin's IC but that sit farther than the limit: the pin's missing cap. Each row gets
        ``intendedCaps``; the moves name the uncovered pin."""
        if not uncovered:
            return []
        raw: Dict[str, Any] = {}
        ics = sorted({r["ic"] for r in uncovered})
        self._audit(params, parts, ics, None, kinds=("decoupling",), raw=raw)
        by_ref = {p["ref"]: p for p in parts}
        pins: Dict[Tuple[str, str], List[Dict[str, Any]]] = {}
        for r in uncovered:
            pins.setdefault((r["ic"], r["net"]), []).append(r)
        moves = []
        for mv in self._suggested_moves(raw.get("tooFar", []), raw.get("links", {}), by_ref):
            rows = pins.get((mv["intendedIc"], mv["net"]))
            if not rows:
                continue
            if mv["pin"] not in [r["pin"] for r in rows]:
                mv["pin"] = rows[0]["pin"]
            for r in rows:
                r.setdefault("intendedCaps", []).append(mv["cap"])
            moves.append(mv)
        return moves

    # ================================================================ find_free_space

    def find_free_space(self, params: Dict[str, Any]) -> Dict[str, Any]:
        err = self._no_board()
        if err:
            return err
        if (
            params.get("ref")
            or params.get("avoidCopper")
            or params.get("routableTo")
            or params.get("keepouts")
            or params.get("exact")
        ):
            return self._find_spots(params)
        try:
            width, height = float(params["width"]), float(params["height"])
            clearance = float(params.get("clearanceMm", 0.25))
            step = float(params.get("gridMm", 0.25))
            count = max(1, int(params.get("count", 1)))
        except (KeyError, TypeError, ValueError) as exc:
            return _fail(f"width and height (mm) are required numbers: {exc}")
        if width <= 0 or height <= 0:
            return _fail("width and height must be positive")
        area, aerr = self._area(params)
        if aerr:
            return _fail(aerr)
        parts = pb.read_parts(self.board)
        side = str(params.get("side") or params.get("layer") or "top").lower()
        sides = {"top": ["F"], "front": ["F"], "f.cu": ["F"], "f": ["F"], "bottom": ["B"]}
        sides.update({"back": ["B"], "b.cu": ["B"], "b": ["B"], "both": ["F", "B"]})
        if side not in sides:
            return _fail("side must be top, bottom or both")
        idx = pg.SpatialIndex()
        for p in parts:
            for s, shape in pb.side_shapes(p).items():
                if s in sides[side]:
                    idx.add(f"{p['ref']}:{s}", shape)
        near = params.get("near")
        if isinstance(near, str):
            fp = self.board.FindFootprintByReference(near)
            if fp is None:
                return _fail(f"near: footprint {near} not found")
            near_pt = pb.xy(fp.GetPosition())
        elif near is not None:
            try:
                near_pt = g.parse_point(near)
            except ValueError as exc:
                return _fail(f"near: {exc}")
        elif area:
            near_pt = (lambda b: ((b[0] + b[2]) / 2, (b[1] + b[3]) / 2))(g.bbox(area[0]))
        else:
            return _fail("near is required when the board has no outline and no zone is given")
        if area:
            box = g.bbox([p for a in area for p in a])
            reach = max(
                math.hypot(near_pt[0] - x, near_pt[1] - y)
                for x in (box[0], box[2])
                for y in (box[1], box[3])
            )
        else:
            reach = 100.0
        max_radius = float(params.get("maxDistanceMm", reach))
        spots = pg.nearest_free_rect(
            width,
            height,
            near_pt,
            idx,
            area,
            clearance,
            step,
            max_radius,
            bool(params.get("allowRotate", True)),
            count,
        )
        if not spots:
            return {
                "success": True,
                "found": False,
                "message": f"No {width} x {height} mm spot clear by {clearance} mm within "
                f"{max_radius:.1f} mm of ({near_pt[0]:.2f}, {near_pt[1]:.2f})",
            }
        best = spots[0]
        return {
            "success": True,
            "found": True,
            "message": f"Nearest free {width} x {height} mm spot: centre ({best['x']}, "
            f"{best['y']}), {best['distanceMm']} mm away"
            + (" (rotated 90)" if best["rotated"] else ""),
            "spot": best,
            **({"alternatives": spots[1:]} if len(spots) > 1 else {}),
        }

    def _find_spots(self, params: Dict[str, Any]) -> Dict[str, Any]:
        """find_free_space with the exact placement model (utils.part_geometry): a
        footprint (``ref``, its own courtyard and pads at each rotation) or a W x H pad,
        clear of courtyards, keep-outs and (``avoidCopper``) other-net copper, optionally
        with a routable path to a pad (``routableTo``). MCP_ISSUES #96, wishlist
        "free-spot finder that knows footprint keepouts and the copper channel"."""
        from commands import placement_spots as ps
        from utils import part_geometry as pgm

        if not pgm.available():
            return _fail("find_free_space with ref/avoidCopper needs shapely: pip install shapely")
        board = self.board
        side_s = str(params.get("side") or params.get("layer") or "").lower()
        side_map = {"top": "F", "front": "F", "f.cu": "F", "f": "F", "bottom": "B",
                    "back": "B", "b.cu": "B", "b": "B"}  # fmt: skip
        if side_s and side_s not in side_map:
            return _fail("side must be top or bottom")
        ref = params.get("ref")
        try:
            clearance = float(params.get("clearanceMm", 0.25 if not ref else 0.0))
            step = float(params.get("gridMm", 0.1 if ref else 0.25))
            count = max(1, int(params.get("count", 1)))
            if ref:
                fp = board.FindFootprintByReference(str(ref))
                if fp is None:
                    return _fail(f"Footprint not found: {ref}")
                side = side_map.get(side_s) or pgm.fp_side(fp)
                base = ps.footprint_part(board, str(ref), side)
                rots = params.get("rotations")
                rotations = (
                    [float(r) for r in rots]
                    if rots
                    else (
                        [base.rot + 90 * k for k in range(4)]
                        if params.get("allowRotate", True)
                        else [base.rot]
                    )
                )
                default_near: Any = (base.x, base.y)
            else:
                width, height = float(params["width"]), float(params["height"])
                if width <= 0 or height <= 0:
                    return _fail("width and height must be positive")
                side = side_map.get(side_s, "F")
                base = ps.rect_part(width, height, side, str(params.get("net") or ""))
                rotations = [0.0, 90.0] if params.get("allowRotate", True) else [0.0]
                default_near = None
        except (KeyError, TypeError, ValueError) as exc:
            return _fail(f"give ref, or width and height (mm): {exc}")
        near_spec = params.get("near")
        try:
            if near_spec is not None:
                near, near_label = ps.resolve_point(board, near_spec)
            elif default_near is not None:
                near, near_label = default_near, str(ref)
            else:
                area, aerr = self._area(params)
                if aerr or not area:
                    return _fail("near is required (a point, a ref or 'REF.PAD')")
                b = g.bbox(area[0])
                near, near_label = ((b[0] + b[2]) / 2, (b[1] + b[3]) / 2), "zone centre"
        except ValueError as exc:
            return _fail(f"near: {exc}")
        area_geom = None
        if params.get("zone") is not None:
            try:
                area_geom = pgm.Polygon(g.parse_polygon(params["zone"]))
            except (TypeError, ValueError) as exc:
                return _fail(f"zone: {exc}")
        keepouts = []
        for i, spec in enumerate(params.get("keepouts") or []):
            try:
                keepouts.append(pgm.Polygon(g.parse_polygon(spec)))
            except (TypeError, ValueError) as exc:
                return _fail(f"keepouts[{i}]: {exc}")
        radius = float(params.get("maxDistanceMm", 10.0 if ref else 20.0))
        avoid = bool(params.get("avoidCopper", False))
        cu_clear = params.get("copperClearanceMm")
        region = (near[0] - radius - 10, near[1] - radius - 10,
                  near[0] + radius + 10, near[1] + radius + 10)  # fmt: skip
        ctx = ps.SpotContext(
            board,
            exclude_refs=[str(ref)] if ref else [],
            gap=clearance,
            keepouts=keepouts,
            area=area_geom,
            copper_clearance=float(cu_clear) if cu_clear is not None else None,
            copper_layers=base.pad_layers() or None,
            copper_region=region,
        )
        route_to = params.get("routableTo")
        want = count * 4 if route_to else count
        spots, stats = ps.search(
            ctx,
            base,
            near,
            radius=radius,
            step=max(step, 0.01),
            rotations=rotations,
            avoid_copper=avoid,
            count=want,
            spread=float(params.get("spreadMm") or 0.0),
            max_seconds=float(params.get("maxSeconds") or 20.0),
            pad_only=not ref,
        )
        routes_checked = 0
        if route_to and spots:
            try:
                spots, routes_checked = self._check_routes(board, base, spots, route_to, params)
            except ValueError as exc:
                return _fail(f"routableTo: {exc}")
            spots = spots[:count]
        what = str(ref) if ref else f"{params.get('width')} x {params.get('height')} mm"
        if not spots:
            why = ", ".join(f"{k} {v}" for k, v in stats.items() if k in (
                "courtyard", "outsideBoard", "keepouts", "copper") and v)  # fmt: skip
            return {
                "success": True,
                "found": False,
                "message": f"No spot for {what} within {radius} mm of {near_label}"
                + (f" (rejected: {why})" if why else "")
                + (" with a routable path" if route_to else ""),
                "search": stats,
            }
        best = spots[0]
        msg = (
            f"Nearest free spot for {what}: ({best['x']}, {best['y']}) rotation "
            f"{best['rotation']}, {best['distanceMm']} mm from {near_label}"
        )
        if avoid:
            msg += f"; copper slack {best.get('slackMm')} mm"
        if best.get("route"):
            msg += f"; route {best['route'].get('lengthMm')} mm"
        return {
            "success": True,
            "found": True,
            "message": msg,
            "spot": best,
            **({"alternatives": spots[1:]} if len(spots) > 1 else {}),
            "model": "exact",
            "search": dict(stats, routesChecked=routes_checked) if route_to else stats,
        }

    def _check_routes(self, board, base, spots, target, params):
        """Keep the spots from which a relaxed A* path reaches ``target`` without crossing
        other-net copper (routable ones first; each spot gets ``route``)."""
        from commands.astar_router import relaxed_path
        from utils import part_geometry as pgm

        if isinstance(target, dict):
            target = f"{target.get('ref')}.{target.get('pad')}"
        tref, _, tpad = str(target).partition(".")
        tfp = board.FindFootprintByReference(tref)
        if tfp is None or not tpad:
            raise ValueError(f"{target}: give a pad as 'REF.PAD'")
        tnet = next((p.GetNetname() for p in tfp.Pads() if str(p.GetNumber()) == tpad), None)
        if tnet is None:
            raise ValueError(f"{tref} has no pad {tpad}")
        net = str(params.get("net") or tnet)
        if not net:
            raise ValueError(f"{target} has no net")
        layer = pgm.outer_layer(base.side)
        secs = float(params.get("routeSeconds") or 5.0)
        ok, bad = [], []
        checked = 0
        for s in spots:
            cand = base.moved(s["x"], s["y"], s["rotation"])
            pads = [p for p in cand.pads if p.net == net] or (
                cand.pads if not params.get("ref") else []
            )
            if not pads:
                s["route"] = {"routable": False, "reason": f"no pad on {net}"}
                bad.append(s)
                continue
            frm = {"x": round(pads[0].x, 4), "y": round(pads[0].y, 4), "layer": layer}
            checked += 1
            r = relaxed_path(board, net, frm, {"ref": tref, "pad": tpad}, max_seconds=secs)
            crossed = sorted((r.get("crossedNets") or {}).keys())
            info = {
                "routable": bool(r.get("success")) and not crossed,
                "lengthMm": r.get("lengthMm"),
                "vias": r.get("vias"),
            }
            if crossed:
                info["crossedNets"] = crossed[:5]
            if not r.get("success"):
                info["reason"] = str(r.get("errorDetails") or r.get("message") or "")[:160]
            s["route"] = info
            (ok if info["routable"] else bad).append(s)
            if len(ok) >= max(1, int(params.get("count", 1))):
                break
        return ok + ([] if params.get("requireRoutable", True) else bad), checked

    # ================================================================ footprint_orientation

    def _orientation(self, fp: Any, outlines: List[g.Polygon]) -> Dict[str, Any]:
        info = pb.part_info(fp)
        pos = (info["x"], info["y"])
        rot = info["rot"]
        geo = pb.fab_geometry(fp)

        def local(pt: Tuple[float, float]) -> Tuple[float, float]:
            return g.rotate((pt[0] - pos[0], pt[1] - pos[1]), -rot)

        pads = [
            p
            for p in info["pads"]
            if not p["npth"]
            and p["num"].upper() not in pg.MECH_PAD_NAMES
            and not p["num"].upper().startswith(("MP", "SH"))
        ] or [p for p in info["pads"] if not p["npth"]]
        pad_pts = [local((p["x"], p["y"])) for p in pads]
        body_src = "F.Fab" if geo["fab"] else ("courtyard" if info["basis"] == "courtyard" else "")
        body = geo["fab"] or (
            [p for poly in info["shape"].polys for p in poly] if body_src else geo["silk"]
        )
        body_src = body_src or ("silkscreen" if geo["silk"] else "none")
        res = pg.infer_facing(pad_pts, [local(p) for p in body], [local(p) for p in geo["edge"]])
        entry: Dict[str, Any] = {
            "ref": info["ref"],
            "footprint": str(fp.GetFPIDAsString()) if hasattr(fp, "GetFPIDAsString") else "",
            "rotation": _r(rot, 2),
            "side": "bottom" if info["side"] == "B" else "top",
        }
        if res is None:
            entry.update(facing=None, reason="no signal pads or body outline to judge from")
            return entry
        current = (res["angle"] + rot) % 360
        entry.update(
            facing=pg.direction_name(current),
            facingAngleDeg=_r(current, 1),
            facingAtRotation0=pg.direction_name(res["angle"]),
            confidence=res["confidence"],
            evidence=f"{res['evidence']} ({body_src})",
        )
        if outlines:
            sh = info["shape"].bbox
            name = pg.direction_name(current)
            gaps = {d: pg.edge_distance_toward(sh, d, outlines) for d in pg.DIR_VECTORS}
            known = {d: v for d, v in gaps.items() if v is not None}
            facing_gap = gaps[name]
            if facing_gap is not None:
                entry["edgeInFacingDirectionMm"] = _r(facing_gap)
                if facing_gap < 0:
                    entry["overhangMm"] = _r(-facing_gap)
            if known:
                entry["facesNearestEdge"] = min(known, key=lambda k: known[k]) == name
        if info["side"] == "B":
            entry["note"] = "bottom side: facingAtRotation0 is for the footprint as flipped"
        return entry

    def footprint_orientation(self, params: Dict[str, Any]) -> Dict[str, Any]:
        err = self._no_board()
        if err:
            return err
        all_refs = [fp.GetReference() for fp in self.board.GetFootprints()]
        pats = params.get("refs")
        if not pats:
            pats = [r for r in all_refs if pg.ref_prefix(r) in ("J", "P", "SW", "CN", "USB")]
        refs, missing = match_refs(pats, all_refs)
        if missing:
            return _fail(f"Footprint(s) not found: {', '.join(missing)}")
        outlines = [o for o, _ in pb.outline(self.board)]
        out = []
        for ref in refs:
            try:
                out.append(self._orientation(self.board.FindFootprintByReference(ref), outlines))
            except Exception as exc:
                logger.warning("orientation of %s failed", ref, exc_info=True)
                out.append({"ref": ref, "facing": None, "reason": str(exc)})
        limit = resolve_limit(params, 25)
        return {
            "success": True,
            "message": f"Orientation of {len(out)} footprint(s); directions are on screen "
            "(up = -y). facing = now, facingAtRotation0 = at rotation 0",
            **summarize_items(out, limit, "footprints"),
        }

    # ================================================================ check_mechanical

    def check_mechanical(self, params: Dict[str, Any]) -> Dict[str, Any]:
        err = self._no_board()
        if err:
            return err
        bfile = pb.board_file(self.board)
        rules = params.get("rules")
        saved = None
        if rules is None:
            rules = mechanical_rules(bfile)
        elif not isinstance(rules, list):
            return _fail("rules must be a list of rule objects")
        problems = self._validate_rules(rules)
        if problems:
            return _fail("Invalid mechanical rule(s)", problems)
        if params.get("rules") is not None and params.get("save", True):
            if not bfile:
                return _fail("The board has no file name, so the rules cannot be stored")
            data = mcp_project_settings.load(bfile).get("mechanical") or {}
            data = data if isinstance(data, dict) else {}
            data["rules"] = rules
            saved = mcp_project_settings.update(bfile, "mechanical", data)
        parts = {p["ref"]: p for p in pb.read_parts(self.board)}
        outlines = [o for o, _ in pb.outline(self.board)]
        box = pb.outline_bbox(self.board)
        if box is None:
            return _fail("The board has no Edge.Cuts outline")
        violations, passed = [], []
        allowed = set()
        for i, rule in enumerate(rules):
            refs, missing = match_refs(rule.get("refs"), list(parts))
            for m in missing:
                violations.append({"rule": i, "ref": m, "problem": "no such footprint"})
            if rule.get("allowOverhang"):
                allowed |= set(refs)
                continue
            if rule.get("mustBeWithinMmOfEdge"):
                spec = rule["mustBeWithinMmOfEdge"]
                edge, edge_mm = str(spec.get("edge", "nearest")).lower(), float(spec["mm"])
                for ref in refs:
                    d, which = self._edge_distance(parts[ref]["shape"], box, outlines, edge)
                    rec = {"rule": i, "ref": ref, "edge": which, "distanceMm": _r(d), "mm": edge_mm}
                    (violations if d > edge_mm + 1e-6 else passed).append(
                        dict(rec, problem="too far from edge") if d > edge_mm + 1e-6 else rec
                    )
            if rule.get("mustFace"):
                want = str(rule["mustFace"]).lower()
                for ref in refs:
                    o = self._orientation(parts[ref]["fp"], outlines)
                    ok = o.get("facesNearestEdge") if want == "edge" else o.get("facing") == want
                    rec = {"rule": i, "ref": ref, "facing": o.get("facing"), "want": want}
                    (passed if ok else violations).append(
                        rec if ok else dict(rec, problem="faces the wrong way")
                    )
        overhangs = []
        # MCP_ISSUES #55: measure what lies outside the board polygon (notches, holes),
        # not the distance a bounding box reaches across the board.
        holes = [h for _, hs in pb.outline(self.board) for h in hs]
        region = pg.board_region(outlines, holes)
        for ref, p in parts.items():
            if not outlines:
                break
            if region is not None:
                depth, area = pg.outside_region(p["shape"], region)
                if depth <= 1e-4 and area <= 1e-4:
                    continue
                overhangs.append(
                    {"ref": ref, "overhangMm": _r(depth), "outsideAreaMm2": _r(area, 2),
                     "allowed": ref in allowed}
                )  # fmt: skip
            elif not p["shape"].inside(outlines):
                rays = [
                    pg.edge_distance_toward(p["shape"].bbox, d, outlines) for d in pg.DIR_VECTORS
                ]
                over = max([0.0] + [-v for v in rays if v is not None])
                overhangs.append({"ref": ref, "overhangMm": _r(over), "allowed": ref in allowed})
        unexpected = [o for o in overhangs if not o["allowed"]]
        for o in unexpected:
            violations.append(
                {"ref": o["ref"], "problem": "courtyard crosses the board edge",
                 "overhangMm": o["overhangMm"],
                 **({"outsideAreaMm2": o["outsideAreaMm2"]} if "outsideAreaMm2" in o else {})}
            )  # fmt: skip
        limit = resolve_limit(params)
        out = {
            "success": True,
            "message": f"{len(rules)} rule(s): {len(violations)} violation(s), "
            f"{len(passed)} check(s) passed, {len(overhangs) - len(unexpected)} accepted "
            f"overhang(s)",
            "rulesStored": saved,
            "acceptedOverhangs": [o for o in overhangs if o["allowed"]][:limit],
            **summarize_items(violations, limit, "violations"),
            "passedCount": len(passed),
        }
        if params.get("detail") == "full":
            out["passed"] = passed
        return out

    @staticmethod
    def _validate_rules(rules: List[Any]) -> List[str]:
        problems = []
        for i, rule in enumerate(rules):
            if not isinstance(rule, dict) or not rule.get("refs"):
                problems.append(f"rule {i}: needs refs")
                continue
            kinds = [k for k in ("mustBeWithinMmOfEdge", "allowOverhang", "mustFace") if k in rule]
            if not kinds:
                problems.append(f"rule {i}: needs mustBeWithinMmOfEdge, allowOverhang or mustFace")
            spec = rule.get("mustBeWithinMmOfEdge")
            if spec is not None:
                if not isinstance(spec, dict) or "mm" not in spec:
                    problems.append(f"rule {i}: mustBeWithinMmOfEdge needs {{edge, mm}}")
                elif str(spec.get("edge", "nearest")).lower() not in EDGES:
                    problems.append(f"rule {i}: edge must be one of {', '.join(EDGES)}")
            face = rule.get("mustFace")
            if face is not None and str(face).lower() not in (
                "edge",
                "left",
                "right",
                "up",
                "down",
            ):
                problems.append(f"rule {i}: mustFace must be edge, left, right, up or down")
        return problems

    @staticmethod
    def _edge_distance(shape: pg.Shape, box, outlines, edge: str) -> Tuple[float, str]:
        sb = shape.bbox
        d = {
            "left": sb[0] - box[0],
            "right": box[2] - sb[2],
            "top": sb[1] - box[1],
            "bottom": box[3] - sb[3],
        }
        if edge != "nearest":
            ray = {"left": "left", "right": "right", "top": "up", "bottom": "down"}[edge]
            v = pg.edge_distance_toward(sb, ray, outlines) if outlines else None
            return (d[edge] if v is None else v), edge
        if outlines:
            best = None
            for o in outlines:
                n = len(o)
                for poly in shape.polys:
                    for i in range(n):
                        a, b = o[i], o[(i + 1) % n]
                        for j in range(len(poly)):
                            dd = g.segment_distance(a, b, poly[j], poly[(j + 1) % len(poly)])
                            if best is None or dd < best:
                                best = dd
            if best is not None:
                inside = shape.inside(outlines)
                return (best if inside else -best), min(d, key=lambda k: d[k])
        k = min(d, key=lambda k: d[k])
        return d[k], k

    # ================================================================ resolve_overlaps

    def resolve_overlaps(self, params: Dict[str, Any]) -> Dict[str, Any]:
        err = self._no_board()
        if err:
            return err
        try:
            max_move = float(params.get("maxMoveMm", 5.0))
            clearance = float(params.get("clearanceMm", 0.0))
            step = float(params.get("gridMm", 0.25))
            region = parse_region(params.get("region"))
        except (TypeError, ValueError) as exc:
            return _fail(f"Bad parameter: {exc}")
        parts = self._read_parts(params)
        by_ref = {p["ref"]: p for p in parts}
        all_refs = list(by_ref)
        if params.get("refs"):
            scope, missing = match_refs(params["refs"], all_refs)
            if missing:
                return _fail(f"Footprint(s) not found: {', '.join(missing)}")
        elif region:
            scope = [
                r for r in all_refs if g.point_in_polygon((by_ref[r]["x"], by_ref[r]["y"]), region)
            ]
        else:
            scope = all_refs
        fixed, _ = match_refs(params.get("fixed") or [], all_refs)
        fixed_set = set(fixed)
        scope_set = set(scope)

        def movable(ref: str) -> bool:
            p = by_ref[ref]
            return (
                ref in scope_set
                and ref not in fixed_set
                and not p["locked"]
                and pg.ref_prefix(ref) not in ("H", "MH", "FID", "MB")
                and p["padCount"] > 0
            )

        bfile = pb.board_file(self.board)
        overhang_ok = overhang_allowed(bfile, all_refs)
        outlines = [o for o, _ in pb.outline(self.board)]
        area = [region] if region and params.get("stayInRegion", True) else None
        idx = {s: self._index(parts, s) for s in ("F", "B")}
        link_list = pg.support_links(parts, **self._audit_opts(params))
        links = {link["ref"]: link for link in link_list}
        owners = self._owners(params, link_list, by_ref)  # before anything moves
        max_decap = _float(params, "maxDecapDistanceMm", DEFAULT_DECAP_MM)
        max_local = _float(params, "maxSupportDistanceMm", 2 * max_decap)
        offsets = pg.spiral_offsets(step, max_move)
        copper = (
            CopperIndex(self.board, parts, float(params.get("copperClearanceMm", 0.15)))
            if params.get("avoidCopper", True)
            else None
        )

        moved: Dict[str, Dict[str, Any]] = {}
        unresolved: Dict[Tuple[str, str], str] = {}
        for _pass in range(int(params.get("maxPasses", 5))):
            changed = False
            for ref in sorted(scope, key=lambda r: (by_ref[r]["shape"].area, r)):
                p = by_ref[ref]
                hits = sorted(
                    {(o, s) for s, sh in pb.side_shapes(p).items()
                     for o in idx[s].hits(sh, clearance, ignore=[ref])}
                )  # fmt: skip
                for other, s in hits:
                    pair = tuple(sorted((ref, other)))
                    mine = pb.side_shapes(by_ref[ref]).get(s)
                    theirs = pb.side_shapes(by_ref[other]).get(s)
                    if mine is None or theirs is None or not mine.overlaps(theirs, clearance):
                        continue
                    cands = [r for r in pair if movable(r)]
                    if not cands:
                        unresolved[pair] = "both parts are fixed, locked or outside the scope"
                        continue
                    mover = min(cands, key=lambda r: (by_ref[r]["shape"].area, r))
                    spot = self._free_spot(
                        by_ref[mover], idx, offsets, clearance, outlines, area,
                        mover in overhang_ok, links.get(mover), by_ref, max_decap, max_local,
                        copper, (owners.get(mover) or {}).get("ic"),
                    )  # fmt: skip
                    if spot is None:
                        unresolved[pair] = (
                            f"no spot for {mover} within {max_move} mm clear of courtyards"
                            + (" and other-net copper (avoidCopper)" if copper else "")
                        )
                        continue
                    self._move_part(by_ref[mover], spot, idx)
                    rec = moved.setdefault(
                        mover, {"ref": mover, "from": [_r(spot[2]), _r(spot[3])]}
                    )
                    rec["to"] = [_r(spot[0]), _r(spot[1])]
                    unresolved.pop(pair, None)
                    changed = True
            if not changed:
                break
        # what is still overlapping
        remaining = set()
        for ref in scope:
            p = by_ref[ref]
            for s, sh in pb.side_shapes(p).items():
                for other in idx[s].hits(sh, clearance, ignore=[ref]):
                    remaining.add(tuple(sorted((ref, other))))
        unresolved = {k: v for k, v in unresolved.items() if k in remaining}
        for pair in remaining:
            unresolved.setdefault(pair, "still overlapping")
        moves = []
        for rec in moved.values():
            rec["distanceMm"] = _r(
                math.hypot(rec["to"][0] - rec["from"][0], rec["to"][1] - rec["from"][1])
            )
            moves.append(rec)
        moves.sort(key=lambda m: m["ref"])
        dry = bool(params.get("dryRun"))
        dangling = 0
        if moves and not dry:
            old_pads = []
            for m in moves:
                fp = by_ref[m["ref"]]["fp"]
                old_pads += [(pd.GetNetname(), *pb.xy(pd.GetPosition())) for pd in fp.Pads()]
                fp.SetPosition(pb.vec(*m["to"]))
            dangling = self._dangling_ends(self.board, old_pads)
        limit = resolve_limit(params)
        audit_refs = [m["ref"] for m in moves]
        audit = (
            self._audit(params, list(by_ref.values()), audit_refs, limit, owners)
            if audit_refs
            else {"checked": 0, "tooFarCount": 0, "tooFar": []}
        )
        un = [{"refs": list(k), "reason": v} for k, v in sorted(unresolved.items())]
        result = {
            "success": True,
            "dryRun": dry,
            "message": f"{'Would move' if dry else 'Moved'} {len(moves)} part(s); "
            f"{len(un)} overlap(s) left; support audit: {audit['tooFarCount']} part(s) too far",
            **summarize_items(moves, limit, "moved"),
            **summarize_items(un, limit, "unresolved"),
            "supportAudit": audit,
        }
        if dangling:
            result["danglingTrackEnds"] = dangling
            result["hint"] = "Moved parts left track ends behind: run cleanup_dangling and re-route"
        if dry or not moves:
            result["_skipAutoSave"] = True
        return result

    def _free_spot(
        self, part, idx, offsets, clearance, outlines, area, may_overhang, link, by_ref,
        max_decap, max_local, copper=None, owner=None,
    ):  # fmt: skip
        x0, y0 = part["x"], part["y"]
        shape = part["shape"]
        fallback = None
        limit = (max_local if link and link["kind"] == "local" else max_decap) if link else None
        inside = bool(outlines) and shape.inside(outlines)
        keep_inside = inside and not may_overhang
        # A part that already crosses the edge may move, but not farther out.
        region = pg.board_region(outlines) if outlines and not inside else None
        over_now = overhang(shape, outlines, region) if outlines and not inside else 0.0
        cu_now = copper.conflicts(part, 0.0, 0.0) if copper is not None else set()
        for dx, dy in offsets[1:]:
            cand = shape.translated(dx, dy)
            if area and not cand.inside(area):
                continue
            if keep_inside and not cand.inside(outlines):
                continue
            if outlines and not inside and overhang(cand, outlines, region) > over_now + 1e-6:
                continue
            if any(
                idx[s].any_hit(sh.translated(dx, dy), clearance, ignore=[part["ref"]])
                for s, sh in pb.side_shapes(part).items()
            ):
                continue
            if copper is not None and not copper.conflicts(part, dx, dy) <= cu_now:
                continue
            spot = (x0 + dx, y0 + dy, x0, y0)
            if link is None:
                return spot
            moved_link = dict(
                link, pads={n: (q[0] + dx, q[1] + dy) for n, q in link["pads"].items()}
            )
            m = pg.measure_link(moved_link, by_ref, owner)
            if m is None or m["distanceMm"] <= limit:
                return spot
            if fallback is None:
                fallback = spot
        return fallback

    @staticmethod
    def _move_part(part, spot, idx) -> None:
        dx, dy = spot[0] - part["x"], spot[1] - part["y"]
        part["x"], part["y"] = spot[0], spot[1]
        part["shape"] = part["shape"].translated(dx, dy)
        part["shapes"] = {s: sh.translated(dx, dy) for s, sh in pb.side_shapes(part).items()}
        part["shapes"][part["side"]] = part["shape"]
        for pad in part["pads"]:
            pad["x"] += dx
            pad["y"] += dy
            b = pad["bbox"]
            pad["bbox"] = (b[0] + dx, b[1] + dy, b[2] + dx, b[3] + dy)
        for s, sh in part["shapes"].items():
            idx[s].add(part["ref"], sh)

    # ================================================================ place_supporting_parts

    def place_supporting_parts(self, params: Dict[str, Any]) -> Dict[str, Any]:
        err = self._no_board()
        if err:
            return err
        ic_ref = params.get("ic")
        if not ic_ref:
            return _fail("ic is required (the reference of the IC the parts support)")
        try:
            max_dist = float(params.get("maxDistanceMm", 10.0))
            clearance = float(params.get("clearanceMm", 0.1))
            step = float(params.get("gridMm", 0.25))
            rotations = [float(r) for r in params.get("rotations", (0, 90, 180, 270))]
        except (TypeError, ValueError) as exc:
            return _fail(f"Bad parameter: {exc}")
        area, aerr = self._area(params)
        if aerr:
            return _fail(aerr)
        if params.get("zones"):
            # Spec 4.3: an owner's block may be several rects; a part must fit in one.
            try:
                area = [g.parse_polygon(z) for z in params["zones"]]
                if params.get("zone") is not None:
                    area.append(g.parse_polygon(params["zone"]))
            except (TypeError, ValueError) as exc:
                return _fail(f"zones: {exc}")
        parts = self._read_parts(params)
        by_ref = {p["ref"]: p for p in parts}
        if ic_ref not in by_ref:
            return _fail(f"IC {ic_ref} not found")
        ic = by_ref[ic_ref]
        opts = self._audit_opts(params)
        link_list = pg.support_links(parts, **opts)
        links = {link["ref"]: link for link in link_list}
        refs_param = params.get("refs", "auto")
        max_decap = _float(params, "maxDecapDistanceMm", DEFAULT_DECAP_MM)
        max_local = _float(params, "maxSupportDistanceMm", 2 * max_decap)
        respect = bool(params.get("respectCurrentOwner", True))
        pin_param = params.get("pin")
        anchor_pin = None
        if pin_param is not None and str(pin_param) != "":
            anchor_pin = next((p for p in ic["pads"] if p["num"] == str(pin_param)), None)
            if anchor_pin is None:
                return _fail(f"{ic_ref} has no pin {pin_param}")
            if not pg.is_connected_net(anchor_pin["net"]):
                return _fail(f"{ic_ref} pin {pin_param} is not connected to a net")
        # Ownership at call time (where the designer put the parts), before anything moves.
        owners = self._owners(params, link_list, by_ref)

        def limit_of(link: Dict[str, Any]) -> float:
            return max_local if link["kind"] == "local" else max_decap

        skipped: List[Dict[str, Any]] = []
        if refs_param == "auto" or refs_param is None:
            chosen = []
            for ref, link in sorted(links.items(), key=lambda kv: _natural(kv[0])):
                if ic_ref not in link["candidates"]:
                    continue
                if params.get("kinds") and link["kind"] not in params["kinds"]:
                    continue
                if anchor_pin is not None and anchor_pin["net"] not in link["nets"]:
                    continue
                if (owners.get(ref) or {}).get("ic") != ic_ref:
                    continue
                if params.get("onlyFar", True):
                    m = pg.measure_link(link, by_ref, ic_ref)
                    if m and m["distanceMm"] <= limit_of(link):
                        continue
                chosen.append(ref)
        else:
            chosen, missing = match_refs(refs_param, list(by_ref))
            if missing:
                return _fail(f"Footprint(s) not found: {', '.join(missing)}")
            if anchor_pin is not None:
                for r in chosen:
                    if r not in links or ic_ref not in links[r]["candidates"]:
                        synth = self._pin_link(by_ref[r], ic_ref, anchor_pin["net"], opts)
                        if synth is not None:
                            links[r] = synth
            if respect:
                # Never take a part that already sits within the limit of another IC's
                # supply pin on its net: it is that IC's part.
                keep = []
                for r in chosen:
                    lk = links.get(r)
                    mine = owners.get(r) or {}
                    other = (
                        pg.held_by_other(lk, by_ref, ic_ref, limit_of(lk))
                        if lk
                        and ic_ref in lk["candidates"]
                        and not (
                            mine.get("ic") == ic_ref and mine.get("basis") == pg.NUMBERING_BASIS
                        )
                        else None
                    )
                    if other is None:
                        keep.append(r)
                        continue
                    skipped.append(
                        {
                            "ref": r,
                            "reason": f"already {other['distanceMm']} mm from {other['ic']} pin "
                            f"{other['pin']} ({other['net']}); pass respectCurrentOwner: false "
                            "to take it anyway",
                        }
                    )
                chosen = keep
        # MCP_ISSUES #65: a listed part that no rule ties to the IC is anchored to an IC
        # pin on a net it shares, or placed after a listed support part it shares a net
        # with (an LED's resistor, a crystal's load cap); a part with neither is skipped,
        # not the whole call.
        chain_owner: Dict[str, str] = {}
        order_keys: Dict[str, Tuple] = {}

        def tied(r: str) -> bool:
            lk = links.get(r)
            if lk is None or ic_ref not in lk["candidates"]:
                return False
            return anchor_pin is None or anchor_pin["net"] in lk["nets"]

        loose = [r for r in chosen if not tied(r)]
        kind_order = {"decoupling": 0, "flying": 1, "local": 2, "chain": 3}
        for r in chosen:
            if r not in loose:
                order_keys[r] = (
                    pg.support_order_class(by_ref[r], links[r]["kind"]),
                    kind_order.get(links[r]["kind"], 3),
                    _natural(r),
                )
        if loose:
            net_size: Dict[str, int] = {}
            for p in parts:
                for pad in p["pads"]:
                    net_size[pad["net"]] = net_size.get(pad["net"], 0) + 1
            for r in loose:
                order_keys[r] = (pg.support_order_class(by_ref[r], "local"), 3, _natural(r))
            pending = sorted(loose, key=lambda r: order_keys[r])
            why: Dict[str, str] = {}
            progress = True
            while pending and progress:  # an owner must be resolved before its parts
                progress = False
                for r in list(pending):
                    lk, owner, why[r] = self._loose_link(
                        by_ref[r], ic, [q for q in chosen if tied(q)], by_ref, order_keys,
                        net_size, opts, anchor_pin,
                    )  # fmt: skip
                    if lk is None:
                        continue
                    links[r] = lk
                    if owner:
                        chain_owner[r] = owner
                    pending.remove(r)
                    progress = True
            for r in pending:
                skipped.append({"ref": r, "reason": why[r]})
            chosen = [r for r in chosen if tied(r)]
        side_param = str(params.get("side", "same")).lower()
        if side_param not in ("same", "top", "bottom"):
            return _fail("side must be same, top or bottom")
        target_side = ic["side"] if side_param == "same" else ("F" if side_param == "top" else "B")
        # Order (spec 4.3): small decaps, other decaps, flying caps, crystals, load caps,
        # the rest; a part whose owner is another listed support part after that part.
        chosen = pg.order_support_parts(chosen, order_keys, chain_owner)

        # Pin usage: one decap per supply pin, round-robin, counting caps already in place.
        usage: Dict[str, int] = {}
        for ref, link in links.items():
            if ref in chosen or ic_ref not in link["candidates"]:
                continue
            m = pg.measure_link(link, by_ref, ic_ref)
            if m and m["distanceMm"] <= max_decap:
                usage[m["pin"]] = usage.get(m["pin"], 0) + 1

        idx = {s: self._index([p for p in parts if p["ref"] not in chosen], s) for s in "FB"}
        try:
            n_keepouts = self._add_keepouts(idx, params)
        except ValueError as exc:
            return _fail(f"keepouts: {exc}")
        lanes = None
        if params.get("keepEscapeLanes", True):
            lane_list = pg.escape_lanes(
                [p for p in parts if p["side"] == target_side and pg.is_ic(p)],
                lane_mm=_float(params, "escapeLaneMm", 1.2),
                pitch_max=_float(params, "escapeLanePitchMm", 0.65),
                skip=chosen,
            )
            lanes = pg.LaneIndex(lane_list) if lane_list else None
        copper = (
            CopperIndex(self.board, parts, float(params.get("copperClearanceMm", 0.15)))
            if params.get("avoidCopper", True)
            else None
        )
        dry = bool(params.get("dryRun"))
        originals = {}
        placed: List[Dict[str, Any]] = []
        failed: List[Dict[str, Any]] = []
        templates: Dict[str, Tuple[Dict[str, Any], set]] = {}
        offsets = pg.spiral_offsets(step, max_dist)
        zone_box = (
            g.bbox([pt for poly in area for pt in poly])
            if params.get("zone") is not None or params.get("zones")
            else None
        )
        for ref in chosen:
            part, link = by_ref[ref], links[ref]
            fp = part["fp"]
            originals[ref] = (
                pb.copy_vec(fp.GetPosition()),
                fp.GetOrientationDegrees(),
                part["side"],
            )
            if part["side"] != target_side:
                pb.flip(fp)
            local = self._local_template(fp)
            plan = self._anchor_plan(link, ic, anchor_pin, usage, by_ref)
            nets = {n for n, _ in local["pads"] if n}
            best = self._best_spot(
                local, rotations, plan["anchor"], link, ic, offsets, step, idx[target_side],
                clearance, area, copper, zone_box=zone_box, legs=plan["legs"], lanes=lanes,
                part_nets=nets,
            )  # fmt: skip
            if best is None:
                fail = self._diagnose_spot(
                    local, rotations, plan["anchor"], offsets, step, idx[target_side],
                    clearance, area, copper, zone_box, max_dist, lanes=lanes, part_nets=nets,
                )  # fmt: skip
                if fail.get("bestRejectedSpot"):
                    fail["bestRejectedSpot"]["side"] = "bottom" if target_side == "B" else "top"
                failed.append({"ref": ref, "pin": plan["pin"], **fail})
                self._restore(fp, originals[ref], target_side)
                del originals[ref]
                for s, sh in pb.side_shapes(part).items():
                    idx[s].add(ref, sh)
                continue
            turned = False
            if len(local["pads"]) == 2:
                best, turned = self._turn_if_crossed(
                    local, best, plan, idx[target_side], clearance, area, copper, lanes, nets
                )
            score, x, y, rot, shape = best
            idx[target_side].add(ref, shape)
            entry = {
                "ref": ref,
                "kind": link["kind"],
                "net": link["net"],
                "pin": plan["pin"],
                **({"pinName": plan["pinName"]} if plan.get("pinName") else {}),
                **({"owner": link["owner"]} if link.get("owner") else {}),
                "x": _r(x),
                "y": _r(y),
                "rotation": rot,
                "side": "bottom" if target_side == "B" else "top",
                "padToPinMm": _r(score),
            }
            if turned:
                entry["turned180"] = True
            placed.append(entry)
            templates[ref] = (local, nets)
            fp.SetOrientationDegrees(rot)
            fp.SetPosition(pb.vec(x, y))
        decap_pass = self._decap_orientation_pass(
            placed, templates, idx[target_side], clearance, area, copper, lanes
        )
        # by_ref still holds the pads where they were before the move.
        placed_refs = {p["ref"] for p in placed}
        old_pads = [(p["net"], p["x"], p["y"]) for ref in placed_refs for p in by_ref[ref]["pads"]]
        fresh = pb.read_parts(self.board, with_shape=False)
        reply_limit = resolve_limit(params)
        self._copy_pin_roles(by_ref, fresh)
        audit = self._audit(params, fresh, [ic_ref], reply_limit, owners)
        if dry:
            for ref, orig in originals.items():
                self._restore(by_ref[ref]["fp"], orig, by_ref[ref]["side"])
        dangling = 0 if dry else self._dangling_ends(self.board, old_pads)
        message = (
            f"{'Would place' if dry else 'Placed'} {len(placed)} of {len(chosen)} "
            f"part(s) around {ic_ref}"
        )
        if failed:
            message += f"; {failed[0]['ref']} not placed: {failed[0]['reason']}"
            if len(failed) > 1:
                message += f" (+{len(failed) - 1} more, see failed)"
        if skipped:
            message += f"; {len(skipped)} skipped (see skipped)"
        message += f"; support audit: {audit['tooFarCount']} part(s) too far"
        result = {
            "success": True,
            "dryRun": dry,
            "message": message,
            **summarize_items(placed, reply_limit, "placed"),
            **summarize_items(failed, reply_limit, "failed"),
            # Pre-#47 key, kept for programs that read it: refs and reasons only.
            "unplaced": [{"ref": f["ref"], "reason": f["reason"]} for f in failed],
            "supportAudit": audit,
            "pinRoles": self._pin_source,
        }
        if lanes is not None:
            result["escapeLanes"] = len(lanes)
        if decap_pass is not None:
            result["decapOrientation"] = decap_pass
        if n_keepouts:
            result["keepouts"] = n_keepouts
        if skipped:
            result.update(summarize_items(skipped, reply_limit, "skipped"))
        if dangling:
            result["danglingTrackEnds"] = dangling
            result["hint"] = "Moved parts left track ends behind: run cleanup_dangling and re-route"
        if dry or not placed:
            result["_skipAutoSave"] = True
        return result

    def _loose_link(
        self, part, ic, resolved, by_ref, order_keys, net_size, opts, anchor_pin
    ) -> Tuple[Optional[Dict[str, Any]], Optional[str], str]:
        """(link, support-part owner, reason) for a listed part that support_links does not
        tie to the IC. A listed crystal it shares a net with is its owner (a load cap goes
        to the crystal); else an IC pin on a shared net (the least shared net first); else
        another listed part it shares a net with, placed before it (an LED's resistor goes
        to the LED, a divider's second resistor to the first)."""
        ground = opts.get("ground_nets", ())
        ic_ref = ic["ref"]
        mine = {
            p["net"]: (p["x"], p["y"])
            for p in part["pads"]
            if pg.is_connected_net(p["net"]) and not pg.is_ground(p["net"], ground)
        }
        if not mine:
            return None, None, "no pad on a connected non-ground net"
        if anchor_pin is not None:
            net = anchor_pin["net"]
            if net not in mine:
                return (
                    None,
                    None,
                    (f"not on the net of {ic_ref} pin {anchor_pin['num']} ({anchor_pin['net']})"),
                )
            return self._net_link(part, ic_ref, net, mine, opts), None, ""

        def owner_on(pred) -> Optional[Tuple[str, str]]:
            best = None
            for q in resolved:
                if q == part["ref"] or not pred(q):
                    continue
                shared = sorted(
                    {p["net"] for p in by_ref[q]["pads"]} & set(mine),
                    key=lambda n: (net_size.get(n, 0), n),
                )
                if shared:
                    key = (order_keys[q], q)
                    if best is None or key < best[0]:
                        best = (key, q, shared[0])
            return (best[1], best[2]) if best else None

        mykey = order_keys[part["ref"]]
        hit = owner_on(lambda q: order_keys[q][0] == CRYSTAL_CLASS < mykey[0])
        if hit is None:
            ic_nets = {p["net"] for p in ic["pads"]}
            shared = sorted((n for n in mine if n in ic_nets), key=lambda n: (net_size[n], n))
            if shared:
                return self._net_link(part, ic_ref, shared[0], mine, opts), None, ""
            hit = owner_on(lambda q: True)
        if hit is None:
            return (
                None,
                None,
                (
                    f"shares no net with {ic_ref} or with another listed part that the tool can "
                    "anchor to"
                ),
            )
        owner, net = hit
        link = self._net_link(part, ic_ref, net, mine, opts)
        link.update(kind="chain", owner=owner)
        return link, owner, ""

    @staticmethod
    def _net_link(part, ic_ref, net, mine, opts) -> Dict[str, Any]:
        others = [p["net"] for p in part["pads"] if p["net"] != net]
        grounded = bool(others) and all(
            pg.is_ground(n, opts.get("ground_nets", ())) for n in others
        )
        cap2 = pg.ref_prefix(part["ref"]) == "C" and len(part["pads"]) == 2
        return {
            "ref": part["ref"],
            "kind": "decoupling" if cap2 and grounded else "local",
            "net": net,
            "nets": [net],
            "candidates": [ic_ref],
            "sameSheet": True,
            "pads": {net: mine[net]},
        }

    def _anchor_plan(self, link, ic, anchor_pin, usage, by_ref) -> Dict[str, Any]:
        """Where to search from and what to measure for one part: ``anchor`` (x, y),
        ``pin`` (label), ``legs`` [(net, [points])] scored by pad distance, ``targets``
        {net: [points]} for the crossed-link rule (the pin, plus the owner's pins within
        1.3 mm of it on the part's other nets, exposed pads excluded)."""

        def xy(p):
            return (p["x"], p["y"])

        if link["kind"] == "chain":
            # Read the owner where it is now: it may have just been placed.
            owner = pb.part_info(by_ref[link["owner"]]["fp"], with_shape=False)
            on_net = [p for p in owner["pads"] if p["net"] == link["net"]]
            pts = [xy(p) for p in on_net] or [xy(owner)]
            anchor = pts[0]
            return {
                "anchor": anchor,
                "pin": f"{link['owner']}.{on_net[0]['num'] if on_net else ''}",
                "legs": [(link["net"], pts)],
                "targets": dict(pg.neighbour_pins(owner, anchor, 3.0), **{link["net"]: pts}),
            }
        if link["kind"] == "flying" and anchor_pin is None and len(link["nets"]) == 2:
            # MCP_ISSUES #65: a flying / bootstrap cap goes to the midpoint of its two pins
            # (C116 BOOT-SW went 5.8 mm away on the far side of U103).
            n1, n2 = link["nets"]
            pairs = [
                (pg._dist(xy(a), xy(b)), _natural(a["num"]), a, b)
                for a in pg.link_pins(link, ic, n1)
                for b in pg.link_pins(link, ic, n2)
            ]
            if pairs:
                _, _, a, b = min(pairs, key=lambda t: (t[0], t[1]))
                mid = ((a["x"] + b["x"]) / 2, (a["y"] + b["y"]) / 2)
                return {
                    "anchor": mid,
                    "pin": f"{a['num']}/{b['num']}",
                    "legs": [(n1, [xy(a)]), (n2, [xy(b)])],
                    "targets": {n1: [xy(a)], n2: [xy(b)]},
                }
        if anchor_pin is not None:
            pin = anchor_pin
        else:
            pins = sorted(pg.link_pins(link, ic, link["net"]), key=lambda p: _natural(p["num"]))
            pin = min(pins, key=lambda p: usage.get(p["num"], 0))
        usage[pin["num"]] = usage.get(pin["num"], 0) + 1
        legs = []
        for net in link["nets"]:
            if net == link["net"] and (link["kind"] == "decoupling" or anchor_pin is not None):
                legs.append((net, [xy(pin)]))
            else:
                legs.append((net, [xy(p) for p in ic["pads"] if p["net"] == net]))
        targets = pg.neighbour_pins(ic, xy(pin))
        targets[link["net"]] = [xy(pin)]
        return {
            "anchor": xy(pin),
            "pin": pin["num"],
            "pinName": pin.get("pinName"),
            "legs": legs,
            "targets": targets,
        }

    def _turn_if_crossed(self, local, best, plan, idx, clearance, area, copper, lanes, nets):
        """Spec 4.3 crossed-link rule: turn a 2-pad part 180 degrees in place when its
        links to the owner pin and that pin's neighbour cross (or, uncrossed, are
        shorter turned round), so check_decap_orientation finds nothing by construction.
        Returns (best, turned)."""
        score, x, y, rot, shape = best
        targets = plan["targets"]

        def links(rt):
            segs = []
            for net, p in self._probe(local, rt)[1]:
                pts = targets.get(net)
                if net and pts:
                    a = (x + p[0], y + p[1])
                    segs.append((a, min(pts, key=lambda q: pg._dist(a, q))))
            return segs

        alt_rot = (rot + 180) % 360
        cur, alt = links(rot), links(alt_rot)
        crossed_now, crossed_alt = pg.links_cross(cur), pg.links_cross(alt)
        better = (crossed_now and not crossed_alt) or (
            len(cur) == 2
            and len(alt) == 2
            and not crossed_alt
            and pg.links_length(alt) < pg.links_length(cur) - 0.05
        )
        if not better:
            return best, False
        shape0, pads0, probe = self._probe(local, alt_rot)
        cand = shape0.translated(x, y)
        if area and not cand.inside(area):
            return best, False
        if idx.any_hit(cand, clearance):
            return best, False
        if copper is not None and copper.conflicts(probe, x, y):
            return best, False
        if lanes is not None and lanes.blocking(cand, nets):
            return best, False
        return (self._leg_score(pads0, x, y, plan["legs"]), x, y, alt_rot, cand), True

    def _decap_orientation_pass(self, placed, templates, idx, clearance, area, copper, lanes):
        """check_decap_orientation over the placed 2-pad parts: one it calls swapped is
        turned 180 degrees in place when that pose is legal (courtyards, zone, copper,
        escape lanes), so the audit finds 0 by construction. None when nothing to check."""
        from commands.pin_audit import check_decap_orientation

        caps = {
            p["ref"]: p
            for p in placed
            if len(templates.get(p["ref"], ({"pads": []},))[0]["pads"]) == 2
        }
        if not caps:
            return None
        try:
            audit = check_decap_orientation(self.board, {"limit": 100000})
        except Exception as exc:  # the audit is a check, never a reason to fail the placement
            logger.warning(f"place_supporting_parts: decap orientation not checked: {exc}")
            return {"checked": 0, "error": str(exc)}
        swapped = [r for r in audit.get("swapped") or [] if r.get("cap") in caps]
        turned, kept = [], []
        for row in swapped:
            ref = row["cap"]
            entry = caps[ref]
            local, nets = templates[ref]
            x, y = entry["x"], entry["y"]
            alt = (float(entry["rotation"]) + 180.0) % 360.0
            _shape0, _pads0, probe = self._probe(local, alt)
            cand = _shape0.translated(x, y)
            legal = not (area and not cand.inside(area))
            legal = legal and not idx.any_hit(cand, clearance, ignore=[ref])
            legal = legal and not (copper is not None and copper.conflicts(probe, x, y))
            legal = legal and not (lanes is not None and lanes.blocking(cand, nets))
            if not legal:
                kept.append(ref)
                continue
            fp = self.board.FindFootprintByReference(ref)
            fp.SetOrientationDegrees(alt)
            idx.remove(ref)
            idx.add(ref, cand)
            entry["rotation"] = alt
            entry["turned180"] = True
            turned.append(ref)
        out: Dict[str, Any] = {"checked": len(caps), "swapped": len(swapped), "turned": turned}
        if kept:
            out["stillSwapped"] = kept
        return out

    @staticmethod
    def _leg_score(pads0, x, y, legs) -> float:
        """Sum over the legs of the distance from the part's pad on the leg's net to the
        nearest of the leg's points."""
        score = 0.0
        for net, pins in legs:
            mine = [(x + p[0], y + p[1]) for n, p in pads0 if n == net]
            if mine and pins:
                score += min(pg._dist(a, b) for a in mine for b in pins)
        return score

    def _add_keepouts(self, idx, params) -> int:
        """Keep-out rects/polygons from ``keepouts`` (e.g. panel tab spans) and the
        board's rule areas that forbid footprints, as obstacles on their sides."""
        n = 0
        for i, spec in enumerate(params.get("keepouts") or []):
            shape = pg.Shape([g.parse_polygon(spec)])
            for s in "FB":
                idx[s].add(f"keepout {i + 1}", shape)
            n += 1
        try:
            zones = list(self.board.Zones())
        except Exception:
            zones = []
        for z in zones:
            try:
                if not (z.GetIsRuleArea() and z.GetDoNotAllowFootprints()):
                    continue
                polys = [o for o, _ in g.zone_polygons(z)]
                name = z.GetZoneName() or "rule area"
                sides = [
                    s for s, lid in (("F", pcbnew.F_Cu), ("B", pcbnew.B_Cu)) if z.IsOnLayer(lid)
                ]
            except Exception:
                continue
            if not polys:
                continue
            for s in sides:
                idx[s].add(f"keepout {name}", pg.Shape(polys))
            n += 1
        return n

    @staticmethod
    def _pin_link(part, ic_ref, net, opts) -> Optional[Dict[str, Any]]:
        """A support link for a 2-pad part with a pad on ``net``, anchored to one IC (the
        ``pin`` override, for a part support_links does not tie to that IC)."""
        pads = [p for p in part["pads"] if pg.is_connected_net(p["net"])]
        if len(part["pads"]) != 2 or not any(p["net"] == net for p in pads):
            return None
        other = [p["net"] for p in pads if p["net"] != net]
        grounded = bool(other) and pg.is_ground(other[0], opts.get("ground_nets", ()))
        kind = "decoupling" if pg.ref_prefix(part["ref"]) == "C" and grounded else "local"
        xy = next((p["x"], p["y"]) for p in pads if p["net"] == net)
        return {
            "ref": part["ref"],
            "kind": kind,
            "net": net,
            "nets": [net],
            "candidates": [ic_ref],
            "sameSheet": True,
            "pads": {net: xy},
        }

    @staticmethod
    def _restore(fp, orig, current_side) -> None:
        pos, rot, side = orig
        if (pb.is_back(fp) and side == "F") or (not pb.is_back(fp) and side == "B"):
            pb.flip(fp)
        fp.SetOrientationDegrees(rot)
        fp.SetPosition(pos)

    @staticmethod
    def _local_template(fp) -> Dict[str, Any]:
        """Courtyard and pads relative to the footprint position at rotation 0."""
        info = pb.part_info(fp)
        pos, rot = (info["x"], info["y"]), info["rot"]

        def loc(p):
            return g.rotate((p[0] - pos[0], p[1] - pos[1]), -rot)

        quarter = int(round(rot / 90.0)) % 2 == 1

        def half(p):  # half size at rotation 0 (bbox read at the current rotation)
            w, h = (p["h"], p["w"]) if quarter else (p["w"], p["h"])
            return w / 2, h / 2

        return {
            "ref": info["ref"],
            "shape": pg.Shape([[loc(p) for p in poly] for poly in info["shape"].polys]),
            "pads": [(p["net"], loc((p["x"], p["y"]))) for p in info["pads"]],
            "half": [half(p) for p in info["pads"]],
        }

    @staticmethod
    def _probe(local, rot):
        """The part at rotation ``rot`` about its origin: (courtyard, pads, copper probe)."""
        shape0 = local["shape"].rotated(rot)
        pads0 = [(n, g.rotate(p, rot)) for n, p in local["pads"]]
        quarter = int(round(rot / 90.0)) % 2 == 1
        probe = {
            "ref": local["ref"],
            "pads": [
                {"net": n, "bbox": (p[0] - hw, p[1] - hh, p[0] + hw, p[1] + hh)}
                for (n, p), (hw, hh) in zip(
                    pads0, [(b, a) if quarter else (a, b) for a, b in local["half"]]
                )
            ],
        }
        return shape0, pads0, probe

    @staticmethod
    def _zone_window(shape0, zone_box, step):
        """Origin ranges that keep the rotated courtyard inside the zone's bbox, and per
        axis whether the grid has no position in that range (then the candidate is clamped
        into the range: a zone barely larger than the part may fall between grid points).
        None when the courtyard does not fit at all."""
        if zone_box is None:
            return None, (False, False)
        sb = shape0.bbox
        xr = (zone_box[0] - sb[0], zone_box[2] - sb[2])
        yr = (zone_box[1] - sb[1], zone_box[3] - sb[3])
        if xr[0] > xr[1] + pg.TOL or yr[0] > yr[1] + pg.TOL:
            return False, (False, False)

        def off_grid(r):
            return math.ceil((r[0] - pg.TOL) / step) * step > r[1] + pg.TOL

        return (xr, yr), (off_grid(xr), off_grid(yr))

    def _rotations(self, local, rotations, zone_box, step):
        """(rot, courtyard, pads, probe, window, fix) per rotation whose courtyard can fit
        the zone (every rotation without a zone)."""
        for rot in rotations:
            shape0, pads0, probe = self._probe(local, rot)
            window, fix = self._zone_window(shape0, zone_box, step)
            if window is not False:
                yield rot, shape0, pads0, probe, window, fix

    @staticmethod
    def _positions(anchor, offsets, step, window, fix):
        """Candidate origins (x, y, dx, dy) nearest the anchor first, on the grid; an axis
        whose zone range holds no grid position is clamped into the range."""
        ax, ay = pg.snap(anchor[0], step), pg.snap(anchor[1], step)
        seen = set()
        for dx, dy in offsets:
            x, y = round(ax + dx, 6), round(ay + dy, 6)
            if window and (fix[0] or fix[1]):
                if fix[0]:
                    x = round(min(max(x, window[0][0]), window[0][1]), 6)
                if fix[1]:
                    y = round(min(max(y, window[1][0]), window[1][1]), 6)
                if (x, y) in seen:
                    continue
                seen.add((x, y))
                dx, dy = x - ax, y - ay
            yield x, y, dx, dy

    def _best_spot(
        self, local, rotations, anchor, link, ic, offsets, step, idx, clearance, area,
        copper=None, per_rotation: int = 12, zone_box=None, legs=None, lanes=None,
        part_nets=(),
    ):  # fmt: skip
        """Free spots nearest the anchor pin for each rotation; the best scores by the
        distance from the part's pad(s) to the IC pin(s) on the same net (``legs``:
        [(net, [points])], default every IC pin on each of the link's nets). ``lanes``
        (``pg.LaneIndex``): escape lanes of pins on none of ``part_nets`` stay free."""
        best = None
        if legs is None:
            legs = []
            for net in link["nets"]:
                pins = [(p["x"], p["y"]) for p in ic["pads"] if p["net"] == net]
                if net == link["net"] and link["kind"] == "decoupling":
                    pins = [anchor]
                legs.append((net, pins))
        for rot, shape0, pads0, probe, window, fix in self._rotations(
            local, rotations, zone_box, step
        ):
            found = 0
            for x, y, dx, dy in self._positions(anchor, offsets, step, window, fix):
                cand = shape0.translated(x, y)
                if area and not cand.inside(area):
                    continue
                if idx.any_hit(cand, clearance):
                    continue
                if lanes is not None and lanes.blocking(cand, part_nets):
                    continue
                if copper is not None and copper.conflicts(probe, x, y):
                    continue
                score = self._leg_score(pads0, x, y, legs)
                key = (round(score, 6), math.hypot(dx, dy), rot)
                if best is None or key < best[0]:
                    best = (key, x, y, rot, cand)
                found += 1
                if found >= per_rotation:
                    break
        if best is None:
            return None
        return best[0][0], best[1], best[2], best[3], best[4]

    def _diagnose_spot(
        self, local, rotations, anchor, offsets, step, idx, clearance, area, copper,
        zone_box, max_dist, lanes=None, part_nets=(),
    ) -> Dict[str, Any]:  # fmt: skip
        """Why ``_best_spot`` found nothing: a reason (``reasonCode`` zoneTooSmall,
        zoneOutOfReach, outsideZone/outsideBoard, courtyard, copper) and the least-bad
        rejected candidate (``bestRejectedSpot``: courtyard-clear spot with the fewest
        copper conflicts, else the spot with the least courtyard overlap)."""
        ref = local["ref"]
        sizes = {}
        for rot in rotations:
            b = local["shape"].rotated(rot).bbox
            sizes[rot] = (b[2] - b[0], b[3] - b[1])
        where = "the zone" if zone_box is not None else "the board outline"
        if zone_box is not None:
            zw, zh = zone_box[2] - zone_box[0], zone_box[3] - zone_box[1]
            fits = [r for r, (w, h) in sizes.items() if w <= zw + pg.TOL and h <= zh + pg.TOL]
            if not fits:
                dims = ", ".join(
                    f"{w:.2f} x {h:.2f} mm at {r:g} deg" for r, (w, h) in sizes.items()
                )
                return {
                    "reasonCode": "zoneTooSmall",
                    "reason": f"zone {zw:.2f} x {zh:.2f} mm is smaller than the courtyard of "
                    f"{ref} ({dims}): no rotation fits",
                    "zoneSizeMm": [_r(zw), _r(zh)],
                    "courtyardSizeMm": {f"{r:g}": [_r(w), _r(h)] for r, (w, h) in sizes.items()},
                }
            px = min(max(anchor[0], zone_box[0]), zone_box[2])
            py = min(max(anchor[1], zone_box[1]), zone_box[3])
            gap = math.hypot(px - anchor[0], py - anchor[1])
            reach = max_dist + max(math.hypot(w, h) / 2 for w, h in sizes.values())
            if gap > reach:
                return {
                    "reasonCode": "zoneOutOfReach",
                    "reason": f"the zone is {gap:.2f} mm from the pin, beyond maxDistanceMm "
                    f"({max_dist}): raise maxDistanceMm",
                    "zoneDistanceMm": _r(gap),
                }
        counts = {"outside": 0, "courtyard": 0, "escapeLane": 0, "copper": 0}
        best_lane: Optional[Tuple[Any, Dict[str, Any]]] = None
        best_cu: Optional[Tuple[Any, Dict[str, Any]]] = None
        best_ov: Optional[Tuple[Any, Dict[str, Any]]] = None
        best_out: Optional[Tuple[Any, Dict[str, Any]]] = None
        cands = (
            (rot, shape0, probe, pos)
            for rot, shape0, _pads, probe, window, fix in self._rotations(
                local, rotations, zone_box, step
            )
            for pos in self._positions(anchor, offsets, step, window, fix)
        )
        for rot, shape0, probe, (x, y, dx, dy) in cands:
            cand = shape0.translated(x, y)
            dist = math.hypot(dx, dy)
            spot = {"x": _r(x), "y": _r(y), "rotation": rot, "pinDistanceMm": _r(dist)}
            if area and not cand.inside(area):
                counts["outside"] += 1
                box = g.bbox([pt for poly in area for pt in poly])
                cb = cand.bbox
                out_mm = max(box[0] - cb[0], box[1] - cb[1], cb[2] - box[2], cb[3] - box[3], 0.0)
                okey = (out_mm, dist)
                if best_out is None or okey < best_out[0]:
                    best_out = (okey, dict(spot, outsideMm=_r(out_mm)))
                continue
            hits = idx.hits(cand, clearance)
            if hits:
                counts["courtyard"] += 1
                ov = 0.0
                for h in hits:
                    a, b = cand.bbox, idx.shapes[h].bbox
                    ov += max(0.0, min(a[2], b[2]) - max(a[0], b[0])) * max(
                        0.0, min(a[3], b[3]) - max(a[1], b[1])
                    )
                key = (len(hits), round(ov, 6), dist)
                if best_ov is None or key < best_ov[0]:
                    best_ov = (key, dict(spot, blockedBy=[str(h) for h in hits],
                                         overlapMm2=_r(ov)))  # fmt: skip
                continue
            blk = lanes.blocking(cand, part_nets) if lanes is not None else []
            if blk:
                counts["escapeLane"] += 1
                lkey = (len(blk), dist)
                if best_lane is None or lkey < best_lane[0]:
                    labels = [f"{b['ref']}.{b['pin']} ({b['net']})" for b in blk[:6]]
                    best_lane = (lkey, dict(spot, blockedBy=labels))
                continue
            if copper is not None:
                ids = copper.conflicts(probe, x, y)
                if ids:
                    counts["copper"] += 1
                    labels = []
                    for k in sorted(ids):
                        net, owner, geo, _box = copper.items[k]
                        kind = {"rect": "pad", "via": "via", "seg": "track"}.get(geo[0], geo[0])
                        lab = f"{owner} {kind} ({net or 'no net'})" if owner else f"{kind} ({net})"
                        if lab not in labels:
                            labels.append(lab)
                    ckey = (len(ids), dist)
                    if best_cu is None or ckey < best_cu[0]:
                        best_cu = (ckey, dict(spot, blockedBy=labels[:6], copperItems=len(ids)))
        inside = counts["courtyard"] + counts["copper"] + counts["escapeLane"]
        if not inside:
            code = "outsideZone" if zone_box is not None else "outsideBoard"
            out: Dict[str, Any] = {
                "reasonCode": code,
                "reason": f"no position within {max_dist} mm of the pin keeps the courtyard "
                f"inside {where}",
            }
            if best_out:
                out["bestRejectedSpot"] = best_out[1]
            return out
        if best_cu is not None:
            spot = best_cu[1]
            out = {
                "reasonCode": "copper",
                "reason": f"every courtyard-clear spot inside {where} touches other-net copper "
                f"(avoidCopper); least: {', '.join(spot['blockedBy'][:3])}",
                "bestRejectedSpot": spot,
            }
        elif best_lane is not None:
            spot = best_lane[1]
            out = {
                "reasonCode": "escapeLane",
                "reason": f"every courtyard-clear spot inside {where} sits in front of another "
                f"net's pin (escape lane, keepEscapeLanes); least: "
                f"{', '.join(spot['blockedBy'][:3])}",
                "bestRejectedSpot": spot,
            }
        else:
            spot = best_ov[1] if best_ov else {}
            out = {
                "reasonCode": "courtyard",
                "reason": f"every spot inside {where} within {max_dist} mm collides with a "
                f"courtyard; least: {', '.join(spot.get('blockedBy', []))} "
                f"({spot.get('overlapMm2', 0)} mm2 overlap)",
                "bestRejectedSpot": spot,
            }
        out["rejected"] = counts
        return out

    # ================================================================ transform_group

    def transform_group(self, params: Dict[str, Any]) -> Dict[str, Any]:
        err = self._no_board()
        if err:
            return err
        board = self.board
        try:
            angle = float(params.get("rotate", 0.0) or 0.0)
            tr = params.get("translate") or {}
            d = (float(tr.get("dx", 0.0)), float(tr.get("dy", 0.0)))
            region = parse_region(params.get("region"))
        except (TypeError, ValueError, AttributeError) as exc:
            return _fail(f"Bad parameter: {exc}")
        parts = self._read_parts(params)
        by_ref = {p["ref"]: p for p in parts}
        if params.get("refs"):
            group, missing = match_refs(params["refs"], list(by_ref))
            if missing:
                return _fail(f"Footprint(s) not found: {', '.join(missing)}")
        elif region:
            group = [r for r, p in by_ref.items() if g.point_in_polygon((p["x"], p["y"]), region)]
        else:
            return _fail("Give refs or region")
        if not group:
            return _fail("No footprint in the group")
        if not angle and d == (0.0, 0.0):
            return _fail("Nothing to do: give rotate and/or translate")
        gset = set(group)
        about = params.get("about", "centroid")
        if isinstance(about, str) and about.lower().startswith("ref:"):
            r = about[4:].strip()
            if r not in by_ref:
                return _fail(f"about: footprint {r} not found")
            center = (by_ref[r]["x"], by_ref[r]["y"])
        elif isinstance(about, str) and about.lower() == "centroid":
            box = g.bbox([pt for r in group for poly in by_ref[r]["shape"].polys for pt in poly])
            center = ((box[0] + box[2]) / 2, (box[1] + box[3]) / 2)
        else:
            try:
                center = g.parse_point(about)
            except ValueError as exc:
                return _fail(f"about: {exc}")
        limit = resolve_limit(params)
        overhang_ok = overhang_allowed(pb.board_file(board), list(by_ref))
        outlines = [o for o, _ in pb.outline(board)]
        before = self._group_overlaps(parts, gset)
        before_out = {r for r in group if outlines and not by_ref[r]["shape"].inside(outlines)}

        carried_items, dragged = [], []
        if params.get("includeTracks", True):
            items = pb.copper_items(board)
            gpads = [dict(p, ref=r) for r in group for p in by_ref[r]["pads"]]
            opads = [dict(p, ref=r) for r, q in by_ref.items() if r not in gset for p in q["pads"]]
            split = pg.copper_groups(items, gpads, opads)
            by_id = {it["id"]: it for it in items}
            carried_items = [by_id[i] for i in split["carried"]]
            dragged = [(by_id[i], end) for i, end in split["dragged"]]

        moved_ids = {it["id"] for it in carried_items} | {it["id"] for it, _ in dragged}
        check = params.get("checkClearance", True)
        hits_before = self._clearance_hits(board, parts, gset, moved_ids, params) if check else []
        known = {tuple(sorted((h["a"], h["b"]))) for h in hits_before}

        # ---- apply, remembering everything for a dry run / reject
        undo: List[Tuple[Any, ...]] = []
        ea = pcbnew.EDA_ANGLE(angle, pcbnew.DEGREES_T) if angle else None
        cvec = pb.vec(*center)
        dvec = pb.vec(*d)
        for r in group:
            fp = by_ref[r]["fp"]
            undo.append(("fp", fp, pb.copy_vec(fp.GetPosition()), fp.GetOrientationDegrees()))
            if ea is not None:
                fp.Rotate(cvec, ea)
            fp.Move(dvec)
        arc_ends = 0
        for it in carried_items:
            t = it["obj"]
            if it["kind"] == "arc":
                undo.append(
                    (
                        "arc",
                        t,
                        pb.copy_vec(t.GetStart()),
                        pb.copy_vec(t.GetMid()),
                        pb.copy_vec(t.GetEnd()),
                    )
                )
            elif it["kind"] == "via":
                undo.append(("via", t, pb.copy_vec(t.GetPosition())))
            else:
                undo.append(("track", t, pb.copy_vec(t.GetStart()), pb.copy_vec(t.GetEnd())))
            if ea is not None:
                t.Rotate(cvec, ea)
            t.Move(dvec)
        for it, end in dragged:
            t = it["obj"]
            if it["kind"] == "arc":
                arc_ends += 1
                continue
            undo.append(("track", t, pb.copy_vec(t.GetStart()), pb.copy_vec(t.GetEnd())))
            p = it[end]
            q = pg.transform_point(p, angle, center, d)
            (t.SetStart if end == "a" else t.SetEnd)(pb.vec(*q))

        # ---- check
        after_parts = pb.read_parts(board)
        self._copy_pin_roles({p["ref"]: p for p in parts}, after_parts)
        after_by = {p["ref"]: p for p in after_parts}
        after = self._group_overlaps(after_parts, gset)
        new_ov = sorted(set(after) - set(before))
        outside = [
            r
            for r in group
            if outlines
            and r not in overhang_ok
            and r not in before_out
            and not after_by[r]["shape"].inside(outlines)
        ]
        hits = []
        if check:
            hits = [
                h
                for h in self._clearance_hits(board, after_parts, gset, moved_ids, params)
                if tuple(sorted((h["a"], h["b"]))) not in known
            ]
        new_problems = bool(new_ov or outside or hits)
        dry = bool(params.get("dryRun"))
        reject = bool(params.get("rejectOnCollision")) and new_problems
        if dry or reject:
            for rec in reversed(undo):
                kind, obj = rec[0], rec[1]
                if kind == "fp":
                    obj.SetOrientationDegrees(rec[3])
                    obj.SetPosition(rec[2])
                elif kind == "arc":
                    obj.SetStart(rec[2])
                    obj.SetMid(rec[3])
                    obj.SetEnd(rec[4])
                elif kind == "via":
                    obj.SetPosition(rec[2])
                else:
                    obj.SetStart(rec[2])
                    obj.SetEnd(rec[3])
        zones = self._zones_touching(board, [after_by[r]["shape"].bbox for r in group])
        audit = self._audit(params, after_parts if not (dry or reject) else parts, group, limit)
        ov = [{"refs": list(p)} for p in new_ov]
        result = {
            "success": not reject,
            "dryRun": dry,
            "message": (
                f"{'Would transform' if dry else ('Rejected' if reject else 'Transformed')} "
                f"{len(group)} footprint(s), {len(carried_items)} copper item(s) carried, "
                f"{len(dragged) - arc_ends} track end(s) dragged; {len(new_ov)} new courtyard "
                f"overlap(s), {len(hits)} clearance hit(s)"
            ),
            "about": [_r(center[0]), _r(center[1])],
            "footprints": len(group),
            "carriedCopper": len(carried_items),
            "draggedTrackEnds": len(dragged) - arc_ends,
            **summarize_items(ov, limit, "newOverlaps"),
            "outsideBoard": outside,
            **summarize_items(hits, limit, "clearanceHits"),
            "clearanceHitsByNet": group_counts(hits, lambda h: h["net"], 10),
            "clearanceHitsBefore": len(hits_before),
            "supportAudit": audit,
        }
        if arc_ends:
            result["arcEndsNotDragged"] = arc_ends
        if zones:
            result["zonesToRefill"] = zones
        if reject:
            result["errorDetails"] = "rejectOnCollision: the transform was undone"
        if dry or reject:
            result["_skipAutoSave"] = True
        return result

    @staticmethod
    def _group_overlaps(parts, gset) -> List[Tuple[str, str]]:
        idx = {s: PlacementCommands._index(parts, s) for s in "FB"}
        out = set()
        for p in parts:
            if p["ref"] not in gset:
                continue
            for s, sh in pb.side_shapes(p).items():
                for o in idx[s].hits(sh, 0.0, ignore=[p["ref"]]):
                    if o not in gset:
                        out.add(tuple(sorted((p["ref"], o))))
        return sorted(out)

    @staticmethod
    def _zones_touching(board, boxes) -> List[str]:
        out = []
        for z in board.Zones():
            try:
                if z.GetIsRuleArea():
                    continue
                zb = pb._bbox_mm(z.GetBoundingBox())
            except Exception:
                continue
            if any(g.bbox_overlap(zb, b) for b in boxes):
                name = z.GetZoneName() or z.GetNetname()
                out.append(f"{name} ({z.GetNetname()})" if name != z.GetNetname() else name)
        return sorted(set(out))

    def _net_clearance(self, net_name: str, cache: Dict[str, float], default: float) -> float:
        if net_name in cache:
            return cache[net_name]
        val = default
        try:
            net = self.board.FindNet(net_name)
            nc = net.GetNetClass() if net else None
            if nc is not None:
                val = nc.GetClearance() / pb.NM
        except Exception:
            pass
        cache[net_name] = val
        return val

    def _clearance_hits(self, board, parts, gset, moved_ids, params) -> List[Dict[str, Any]]:
        """Moved copper (group pads, carried/dragged tracks) closer than the net-class
        clearance to other-net copper on a shared layer."""
        default = float(params.get("clearanceMm", 0.2))
        override = params.get("clearanceMm") is not None
        cache: Dict[str, float] = {}

        def clr(a: str, b: str) -> float:
            if override:
                return default
            return max(
                self._net_clearance(a, cache, default), self._net_clearance(b, cache, default)
            )

        shapes = []  # (label, net, layers, kind, geom, bbox, moved)
        for p in parts:
            moved = p["ref"] in gset
            for pad in p["pads"]:
                if not pad["net"]:
                    continue
                layers = self._pad_layers(p["fp"], pad["num"])
                poly = g.rect_polygon(*pad["bbox"])
                shapes.append((f"{p['ref']}.{pad['num']}", pad["net"], layers, "poly", poly,
                               pad["bbox"], moved))  # fmt: skip
        for it in pb.copper_items(board):
            layers = None if it["kind"] == "via" else {it.get("layer")}
            label = f"{it['kind']} {it['id'][:8]}"
            shapes.append((label, it["net"], layers, "seg", (it["a"], it["b"], it["width"] / 2),
                           pb.item_bbox(it), it["id"] in moved_ids))  # fmt: skip
        idx = pg.SpatialIndex(cell=2.0)
        for i, s in enumerate(shapes):
            idx.add(i, pg.Shape.rect(*s[5]))
        hits, seen = [], set()
        for i, s in enumerate(shapes):
            if not s[6]:
                continue
            for j in idx.query(s[5], 1.0):
                if j == i:
                    continue
                o = shapes[j]
                if o[1] == s[1] or (o[6] and j < i):
                    continue
                if s[2] is not None and o[2] is not None and not (s[2] & o[2]):
                    continue
                need = clr(s[1], o[1])
                gap = _gap(s, o)
                if gap < need - 1e-4:
                    key = tuple(sorted((s[0], o[0])))
                    if key in seen:
                        continue
                    seen.add(key)
                    hits.append(
                        {"a": s[0], "b": o[0], "net": s[1], "otherNet": o[1],
                         "gapMm": _r(max(gap, 0.0)), "requiredMm": _r(need)}
                    )  # fmt: skip
        hits.sort(key=lambda h: h["gapMm"])
        return hits

    @staticmethod
    def _pad_layers(fp, num) -> Optional[set]:
        for pad in fp.Pads():
            if str(pad.GetNumber()) == num:
                try:
                    return set(pad.GetLayerSet().CuStack())
                except Exception:
                    return None
        return None


def _gap(s, o) -> float:
    """Copper-to-copper distance between two (kind, geom) shapes."""
    if s[3] == "seg" and o[3] == "seg":
        a1, b1, h1 = s[4]
        a2, b2, h2 = o[4]
        return g.segment_distance(a1, b1, a2, b2) - h1 - h2
    if s[3] == "poly" and o[3] == "poly":
        p, q = s[4], o[4]
        if g.polygons_overlap_strictly(p, q):
            return 0.0
        return min(
            g.segment_distance(p[i], p[(i + 1) % len(p)], q[j], q[(j + 1) % len(q)])
            for i in range(len(p))
            for j in range(len(q))
        )
    seg, poly = (s, o) if s[3] == "seg" else (o, s)
    a, b, h = seg[4]
    p = poly[4]
    if g.point_in_polygon(a, p) or g.point_in_polygon(b, p):
        return 0.0
    return min(g.segment_distance(a, b, p[i], p[(i + 1) % len(p)]) for i in range(len(p))) - h


def _natural(s: str):
    import re

    return [int(t) if t.isdigit() else t for t in re.split(r"(\d+)", str(s))]
