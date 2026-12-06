"""Post-route audits: the quality numbers a routing reply carries beside opens and DRC (spec 2.8).

A router result can pass KiCad DRC and still be wrong in ways nobody sees until a current check
or the fab quote: power copper routed at the neck / Default width (#69, #72), vias dropped
inside SMD pads (#73), track spread over a plane layer (#67), and "unconnected" counts inflated
by the cable gaps of a panel (#70). These audits turn those into numbers.

Public API (stable; other modules build on it)::

    power_classes(resolver, extra=(), exclude=()) -> [class name]
        classes whose track width exceeds Default's, plus ``extra``
    under_width(board, nets=None, min_len=0.6, classes=None, resolver=None)
        -> {"mm", "segments", "nets", "neckMm", "powerClasses", "byNet": {net: {...}}}
        power-class copper narrower than its class width (port of the lab's width_audit.py);
        segments shorter than ``min_len`` mm count as pad neck-downs (``neckMm``), not as
        under-width copper
    via_in_pad(board, nets=None, limit=5) -> {"count", "drillInside", "sameNet", "first": [...]}
    track_per_layer(board, nets=None) -> {"byLayer": {layer: mm}, "trackMm", "vias"}
    real_opens(violations, board=None, board_path=None, limit=5)
        -> {"unconnected", "crossesBoards", "realOpens", "byNet": {net: n}}  (KiCad DRC based)
    audit(board, nets=None, violations=None, detail="summary", limit=5, min_len=0.6,
          classes=None, include_via_in_pad=True) -> compact dict (see ``audit``)
    notable(audit_dict) -> [str]   one line per thing worth a look (empty: nothing notable)
    drc_report_for_board(board, board_path=None, timeout=600, refill=True)
        -> (kicad-cli DRC JSON report or None, info)   on a saved copy of the in-memory board
    report_violations(report) -> [violation dicts like run_drc's violations file]

Under-width rules: a net counts when its class (``utils.netclass_match``, KiCad's matching) is a
power class: by default every class whose ``track_width`` is larger than Default's (PWR 0.2 and
PWR_HI 0.3 over Default 0.15 on BC_Player), except impedance-controlled classes named like one
(USB90, SATA100, 50R, DIFF100: wide for impedance, not current); or exactly the names given in
``classes``. Its required width is the effective class width of the net.
"""

from __future__ import annotations

import json
import logging
import os
import re
import shutil
import subprocess
import tempfile
from typing import Any, Dict, Iterable, List, Optional, Sequence, Set, Tuple

from utils import copper_geometry as cg
from utils.subprocess_flags import windows_no_console_flags

logger = logging.getLogger("kicad_interface")

#: Segments shorter than this (mm) below class width are pad neck-downs, not under-width copper.
DEFAULT_MIN_LEN_MM = 0.6
#: Width tolerance (mm): a track this much narrower than its class still counts as at width.
WIDTH_TOL_MM = 1e-3


def _r(v: float, nd: int = 1) -> float:
    return round(float(v), nd)


def _resolver(board: Any, resolver: Any = None) -> Any:
    if resolver is not None:
        return resolver
    from utils.netclass_match import NetclassResolver

    return NetclassResolver.from_board(board)


#: Names of impedance-controlled classes: wider than Default for impedance, not for current.
IMPEDANCE_CLASS = re.compile(
    r"(?i)(usb|sata|hdmi|pcie|eth|lvds|mipi|ddr|diff|imped|z0|\d+\s*(ohm|r)(\b|_))"
)


def power_classes(
    resolver: Any, extra: Iterable[str] = (), exclude: Iterable[str] = ()
) -> List[str]:
    """Classes whose track width exceeds Default's, except impedance-controlled ones (named
    like USB90, SATA100, 50R, DIFF100: ``IMPEDANCE_CLASS``), plus ``extra``, minus
    ``exclude``."""
    default_w = (resolver.classes.get("Default") or {}).get("track_width")
    out: Set[str] = set(extra or [])
    for name, values in resolver.classes.items():
        w = values.get("track_width")
        if name == "Default" or not w or IMPEDANCE_CLASS.search(name):
            continue
        if default_w is None or w > default_w + WIDTH_TOL_MM:
            out.add(name)
    out -= set(exclude or [])
    return sorted(out)


def _wanted(nets: Optional[Iterable[str]]) -> Optional[Set[str]]:
    if nets is None:
        return None
    if isinstance(nets, str):
        return {nets}
    return {str(n) for n in nets}


def under_width(
    board: Any,
    nets: Optional[Iterable[str]] = None,
    min_len: float = DEFAULT_MIN_LEN_MM,
    classes: Optional[Iterable[str]] = None,
    resolver: Any = None,
) -> Dict[str, Any]:
    """Power-class copper below its class width, per net (see module docstring)."""
    res = _resolver(board, resolver)
    power = set(classes) if classes else set(power_classes(res))
    wanted = _wanted(nets)
    by_net: Dict[str, Dict[str, Any]] = {}
    cls_cache: Dict[str, Tuple[bool, str, float]] = {}
    for t in board.GetTracks():
        try:
            if t.GetClass() == "PCB_VIA":
                continue
            net = t.GetNetname()
        except Exception:
            continue
        if not net or (wanted is not None and net not in wanted):
            continue
        info = cls_cache.get(net)
        if info is None:
            names = res.class_names(net)
            hit = any(n in power for n in names)
            need = float(res.rules_for(net).get("track_width") or 0.0)
            info = (hit, res.class_of(net), need)
            cls_cache[net] = info
        if not info[0] or info[2] <= 0:
            continue
        length = t.GetLength() / cg.NM
        width = t.GetWidth() / cg.NM
        row = by_net.get(net)
        if row is None:
            row = by_net[net] = {
                "class": info[1],
                "classWidth": info[2],
                "underMm": 0.0,
                "segments": 0,
                "neckMm": 0.0,
                "totalMm": 0.0,
                "minWidth": width,
            }
        row["totalMm"] += length
        row["minWidth"] = min(row["minWidth"], width)
        if width < info[2] - WIDTH_TOL_MM:
            if length <= min_len:
                row["neckMm"] += length
            else:
                row["underMm"] += length
                row["segments"] += 1
    for row in by_net.values():
        for k in ("underMm", "neckMm", "totalMm"):
            row[k] = _r(row[k])
        row["minWidth"] = round(row["minWidth"], 3)
    under = {n: r for n, r in by_net.items() if r["underMm"] > 0}
    ordered = dict(sorted(under.items(), key=lambda kv: (-kv[1]["underMm"], kv[0])))
    return {
        "mm": _r(sum(r["underMm"] for r in under.values())),
        "segments": sum(r["segments"] for r in under.values()),
        "nets": len(under),
        "neckMm": _r(sum(r["neckMm"] for r in by_net.values())),
        "powerClasses": sorted(power),
        "checkedNets": len(by_net),
        "byNet": ordered,
    }


def via_in_pad(board: Any, nets: Optional[Iterable[str]] = None, limit: int = 5) -> Dict[str, Any]:
    """Vias inside SMD pads (``utils.via_in_pad``): counts plus the first ``limit``."""
    from utils import via_in_pad as vip

    wanted = _wanted(nets)
    scan = vip.scan_board(board, nets=sorted(wanted) if wanted else None)
    c = vip.counts(scan["hits"], scan.get("exposedSkipped", 0))
    out: Dict[str, Any] = {
        "count": c["flagged"],
        "drillInside": c["drillInside"],
        "sameNet": c["sameNet"],
        "otherNet": c["otherNet"],
    }
    if limit and scan["hits"]:
        rows = [vip.item_row(rows[0]) for rows in vip.by_via(scan["hits"]).values()]
        out["first"] = rows[: max(0, int(limit))]
    return out


def track_per_layer(board: Any, nets: Optional[Iterable[str]] = None) -> Dict[str, Any]:
    """Track length per copper layer (mm), total track and via count."""
    wanted = _wanted(nets)
    by_layer: Dict[str, float] = {}
    vias = 0
    for t in board.GetTracks():
        try:
            if wanted is not None and t.GetNetname() not in wanted:
                continue
            if t.GetClass() == "PCB_VIA":
                vias += 1
                continue
            layer = board.GetLayerName(t.GetLayer())
            by_layer[layer] = by_layer.get(layer, 0.0) + t.GetLength() / cg.NM
        except Exception:
            continue
    return {
        "byLayer": {k: _r(v) for k, v in sorted(by_layer.items(), key=lambda kv: -kv[1])},
        "trackMm": _r(sum(by_layer.values())),
        "vias": vias,
    }


def real_opens(
    violations: Sequence[Dict[str, Any]],
    board: Any = None,
    board_path: Optional[str] = None,
    limit: int = 5,
) -> Dict[str, Any]:
    """KiCad's unconnected items minus the cross-board ones (``utils.board_outlines``)."""
    from utils.board_outlines import split_cross_board, violation_nets

    unconnected = [
        v
        for v in violations
        if v.get("type") == "unconnected_items" or v.get("category") == "unconnected_items"
    ]
    cross, real = split_cross_board(unconnected, board, board_path=board_path)
    by_net: Dict[str, int] = {}
    for v in real:
        for n in violation_nets(v) or ["?"]:
            by_net[n] = by_net.get(n, 0) + 1
    ordered = sorted(by_net.items(), key=lambda kv: (-kv[1], kv[0]))
    out: Dict[str, Any] = {
        "unconnected": len(unconnected),
        "crossesBoards": len(cross),
        "realOpens": len(real),
        "byNet": dict(ordered[: max(0, int(limit))] if limit else ordered),
    }
    if limit and len(ordered) > limit:
        out["netsOmitted"] = len(ordered) - limit
    apply_unconnected_cap(out, board)
    return out


#: kicad-cli lists at most this many unconnected items (MCP_ISSUES #104, TOKEN_AUDIT "DRC").
UNCONNECTED_REPORT_CAP = 499


def board_unconnected_count(board: Any) -> Optional[int]:
    """The board's own count of missing connections (ratsnest edges), or None."""
    if board is None:
        return None
    try:
        board.BuildConnectivity()
        return int(board.GetConnectivity().GetUnconnectedCount(False))
    except Exception:
        return None


def apply_unconnected_cap(out: Dict[str, Any], board: Any) -> Dict[str, Any]:
    """When the DRC report hit kicad-cli's 499-item cap, ``realOpens`` is a floor, not a
    count: take the board connectivity count instead and say ``capped: true`` (#104)."""
    if int(out.get("unconnected") or 0) < UNCONNECTED_REPORT_CAP:
        return out
    out["capped"] = True
    out["reportCap"] = UNCONNECTED_REPORT_CAP
    count = board_unconnected_count(board)
    if count is not None and count > int(out.get("realOpens") or 0):
        out["realOpensReport"] = out.get("realOpens")
        out["realOpens"] = count - int(out.get("crossesBoards") or 0)
        out["realOpensSource"] = "board connectivity (DRC report capped at 499)"
    else:
        out["realOpensSource"] = "DRC report (capped at 499: a floor, not a count)"
    return out


def errors_by_type(violations: Sequence[Dict[str, Any]]) -> Dict[str, int]:
    out: Dict[str, int] = {}
    for v in violations:
        if v.get("severity", "error") != "error":
            continue
        if v.get("type") == "unconnected_items" or v.get("category") == "unconnected_items":
            continue
        if v.get("category") == "schematic_parity":
            continue
        t = str(v.get("type", "unknown"))
        out[t] = out.get(t, 0) + 1
    return dict(sorted(out.items(), key=lambda kv: (-kv[1], kv[0])))


def audit(
    board: Any,
    nets: Optional[Iterable[str]] = None,
    violations: Optional[Sequence[Dict[str, Any]]] = None,
    detail: str = "summary",
    limit: int = 5,
    min_len: float = DEFAULT_MIN_LEN_MM,
    classes: Optional[Iterable[str]] = None,
    include_via_in_pad: bool = True,
    board_path: Optional[str] = None,
) -> Dict[str, Any]:
    """The combined post-route audit, compact.

    ``{underWidth: {mm, segments, nets, byNet: {net: mm}}, viaInPad: {count, drillInside, ...},
    trackPerLayer: {layer: mm}, trackMm, vias, realOpens?: {...}, drcErrors?: {type: n}}``.
    ``realOpens`` / ``drcErrors`` need ``violations`` (a DRC run). ``detail``: "summary" keeps
    the first ``limit`` nets and vias; "items" lists every net with its numbers; "full" adds the
    per-net rows of under_width.
    """
    detail = str(detail or "summary")
    limit = max(0, int(limit if limit is not None else 5))
    wanted = _wanted(nets)
    uw = under_width(board, wanted, min_len, classes)
    rows = uw["byNet"]
    if detail == "full":
        uw_out: Dict[str, Any] = dict(uw)
    else:
        items = list(rows.items()) if detail == "items" else list(rows.items())[:limit]
        uw_out = {k: uw[k] for k in ("mm", "segments", "nets") if k in uw}
        if items:
            uw_out["byNet"] = {n: r["underMm"] for n, r in items}
        if uw["neckMm"]:
            uw_out["neckMm"] = uw["neckMm"]
        if detail == "items":
            uw_out["powerClasses"] = uw["powerClasses"]
    out: Dict[str, Any] = {"underWidth": uw_out}
    if include_via_in_pad:
        try:
            out["viaInPad"] = via_in_pad(
                board, wanted, limit if detail == "summary" else max(limit, 50)
            )
        except Exception as exc:
            logger.debug(f"via-in-pad audit failed: {exc}")
            out["viaInPad"] = {"error": str(exc)}
    tl = track_per_layer(board, wanted)
    out["trackPerLayer"] = tl["byLayer"]
    out["trackMm"] = tl["trackMm"]
    out["vias"] = tl["vias"]
    if wanted is not None:
        out["nets"] = len(wanted)
    if violations is not None:
        out["realOpens"] = real_opens(
            violations, board, board_path, 0 if detail != "summary" else limit
        )
        out["drcErrors"] = errors_by_type(violations)
    return out


def notable(a: Dict[str, Any]) -> List[str]:
    """One short line per audit finding worth a look; empty when nothing is notable."""
    out: List[str] = []
    uw = a.get("underWidth") or {}
    if uw.get("mm"):
        nets = list((uw.get("byNet") or {}).keys())[:3]
        out.append(
            f"{uw['mm']} mm of power copper below class width ({uw.get('segments', 0)} segments"
            + (f": {', '.join(nets)}" if nets else "")
            + ")"
        )
    vip = a.get("viaInPad") or {}
    if vip.get("count"):
        out.append(f"{vip['count']} via(s) in SMD pads ({vip.get('drillInside', 0)} drill inside)")
    ro = a.get("realOpens") or {}
    if ro.get("crossesBoards"):
        out.append(f"{ro['crossesBoards']} unconnected item(s) cross board outlines (by design)")
    return out


# ---------------------------------------------------------------------------
# KiCad DRC on a saved copy of the in-memory board
# ---------------------------------------------------------------------------


def report_violations(report: Dict[str, Any]) -> List[Dict[str, Any]]:
    """A kicad-cli DRC JSON report flattened like run_drc's violations file
    (``{type, severity, category, message, items: [{description, uuid, pos}]}``)."""
    out: List[Dict[str, Any]] = []
    for category in ("violations", "unconnected_items", "schematic_parity"):
        for v in report.get(category, []) or []:
            out.append(
                {
                    "type": v.get("type", "unknown"),
                    "severity": v.get("severity", "error"),
                    "category": category,
                    "message": v.get("description", ""),
                    "items": [
                        {
                            "description": it.get("description", ""),
                            "uuid": it.get("uuid"),
                            "pos": it.get("pos"),
                        }
                        for it in (v.get("items") or [])
                    ],
                }
            )
    return out


def _board_path(board: Any) -> Optional[str]:
    try:
        path = board.GetFileName()
    except Exception:
        return None
    return str(path) if path else None


def drc_report_for_board(
    board: Any,
    board_path: Optional[str] = None,
    timeout: float = 600,
    refill: bool = True,
) -> Tuple[Optional[Dict[str, Any]], Dict[str, Any]]:
    """Run kicad-cli DRC (zones refilled) on a copy of the in-memory board.

    The board is written with ``SaveBoard(..., aSkipSettings=True)`` into a temp dir next to
    copies of the project's ``.kicad_pro`` / ``.kicad_dru`` / library tables (the staging
    ``autoroute`` uses), so the live board file is never touched and unsaved edits are checked.
    The child process is hidden (``utils.hidden_windows``) with stdin closed. Returns
    ``(report or None, {"zonesRefilled", "seconds", "error"?})``.
    """
    import time

    from commands.autoroute_pipeline import stage_project
    from commands.design_rules import DesignRuleCommands
    from utils.kicad_cli import resolve_kicad_cli

    t0 = time.time()
    info: Dict[str, Any] = {"zonesRefilled": False}
    path = board_path or _board_path(board)
    if not path:
        info["error"] = "the board has no file name (save it first)"
        return None, info
    cli = resolve_kicad_cli()
    if not cli:
        info["error"] = "kicad-cli not found"
        return None, info
    stage = tempfile.mkdtemp(prefix="kicad-mcp-audit-")
    try:
        staged = stage_project(board, path, stage)
        out_json = os.path.join(stage, "drc.json")
        cmd = [cli, "pcb", "drc", "--format", "json", "--output", out_json, "--units", "mm"]
        if refill and DesignRuleCommands._cli_supports_refill(cli):
            cmd.append("--refill-zones")
            info["zonesRefilled"] = True
        cmd.append(staged["staged"])
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=timeout,
            stdin=subprocess.DEVNULL,
            creationflags=windows_no_console_flags(),
        )
        if proc.returncode != 0 or not os.path.isfile(out_json):
            err = (proc.stderr or proc.stdout or "").strip().splitlines()[-3:]
            info["error"] = "kicad-cli DRC failed: " + " | ".join(err)
            return None, info
        with open(out_json, "r", encoding="utf-8") as fh:
            report = json.load(fh)
        return report, info
    except subprocess.TimeoutExpired:
        info["error"] = f"kicad-cli DRC timed out after {timeout:g} s"
        return None, info
    except Exception as exc:
        info["error"] = f"{type(exc).__name__}: {exc}"
        return None, info
    finally:
        info["seconds"] = round(time.time() - t0, 2)
        shutil.rmtree(stage, ignore_errors=True)
