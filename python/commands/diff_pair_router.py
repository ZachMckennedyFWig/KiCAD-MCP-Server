"""``route_diff_pair``: route a differential pair as one coupled object.

``route_connection`` routes P and N independently (one of them detoured
31 mm on the BC_Player board) and ``route_differential_pair`` only draws two
straight parallel segments. This router treats the pair as a two-member
bundle of the parallel bus router (``commands.bus_router.BundlePlanner``):

- one coupled centreline is routed with the grid A* router, with the
  obstacle inflation widened to the whole pair (gap/2 + width + clearance);
- P and N are the centreline offset by +-(gap + width)/2 with miter joins,
  so they stay at the fixed edge-to-edge ``gap`` along the coupled section;
- short A* fan-in / fan-out legs join each pad to its trace; when the pads'
  polarity is swapped between the two ends the legs must cross the pair,
  which needs a crossing via (``allowCrossingVia``);
- everything is re-checked with the exact clearance check (the pair's own
  gap is the P-to-N clearance) before an all-or-nothing write.

``neckDown`` (as in ``route_connection``: an explicit ``{width, withinMm,
clearance?, mode?}``, else the project's setting for the net class, ``false``
= off) lets the fan-in/fan-out legs narrow near their pads, for fine-pitch
pins (0.4 mm) where the full width does not escape.

The reply reports both lengths and the length skew. Widths/gap default to
the net class (or are solved for ``targetImpedance`` from the stackup).
"""

from __future__ import annotations

import logging
import time
from typing import Any, Dict, List, Optional

from commands.astar_support import resolve_layer

logger = logging.getLogger("kicad_interface")

DEFAULT_GAP_MM = 0.2
DEFAULT_MAX_SECONDS = 60.0
MAX_MAX_SECONDS = 1500.0


def _fail(message: str, details: str = "", **extra: Any) -> Dict[str, Any]:
    out: Dict[str, Any] = {"success": False, "message": message}
    if details:
        out["errorDetails"] = details
    out.update(extra)
    return out


def _ends(spec: Any, what: str):
    """{positive: {ref,pad}, negative: {ref,pad}} -> (p, n) or (None, None)."""
    if spec is None:
        return None, None
    if not isinstance(spec, dict) or "positive" not in spec or "negative" not in spec:
        raise ValueError(f"{what} must be {{positive: {{ref, pad}}, negative: {{ref, pad}}}}")
    return spec["positive"], spec["negative"]


def _pass_params(params: Dict[str, Any]) -> Dict[str, Any]:
    """The router options passed on to the bundle planner."""
    keys = (
        "clearance",
        "layersAllowed",
        "avoidRegions",
        "viaCost",
        "gridStep",
        "refine",
        "searchMargin",
        "via",
        "breakoutRadius",
        "legRoom",
        "allowViaInPad",
    )
    return {k: params[k] for k in keys if k in params}


class DiffPairRouter:
    """route_diff_pair on top of a RouterCommands instance."""

    def __init__(self, router: Any) -> None:
        self.rc = router

    def route_diff_pair(self, params: Dict[str, Any]) -> Dict[str, Any]:
        rc = self.rc
        board = rc.board
        if not board:
            return _fail("No board is loaded", "Load or create a board first")
        t0 = time.time()
        pos = params.get("positiveNet")
        neg = params.get("negativeNet")
        try:
            if not pos or not neg or pos == neg:
                raise ValueError("positiveNet and negativeNet are required and must differ")
            for n in (pos, neg):
                if board.FindNet(n) is None:
                    raise ValueError(f"net {n} not found on the board")
            fp, fn = _ends(params.get("from"), "from")
            tp, tn = _ends(params.get("to"), "to")
            if (fp is None) != (tp is None):
                raise ValueError("give both from and to, or neither (each net's missing link)")
            ms = params.get("maxSeconds", DEFAULT_MAX_SECONDS)
            if isinstance(ms, bool) or not isinstance(ms, (int, float)) or ms <= 0:
                raise ValueError("maxSeconds must be a positive number of seconds")
            max_s = min(float(ms), MAX_MAX_SECONDS)
            ctx = rc._context()
            layer = params.get("layer")
            if layer is not None:
                resolved = resolve_layer(ctx["aliases"], layer)
                if resolved is None:
                    raise ValueError(f"unknown copper layer '{layer}'; board has {ctx['cu']}")
                layer = resolved
            width, gap, impedance, notes = self._size(ctx, pos, neg, params, layer)
            nd = params.get("neckDown")
            if nd is not None and nd is not False and not isinstance(nd, dict):
                raise ValueError("neckDown must be {width, withinMm?, clearance?, mode?} or false")
            if isinstance(nd, dict) and nd.get("mode", "auto") not in ("auto", "always"):
                raise ValueError("neckDown.mode must be 'auto' or 'always'")
            neck = rc._neck_spec(ctx, pos, params, width)
        except ValueError as exc:
            return _fail("Invalid route_diff_pair request", str(exc))
        except Exception as exc:
            logger.exception("route_diff_pair failed")
            return _fail("route_diff_pair failed", f"{type(exc).__name__}: {exc}")

        dry = bool(params.get("dryRun", False))
        locked = bool(params.get("locked", False))
        jumper_rows: Optional[List[Dict[str, Any]]] = None
        jumper_written: List[Any] = []
        jump = params.get("usbCJumper")
        if jump is not None and jump is not False:
            jref = (
                jump
                if isinstance(jump, str)
                else (jump.get("ref") if isinstance(jump, dict) else None)
            )
            if not jref or not isinstance(jref, str):
                return _fail(
                    "Invalid route_diff_pair request",
                    "usbCJumper must be the connector reference or {ref}",
                )
            from commands.usbc_jumper import plan_usbc_jumpers

            try:
                jplans, jumper_rows = plan_usbc_jumpers(rc, ctx, jref, [pos, neg], params)
            except ValueError as exc:
                return _fail("Invalid route_diff_pair request", str(exc))
            failed = [r for r in jumper_rows if r["status"] == "failed"]
            if failed:
                return _fail(
                    f"USB-C jumper {failed[0]['jumper']} has no legal path; nothing was written",
                    "the B-row pin drops through a via straight out of its pad and comes back up "
                    "in front of its A-row partner; clear the area or move the via: "
                    + str(failed[0].get("violation")),
                    usbCJumper=jumper_rows,
                )
            if not dry:
                try:
                    for net, plan, opts in jplans:
                        jumper_written += rc._write(net, plan, opts, locked)
                except Exception as exc:
                    rc._delete(jumper_written)
                    return _fail(
                        "Writing the USB-C jumpers failed; the board is unchanged", str(exc)
                    )
            if fp is None:
                done = [r for r in jumper_rows if r["status"] == "planned"]
                return {
                    "success": bool(done)
                    or all(r["status"] == "alreadyConnected" for r in jumper_rows),
                    "message": (
                        f"{'Planned' if dry else 'Wrote'} {len(done)} USB-C jumper(s) on {jref}"
                        + ("" if done else ": nothing to join")
                    ),
                    "usbCJumper": jumper_rows,
                    "written": bool(jumper_written),
                    "dryRun": dry,
                    "seconds": round(time.time() - t0, 3),
                }
            if jumper_written:
                ctx = rc._context()

        def bail(res: Dict[str, Any]) -> Dict[str, Any]:
            rc._delete(jumper_written)
            if jumper_rows is not None:
                res["usbCJumper"] = jumper_rows
            return res

        from commands.bus_router import BundleFallback, BundlePlanner

        conns: List[Dict[str, Any]] = [{"net": pos}, {"net": neg}]
        if fp is not None:
            conns[0].update({"from": fp, "to": tp})
            conns[1].update({"from": fn, "to": tn})
        bparams: Dict[str, Any] = _pass_params(params)
        bparams.update(
            {
                "connections": conns,
                "width": width,
                "pitch": round(width + gap, 6),
                "memberClearance": gap,
                "allowVias": bool(params.get("allowCrossingVia", False)),
                "timeBudget": max_s,
                "_deadline": t0 + max_s,
            }
        )
        if neck is not None:
            bparams["_neck"] = neck
        if layer:
            bparams["layer"] = layer
            if "layersAllowed" not in bparams:
                bparams["layersAllowed"] = [layer] + (
                    [L for L in (ctx["cu"][0], ctx["cu"][-1]) if L != layer]
                    if bparams["allowVias"]
                    else []
                )
        # the default grid first, then a finer one (pad-pitch escapes of
        # connectors often only fit at 0.05 mm), unless gridStep was given
        steps = [None] if "gridStep" in params else [None, 0.05]
        bundle = None
        tried = []
        planner = None
        try:
            for step in steps:
                if step is not None:
                    if time.time() > t0 + max_s:
                        break
                    bparams["gridStep"] = step
                try:
                    planner = BundlePlanner(rc, ctx, bparams)
                    bundle = planner.plan()
                    break
                except BundleFallback as exc:
                    tried.append(exc)
            if bundle is None:
                raise tried[-1] if tried else BundleFallback("time budget exhausted")
        except BundleFallback as exc:
            hint = ""
            if "cross" in str(exc) or "legs failed" in str(exc):
                hint = " (if P and N swap sides between the ends, pass allowCrossingVia: true"
                hint += (
                    "; for fine-pitch pins pass neckDown: {width, withinMm})"
                    if neck is None
                    else ")"
                )
            return bail(
                _fail(
                    f"Could not route {pos}/{neg} as a coupled pair; nothing was written",
                    str(exc) + hint,
                    seconds=round(time.time() - t0, 3),
                )
            )
        except ValueError as exc:
            return bail(_fail("Invalid route_diff_pair request", str(exc)))
        except Exception as exc:
            logger.exception("route_diff_pair failed")
            return bail(_fail("route_diff_pair failed", f"{type(exc).__name__}: {exc}"))
        planned = bundle.pop("planned")
        members = {m["net"]: m for m in bundle["members"]}
        if pos not in members or neg not in members:
            return bail(
                _fail(
                    "One of the nets has no missing connection; nothing was written",
                    f"skipped: {bundle.get('skipped')}",
                )
            )
        if not dry:
            written: List[Any] = []
            try:
                for net, plan, opts in planned:
                    written += rc._write(net, plan, opts, locked)
            except Exception as exc:
                rc._delete(written)
                return bail(_fail("Writing the pair failed; the board is unchanged", str(exc)))
        lp, ln = members[pos]["lengthMm"], members[neg]["lengthMm"]
        coupled = None
        for par in bundle.get("parallelism") or []:
            coupled = par.get("routeAtPitch")

        def member(m: Dict[str, Any]) -> Dict[str, Any]:
            return {
                "net": m["net"],
                "from": m["from"],
                "to": m["to"],
                "lengthMm": m["lengthMm"],
                "vias": m["vias"],
                "segments": m["segments"],
            }

        skew = round(lp - ln, 3)
        out: Dict[str, Any] = {
            "success": True,
            "message": (
                f"{'Planned' if dry else 'Routed'} {pos}/{neg} as a coupled pair on "
                f"{bundle['layer']}: width {width} mm, gap {gap} mm, lengths {lp} / {ln} mm, "
                f"skew {skew} mm"
            ),
            "positive": member(members[pos]),
            "negative": member(members[neg]),
            "skewMm": skew,
            "widthMm": width,
            "gapMm": gap,
            "layer": bundle["layer"],
            "coupledFraction": coupled,
            "written": not dry,
            "dryRun": dry,
            "locked": locked,
            "seconds": round(time.time() - t0, 3),
        }
        if impedance is not None:
            out["impedance"] = impedance
        if jumper_rows is not None:
            out["usbCJumper"] = jumper_rows
        if neck is not None and planner is not None and planner.necked:
            out["neckDown"] = {
                "width": neck["width"],
                "withinMm": neck["withinMm"],
                "nets": sorted(planner.necked),
                "source": neck["source"],
            }
            if neck.get("clearance") is not None:
                out["neckDown"]["clearance"] = neck["clearance"]
        notes = notes + list(bundle.get("notes") or [])
        if notes:
            out["notes"] = notes
        if str(params.get("detail", "")).lower() in ("full", "all"):
            out["guide"] = bundle.get("guide")
            out["timing"] = bundle.get("timing")
            out["paths"] = {
                net: [{"x": x, "y": y, "layer": L} for x, y, L in plan.points]
                for net, plan, _ in planned
            }
        return out

    def _size(self, ctx, pos: str, neg: str, params: Dict[str, Any], layer: Optional[str]):
        """(width, gap, impedance report or None, notes)."""
        from commands import impedance as imp

        board = self.rc.board
        rules = ctx["rules"].for_net(pos)
        width = params.get("width")
        gap = params.get("gap")
        notes: List[str] = []
        target = params.get("targetImpedance")
        geometry = None
        geo_layer = layer or ctx["cu"][0]
        if target is not None:
            if isinstance(target, bool) or not isinstance(target, (int, float)) or target <= 0:
                raise ValueError("targetImpedance must be a positive number of ohms")
            try:
                geometry = imp.read_layer_geometry(board, geo_layer)
            except Exception as exc:
                raise ValueError(f"cannot size the pair for targetImpedance: {exc}") from exc
            if not (width and gap):
                bounds = imp.board_minimums(board)
                try:
                    if width:
                        width, gap, _ = imp.solve_pair(
                            geometry, float(target), float(width), None, bounds
                        )
                    else:
                        fixed = gap or imp.net_class_diff_pair_gap(board, pos) or DEFAULT_GAP_MM
                        width, gap, _ = imp.solve_pair(
                            geometry, float(target), None, float(fixed), bounds
                        )
                except Exception as exc:
                    raise ValueError(f"target impedance is out of reach: {exc}") from exc
                width, gap = round(width, 3), round(gap, 3)
        if gap is None:
            try:
                gap = imp.net_class_diff_pair_gap(board, pos)
            except Exception:
                gap = None
            if not gap:
                gap = DEFAULT_GAP_MM
                notes.append(f"no diff-pair gap in the net class: using {DEFAULT_GAP_MM} mm")
        width = float(width or rules["track_width"])
        gap = float(gap)
        if width <= 0 or gap <= 0:
            raise ValueError("width and gap must be positive")
        if neg and ctx["rules"].for_net(neg)["track_width"] != rules["track_width"]:
            notes.append("P and N are in different net classes; the positive net's width is used")
        impedance = None
        try:
            if geometry is None:
                geometry = imp.read_layer_geometry(board, geo_layer)
            impedance = imp.format_pair_impedance(imp.pair_impedance(geometry, width, gap))
        except Exception:
            impedance = None
        if impedance is not None and target is not None:
            impedance["target"] = target
        return width, gap, impedance, notes
