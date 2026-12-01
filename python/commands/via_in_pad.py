"""``via_in_pad`` (audit) and ``fix_via_in_pad`` (MCP_ISSUES #48, MCP_WISHLIST).

``via_in_pad`` lists the vias inside SMD pads (``utils.via_in_pad``): counts by class
(``drillInside`` / ``touching``), same-net vs other-net, by footprint, then the first ``limit``
vias with their uuid prefix, pad, net and position.

``fix_via_in_pad`` moves the same-net ones out, one via at a time, each as a transaction
(the BC_Player ``tools/fix_via_in_pad.py`` script as a tool):

1. The via is detached from the board (``detach_board_item``: kept alive, re-added on
   rollback, so a restored via keeps its UUID and every setting).
2. The net's unconnected count (pad clusters - 1) is compared with the one before:

   * unchanged -- the via was redundant (the pad is still connected): it stays removed;
   * more than one worse -- the via joins several islands, which one reconnection cannot
     restore: the via is put back (``restored``);
   * one worse -- the pad is reconnected:

     a. plane nets (the net has a zone on a copper layer other than the pad's): a stub and a
        via beside the pad into the plane (``drop_plane_vias {items: ['REF.PAD']}``, which
        never places a via in an SMD pad);
     b. otherwise, or when (a) finds no spot: ``route_connection {from: REF.PAD, keepIf:
        'fewerUnconnected'}`` (the A* router, which keeps new vias out of SMD pads), accepted
        only within ``maxRouteMm`` / ``maxRouteVias``.

   Whatever (a)/(b) wrote is deleted again and the via restored when neither reconnects the
   pad, or when the net ends up with more unconnected connections than before the via was
   removed.
3. Dangling copper: removing the via can leave the track that came down to it on the other
   layer ending in mid-air. After a fix is accepted, ``cleanup_dangling`` trims it, restricted
   to the via's net and a box of :data:`STUB_TRIM_MM` around the old via, with via removal and
   corner-via replacement off (``trimStubs: false`` keeps the stubs). It is connectivity-checked
   and rolls itself back when it would disconnect anything. Trimming only after the fix is
   accepted means a restored via never has anything to put back but itself and the
   reconnection's own copper.

Other-net vias in pads (shorts DRC already reports), touching-only vias (unless
``includeTouching``), exposed/thermal pads (unless ``includeExposedPads``), locked vias with
``keepLocked`` and ``skipNets`` are skipped with a reason. ``dryRun`` reports the plan and
changes nothing. Zones are not refilled: refill (refill_zones) and run DRC afterwards.

mode (MCP_UPGRADE_SPEC 3.2, MCP_ISSUES #66 / #73): "reroute" (default) is the above;
"nudge" moves each via just out of its pad with stubs and checks the whole batch with one
KiCad DRC (commands.via_nudge); "auto" nudges first and re-routes what the nudge could
not move. Nudge/auto replies list what stays in a pad under needsPofv with the fab note
(utils.via_in_pad.fab_option).
"""

from __future__ import annotations

import fnmatch
import logging
import time
from types import SimpleNamespace
from typing import Any, Callable, Dict, List, Optional, Set

from commands import via_nudge
from utils import via_in_pad as vip
from utils.board_items import delete_board_item, detach_board_item
from utils.rect_params import SPELLINGS, rect_from_mapping
from utils.summarize import group_counts, resolve_limit, summarize_items

logger = logging.getLogger("kicad_interface")

# Box half-size (mm) around a removed via in which dangling stubs of its net are trimmed.
STUB_TRIM_MM = 5.0
DEFAULT_MAX_ROUTE_MM = 3.0
DEFAULT_MAX_ROUTE_VIAS = 1
DEFAULT_ROUTE_SECONDS = 15.0
DEFAULT_TOTAL_SECONDS = 540.0
DEFAULT_PLANE_DISTANCE_MM = 1.5
MODES = ("reroute", "nudge", "auto")


def _fail(message: str, details: Any = None) -> Dict[str, Any]:
    out: Dict[str, Any] = {"success": False, "message": message}
    if details is not None:
        out["errorDetails"] = details
    return out


def _region(raw: Any) -> Optional[tuple]:
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise ValueError(f"region must be a box {SPELLINGS}")
    try:
        box = rect_from_mapping(raw)
    except ValueError as exc:
        raise ValueError(f"region: {exc}") from None
    if box is None:
        raise ValueError(f"region must be a box {SPELLINGS}")
    return box


def _num(params: Dict[str, Any], key: str, default: float, lo: float, hi: float) -> float:
    raw = params.get(key)
    if raw is None:
        return default
    try:
        val = float(raw)
    except (TypeError, ValueError):
        raise ValueError(f"{key} must be a number")
    if not lo <= val <= hi:
        raise ValueError(f"{key} must be in [{lo}, {hi}]")
    return val


def _uuid(item: Any) -> str:
    try:
        u = item.m_Uuid.AsString()
        return u if isinstance(u, str) else ""
    except Exception:
        return ""


def _via_rows(groups: Dict[str, List[Dict[str, Any]]]) -> List[Dict[str, Any]]:
    """One list row per via: its worst pad, plus the other pads it overlaps."""
    out = []
    for rows in groups.values():
        cls, _same = vip.via_class(rows)
        row = vip.item_row(rows[0])
        row["class"] = cls
        if len(rows) > 1:
            row["alsoOverlaps"] = [r["pad"] for r in rows[1:]]
        if rows[0].get("locked"):
            row["locked"] = True
        out.append(row)
    return out


class ViaInPadCommands:
    """via_in_pad / fix_via_in_pad on the live board (read through ``board_provider``)."""

    def __init__(self, board_provider: Callable[[], Any]) -> None:
        self._board_provider = board_provider

    @property
    def board(self) -> Any:
        return self._board_provider()

    def _guard(self, name: str, run: Callable[[], Dict[str, Any]]) -> Dict[str, Any]:
        if not self.board:
            return _fail("No board is loaded", "Load or create a board first")
        try:
            return run()
        except ValueError as exc:
            return _fail(f"Invalid {name} request; the board is unchanged", str(exc))
        except Exception as exc:
            logger.exception(f"{name} failed")
            return _fail(f"{name} failed", f"{type(exc).__name__}: {exc}")

    def _scan(self, params: Dict[str, Any]) -> Dict[str, Any]:
        return vip.scan_board(
            self.board,
            include_exposed=bool(params.get("includeExposedPads", False)),
            refs=params.get("refs"),
            nets=params.get("nets"),
            region=_region(params.get("region")),
        )

    # ------------------------------------------------------------------ audit

    def via_in_pad(self, params: Dict[str, Any]) -> Dict[str, Any]:
        return self._guard("via_in_pad", lambda: self._audit(params or {}))

    def _audit(self, params: Dict[str, Any]) -> Dict[str, Any]:
        scan = self._scan(params)
        hits = scan["hits"]
        groups = vip.by_via(hits)
        c = vip.counts(hits, scan["exposedSkipped"])
        limit = resolve_limit(params)
        rows = _via_rows(groups)
        msg = (
            f"{c['flagged']} of {scan['vias']} via(s) overlap an SMD pad: "
            f"{c['drillInside']} with the drill inside the pad, {c['touching']} touching one"
        )
        if c["otherNet"]:
            msg += f"; {c['otherNet']} on another net's pad (a short DRC reports)"
        if c["exposedSkipped"]:
            msg += f"; {c['exposedSkipped']} in exposed/thermal pads not counted"
        out: Dict[str, Any] = {
            "success": True,
            "message": msg,
            "counts": dict(c, viasScanned=scan["vias"]),
            "byFootprint": group_counts(rows, lambda r: r["footprint"] or "?"),
            "byNet": group_counts(rows, lambda r: r["net"] or "(no net)", top=10),
            **summarize_items(rows, limit, "items"),
        }
        notes = []
        if c["otherNet"]:
            notes.append(vip.OTHER_NET_NOTE)
        if c["flagged"]:
            notes.append(
                "fix_via_in_pad moves the same-net vias out of the pads (dryRun first to see "
                "the plan)"
            )
        if notes:
            out["notes"] = notes
        option = vip.fab_option(c, scan.get("copperLayers"), hits, limit or 10)
        if option:
            # Wishlist "fab-options note": what leaving them costs at the fab.
            out["fabOption"] = option
        return out

    # ------------------------------------------------------------------ fix

    def fix_via_in_pad(self, params: Dict[str, Any]) -> Dict[str, Any]:
        return self._guard("fix_via_in_pad", lambda: self._fix(params or {}))

    def _plane_layers(self) -> Dict[str, Set[str]]:
        """Net -> copper layers holding a (non rule-area) zone of that net."""
        board = self.board
        cu = {lid: board.GetLayerName(lid) for lid in board.GetEnabledLayers().CuStack()}
        out: Dict[str, Set[str]] = {}
        for z in board.Zones():
            try:
                if z.GetIsRuleArea() or not z.GetNetname():
                    continue
                lset = z.GetLayerSet()
                layers = {name for lid, name in cu.items() if lset.Contains(lid)}
            except Exception:
                continue
            out.setdefault(z.GetNetname(), set()).update(layers)
        return out

    def _fix(self, params: Dict[str, Any]) -> Dict[str, Any]:
        mode = params.get("mode", "reroute")
        if mode not in MODES:
            raise ValueError(f"mode must be one of {list(MODES)} (got {mode!r})")
        if mode != "reroute":
            return self._nudge(params, mode)
        return self._reroute(params)

    def _reroute(self, params: Dict[str, Any]) -> Dict[str, Any]:
        include_touching = bool(params.get("includeTouching", False))
        keep_locked = bool(params.get("keepLocked", False))
        skip_nets = params.get("skipNets") or []
        if isinstance(skip_nets, str):
            skip_nets = [skip_nets]
        opts = {
            "maxRouteMm": _num(params, "maxRouteMm", DEFAULT_MAX_ROUTE_MM, 0.1, 100.0),
            "maxRouteVias": int(_num(params, "maxRouteVias", DEFAULT_MAX_ROUTE_VIAS, 0, 10)),
            "maxSeconds": _num(params, "maxSeconds", DEFAULT_ROUTE_SECONDS, 1.0, 300.0),
            "maxDistanceMm": _num(params, "maxDistanceMm", DEFAULT_PLANE_DISTANCE_MM, 0.1, 10.0),
            "layersAllowed": params.get("layersAllowed"),
            "trimStubs": params.get("trimStubs", True) is not False,
        }
        total_s = _num(params, "maxTotalSeconds", DEFAULT_TOTAL_SECONDS, 5.0, 1800.0)
        dry = bool(params.get("dryRun", False))
        limit = resolve_limit(params)
        t0 = time.time()

        scan = self._scan(params)
        groups = vip.by_via(scan["hits"])
        only = params.get("_onlyVias")
        if only is not None:
            groups = {u: rows for u, rows in groups.items() if u in only}
        planes = self._plane_layers()
        results: List[Dict[str, Any]] = []
        unconnected_before = self._board_unconnected()
        for uuid, rows in groups.items():
            cls, same = vip.via_class(rows)
            h = rows[0]
            entry: Dict[str, Any] = {
                "via": uuid[:8],
                "pad": h["pad"],
                "net": h["net"],
                "class": cls,
                "at": [h["x"], h["y"]],
            }
            results.append(entry)
            reason = None
            if not same:
                reason = "otherNet: the via overlaps a pad of another net (a short DRC reports)"
            elif cls == "touching" and not include_touching:
                reason = "touching only (the drill is outside the pad); includeTouching fixes it"
            elif keep_locked and any(r["locked"] for r in rows):
                reason = "locked (keepLocked)"
            elif skip_nets and any(fnmatch.fnmatchcase(h["net"], str(p)) for p in skip_nets):
                reason = "net in skipNets"
            if reason:
                entry.update(status="skipped", reason=reason)
                continue
            plane = bool(planes.get(h["net"], set()) - {h["layer"]})
            entry["plan"] = "planeVia, else route" if plane else "route"
            if dry:
                entry["status"] = "planned"
                continue
            if time.time() - t0 > total_s:
                entry.update(
                    status="skipped",
                    reason="maxTotalSeconds used up before this via; run again for the rest",
                )
                continue
            try:
                entry.update(self._fix_one(uuid, h, plane, opts))
            except Exception as exc:
                logger.exception("fix_via_in_pad: via %s failed", uuid)
                entry.update(status="restored", reason=f"error: {type(exc).__name__}: {exc}")
        return self._reply(results, scan, dry, limit, unconnected_before, t0)

    # ------------------------------------------------------------------ nudge / auto

    def _nudge(self, params: Dict[str, Any], mode: str) -> Dict[str, Any]:
        from commands.via_nudge import Nudger, _move_row

        via_nudge.nudge_options(params)  # validate before anything is scanned
        t0 = time.time()
        dry = bool(params.get("dryRun", False))
        limit = resolve_limit(params)
        include_touching = bool(params.get("includeTouching", False))
        scan = self._scan(params)
        before = vip.counts(scan["hits"], scan["exposedSkipped"])
        groups = vip.by_via(scan["hits"])
        nudger = Nudger(self.board, params)
        picked, skipped = nudger.select(groups, include_touching)
        res = nudger.run(picked, dry)
        moves = res["moves"]
        out: Dict[str, Any] = {"success": True, "dryRun": dry, "mode": mode}
        if dry:
            planned = [_move_row(m) for m in moves]
            out.update(
                {
                    "message": (
                        f"Would nudge {len(planned)} of {len(groups)} via(s) out of SMD pads "
                        f"({len(res['noSpot'])} without a legal spot, {len(skipped)} skipped); "
                        "nothing was changed"
                    ),
                    "counts": {
                        "flagged": len(groups),
                        "planned": len(planned),
                        "noSpot": len(res["noSpot"]),
                        "skipped": len(skipped),
                    },
                    "skippedBy": group_counts(skipped, lambda e: str(e["reason"]).split(":")[0]),
                    **summarize_items(planned, limit, "planned"),
                    **summarize_items(res["noSpot"], limit, "noSpot"),
                    **summarize_items(skipped, limit, "skipped"),
                    "_skipAutoSave": True,
                    "seconds": round(time.time() - t0, 1),
                }
            )
            return out
        moved = [_move_row(m) for m in moves if m.get("applied")]
        sub: Optional[Dict[str, Any]] = None
        if mode == "auto":
            done = {m["via"]["uuid"] for m in moves if m.get("applied")}
            rest = {u for u, _rows in picked if u not in done}
            if rest:
                sub = self._reroute(dict(params, mode="reroute", _onlyVias=rest))
        after_scan = self._scan(params)
        after = vip.counts(after_scan["hits"], after_scan["exposedSkipped"])
        left = [
            vip.item_row(rows[0])
            for rows in vip.by_via(after_scan["hits"]).values()
            if vip.via_class(rows)[1]
            and (include_touching or vip.via_class(rows)[0] == "drillInside")
        ]
        changed = bool(moved) or bool(sub and (sub.get("counts") or {}).get("fixed"))
        counts = {
            "flagged": len(groups),
            "nudged": len(moved),
            "reverted": len(res["reverted"]),
            "noSpot": len(res["noSpot"]),
            "skipped": len(skipped),
        }
        if sub is not None:
            counts["rerouted"] = int((sub.get("counts") or {}).get("fixed") or 0)
        msg = (
            f"Nudged {len(moved)} of {len(groups)} via(s) out of SMD pads"
            f" ({len(res['reverted'])} put back by DRC/new opens, {len(res['noSpot'])} without "
            f"a legal spot, {len(skipped)} skipped)"
        )
        if sub is not None:
            msg += f"; reroute fixed {counts['rerouted']} more"
        msg += f"; vias in pads {before['flagged']} -> {after['flagged']}"
        out.update(
            {
                "message": msg,
                "counts": counts,
                "viaInPad": {"before": before["flagged"], "after": after["flagged"]},
                "drc": res.get("drc"),
                "keepRule": res.get("keepRule"),
                "drcRuns": res.get("drcRuns"),
                "skippedBy": group_counts(skipped, lambda e: str(e["reason"]).split(":")[0]),
                "revertedBy": group_counts(
                    res["reverted"], lambda e: str(e["reason"]).split(":")[0]
                ),
                **summarize_items(moved, limit, "nudged"),
                **summarize_items(res["reverted"], limit, "reverted"),
                **summarize_items(res["noSpot"], limit, "noSpot"),
                **summarize_items(skipped, limit, "skipped"),
            }
        )
        if sub is not None:
            out["reroute"] = {
                k: sub.get(k) for k in ("counts", "fixedBy", "restored") if sub.get(k) is not None
            }
        out["needsPofv"] = {
            "count": len(left),
            "byFootprint": group_counts(left, lambda r: r["footprint"] or "?"),
            **summarize_items(left, limit, "items"),
        }
        note = vip.fab_option(len(left))
        if note:
            out["needsPofv"]["fabNote"] = note
        if changed:
            out["hint"] = "zones were refilled only in the DRC copy: refill_zones before export"
        else:
            out["_skipAutoSave"] = True
        out["seconds"] = round(time.time() - t0, 1)
        return out

    def _board_unconnected(self) -> Optional[int]:
        try:
            self.board.BuildConnectivity()
            return int(self.board.GetConnectivity().GetUnconnectedCount(False))
        except Exception:
            return None

    def _find_via(self, uuid: str) -> Any:
        for t in self.board.GetTracks():
            if t.GetClass() == "PCB_VIA" and _uuid(t) == uuid:
                return t
        return None

    def _track_ids(self) -> Set[str]:
        return {_uuid(t) for t in self.board.GetTracks()}

    def _delete_new(self, before: Set[str]) -> int:
        """Delete every track/via that was not on the board in ``before`` (a failed
        reconnection's copper). The detached via is off the board, so it is never hit."""
        new = [t for t in list(self.board.GetTracks()) if _uuid(t) not in before]
        for t in new:
            delete_board_item(self.board, t)
        return len(new)

    def _fix_one(
        self, uuid: str, h: Dict[str, Any], plane: bool, opts: Dict[str, Any]
    ) -> Dict[str, Any]:
        from commands.astar_router import RouterCommands
        from commands.board_repair import RepairCommands

        board = self.board
        via = self._find_via(uuid)
        if via is None:
            return {"status": "skipped", "reason": "via not found (gone earlier in this call)"}
        net = h["net"]
        router = RouterCommands(board_provider=self._board_provider)

        def unconnected() -> int:
            return int(router._net_metrics([net])[net]["unconnected"])

        base = unconnected()
        before_ids = self._track_ids()
        detached = detach_board_item(board, via)
        on_board = False

        def restore(reason: str, **extra: Any) -> Dict[str, Any]:
            nonlocal on_board
            self._delete_new(before_ids)
            board.Add(detached)
            on_board = True
            board.BuildConnectivity()
            return dict({"status": "restored", "reason": reason}, **extra)

        def commit(method: str, **extra: Any) -> Dict[str, Any]:
            nonlocal on_board
            # Hand the detached via back to C++ and delete it properly (board_items).
            board.Add(detached)
            on_board = True
            delete_board_item(board, detached)
            out = dict({"status": "fixed", "method": method}, **extra)
            if opts["trimStubs"]:
                out.update(self._trim(net, h["x"], h["y"]))
            return out

        try:
            after = unconnected()
            if after <= base:
                return commit("removed", detail="redundant: the pad stays connected without it")
            if after > base + 1:
                return restore(
                    f"the via joins {after - base + 1} islands of {net}; one reconnection "
                    "cannot restore them"
                )
            attempts: List[str] = []
            if plane:
                res = RepairCommands(self._board_provider).drop_plane_vias(
                    {
                        "nets": [net],
                        "items": [h["pad"]],
                        "maxDistanceMm": opts["maxDistanceMm"],
                    }
                )
                closed = res.get("closed") or []
                if res.get("success") and closed and unconnected() <= base:
                    c0 = closed[0]
                    return commit("planeVia", newVia=c0.get("via"), stubMm=c0.get("stubMm"))
                if res.get("success") and closed:
                    attempts.append("planeVia: placed, but the pad was still unconnected")
                else:
                    why = (res.get("unclosed") or [{}])[0].get("reason") if res else None
                    attempts.append(
                        f"planeVia: {why or res.get('errorDetails') or res.get('message')}"
                    )
                self._delete_new(before_ids)
            route_params: Dict[str, Any] = {
                "net": net,
                "from": {"ref": h["ref"], "pad": h["number"]},
                "keepIf": "fewerUnconnected",
                "maxSeconds": opts["maxSeconds"],
            }
            if opts.get("layersAllowed"):
                route_params["layersAllowed"] = opts["layersAllowed"]
            res = router.route_connection(route_params)
            if res.get("success") and res.get("written"):
                length = float(res.get("lengthMm") or 0.0)
                n_vias = int(res.get("vias") or 0)
                info = {"lengthMm": round(length, 3), "vias": n_vias}
                if length > opts["maxRouteMm"] + 1e-9:
                    attempts.append(f"route: {length:.2f} mm > maxRouteMm {opts['maxRouteMm']}")
                elif n_vias > opts["maxRouteVias"]:
                    attempts.append(f"route: {n_vias} vias > maxRouteVias {opts['maxRouteVias']}")
                elif unconnected() > base:
                    attempts.append("route: the net still has more unconnected than before")
                else:
                    return commit("route", **info)
            else:
                attempts.append(
                    "route: "
                    + str(res.get("errorDetails") or res.get("message") or "no route")[:160]
                )
            return restore("; ".join(attempts))
        finally:
            if not on_board:  # an exception between detach and commit/restore
                try:
                    self._delete_new(before_ids)
                finally:
                    board.Add(detached)
                    board.BuildConnectivity()

    def _trim(self, net: str, x: float, y: float) -> Dict[str, Any]:
        """Trim stubs of ``net`` left dangling near the removed via (``cleanup_dangling``)."""
        from commands.finishing import FinishingCommands

        r = STUB_TRIM_MM
        # No _auto_save_board on this shim: the dispatcher saves once after the whole call.
        res = FinishingCommands(SimpleNamespace(board=self.board)).cleanup_dangling(
            {
                "nets": [net],
                "region": {"x1": x - r, "y1": y - r, "x2": x + r, "y2": y + r},
                "removeVias": False,
                "replaceCornerVias": False,
                "staleFanout": "ignore",
            }
        )
        if res.get("rolledBack"):
            return {"stubs": "kept (trimming would have broken connectivity)"}
        if not res.get("success", True) and res.get("message"):
            return {"stubs": f"not trimmed: {res.get('message')}"}
        n = int(res.get("removedTracks") or 0) + int(res.get("trimmedTracks") or 0)
        return {"stubsTrimmed": n} if n else {}

    def _reply(
        self,
        results: List[Dict[str, Any]],
        scan: Dict[str, Any],
        dry: bool,
        limit: Optional[int],
        unconnected_before: Optional[int],
        t0: float,
    ) -> Dict[str, Any]:
        def rows(status: str) -> List[Dict[str, Any]]:
            return [
                {k: v for k, v in e.items() if k != "status"}
                for e in results
                if e.get("status") == status
            ]

        fixed, restored = rows("fixed"), rows("restored")
        skipped, planned = rows("skipped"), rows("planned")
        counts = {
            "flagged": len(results),
            "fixed": len(fixed),
            "restored": len(restored),
            "skipped": len(skipped),
        }
        if dry:
            counts["planned"] = len(planned)
            msg = (
                f"Would fix {len(planned)} of {len(results)} via(s) in SMD pads "
                f"({len(skipped)} skipped); nothing was changed"
            )
        else:
            msg = (
                f"Moved {len(fixed)} of {len(results)} via(s) out of SMD pads; "
                f"{len(restored)} restored, {len(skipped)} skipped"
            )
        out: Dict[str, Any] = {
            "success": True,
            "dryRun": dry,
            "message": msg,
            "counts": counts,
            "fixedBy": group_counts(fixed, lambda e: e.get("method")),
            "skippedBy": group_counts(skipped, lambda e: str(e.get("reason")).split(":")[0][:60]),
            "exposedSkipped": scan.get("exposedSkipped", 0),
        }
        if dry:
            out["planBy"] = group_counts(planned, lambda e: e.get("plan"))
            out.update(summarize_items(planned, limit, "planned"))
        else:
            out.update(summarize_items(fixed, limit, "fixed"))
            out.update(summarize_items(restored, limit, "restored"))
            trimmed = sum(int(e.get("stubsTrimmed") or 0) for e in fixed)
            if trimmed:
                out["stubsTrimmed"] = trimmed
        out.update(summarize_items(skipped, limit, "skipped"))
        if not dry and fixed:
            after = self._board_unconnected()
            out["unconnected"] = {"before": unconnected_before, "after": after}
            out["hint"] = (
                "Refill zones (refill_zones) so the planes meet the new vias, then run_drc"
            )
            out["seconds"] = round(time.time() - t0, 1)
            return out
        out["_skipAutoSave"] = True
        out["seconds"] = round(time.time() - t0, 1)
        return out


def via_in_pad_routes(board_provider: Callable[[], Any]) -> Dict[str, Callable]:
    cmds = ViaInPadCommands(board_provider)
    return {"via_in_pad": cmds.via_in_pad, "fix_via_in_pad": cmds.fix_via_in_pad}
