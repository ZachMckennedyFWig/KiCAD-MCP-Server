"""``route_audit``: the post-route quality audit as a read-only tool (spec 2.8).

Combines, for the board in memory (unsaved edits included):

* ``underWidth``: power-class copper below its class width, per net (``utils.route_audit``,
  KiCad's netclass matching from ``utils.netclass_match``);
* ``viaInPad``: vias inside SMD pads;
* ``trackPerLayer`` / ``trackMm`` / ``vias``;
* ``realOpens``: KiCad DRC's unconnected items (zones refilled, on a saved copy of the board)
  minus the ones between two board outlines (``crossesBoards``, ``utils.board_outlines``), and
  ``drcErrors`` by type. ``drc: false`` skips kicad-cli.

Nothing is written. ``nets`` narrows every part to those nets.
"""

from __future__ import annotations

import logging
import time
from typing import Any, Callable, Dict, List, Optional

logger = logging.getLogger("kicad_interface")

DETAILS = ("summary", "items", "full")


def _fail(message: str, details: str = "") -> Dict[str, Any]:
    out: Dict[str, Any] = {"success": False, "message": message}
    if details:
        out["errorDetails"] = details
    return out


class RouteAuditCommands:
    def __init__(self, board_provider: Callable[[], Any]) -> None:
        self._board = board_provider

    def route_audit(self, params: Dict[str, Any]) -> Dict[str, Any]:
        from utils import route_audit
        from utils.board_outlines import OutlineIndex, cross_board_nets, violation_nets

        board = self._board()
        if not board:
            return _fail("No board is loaded", "Load or create a board first")
        t0 = time.time()
        params = params or {}
        detail = str(params.get("detail") or "summary")
        if detail not in DETAILS:
            return _fail("Invalid route_audit request", f"detail must be one of {DETAILS}")
        try:
            limit = int(params.get("limit", 5))
            min_len = float(params.get("minLen", route_audit.DEFAULT_MIN_LEN_MM))
            timeout = float(params.get("timeoutSec", 600))
        except (TypeError, ValueError):
            return _fail("Invalid route_audit request", "limit/minLen/timeoutSec must be numbers")
        nets = params.get("nets")
        if nets is not None and (
            not isinstance(nets, list) or not all(isinstance(n, str) and n for n in nets)
        ):
            return _fail("Invalid route_audit request", "nets must be a list of net names")
        classes = params.get("classes")
        if classes is not None and (
            not isinstance(classes, list) or not all(isinstance(c, str) for c in classes)
        ):
            return _fail("Invalid route_audit request", "classes must be a list of class names")
        if nets is not None:
            missing = [n for n in nets if board.FindNet(n) is None]
            if missing:
                return _fail("Invalid route_audit request", f"nets not found: {missing[:10]}")
        run_drc = params.get("drc", True) is not False

        violations: Optional[List[Dict[str, Any]]] = None
        drc_info: Dict[str, Any] = {}
        warnings: List[str] = []
        if run_drc:
            report, drc_info = route_audit.drc_report_for_board(board, timeout=timeout)
            if report is None:
                warnings.append(f"DRC did not run: {drc_info.get('error')}")
            else:
                violations = route_audit.report_violations(report)
                if nets:
                    wanted = set(nets)
                    violations = [
                        v
                        for v in violations
                        if not violation_nets(v) or set(violation_nets(v)) & wanted
                    ]
        try:
            audit = route_audit.audit(
                board,
                nets=nets,
                violations=violations,
                detail=detail,
                limit=limit,
                min_len=min_len,
                classes=classes,
            )
        except Exception as exc:
            logger.exception("route_audit failed")
            return _fail("route_audit failed", f"{type(exc).__name__}: {exc}")
        out: Dict[str, Any] = {"success": True}
        out.update(audit)
        if violations is not None:
            out["drcErrorCount"] = sum(audit["drcErrors"].values())
            out["zonesRefilled"] = drc_info.get("zonesRefilled")
        try:
            import pcbnew

            index = OutlineIndex.for_board(board, pcbnew)
            out["outlines"] = len(index)
            if index.multi or detail != "summary":
                cb = cross_board_nets(board, index)
                if nets:
                    cb = {n: ids for n, ids in cb.items() if n in set(nets)}
                if cb:
                    shown = list(cb.items()) if detail != "summary" else list(cb.items())[:limit]
                    out["crossBoardNets"] = {"count": len(cb), "nets": dict(shown)}
        except Exception as exc:
            logger.debug(f"route_audit: outlines unavailable: {exc}")
        if warnings:
            out["warnings"] = warnings
        parts = []
        if "realOpens" in out:
            ro = out["realOpens"]
            parts.append(
                f"{ro['realOpens']} real opens"
                + (f" (+{ro['crossesBoards']} between boards)" if ro["crossesBoards"] else "")
            )
            parts.append(f"{out['drcErrorCount']} DRC errors")
        uw = out["underWidth"]
        parts.append(f"{uw['mm']} mm power copper under class width")
        if isinstance(out.get("viaInPad"), dict) and "count" in out["viaInPad"]:
            parts.append(f"{out['viaInPad']['count']} vias in pads")
        parts.append(f"{out['vias']} vias, {out['trackMm']} mm track")
        out["message"] = "Route audit: " + ", ".join(parts)
        out["seconds"] = round(time.time() - t0, 2)
        return out


def route_audit_routes(board_provider: Callable[[], Any]) -> Dict[str, Callable]:
    cmds = RouteAuditCommands(board_provider)
    return {"route_audit": cmds.route_audit}
