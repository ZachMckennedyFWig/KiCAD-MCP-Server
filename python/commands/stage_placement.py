"""Stage A placement tools of the routability methodology (spec section 1, 4.1, 4.2).

* ``place_power_stage``  -- order a converter's parts around its IC by optimisation
                           (simulated annealing over position and rotation; lab E9)
* ``plan_pin_swaps``     -- planar remap of swappable IC outputs (geodesic Hungarian; lab
                           E3), written back to the schematic's labels, with a firmware map
* ``suggest_orientation`` -- score an IC's rotations by wrap travel (lab E2b); keep the
                           current rotation unless wrap travel clearly says otherwise

The searches run on plain data read from the board (``power_stage_model``,
``pin_swap_model``); only reading the board and applying the result touch pcbnew.
"""

import logging
import math
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Set, Tuple

import pcbnew
from commands import fanout_geom as fg
from commands import pin_swap_model as psm
from commands import pin_swap_schematic as pss
from commands import placement_board as pb
from commands import placement_geom as pg
from commands import power_stage_model as psp
from commands import schematic_pin_roles as pin_roles
from utils import poly2d as g
from utils.rect_params import rect_from_mapping
from utils.summarize import resolve_limit, summarize_items

logger = logging.getLogger("kicad_interface")

DEFAULT_ITERATIONS = 20000
DEFAULT_RESTARTS = 3
DEFAULT_MAX_SECONDS = 60.0
MAX_SECONDS_CAP = 1800.0


def _fail(message: str, details: Any = None) -> Dict[str, Any]:
    out: Dict[str, Any] = {"success": False, "message": message}
    if details is not None:
        out["errorDetails"] = details
    return out


def _r(v: float, n: int = 3) -> float:
    return round(float(v), n)


def _natural(s: str) -> List[Any]:
    return pg._natural_key(s)


def _region_param(value: Any) -> Optional[Tuple[float, float, float, float]]:
    if value is None:
        return None
    if isinstance(value, dict):
        box = rect_from_mapping(value)
        if box is None:
            raise ValueError("region must be a box {x1, y1, x2, y2} or a polygon")
        return box
    return g.bbox(g.parse_polygon(value))


def plane_nets_of(board: Any, parts: Sequence[Dict[str, Any]]) -> Set[str]:
    """Ground nets, plus nets that own a copper zone on an inner layer (a plane: their
    pads drop a via instead of routing)."""
    out = {pad["net"] for p in parts for pad in p["pads"] if pg.is_ground(pad["net"])}
    try:
        inner = {lid for lid in range(1, 31) if pcbnew.IsCopperLayer(lid)} - {
            pcbnew.F_Cu,
            pcbnew.B_Cu,
        }
        for z in board.Zones():
            if z.GetIsRuleArea() or not z.GetNetname():
                continue
            layers = {int(lid) for lid in z.GetLayerSet().Seq()}
            if layers & inner:
                out.add(z.GetNetname())
    except Exception:
        logger.debug("plane nets: zone scan failed", exc_info=True)
    return out


def keepout_polys(board: Any) -> List[Tuple[str, List[Tuple[float, float]]]]:
    """Rule areas that forbid footprints: ``[(side F|B|both, polygon)]``."""
    out = []
    try:
        for z in board.Zones():
            if not z.GetIsRuleArea() or not z.GetDoNotAllowFootprints():
                continue
            f, b = z.IsOnLayer(pcbnew.F_Cu), z.IsOnLayer(pcbnew.B_Cu)
            side = "both" if f and b else ("F" if f else ("B" if b else None))
            if side is None:
                continue
            for outline, _holes in g.zone_polygons(z):
                out.append((side, outline))
    except Exception:
        logger.debug("keep-out scan failed", exc_info=True)
    return out


def _match(patterns: Any, refs: Sequence[str]) -> Tuple[List[str], List[str]]:
    from commands.placement import match_refs

    return match_refs(patterns, refs)


class StagePlacementCommands:
    def __init__(
        self,
        board_provider: Callable[[], Any],
        save_board: Optional[Callable[[], Dict[str, Any]]] = None,
        sync_board: Optional[Callable[[Dict[str, Any]], Dict[str, Any]]] = None,
    ):
        self._board = board_provider
        self._save = save_board
        self._sync = sync_board

    @property
    def board(self) -> Any:
        return self._board()

    def _read_parts(self, board: Any, params: Dict[str, Any]) -> Tuple[List[Dict[str, Any]], str]:
        parts = pb.read_parts(board, with_shape=True)
        source = "none"
        if params.get("useSchematic", True):
            try:
                source = pin_roles.annotate_parts(parts, pb.board_file(board))
            except Exception:
                logger.warning("pin roles unavailable", exc_info=True)
        return parts, source

    # ================================================================ place_power_stage

    def place_power_stage(self, params: Dict[str, Any]) -> Dict[str, Any]:
        board = self.board
        if board is None:
            return _fail("No board is loaded")
        try:
            setup = self._stage_setup(board, params)
        except ValueError as exc:
            return _fail("Invalid place_power_stage request", str(exc))
        if "error" in setup:
            return setup["error"]
        prob: psp.StageProblem = setup["problem"]
        dry = bool(params.get("dryRun", False))
        iterations = max(100, int(params.get("iterations") or DEFAULT_ITERATIONS))
        restarts = max(1, int(params.get("restarts") or DEFAULT_RESTARTS))
        seed = int(params.get("seed", 1) if params.get("seed") is not None else 1)
        max_s = min(float(params.get("maxSeconds") or DEFAULT_MAX_SECONDS), MAX_SECONDS_CAP)
        before = prob.evaluate(prob.start, detail=True)

        def compute(progress=None, cancelled=None) -> Dict[str, Any]:
            return prob.anneal(
                iterations=iterations,
                restarts=restarts,
                seed=seed,
                max_seconds=max_s,
                progress=progress,
                cancelled=cancelled,
            )

        if params.get("async"):
            from utils.jobs import JOBS

            holder: Dict[str, Any] = {}

            def work(jctx) -> Dict[str, Any]:
                out = compute(lambda f, m: jctx.progress(f, m), lambda: jctx.cancelled)
                holder["outcome"] = out
                reply = self._stage_reply(setup, before, out, params, applied=False)
                reply["dryRun"] = dry  # applied by job_apply unless dryRun
                reply["message"] = (
                    reply["message"] + "; call job_apply to move the parts"
                    if not dry and reply.get("movesCount")
                    else reply["message"]
                )
                return reply

            def apply_fn(job, _opts: Dict[str, Any]) -> Dict[str, Any]:
                out = holder.get("outcome")
                if not out:
                    return _fail("The place_power_stage job has no result to apply")
                live = self.board
                if live is None:
                    return _fail("No board is loaded")
                reply = self._stage_reply(setup, before, out, params, applied=not dry, board=live)
                if reply.get("applied") and self._save is not None:
                    status = self._save()
                    if not status.get("saved"):
                        reply.setdefault("warnings", []).append(
                            status.get("warning") or "the board was not saved"
                        )
                return reply

            job = JOBS.start(
                "place_power_stage",
                work,
                params={"ic": prob.ic["ref"], "movable": prob.mov, "maxSeconds": max_s},
                apply_fn=apply_fn,
                stall_timeout=max(60.0, max_s + 30.0),
            )
            return {
                "success": True,
                "async": True,
                "jobId": job.id,
                "state": job.state,
                "movable": prob.mov,
                "message": (
                    f"place_power_stage started for {prob.ic['ref']} ({len(prob.mov)} parts); poll "
                    "job_status, then job_apply to move the parts"
                ),
                "_skipAutoSave": True,
            }

        out = compute()
        reply = self._stage_reply(setup, before, out, params, applied=not dry, board=board)
        if not reply.get("applied"):
            reply["_skipAutoSave"] = True
        return reply

    def _stage_setup(self, board: Any, params: Dict[str, Any]) -> Dict[str, Any]:
        ic_ref = params.get("ic")
        if not ic_ref:
            raise ValueError("ic is required (the converter IC's reference, e.g. U101)")
        parts, source = self._read_parts(board, params)
        by_ref = {p["ref"]: p for p in parts}
        ic = by_ref.get(str(ic_ref))
        if ic is None:
            return {"error": _fail(f"Footprint not found: {ic_ref}")}
        if params.get("planeNets") is not None:
            planes = set(params["planeNets"]) | {
                pad["net"] for p in parts for pad in p["pads"] if pg.is_ground(pad["net"])
            }
        else:
            planes = plane_nets_of(board, parts)
        skipped: List[Dict[str, Any]] = []
        refs_param = params.get("refs")
        if refs_param in (None, "auto"):
            links = pg.support_links(parts)
            owners = pg.assign_owners(links, by_ref, 4.0)
            refs, skipped = psp.stage_candidates(
                ic, parts, owners, float(params.get("radiusMm") or 12.0), plane_nets=planes
            )
            basis = "auto"
        else:
            refs, missing = _match(refs_param, [p["ref"] for p in parts])
            if missing:
                return {"error": _fail(f"Footprint(s) not found: {', '.join(missing)}")}
            refs = [r for r in refs if r != ic["ref"]]
            locked = [r for r in refs if by_ref[r].get("locked")]
            if locked and not params.get("includeLocked"):
                skipped += [
                    {"ref": r, "reason": "locked (includeLocked to move it)"} for r in locked
                ]
                refs = [r for r in refs if r not in locked]
            basis = "given"
        if not refs:
            msg = f"No movable stage parts around {ic['ref']}"
            if skipped:
                msg += f" ({len(skipped)} skipped: {skipped[0]['ref']} {skipped[0]['reason']})"
            return {"error": _fail(msg, {"skipped": skipped})}
        refs = sorted(refs, key=_natural)  # the search order must not follow the file order
        movable = [by_ref[r] for r in refs]
        others = [p for p in parts if p["ref"] not in set(refs) and p["ref"] != ic["ref"]]
        outline = pb.outline(board)
        region = _region_param(params.get("region"))
        if region is None:
            boxes = [ic["shape"].bbox] + [p["shape"].bbox for p in movable]
            m = float(params.get("marginMm") if params.get("marginMm") is not None else 2.0)
            region = (
                min(b[0] for b in boxes) - m,
                min(b[1] for b in boxes) - m,
                max(b[2] for b in boxes) + m,
                max(b[3] for b in boxes) + m,
            )
            ob = pb.outline_bbox(board)
            if ob:
                region = (
                    max(region[0], ob[0]),
                    max(region[1], ob[1]),
                    min(region[2], ob[2]),
                    min(region[3], ob[3]),
                )
        topology = str(params.get("topology") or "auto")
        if topology not in psp.TOPOLOGIES + ("auto",):
            raise ValueError("topology must be boost, buck, charger or auto")
        prob = psp.StageProblem(
            ic,
            movable,
            others,
            region=region,
            outline=outline,
            keepouts=keepout_polys(board),
            topology=topology,
            weights=params.get("weights"),
            terms=params.get("termWeights"),
            plane_nets=planes,
            clearance=float(
                params.get("clearanceMm") if params.get("clearanceMm") is not None else 0.15
            ),
            grid=float(params.get("gridMm") or 0.05),
            rotations=params.get("rotations"),
        )
        return {
            "problem": prob,
            "skipped": skipped,
            "basis": basis,
            "pinRoles": source,
            "region": region,
            "old_pads": {
                p["ref"]: [(pad["net"], pad["x"], pad["y"]) for pad in p["pads"]] for p in movable
            },
        }

    def _stage_reply(
        self,
        setup: Dict[str, Any],
        before: Dict[str, Any],
        out: Dict[str, Any],
        params: Dict[str, Any],
        applied: bool,
        board: Any = None,
    ) -> Dict[str, Any]:
        prob: psp.StageProblem = setup["problem"]
        best = out["best"]
        after = prob.evaluate(best, detail=True)
        improved = after["cost"] < before["cost"] - 1e-6
        if not improved:
            best = dict(prob.start)
            after = before
        moves = []
        for r in prob.mov:
            a, b = prob.start[r], best[r]
            d = fg.dist(a[:2], b[:2])
            if d < 1e-6 and a[2] == b[2]:
                continue
            moves.append(
                {
                    "ref": r,
                    "from": {"x": _r(a[0]), "y": _r(a[1]), "rotation": a[2]},
                    "to": {"x": _r(b[0]), "y": _r(b[1]), "rotation": b[2]},
                    "movedMm": _r(d, 2),
                }
            )
        limit = resolve_limit(params)
        exact = self._exact_courtyards(board if board is not None else self.board, prob, best)
        if exact["changed"]:
            best = exact["state"]
            after = prob.evaluate(best, detail=True)
            moves = [
                mv
                for mv in (
                    {
                        "ref": r,
                        "from": {"x": _r(prob.start[r][0]), "y": _r(prob.start[r][1]),
                                 "rotation": prob.start[r][2]},
                        "to": {"x": _r(best[r][0]), "y": _r(best[r][1]), "rotation": best[r][2]},
                        "movedMm": _r(fg.dist(prob.start[r][:2], best[r][:2]), 2),
                    }
                    for r in prob.mov
                )
                if mv["movedMm"] > 0 or mv["from"]["rotation"] != mv["to"]["rotation"]
            ]  # fmt: skip
        overlaps = exact["overlaps"]
        did_apply = False
        dangling = 0
        if applied and moves and board is not None:
            for mv in moves:
                fp = board.FindFootprintByReference(mv["ref"])
                if fp is None:
                    continue
                fp.SetOrientationDegrees(float(mv["to"]["rotation"]))
                fp.SetPosition(pb.vec(mv["to"]["x"], mv["to"]["y"]))
            did_apply = True
            from commands.placement import PlacementCommands

            old = [o for m in moves for o in setup["old_pads"].get(m["ref"], [])]
            dangling = PlacementCommands._dangling_ends(board, old)

        def terms(t: Dict[str, Any]) -> Dict[str, Any]:
            keep = ("cost", "crossings", "weightedLength", "netLength", "gndReturnMm",
                    "hotLoopAreaMm2", "hotLoopCap", "movedMm", "rules")  # fmt: skip
            res = {k: t[k] for k in keep if t.get(k) is not None}
            res["viaRoomMissing"] = len(t.get("viaRoomMissing") or [])
            return res

        tb, ta = terms(before), terms(after)
        verb = "Moved" if did_apply else "Would move"
        if not moves:
            message = (
                f"{prob.ic['ref']} stage ({len(prob.mov)} parts): no better arrangement found; "
                "nothing moved"
            )
        else:
            message = (
                f"{verb} {len(moves)} of {len(prob.mov)} part(s) around {prob.ic['ref']} "
                f"({prob.topology}): crossings {tb['crossings']} -> {ta['crossings']}, weighted "
                f"length {tb['weightedLength']} -> {ta['weightedLength']} mm"
            )
            if tb.get("hotLoopAreaMm2") is not None:
                message += f", hot loop {tb['hotLoopAreaMm2']} -> {ta.get('hotLoopAreaMm2')} mm2"
        if overlaps:
            message += f"; {len(overlaps)} courtyard conflict(s) remain (see overlaps)"
        reply: Dict[str, Any] = {
            "success": True,
            "dryRun": not applied,
            "applied": did_apply,
            "message": message,
            "ic": prob.ic["ref"],
            "topology": prob.topology,
            "movable": prob.mov,
            "movableBasis": setup["basis"],
            "region": {k: _r(v) for k, v in zip(("x1", "y1", "x2", "y2"), setup["region"])},
            "before": tb,
            "after": ta,
            **summarize_items(moves, limit, "moves"),
            "overlaps": overlaps,
            "search": {
                "seed": int(params.get("seed", 1) if params.get("seed") is not None else 1),
                "iterations": out["iterations"],
                "restartsBest": out["restartsBest"],
                "stoppedBy": out["stoppedBy"],
                "seconds": out["seconds"],
            },
            "pinRoles": setup["pinRoles"],
        }
        if str(params.get("detail", "")).lower() in ("full", "items"):
            reply["netWeights"] = {
                n: w for n, w in sorted(prob.weights.items()) if n in prob.mov_nets
            }
            reply["netRoles"] = {n: prob.roles[n] for n in sorted(prob.mov_nets) if n in prob.roles}
            reply["viaRoomMissing"] = after.get("viaRoomMissing") or []
        if setup["skipped"]:
            reply.update(summarize_items(setup["skipped"], limit, "skipped"))
        if out["stoppedBy"] == "time":
            reply.setdefault("warnings", []).append(
                "stopped at maxSeconds: the result depends on machine speed, not only on seed"
            )
        if dangling:
            reply["danglingTrackEnds"] = dangling
            reply["hint"] = "Moved parts left track ends behind: run cleanup_dangling and re-route"
        reply["courtyardModel"] = "exact"
        if exact["repaired"] or exact["reverted"]:
            reply["courtyardRepair"] = {
                "nudged": exact["repaired"],
                "keptAtStart": exact["reverted"],
            }
        return reply

    @staticmethod
    def _exact_courtyards(board: Any, prob: psp.StageProblem, state: Dict[str, Any]):
        """Check the search's result with the exact courtyard model (utils.part_geometry,
        the one check_courtyard_overlaps uses; MCP_ISSUES #91: 0.1 mm overlaps were left).
        A moved part that overlaps is nudged to the nearest clear spot within 1 mm (same
        rotation, inside the region), else put back where it started when that is clear.
        Returns {state, changed, overlaps, repaired, reverted}."""
        from utils import part_geometry as pgm

        out: Dict[str, Any] = {"state": dict(state), "changed": False, "overlaps": [],
                               "repaired": [], "reverted": []}  # fmt: skip
        if board is None or not pgm.available():
            out["overlaps"] = prob.blockers(state)
            return out
        models = pgm.read_parts(board)
        if any(r not in models for r in prob.mov):
            out["overlaps"] = prob.blockers(state)
            return out
        fixed = [m for r, m in models.items() if r not in set(prob.mov)]
        R = prob.region
        region_geom = pgm.board_region(board)

        def legal(part: Any, others: List[Any]) -> bool:
            geom = part.outline()
            if geom is not None:
                b = geom.bounds
                if (
                    b[0] < R[0] - 1e-6
                    or b[1] < R[1] - 1e-6
                    or b[2] > R[2] + 1e-6
                    or (b[3] > R[3] + 1e-6)
                ):
                    return False
                if region_geom is not None and not region_geom.buffer(1e-4).covers(geom):
                    return False
            return not pgm.conflicts_of(part, others)

        st = out["state"]
        placed = {r: models[r].moved(*st[r]) for r in prob.mov}
        for r in prob.mov:
            others = fixed + [placed[o] for o in prob.mov if o != r]
            if not pgm.conflicts_of(placed[r], others):
                continue
            base = placed[r]
            fixed_spot = None
            for dx, dy, d in pgm.iter_spiral(max(prob.grid, 0.05), 1.0):
                if d == 0:
                    continue
                cand = base.moved(base.x + dx, base.y + dy)
                if legal(cand, others):
                    fixed_spot = cand
                    break
            if fixed_spot is not None:
                placed[r] = fixed_spot
                st[r] = (round(fixed_spot.x, 4), round(fixed_spot.y, 4), st[r][2])
                out["repaired"].append(r)
                out["changed"] = True
                continue
            start = models[r].moved(*prob.start[r])
            if (st[r][0], st[r][1], st[r][2]) != tuple(prob.start[r]) and not pgm.conflicts_of(
                start, others
            ):
                placed[r] = start
                st[r] = tuple(prob.start[r])
                out["reverted"].append(r)
                out["changed"] = True
        for r in prob.mov:
            others = fixed + [placed[o] for o in prob.mov if o != r]
            for other, _side, region in pgm.conflicts_of(placed[r], others):
                if other in prob.mov and other < r:
                    continue
                out["overlaps"].append({"ref": r, "with": other, "areaMm2": round(region.area, 4)})
        return out

    # ================================================================ suggest_orientation

    def suggest_orientation(self, params: Dict[str, Any]) -> Dict[str, Any]:
        board = self.board
        if board is None:
            return _fail("No board is loaded")
        ref = params.get("ref")
        if not ref:
            return _fail("ref is required")
        parts, _source = self._read_parts(board, params)
        by_ref = {p["ref"]: p for p in parts}
        ic = by_ref.get(str(ref))
        if ic is None:
            return _fail(f"Footprint not found: {ref}")
        planes = (
            set(params["planeNets"])
            if params.get("planeNets") is not None
            else plane_nets_of(board, parts)
        )
        if params.get("group") is not None:
            group, missing = _match(params["group"], [p["ref"] for p in parts])
            if missing:
                return _fail(f"Footprint(s) not found: {', '.join(missing)}")
        else:
            links = pg.support_links(parts)
            owners = pg.assign_owners(links, by_ref, 4.0)
            # the IC's own support parts right beside it (its decaps, ISET resistor...)
            b = ic["shape"].bbox
            near = (b[0] - 3.0, b[1] - 3.0, b[2] + 3.0, b[3] + 3.0)
            group = sorted(
                (
                    r
                    for r, o in owners.items()
                    if o["ic"] == ic["ref"]
                    and near[0] <= by_ref[r]["x"] <= near[2]
                    and near[1] <= by_ref[r]["y"] <= near[3]
                ),
                key=_natural,
            )
        group = [r for r in group if r != ic["ref"]]
        skip = set(group) | {ic["ref"]}
        targets: Dict[str, List[Tuple[float, float]]] = {}
        for p in parts:
            if p["ref"] in skip:
                continue
            for pad in p["pads"]:
                targets.setdefault(pad["net"], []).append((pad["x"], pad["y"]))
        cur = psp._norm_rot(ic["rot"])
        rots = params.get("rotations")
        rotations = (
            [psp._norm_rot(r) for r in rots]
            if rots
            else [psp._norm_rot(cur + 90 * k) for k in range(4)]
        )
        if cur not in rotations:
            rotations.insert(0, cur)
        origin = (ic["x"], ic["y"])
        side_idx = pg.SpatialIndex(cell=5.0)
        for p in parts:
            if p["ref"] in skip:
                continue
            sh = pb.side_shapes(p).get(ic["side"])
            if sh is not None:
                side_idx.add(p["ref"], sh)
        rows = []
        cur_wraps: List[Dict[str, Any]] = []
        used = [
            pad
            for pad in ic["pads"]
            if pg.is_connected_net(pad["net"])
            and pad["net"] not in planes
            and targets.get(pad["net"])
        ]
        used_ids = {id(pad) for pad in used}
        for rot in dict.fromkeys(rotations):
            delta = rot - cur
            quarter = int(round(delta / 90.0)) % 2 == 1
            pads = []
            for pad in ic["pads"]:
                x, y = g.rotate((pad["x"], pad["y"]), delta, origin)
                w, h = (pad["h"], pad["w"]) if quarter else (pad["w"], pad["h"])
                pads.append(
                    dict(pad, x=x, y=y, w=w, h=h, bbox=(x - w / 2, y - h / 2, x + w / 2, y + h / 2))
                )
            centre = fg.pad_centre(pads)
            mine = [
                dict(pad, esc=fg.escape_dir(pad, centre, pads))
                for pad, orig in zip(pads, ic["pads"])
                if id(orig) in used_ids
            ]
            score = fg.wrap_score(mine, targets, centre, skip_nets=sorted(planes))
            shape = ic["shape"].rotated(delta, origin)
            row = {
                "rotation": rot,
                "delta": psp._norm_rot(delta),
                "wrapTravel": score["wrapTravel"],
                "crossings": score["crossings"],
                "lengthMm": score["lengthMm"],
                "pins": score["pins"],
                "wrapPins": len(score["wrapPins"]),
                "courtyardConflicts": side_idx.hits(shape),
            }
            if rot == cur:
                row["current"] = True
                cur_wraps = score["wrapPins"]
            rows.append(row)
        current = next(r for r in rows if r.get("current"))
        ranked = sorted(
            rows, key=lambda r: (r["wrapTravel"], r["crossings"], r["lengthMm"], r["delta"])
        )
        best = ranked[0]
        margin = float(
            params.get("marginQuarterTurns")
            if params.get("marginQuarterTurns") is not None
            else 1.0
        )
        gain = current["wrapTravel"] - best["wrapTravel"]
        clear = best is not current and gain >= max(margin, 0.15 * current["wrapTravel"])
        rec = best if clear else current
        if clear:
            reason = (
                f"rotation {best['rotation']:g} saves {gain:.1f} quarter turns of wrap travel "
                f"({current['wrapTravel']} -> {best['wrapTravel']})"
            )
        elif best is not current:
            reason = (
                f"keep {cur:g}: the best other rotation ({best['rotation']:g}) saves only "
                f"{gain:.1f} quarter turns of wrap travel (needs >= {max(margin, 0.15 * current['wrapTravel']):.1f})"
            )
        else:
            reason = f"keep {cur:g}: it has the least wrap travel"
        limit = resolve_limit(params)
        reply: Dict[str, Any] = {
            "success": True,
            "message": f"{ic['ref']}: recommend rotation {rec['rotation']:g} ({reason})",
            "ref": ic["ref"],
            "currentRotation": cur,
            "recommendedRotation": rec["rotation"],
            "keepCurrent": rec is current,
            "reason": reason,
            "rotations": rows,
            "group": group,
            **summarize_items(cur_wraps, limit, "currentWrapPins"),
            "note": (
                "Scored by wrap travel (lab E2b predicted the routed order of U901's rotations); "
                "the LDS escape-feasibility score is deliberately not used (it picked the wrong "
                "rotation)."
            ),
        }
        if rec is not current:
            reply["applyWith"] = {
                "tool": "transform_group",
                "params": {
                    "refs": [ic["ref"]] + group,
                    "rotate": psp._norm_rot(rec["rotation"] - cur),
                    "about": f"ref:{ic['ref']}",
                },
            }
            if rec["courtyardConflicts"]:
                reply.setdefault("warnings", []).append(
                    f"rotated, {ic['ref']}'s courtyard meets {', '.join(rec['courtyardConflicts'][:5])}"
                )
        return reply

    # ================================================================ plan_pin_swaps

    def plan_pin_swaps(self, params: Dict[str, Any]) -> Dict[str, Any]:
        board = self.board
        if board is None:
            return _fail("No board is loaded")
        ref = params.get("ref")
        groups_param = params.get("groups")
        if not ref:
            return _fail("ref is required")
        if not groups_param or not isinstance(groups_param, list):
            return _fail("groups is required: [{pins: [...], netPrefix?: '...'}, ...]")
        write_back = str(params.get("writeBack") or "schematic")
        if write_back not in ("schematic", "none"):
            return _fail("writeBack must be 'schematic' or 'none'")
        apply = bool(params.get("apply", False))
        fw = params.get("firmwareMap")
        if fw is not None and (not isinstance(fw, dict) or not fw.get("path")):
            return _fail("firmwareMap needs {path, format?}")
        t0 = time.time()
        parts, _source = self._read_parts(board, params)
        by_ref = {p["ref"]: p for p in parts}
        ic = by_ref.get(str(ref))
        if ic is None:
            return _fail(f"Footprint not found: {ref}")
        planes = (
            set(params["planeNets"])
            if params.get("planeNets") is not None
            else plane_nets_of(board, parts)
        )
        pads_by_num: Dict[str, Dict[str, Any]] = {}
        for pad in ic["pads"]:
            pads_by_num.setdefault(pad["num"], pad)
        centre = fg.pad_centre(ic["pads"])
        # ----- groups
        groups: List[Dict[str, Any]] = []
        taken: Set[str] = set()
        for k, gp in enumerate(groups_param):
            if not isinstance(gp, dict):
                return _fail(f"groups[{k}] must be an object {{pins, netPrefix}}")
            prefix = gp.get("netPrefix")
            pins = [str(p) for p in gp.get("pins") or []]
            if not pins and prefix:
                pins = [
                    p["num"]
                    for p in ic["pads"]
                    if pg.net_leaf(p["net"]).startswith(str(prefix).upper())
                    or p["net"].rsplit("/", 1)[-1].startswith(str(prefix))
                ]
                pins = list(dict.fromkeys(pins))
            if not pins:
                return _fail(f"groups[{k}]: no pins (give pins, or a netPrefix that matches)")
            bad = [p for p in pins if p not in pads_by_num]
            if bad:
                return _fail(f"groups[{k}]: {ref} has no pin(s) {', '.join(bad)}")
            dup = [p for p in pins if p in taken]
            if dup:
                return _fail(f"groups[{k}]: pin(s) {', '.join(dup)} already in another group")
            taken |= set(pins)
            nets = [pads_by_num[p]["net"] for p in pins]
            connected = [n for n in nets if pg.is_connected_net(n)]
            if len(set(connected)) != len(connected):
                return _fail(
                    f"groups[{k}]: two pins share a net; a swap group needs one net per pin"
                )
            no_esc = [p for p in pins if fg.escape_dir(pads_by_num[p], centre, ic["pads"]) is None]
            if no_esc:
                return _fail(
                    f"groups[{k}]: pin(s) {', '.join(no_esc)} have no escape direction (centre pad)"
                )
            name = str(prefix or gp.get("name") or f"group{k + 1}")
            groups.append({"name": name, "pins": pins, "nets": connected})
        # ----- grid
        targets: Dict[str, List[Tuple[float, float, str]]] = {}
        for p in parts:
            if p["ref"] == ic["ref"]:
                continue
            for pad in p["pads"]:
                if pg.is_connected_net(pad["net"]):
                    targets.setdefault(pad["net"], []).append((pad["x"], pad["y"], p["ref"]))
        group_nets = {n for grp in groups for n in grp["nets"]}
        missing = sorted(n for n in group_nets if not targets.get(n))
        if missing:
            return _fail(f"net(s) with no pad off {ref}: {', '.join(missing[:5])}")
        pts = [(q[0], q[1]) for n in group_nets for q in targets[n]]
        ic_box = ic["shape"].bbox
        margin = float(params.get("marginMm") if params.get("marginMm") is not None else 5.0)
        box = (
            min([ic_box[0]] + [p[0] for p in pts]) - margin,
            min([ic_box[1]] + [p[1] for p in pts]) - margin,
            max([ic_box[2]] + [p[0] for p in pts]) + margin,
            max([ic_box[3]] + [p[1] for p in pts]) + margin,
        )
        step = float(params.get("gridMm") or 0.5)
        while ((box[2] - box[0]) / step) * ((box[3] - box[1]) / step) > 90000:
            step *= 1.25
        grid = psm.Grid(box, step)
        target_refs = {q[2] for n in group_nets for q in targets[n]}
        for p in parts:
            sh = pb.side_shapes(p).get(ic["side"])
            if sh is None or not g.bbox_overlap(sh.bbox, box):
                continue
            for poly in sh.polys:
                grid.block_polygon(poly)
        for side, poly in keepout_polys(board):
            if side in ("both", ic["side"]):
                grid.block_polygon(poly)
        outline = pb.outline(board)
        grid.keep_inside([o for o, _h in outline])
        for _o, holes in outline:
            for h in holes:
                grid.block_polygon(h)
        radius_of = {}
        for r in target_refs:
            b = by_ref[r]["shape"].bbox
            radius_of[r] = math.hypot(b[2] - b[0], b[3] - b[1]) / 2 + 2 * step
        tsets: Dict[str, List[psm.TargetSet]] = {
            n: [psm.TargetSet(grid, (q[0], q[1]), radius_of[q[2]]) for q in targets[n]]
            for n in group_nets
        }
        # ----- costs and assignment per group
        plan_rows: List[Dict[str, Any]] = []
        group_out: List[Dict[str, Any]] = []
        lines_before: List[Tuple[Tuple[float, float], Tuple[float, float]]] = []
        lines_after: List[Tuple[Tuple[float, float], Tuple[float, float]]] = []
        new_net_of: Dict[str, str] = {}
        for grp in groups:
            pins, nets = grp["pins"], grp["nets"]
            starts: Dict[str, Tuple[float, float]] = {}
            cost: List[List[float]] = []
            reach: Dict[str, List[Any]] = {}
            for pin in pins:
                pad = pads_by_num[pin]
                esc = fg.escape_dir(pad, centre, ic["pads"])
                st = psm.escape_start(pad, esc, ic_box, step)
                starts[pin] = st
                cell = grid.nearest_free(grid.cell(st))
                crow: List[float] = []
                best_pad: List[Any] = []
                if cell is None:
                    crow = [psm.UNREACHABLE] * len(nets)
                    best_pad = [None] * len(nets)
                else:
                    extra = fg.dist(st, grid.centre(*cell))
                    dist = grid.dijkstra(cell)
                    for n in nets:
                        vals = [(ts.cost(dist), ts.pad) for ts in tsets[n]]
                        v, tp = min(vals, key=lambda t: t[0])
                        crow.append(v + extra if v < psm.UNREACHABLE else psm.UNREACHABLE)
                        best_pad.append(tp)
                cost.append(crow)
                reach[pin] = best_pad
            sol = psm.assign(cost)
            cur_net = {pin: pads_by_num[pin]["net"] for pin in pins}
            total_before = total_after = 0.0
            changed = 0
            for i, pin in enumerate(pins):
                old = cur_net[pin]
                new = nets[sol[i]] if sol[i] >= 0 else ""
                if pg.is_connected_net(old):
                    total_before += cost[i][nets.index(old)]
                    t_old = reach[pin][nets.index(old)]
                    if t_old:
                        lines_before.append((starts[pin], t_old))
                if new:
                    total_after += cost[i][sol[i]]
                    t_new = reach[pin][sol[i]]
                    if t_new:
                        lines_after.append((starts[pin], t_new))
                if new != old:
                    changed += 1
                new_net_of[pin] = new
                plan_rows.append(
                    {
                        "group": grp["name"],
                        "pin": pin,
                        **(
                            {"pinName": pads_by_num[pin].get("pinName")}
                            if pads_by_num[pin].get("pinName")
                            else {}
                        ),
                        "from": old,
                        "to": new,
                        "costMm": _r(cost[i][sol[i]], 2) if sol[i] >= 0 else None,
                    }
                )
            group_out.append(
                {
                    "name": grp["name"],
                    "pins": len(pins),
                    "changed": changed,
                    "lengthMmBefore": _r(total_before, 1),
                    "lengthMmAfter": _r(total_after, 1),
                    "unreachable": sum(1 for crow in cost for v in crow if v >= psm.UNREACHABLE),
                }
            )
        # other used pins' straight connections: the inherent crossings a swap cannot remove
        others = []
        for pad in ic["pads"]:
            n = pad["net"]
            if (
                pad["num"] in taken
                or not pg.is_connected_net(n)
                or n in planes
                or not targets.get(n)
            ):
                continue
            esc = fg.escape_dir(pad, centre, ic["pads"])
            if esc is None:
                continue
            st = fg.escape_end(pad, esc)
            q = min(targets[n], key=lambda t: fg.dist(st, (t[0], t[1])))
            others.append((st, (q[0], q[1])))
        wb, ab = psm.count_crossings(lines_before, others)
        wa, aa = psm.count_crossings(lines_after, others)
        changed_rows = [r for r in plan_rows if r["from"] != r["to"]]
        limit = resolve_limit(params)
        reply: Dict[str, Any] = {
            "success": True,
            "ref": ic["ref"],
            "apply": apply,
            "writeBack": write_back,
            "groups": group_out,
            "crossings": {
                "before": {"withinGroups": wb, "againstOtherPins": ab},
                "after": {"withinGroups": wa, "againstOtherPins": aa},
            },
            "lengthMm": {
                "before": _r(sum(gr["lengthMmBefore"] for gr in group_out), 1),
                "after": _r(sum(gr["lengthMmAfter"] for gr in group_out), 1),
            },
            "gridMm": _r(step, 3),
            **summarize_items(
                changed_rows if str(params.get("detail", "")).lower() != "full" else plan_rows,
                limit,
                "assignment",
            ),
        }
        message = (
            f"{ic['ref']}: {len(changed_rows)} of {len(plan_rows)} pin(s) change net; crossings "
            f"{wb} -> {wa} within the group(s) ({ab} -> {aa} against other pins), geodesic "
            f"length {reply['lengthMm']['before']} -> {reply['lengthMm']['after']} mm"
        )
        files: List[str] = []
        warnings: List[str] = []
        # ----- schematic write-back (labels on the IC's pins)
        board_file = pb.board_file(board)
        sch_root = (
            Path(params["schematicPath"])
            if params.get("schematicPath")
            else pin_roles.root_schematic_for(board_file)
        )
        sheet = None
        renames: List[Tuple[str, str, Tuple[float, float], str]] = []
        pin_texts: Dict[str, str] = {}
        if write_back == "schematic" and changed_rows:
            if sch_root is None or not Path(sch_root).is_file():
                warnings.append(
                    "no schematic found next to the board: write-back not possible (pass schematicPath)"
                )
            else:
                from commands.schematic_connectivity import find_root_schematic

                root = find_root_schematic(Path(sch_root))
                sheet = pss.find_symbol_sheet(root, ic["ref"])
                if sheet is None:
                    warnings.append(
                        f"{ic['ref']} not found in the schematic hierarchy of {Path(root).name}"
                    )
                else:
                    all_pins = [r["pin"] for r in plan_rows]
                    info = pss.pin_labels(sheet, ic["ref"], all_pins)
                    problems = [
                        {"pin": p, "problem": info[p]["problem"]}
                        for p in all_pins
                        if info[p]["problem"] and (new_net_of.get(p) != pads_by_num[p]["net"])
                    ]
                    for p in all_pins:
                        if info[p]["labels"]:
                            pin_texts[p] = info[p]["labels"][0][1]
                    text_of_net = {pads_by_num[p]["net"]: pin_texts.get(p) for p in all_pins}
                    for row in changed_rows:
                        p, new = row["pin"], row["to"]
                        if not new:
                            problems.append(
                                {"pin": p, "problem": "would be left without a net (spare pin)"}
                            )
                            continue
                        if not pg.is_connected_net(row["from"]):
                            problems.append({"pin": p, "problem": "spare pin: no label to rename"})
                            continue
                        new_text = text_of_net.get(new)
                        if not new_text:
                            continue  # the source pin's problem is listed already
                        row["label"] = new_text
                        for kind, text, pos in info[p]["labels"]:
                            renames.append((kind, text, pos, new_text))
                    kinds_ok = self._kinds_preserved(info, changed_rows, text_of_net)
                    if not kinds_ok:
                        problems.append(
                            {
                                "pin": "*",
                                "problem": "the swap moves a name between label kinds (local/global/hierarchical)",
                            }
                        )
                    reply["schematic"] = {"sheet": str(sheet), "labelsToRename": len(renames)}
                    if problems:
                        reply["schematic"]["problems"] = problems[: limit or len(problems)]
                        warnings.append(
                            f"schematic write-back refused: {len(problems)} pin(s) cannot be swapped by "
                            f"renaming their labels (first: pin {problems[0]['pin']}: {problems[0]['problem']})"
                        )
                        renames = []
                        sheet = None
        if apply and write_back == "schematic" and sheet is not None and renames:
            try:
                n = pss.rename_labels(sheet, renames)
                files.append(str(sheet))
                reply["schematic"]["labelsRenamed"] = n
                message += f"; renamed {n} label(s) in {Path(sheet).name}"
            except ValueError as exc:
                return _fail("Schematic write-back failed (nothing written)", str(exc))
            if params.get("verify", True):
                reply["schematic"]["netlistCheck"] = self._verify_netlist(
                    Path(sch_root), ic["ref"], changed_rows
                )
            if params.get("syncBoard") and self._sync is not None:
                from commands.schematic_connectivity import find_root_schematic

                sync = self._sync({"schematicPath": str(find_root_schematic(Path(sch_root)))})
                reply["boardSync"] = {
                    "success": bool(sync.get("success")),
                    "message": sync.get("message"),
                }
                if sync.get("success"):
                    message += "; board synced"
        elif apply and write_back == "schematic" and changed_rows and not renames:
            reply["success"] = False
            message += "; nothing written (see warnings)"
        # ----- firmware map
        if fw:
            fmt = pss.map_format(str(fw["path"]), fw.get("format"))
            fw_groups = []
            for grp in groups:
                rows = []
                for prow in plan_rows:
                    if prow["group"] != grp["name"] or not prow["to"]:
                        continue
                    label = prow.get("label") or text_of_net_leaf(prow["to"])
                    rows.append(
                        {"net": label, "pin": prow["pin"], "pinName": prow.get("pinName") or ""}
                    )
                fw_groups.append({"name": grp["name"], "rows": rows})
            text = pss.firmware_map(ic["ref"], fw_groups, fmt, str(fw["path"]))
            if apply and reply["success"]:
                path = Path(str(fw["path"]))
                if not path.is_absolute() and board_file:
                    path = Path(board_file).parent / path
                pss.write_map_file(path, text)
                files.append(str(path))
            else:
                reply["firmwareMapPreview"] = text.splitlines()[:24]
        if not apply:
            message += "; plan only (apply: true writes it)"
        reply["filesWritten"] = files
        reply["message"] = message
        reply["seconds"] = round(time.time() - t0, 2)
        if warnings:
            reply["warnings"] = warnings
        if not (apply and reply.get("boardSync", {}).get("success")):
            reply["_skipAutoSave"] = True
        return reply

    @staticmethod
    def _kinds_preserved(info, changed_rows, text_of_net) -> bool:
        """Each label kind keeps the same multiset of names (a hierarchical label's name
        must stay one of the sheet's hierarchical labels)."""
        before: Dict[str, List[str]] = {}
        after: Dict[str, List[str]] = {}
        for row in changed_rows:
            labels = info.get(row["pin"], {}).get("labels") or []
            new_text = text_of_net.get(row["to"])
            for kind, text, _pos in labels:
                before.setdefault(kind, []).append(text)
                if new_text:
                    after.setdefault(kind, []).append(new_text)
        return all(
            sorted(before.get(k, [])) == sorted(after.get(k, [])) for k in set(before) | set(after)
        )

    @staticmethod
    def _verify_netlist(sch_root: Path, ref: str, rows: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
        """Export KiCad's netlist and check every swapped pin is on its new net."""
        from commands.schematic_connectivity import find_root_schematic
        from utils.kicad_cli import resolve_kicad_cli
        from utils.kicad_netlist import export_netlist

        cli = resolve_kicad_cli()
        if not cli:
            return {"checked": False, "reason": "kicad-cli not found"}
        net = export_netlist(cli, str(find_root_schematic(sch_root)))
        if net is None:
            return {"checked": False, "reason": "kicad-cli netlist export failed"}
        wrong = []
        for row in rows:
            want = row.get("label") or text_of_net_leaf(row["to"])
            got = net.pad_nets.get((ref, str(row["pin"])), "")
            if got.rsplit("/", 1)[-1] != want:
                wrong.append({"pin": row["pin"], "expected": want, "netlist": got})
        return {"checked": True, "ok": not wrong, "pins": len(rows), "wrong": wrong[:10]}


def text_of_net_leaf(net: str) -> str:
    return (net or "").rsplit("/", 1)[-1]


def stage_placement_routes(
    board_provider: Callable[[], Any],
    save_board: Optional[Callable[[], Dict[str, Any]]] = None,
    sync_board: Optional[Callable[[Dict[str, Any]], Dict[str, Any]]] = None,
) -> Dict[str, Callable]:
    cmds = StagePlacementCommands(board_provider, save_board, sync_board)
    return {
        "place_power_stage": cmds.place_power_stage,
        "plan_pin_swaps": cmds.plan_pin_swaps,
        "suggest_orientation": cmds.suggest_orientation,
    }
