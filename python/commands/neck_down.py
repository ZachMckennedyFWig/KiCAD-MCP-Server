"""Net-class neck-down: a narrower width and clearance next to fine-pitch pads (wishlist #6).

A PWR class at 0.4 mm (or SATA at 0.25 mm / 0.2 mm clearance) cannot land on 0.4-0.5 mm pitch
pins: Freerouting skips those nets silently and the A* router reports "boxed in". A neck-down lets
the class narrow to ``width`` with ``clearance`` within ``withinMm`` of a pad. It is stored in two
places:

* ``<project>.kicad_mcp.json`` under ``neckDown`` (``utils.mcp_project_settings``), read by the
  routers: ``{"<class>": {"width", "clearance", "withinMm", "footprints"?}}`` in mm.
* a custom rule in the project's ``.kicad_dru`` so KiCad's DRC accepts the necked copper::

    (rule "mcp_neckdown_PWR"
      (condition "A.hasNetclass('PWR') && (A.Type == 'Track' || A.Type == 'Arc')
                  && A.intersectsCourtyard('*')")
      (constraint track_width (min 0.15mm))
      (constraint clearance (min 0.15mm)))

  KiCad's rule language has no "distance to a pad" predicate, so the rule scopes the relaxation
  to tracks/arcs of the class that intersect a footprint courtyard (the escape region of the
  fine-pitch parts, ``footprints`` narrows it to given references, e.g. ``['U101', 'U2*']``). Only
  tracks are relaxed, never the class's pads, vias or zones. Netclass track widths are not a DRC
  minimum in KiCad (only the board minimum is), so the track_width constraint documents the
  narrowest accepted neck; the clearance constraint is what lets DRC pass. KiCad's board-level
  minimums (Board Setup > Constraints) still apply: a neck below them is reported as a warning.
"""

from __future__ import annotations

import logging
from typing import Any, Dict, List, Optional

from utils import mcp_project_settings

logger = logging.getLogger("kicad_interface")

RULE_PREFIX = "mcp_neckdown_"


def rule_name(net_class: str) -> str:
    safe = "".join(ch if ch.isalnum() or ch in "_-+" else "_" for ch in net_class)
    return f"{RULE_PREFIX}{safe}"


def _mm(value: float) -> str:
    return f"{float(value):.4f}".rstrip("0").rstrip(".") + "mm"


def build_rule(
    net_class: str,
    width: float,
    clearance: Optional[float] = None,
    footprints: Optional[List[str]] = None,
) -> str:
    """The ``.kicad_dru`` rule text for one class (see the module docstring)."""
    cls = net_class.replace("\\", "\\\\").replace("'", "\\'")
    refs = [str(r).replace("'", "") for r in (footprints or []) if str(r).strip()] or ["*"]
    courtyard = " || ".join(f"A.intersectsCourtyard('{r}')" for r in refs)
    if len(refs) > 1:
        courtyard = f"({courtyard})"
    condition = f"A.hasNetclass('{cls}') && (A.Type == 'Track' || A.Type == 'Arc') && {courtyard}"
    condition = condition.replace('"', '\\"')
    lines = [
        f'(rule "{rule_name(net_class)}"',
        f'  (condition "{condition}")',
        f"  (constraint track_width (min {_mm(width)}))",
    ]
    if clearance is not None:
        lines.append(f"  (constraint clearance (min {_mm(clearance)}))")
    lines[-1] += ")"
    return "\n".join(lines)


def _board_file(board: Any, params: Dict[str, Any]) -> Optional[str]:
    path = params.get("boardPath")
    if not path and board is not None:
        try:
            path = board.GetFileName()
        except Exception:
            path = None
    return path or None


def _class_values(board_file: str, net_class: str) -> Dict[str, Any]:
    """The class's track_width / clearance from the project file (mm), or {}."""
    import json
    from pathlib import Path

    pro = Path(board_file).with_suffix(".kicad_pro")
    try:
        data = json.loads(pro.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    for cls in (data.get("net_settings") or {}).get("classes") or []:
        if isinstance(cls, dict) and cls.get("name") == net_class:
            return cls
    return {}


def _board_minimums(board: Any) -> Dict[str, float]:
    try:
        ds = board.GetDesignSettings()
        return {
            "track": int(ds.m_TrackMinWidth) / 1e6,
            "clearance": int(ds.m_MinClearance) / 1e6,
        }
    except Exception:
        return {}


def apply_neck_down(board: Any, params: Dict[str, Any]) -> Dict[str, Any]:
    """Store a class's neck-down and write its DRC rule. See ``set_neck_down``."""
    from commands.drc_rules import DrcRuleCommands

    net_class = params.get("netClass") or params.get("name")
    if not net_class:
        return {"success": False, "message": "netClass is required"}
    board_file = _board_file(board, params)
    if not board_file:
        return {"success": False, "message": "No board is loaded (or pass boardPath)"}
    drc = DrcRuleCommands(board)
    rule_params = {"boardPath": board_file}
    if params.get("projectPath"):
        rule_params["projectPath"] = params["projectPath"]
    name = rule_name(str(net_class))
    settings = mcp_project_settings.neck_down(board_file)

    if params.get("remove"):
        existed = settings.pop(str(net_class), None)
        mcp_project_settings.update(board_file, "neckDown", settings)
        removed = drc.remove_drc_rule({**rule_params, "names": [name]})
        return {
            "success": True,
            "message": f"Removed the neck-down of {net_class}"
            + ("" if existed or removed.get("success") else " (none was set)"),
            "ruleRemoved": bool(removed.get("success")),
        }

    try:
        width = float(params["width"])
    except (KeyError, TypeError, ValueError):
        return {"success": False, "message": "width (mm) is required"}
    clearance = params.get("clearance")
    clearance = None if clearance is None else float(clearance)
    within = float(params.get("withinMm", 1.0) or 1.0)
    if width <= 0 or (clearance is not None and clearance < 0) or within <= 0:
        return {"success": False, "message": "width and withinMm must be > 0, clearance >= 0"}
    footprints = [str(r) for r in (params.get("footprints") or []) if str(r).strip()]

    warnings: List[str] = []
    values = params.get("classValues") or _class_values(board_file, str(net_class))
    if not values:
        warnings.append(f"net class '{net_class}' is not defined in the project file")
    cls_width, cls_clear = values.get("track_width"), values.get("clearance")
    if isinstance(cls_width, (int, float)) and width >= cls_width:
        warnings.append(
            f"neck width {width} mm is not narrower than the class width {cls_width} mm"
        )
    if isinstance(cls_clear, (int, float)) and clearance is not None and clearance > cls_clear:
        warnings.append(
            f"neck clearance {clearance} mm is larger than the class clearance {cls_clear} mm"
        )
    mins = _board_minimums(board) if board is not None else {}
    if mins.get("track") and width < mins["track"] - 1e-9:
        warnings.append(
            f"neck width {width} mm is below the board minimum track width {mins['track']} mm, "
            "which custom rules cannot override (set_board_rules minTrackWidth)"
        )
    if mins.get("clearance") and clearance is not None and clearance < mins["clearance"] - 1e-9:
        warnings.append(
            f"neck clearance {clearance} mm is below the board minimum clearance "
            f"{mins['clearance']} mm (set_board_rules minClearance)"
        )

    entry: Dict[str, Any] = {"width": width, "withinMm": within}
    if clearance is not None:
        entry["clearance"] = clearance
    if footprints:
        entry["footprints"] = footprints
    text = build_rule(str(net_class), width, clearance, footprints)
    dry_run = bool(params.get("dryRun", False))
    added = drc.add_drc_rule(
        {
            **rule_params,
            "ruleText": text,
            "replace": True,
            "measure": bool(params.get("verifyRule", False)),
            "dryRun": dry_run,
        }
    )
    if not added.get("success"):
        detail = added.get("errorDetails") or added.get("message")
        return {
            "success": False,
            "message": f"The DRC rule was not written: {added.get('message')}",
            "errorDetails": detail,
            "rule": text,
        }
    settings_file = None
    if not dry_run:
        settings[str(net_class)] = entry
        settings_file = mcp_project_settings.update(board_file, "neckDown", settings)
    result: Dict[str, Any] = {
        "success": True,
        "dryRun": dry_run,
        "message": (
            f"{'Would set' if dry_run else 'Set'} neck-down for {net_class}: {width} mm"
            + (f" / clearance {clearance} mm" if clearance is not None else "")
            + f" within {within} mm of pads; DRC rule {name}"
        ),
        "settings": entry,
        "settingsFile": settings_file,
        "rule": text,
        "druFile": added.get("druFile"),
        "kicadAccepted": added.get("kicadAccepted"),
    }
    if added.get("drc"):
        result["drc"] = {
            k: added["drc"].get(k) for k in ("before", "after", "newCount", "resolvedCount")
        }
    if warnings:
        result["warnings"] = warnings
    return result


class NeckDownCommands:
    def __init__(self, board_provider):
        self._board = board_provider

    def set_neck_down(self, params: Dict[str, Any]) -> Dict[str, Any]:
        try:
            board = self._board()
            return apply_neck_down(board, params)
        except Exception as exc:
            logger.exception("set_neck_down failed")
            return {"success": False, "message": f"set_neck_down failed: {exc}"}
