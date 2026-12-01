"""Rip-up helpers of the A* tools: power-corridor suspension and ``rerouteWith: 'freerouting'``.

``route_connection {ripupRadius}`` rips other nets' unlocked copper near a boxed-in end, routes
the stuck net and re-routes the ripped nets. With its own A* that re-route often leaves some
ripped nets open, so the whole step is reverted (MCP_ISSUES #61: 15 nets ripped, 9 re-routed).
``rerouteWith: 'freerouting'`` (:func:`ripup_with_freerouting`) hands the ripped nets to
Freerouting instead, all in one transaction:

1. measure the board with the keep rule (``utils.keep_rule``: KiCad DRC with refilled zones,
   real opens, DRC errors) and take a checkpoint (``commands.checkpoints``);
2. rip every unlocked other-net track/via within ``ripupRadius`` of the ends (deleted, so
   Freerouting may use the room: it never rips copper it did not create, spec 2.11 #59) and
   suspend the power corridors (``PWR_*`` zones) touching the rip window (spec A9);
3. route the stuck net with A* and write it;
4. re-drop the plane fan-out vias of the ripped plane nets (nets with a copper zone) with
   ``fanout_to_planes`` on the footprints in the window;
5. ``autoroute {nets: the other ripped nets}`` through the dispatcher (its existing params);
6. rebuild the suspended corridors, measure again and keep the result only when the keep rule
   says it is better (completion: fewer real opens, no more DRC errors); otherwise revert to
   the checkpoint (board reloaded). ``dryRun`` always reverts and reports ``wouldKeep``.

The corridor helpers are also used by the A* rip-up (``RouterCommands._route_with_ripup``) and
by ``route_nets`` when it rips locked copper.
"""

from __future__ import annotations

import logging
import time
from typing import Any, Dict, List, Optional, Sequence, Tuple

from utils import copper_geometry as cg

logger = logging.getLogger("kicad_interface")

# Freerouting budget (seconds) of rerouteWith: 'freerouting' when rerouteSeconds is not given
DEFAULT_REROUTE_SECONDS = 300.0
MAX_REROUTE_SECONDS = 3600.0

Box = Tuple[float, float, float, float]


# ---------------------------------------------------------------- power corridors (spec A9)


def window_box(points: Sequence[Tuple[float, float]], margin: float) -> Box:
    xs = [p[0] for p in points]
    ys = [p[1] for p in points]
    return (min(xs) - margin, min(ys) - margin, max(xs) + margin, max(ys) + margin)


def records_box(records: Sequence[Dict[str, Any]], margin: float = 0.5) -> Optional[Box]:
    """Bounding box (mm) of ripped track/via records (``astar_support.record_item``)."""
    pts: List[Tuple[float, float]] = []
    for r in records:
        for key in ("pos", "start", "end", "mid"):
            if key in r:
                pts.append((r[key][0] / cg.NM, r[key][1] / cg.NM))
    return window_box(pts, margin) if pts else None


def suspend_window_corridors(board: Any, region: Optional[Box]) -> Optional[Dict[str, Any]]:
    """Detach the power corridors touching ``region`` (None when there are none)."""
    if region is None:
        return None
    try:
        from commands.power_finishing import suspend_corridors

        rec = suspend_corridors(board, region=region, detach=True)
    except Exception:
        logger.debug("suspend_corridors failed", exc_info=True)
        return None
    return rec if rec.get("removed") else None


def restore_window_corridors(board: Any, rec: Optional[Dict[str, Any]]) -> int:
    """Put detached corridors back (rollback); returns how many."""
    if not rec:
        return 0
    n = 0
    for z in rec.get("_detached") or []:
        try:
            board.Add(z)
            n += 1
        except Exception:
            continue
    rec["_detached"] = []
    return n


def rebuild_window_corridors(board: Any, rec: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """Rebuild suspended corridors from the routes as they are now (``{suspended, rebuilt}``);
    when that fails the old corridors are put back."""
    if not rec:
        return None
    out: Dict[str, Any] = {"suspended": len(rec.get("removed") or [])}
    try:
        from commands.power_finishing import rebuild_corridors

        res = rebuild_corridors(board, {k: v for k, v in rec.items() if k != "_detached"})
        out["rebuilt"] = int(res.get("zones", 0) or 0)
        rec["_detached"] = []
    except Exception as exc:
        logger.debug("rebuild_corridors failed", exc_info=True)
        out["error"] = f"{type(exc).__name__}: {exc}"
        out["restored"] = restore_window_corridors(board, rec)
    return out


# ---------------------------------------------------------------- rerouteWith: freerouting


def _plane_nets(board: Any, nets: Sequence[str]) -> List[str]:
    """The nets among ``nets`` that own a copper zone (planes / pours)."""
    wanted = set(nets)
    out = set()
    for z in board.Zones():
        try:
            if not z.GetIsRuleArea() and z.GetNetname() in wanted:
                out.add(z.GetNetname())
        except Exception:
            continue
    return sorted(out)


def _refs_in(board: Any, box: Box) -> List[str]:
    refs = set()
    for fp in board.GetFootprints():
        for pad in fp.Pads():
            p = pad.GetPosition()
            x, y = cg.mm(p.x), cg.mm(p.y)
            if box[0] <= x <= box[2] and box[1] <= y <= box[3]:
                refs.add(fp.GetReference())
                break
    return sorted(refs)


def _metrics(m: Dict[str, Any]) -> Dict[str, Any]:
    return {k: m.get(k) for k in ("realOpens", "drcErrorCount", "openNets") if k in m}


def ripup_with_freerouting(
    rc: Any, iface: Any, net: str, p: Dict[str, Any], failed: Dict[str, Any]
) -> Dict[str, Any]:
    """``route_connection {ripupRadius, rerouteWith: 'freerouting'}`` (see module docstring).

    ``failed`` is the reply of the plain route that found no path (its ``_a0`` / ``_b0`` are
    the ends). Returns the route_connection reply: ``ripup`` {radiusMm, ripped, rippedNets,
    rerouteWith, fanout?, autoroute, corridors?}, ``keep`` {kept, reason, before, after},
    ``written``; the board is the checkpoint again unless the step was kept.
    """
    import pcbnew

    from commands.astar_support import items_near, record_item
    from commands.checkpoints import create_checkpoint, revert_checkpoint
    from utils.keep_rule import measure, verdict

    board = rc.board
    radius = float(p["ripupRadius"])
    dry = bool(p.get("dryRun", False))
    locked = bool(p.get("locked", False))
    path = board.GetFileName() if board is not None else None
    if iface is None or not path:
        failed["ripup"] = {
            "rerouteWith": "freerouting",
            "error": "needs a board loaded from a file in the MCP session (checkpoint, autoroute)",
        }
        return failed
    secs = p.get("rerouteSeconds", DEFAULT_REROUTE_SECONDS)
    if isinstance(secs, bool) or not isinstance(secs, (int, float)) or secs <= 0:
        raise ValueError("rerouteSeconds must be a positive number of seconds")
    secs = min(float(secs), MAX_REROUTE_SECONDS)
    t0 = time.time()
    protect = [str(x) for x in (p.get("ripupProtect") or [])]
    ends = [failed["_a0"]] + ([failed["_b0"]] if failed.get("_b0") else [])
    items = items_near(board, ends, radius, net, protect)
    info: Dict[str, Any] = {"radiusMm": radius, "rerouteWith": "freerouting"}
    if not items:
        info.update(ripped=0, note="no unlocked other-net copper within the radius")
        failed["ripup"] = info
        return failed
    before = measure(board, path)
    ckpt = create_checkpoint(iface, label=f"route_connection {net} rerouteWith freerouting")
    box = window_box(ends, radius)
    records = [record_item(board, pcbnew, it) for it in items]
    ripped = sorted({r["net"] for r in records})
    info.update(ripped=len(records), rippedNets=ripped)
    corridors = suspend_window_corridors(board, box)
    rc._delete(items)
    try:
        board.BuildConnectivity()
    except Exception:
        pass

    def revert(reason: str) -> None:
        try:
            revert_checkpoint(iface, ckpt["id"])
            info["reverted"] = reason
        except Exception as exc:  # the checkpoint stays on disk for a manual restore
            logger.exception("rerouteWith freerouting: revert failed")
            info["revertError"] = f"{type(exc).__name__}: {exc} (checkpoint {ckpt['id']})"

    try:
        # 3. the stuck net first, with A*
        p_net = {k: v for k, v in p.items() if k not in ("ripupRadius", "rerouteWith")}
        ctx = rc._context()
        out = rc._route_one(ctx, net, p_net)
        if not out.get("success") or out.get("alreadyConnected"):
            revert("the stuck net still found no path after the rip-up")
            failed["ripup"] = info
            if out.get("errorDetails"):
                info["afterRipup"] = out["errorDetails"]
            return failed
        added = rc._write(net, out["plan"], out["_opts"], locked)
        bad = rc._verify_written(ctx, net, added, out)
        if bad:
            revert("the stuck net's route fails the .kicad_dru check")
            failed["ripup"] = info
            failed["drcCheck"] = bad
            return failed
        board.BuildConnectivity()
        # 4. plane fan-out of the ripped plane nets, inside the window
        planes = _plane_nets(board, ripped)
        if planes:
            refs = _refs_in(board, box)
            fan = (
                iface.handle_command("fanout_to_planes", {"nets": planes, "refs": refs})
                if refs
                else {"success": True, "placed": {"vias": 0}}
            )
            info["fanout"] = {
                "nets": planes,
                "success": fan.get("success", True) is not False,
                "vias": (fan.get("placed") or {}).get("vias", 0),
            }
        # 5. Freerouting on the other ripped nets
        signal = [n for n in ripped if n not in planes]
        if signal:
            ar_params: Dict[str, Any] = {
                "nets": signal,
                "timeout": int(secs),
                "importMode": "always",
                "evaluate": False,
                "saveFirst": True,
            }
            ar = iface.handle_command("autoroute", ar_params)
            info["autoroute"] = {
                "nets": len(signal),
                "success": ar.get("success", True) is not False,
                "message": str(ar.get("message") or "")[:200],
            }
            if ar.get("applied") is not None:
                info["autoroute"]["applied"] = ar.get("applied")
        board = rc.board  # autoroute may have reloaded the board
        # 6. corridors, measure, keep or revert
        if corridors:
            info["corridors"] = rebuild_window_corridors(board, corridors)
        after = measure(board, path)
        v = verdict(after, before, "completion")
    except Exception as exc:
        logger.exception("rerouteWith freerouting failed")
        revert(f"{type(exc).__name__}: {exc}")
        failed["ripup"] = info
        failed["errorDetails"] = f"rerouteWith freerouting failed: {exc}"
        return failed
    keep = {
        "rule": "completion",
        "before": _metrics(before),
        "after": _metrics(after),
        "reason": v.get("reason"),
    }
    if dry:
        keep["wouldKeep"] = bool(v["kept"])
    else:
        keep["kept"] = bool(v["kept"])
    if dry or not v["kept"]:
        revert("dry run" if dry else "not better by the keep rule")
    out["ripup"] = info
    out["keep"] = keep
    out["written"] = bool(v["kept"]) and not dry
    out["success"] = bool(v["kept"]) or dry
    out["dryRun"] = dry
    out["locked"] = locked
    verb = "Planned" if dry else ("Routed" if v["kept"] else "Reverted")
    out["message"] = (
        f"{verb} {net} {out['from']} -> {out['to']} after ripping {len(records)} items of "
        f"{len(ripped)} nets within {radius} mm; Freerouting re-routed the ripped nets; "
        f"keep rule: {'kept' if v['kept'] else 'not better'} (real opens "
        f"{before.get('realOpens')} -> {after.get('realOpens')}, DRC errors "
        f"{before.get('drcErrorCount')} -> {after.get('drcErrorCount')})"
    )
    if not out["success"]:
        out["errorDetails"] = str(v.get("reason") or "not better by the keep rule")
    out["ripupSeconds"] = round(time.time() - t0, 1)
    out.pop("plan", None)
    return out
