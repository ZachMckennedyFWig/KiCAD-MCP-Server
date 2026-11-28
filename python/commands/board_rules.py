"""Board setup tools: set_board_rules, copy_stackup_from and project_file_history.

* ``set_board_rules`` edits the project's board constraints (``board.design_settings.rules`` in
  ``.kicad_pro``: min hole, min via, annular ring, clearances, copper-to-edge, ...), which
  ``set_design_rules`` does not cover, and mirrors them into the loaded board so the next save
  keeps them.
* ``copy_stackup_from`` copies a proven ``(stackup ...)`` (and the board thickness) from another
  ``.kicad_pcb`` with the same copper layer count.
* ``project_file_history`` lists, diffs and restores the ``.kicad_pro`` snapshots that the project
  file guard (``utils.project_file_guard``) keeps in ``.mcp-backups/``.
"""

from __future__ import annotations

import json
import logging
import re
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from utils.project_file_guard import _SEP, list_backups, summarize_diff, write_backup
from utils.project_settings_guard import write_project_json_atomic
from utils.summarize import resolve_limit

logger = logging.getLogger("kicad_interface")

# .kicad_pro rules key -> (BOARD_DESIGN_SETTINGS member, kind)
_MEMBER_BY_KEY: Dict[str, Tuple[str, str]] = {
    "min_clearance": ("m_MinClearance", "mm"),
    "min_track_width": ("m_TrackMinWidth", "mm"),
    "min_connection": ("m_MinConn", "mm"),
    "min_via_annular_width": ("m_ViasMinAnnularWidth", "mm"),
    "min_via_diameter": ("m_ViasMinSize", "mm"),
    "min_through_hole_diameter": ("m_MinThroughDrill", "mm"),
    "min_hole_clearance": ("m_HoleClearance", "mm"),
    "min_hole_to_hole": ("m_HoleToHoleMin", "mm"),
    "min_copper_edge_clearance": ("m_CopperEdgeClearance", "mm"),
    "min_microvia_diameter": ("m_MicroViasMinSize", "mm"),
    "min_microvia_drill": ("m_MicroViasMinDrill", "mm"),
    "min_silk_clearance": ("m_SilkClearance", "mm"),
    "min_text_height": ("m_MinSilkTextHeight", "mm"),
    "min_text_thickness": ("m_MinSilkTextThickness", "mm"),
    "solder_mask_to_copper_clearance": ("m_SolderMaskToCopperClearance", "mm"),
    "min_groove_width": ("m_MinGrooveWidth", "mm"),
    "min_resolved_spokes": ("m_MinResolvedSpokes", "int"),
}
_PASSIVE_PARAMS = ("projectPath", "boardPath", "dryRun", "detail", "limit")


def requested_rules(params: Dict[str, Any]) -> Tuple[Dict[str, Any], List[str], Optional[str]]:
    """(rules key -> value, unknown parameter names, error) from set_board_rules params."""
    names = {
        "minClearance": "min_clearance",
        "minTrackWidth": "min_track_width",
        "minConnection": "min_connection",
        "minViaAnnulus": "min_via_annular_width",
        "minAnnularRing": "min_via_annular_width",
        "minVia": "min_via_diameter",
        "minViaDiameter": "min_via_diameter",
        "minHole": "min_through_hole_diameter",
        "minThroughHole": "min_through_hole_diameter",
        "minHoleDiameter": "min_through_hole_diameter",
        "minHoleClearance": "min_hole_clearance",
        "minHoleToHole": "min_hole_to_hole",
        "copperToEdge": "min_copper_edge_clearance",
        "copperToEdgeClearance": "min_copper_edge_clearance",
        "minMicroVia": "min_microvia_diameter",
        "minMicroViaDrill": "min_microvia_drill",
        "minSilkClearance": "min_silk_clearance",
        "minTextHeight": "min_text_height",
        "minTextThickness": "min_text_thickness",
        "solderMaskToCopper": "solder_mask_to_copper_clearance",
        "minGrooveWidth": "min_groove_width",
        "minResolvedSpokes": "min_resolved_spokes",
    }
    wanted: Dict[str, Any] = {}
    unknown: List[str] = []
    for name, value in params.items():
        if name in _PASSIVE_PARAMS:
            continue
        key = names.get(name)
        if key is None:
            unknown.append(name)
            continue
        if value is None:
            continue
        kind = _MEMBER_BY_KEY[key][1]
        try:
            num = int(value) if kind == "int" else float(value)
        except (TypeError, ValueError):
            return {}, [], f"{name} must be a number"
        if num < 0:
            return {}, [], f"{name} must be >= 0"
        wanted[key] = num
    return wanted, unknown, None


def apply_rules_to_board(board: Any, rules: Dict[str, Any]) -> List[str]:
    """Set ``.kicad_pro``-style rules (mm) on a board's design settings. Returns keys set."""
    ds = board.GetDesignSettings()
    done = []
    for key, value in rules.items():
        if key not in _MEMBER_BY_KEY or not isinstance(value, (int, float)):
            continue
        member, kind = _MEMBER_BY_KEY[key]
        if not hasattr(ds, member):
            continue
        setattr(ds, member, int(value) if kind == "int" else int(round(float(value) * 1e6)))
        done.append(key)
    return done


def _resolve_pro(iface: Any, params: Dict[str, Any]) -> Optional[Path]:
    proj = params.get("projectPath")
    if proj:
        p = Path(proj)
        if p.is_dir():
            pros = sorted(p.glob("*.kicad_pro"))
            return pros[0] if len(pros) == 1 else None
        return p.with_suffix(".kicad_pro")
    board_path = params.get("boardPath")
    if not board_path and getattr(iface, "board", None) is not None:
        try:
            board_path = iface.board.GetFileName()
        except Exception:
            board_path = None
    return Path(board_path).with_suffix(".kicad_pro") if board_path else None


def _loaded_board_of(iface: Any, pro: Path) -> Any:
    board = getattr(iface, "board", None)
    if board is None:
        return None
    try:
        name = board.GetFileName()
    except Exception:
        return None
    if name and Path(name).with_suffix(".kicad_pro").resolve() == pro.resolve():
        return board
    return None


# --------------------------------------------------------------------------- stackup text


def _span(text: str, head: str, start: int = 0) -> Optional[Tuple[int, int]]:
    from commands.stackup import _find_list

    return _find_list(text, head, start)


def _setup_stackup(text: str) -> Tuple[Optional[Tuple[int, int]], Optional[Tuple[int, int]]]:
    """(setup span, stackup span) of a board file; inclusive spans in ``text``."""
    setup = _span(text, "setup")
    if setup is None:
        return None, None
    block = text[setup[0] : setup[1] + 1]
    inner = _span(block, "stackup")
    if inner is None:
        return setup, None
    return setup, (setup[0] + inner[0], setup[0] + inner[1])


def _stackup_copper(stackup: str) -> List[str]:
    return re.findall(r'\(layer\s+"([^"]+)"\s*\(type\s+"copper"\)', stackup)


def _board_copper(text: str) -> List[str]:
    layers = _span(text, "layers")
    if layers is None:
        return []
    block = text[layers[0] : layers[1] + 1]
    return re.findall(r'\(\d+\s+"([^"]+\.Cu)"\s+(?:signal|power|mixed|jumper)', block)


def _thickness(text: str) -> Optional[str]:
    general = _span(text, "general")
    if general is None:
        return None
    m = re.search(r"\(thickness\s+([\d.]+)\)", text[general[0] : general[1] + 1])
    return m.group(1) if m else None


class BoardSetupCommands:
    def __init__(self, iface: Any):
        self.iface = iface

    # ----------------------------------------------------------------- set_board_rules
    def set_board_rules(self, params: Dict[str, Any]) -> Dict[str, Any]:
        try:
            return self._set_board_rules(params)
        except Exception as exc:
            logger.exception("set_board_rules failed")
            return {"success": False, "message": f"set_board_rules failed: {exc}"}

    def _set_board_rules(self, params: Dict[str, Any]) -> Dict[str, Any]:
        pro = _resolve_pro(self.iface, params)
        if pro is None or not pro.is_file():
            return {
                "success": False,
                "message": "No project file: open a board or pass projectPath/boardPath",
            }
        wanted, unknown, error = requested_rules(params)
        if error:
            return {"success": False, "message": error}
        if unknown:
            return {
                "success": False,
                "message": f"unknown rule(s): {', '.join(unknown)}",
                "errorDetails": "known: minClearance, minTrackWidth, minConnection, minVia, "
                "minViaAnnulus, minHole, minHoleClearance, minHoleToHole, copperToEdge, "
                "minMicroVia, minMicroViaDrill, minSilkClearance, minTextHeight, "
                "minTextThickness, solderMaskToCopper, minGrooveWidth, minResolvedSpokes",
            }
        if not wanted:
            return {"success": False, "message": "pass at least one rule, e.g. minHole: 0.2"}

        data = json.loads(pro.read_text(encoding="utf-8"))
        rules = (
            data.setdefault("board", {}).setdefault("design_settings", {}).setdefault("rules", {})
        )
        changed = {k: [rules.get(k), v] for k, v in wanted.items() if rules.get(k) != v}
        merged = {**rules, **wanted}
        warnings = []
        via, hole = merged.get("min_via_diameter"), merged.get("min_through_hole_diameter")
        ring = merged.get("min_via_annular_width")
        if (
            isinstance(via, (int, float))
            and isinstance(hole, (int, float))
            and isinstance(ring, (int, float))
            and via < hole + 2 * ring
        ):
            warnings.append(
                f"min via {via} mm < min hole {hole} mm + 2 x annular ring {ring} mm: "
                "the smallest legal via is set by hole + ring, not by min via"
            )
        dry_run = bool(params.get("dryRun", False))
        memory = None
        if not dry_run and changed:
            rules.update(wanted)
            write_project_json_atomic(str(pro), data)
            board = _loaded_board_of(self.iface, pro)
            if board is not None:
                memory = apply_rules_to_board(board, wanted)
        result: Dict[str, Any] = {
            "success": True,
            "dryRun": dry_run,
            "message": (
                f"{'Would change' if dry_run else 'Changed'} {len(changed)} board rule(s)"
                + (f": {', '.join(changed)}" if changed else " (already set)")
            ),
            "changed": changed,
            "projectFile": str(pro),
        }
        if memory is not None:
            result["appliedToLoadedBoard"] = True
        if str(params.get("detail", "")).lower() == "full":
            result["rules"] = merged
        if warnings:
            result["warnings"] = warnings
        return result

    # ----------------------------------------------------------------- copy_stackup_from
    def copy_stackup_from(self, params: Dict[str, Any]) -> Dict[str, Any]:
        try:
            return self._copy_stackup(params)
        except Exception as exc:
            logger.exception("copy_stackup_from failed")
            return {"success": False, "message": f"copy_stackup_from failed: {exc}"}

    def _copy_stackup(self, params: Dict[str, Any]) -> Dict[str, Any]:
        source = params.get("board") or params.get("sourceBoard")
        if not source or not Path(source).is_file():
            return {"success": False, "message": f"source board not found: {source}"}
        loaded = getattr(self.iface, "board", None)
        loaded_path = None
        if loaded is not None:
            try:
                loaded_path = loaded.GetFileName() or None
            except Exception:
                loaded_path = None
        target = params.get("targetBoardPath") or loaded_path
        if not target or not Path(target).is_file():
            return {
                "success": False,
                "message": "No target board: open one or pass targetBoardPath",
            }
        if Path(target).resolve() == Path(source).resolve():
            return {"success": False, "message": "source and target are the same board"}

        src = Path(source).read_text(encoding="utf-8")
        dst = Path(target).read_text(encoding="utf-8")
        _, src_stack = _setup_stackup(src)
        if src_stack is None:
            return {"success": False, "message": f"{Path(source).name} has no (stackup) section"}
        stack_text = src[src_stack[0] : src_stack[1] + 1]
        src_cu = _stackup_copper(stack_text)
        dst_cu = _board_copper(dst)
        if len(src_cu) != len(dst_cu):
            return {
                "success": False,
                "message": (
                    f"copper layer count differs: source stackup has {len(src_cu)} "
                    f"({', '.join(src_cu)}), target board has {len(dst_cu)} ({', '.join(dst_cu)})"
                ),
            }
        if sorted(src_cu) != sorted(dst_cu):
            return {
                "success": False,
                "message": f"copper layer names differ: {src_cu} vs {dst_cu}",
            }
        setup, dst_stack = _setup_stackup(dst)
        if setup is None:
            return {"success": False, "message": f"{Path(target).name} has no (setup) section"}
        # The block is copied verbatim (KiCad re-indents on its next save).
        if dst_stack is not None:
            new = dst[: dst_stack[0]] + stack_text.strip() + dst[dst_stack[1] + 1 :]
        else:
            insert_at = setup[0] + len("(setup")
            new = dst[:insert_at] + "\n\t\t" + stack_text.strip() + dst[insert_at:]
        thickness = _thickness(src) if params.get("includeThickness", True) else None
        old_thickness = _thickness(new)
        if thickness and old_thickness and thickness != old_thickness:
            general = _span(new, "general")
            block = new[general[0] : general[1] + 1]
            block2 = re.sub(r"\(thickness\s+[\d.]+\)", f"(thickness {thickness})", block, count=1)
            new = new[: general[0]] + block2 + new[general[1] + 1 :]

        result: Dict[str, Any] = {
            "success": True,
            "dryRun": bool(params.get("dryRun", False)),
            "message": (
                f"{'Would copy' if params.get('dryRun') else 'Copied'} the {len(src_cu)}-layer "
                f"stackup of {Path(source).name} to {Path(target).name}"
                + (
                    f"; board thickness {old_thickness} -> {thickness} mm"
                    if thickness and old_thickness and thickness != old_thickness
                    else ""
                )
            ),
            "copperLayers": src_cu,
            "stackupRows": len(re.findall(r'\(layer\s+"', stack_text)),
            "replacedExisting": dst_stack is not None,
        }
        if params.get("dryRun") or new == dst:
            if new == dst:
                result["message"] = "The target already has this stackup"
            return result

        is_loaded = loaded_path and Path(loaded_path).resolve() == Path(target).resolve()
        from commands.stackup import StackupCommands

        writer = StackupCommands(loaded, self.iface if is_loaded else None)
        if is_loaded:
            refused = writer._refuse_direct_write()
            if refused is not None:
                return refused
        writer._backup_board(Path(target))
        writer._write_board(Path(target), new)
        if is_loaded:
            result["_boardFileWritten"] = {"mode": "disk", "path": str(target)}
        return result

    # ----------------------------------------------------------------- history
    def project_file_history(self, params: Dict[str, Any]) -> Dict[str, Any]:
        try:
            return self._history(params)
        except Exception as exc:
            logger.exception("project_file_history failed")
            return {"success": False, "message": f"project_file_history failed: {exc}"}

    def _history(self, params: Dict[str, Any]) -> Dict[str, Any]:
        pro = _resolve_pro(self.iface, params)
        if pro is None or not pro.is_file():
            return {
                "success": False,
                "message": "No project file: pass projectPath or open a board",
            }
        action = str(params.get("action") or "list").lower()
        snaps = list_backups(str(pro))
        current = json.loads(pro.read_text(encoding="utf-8"))

        def info(i: int, p: Path) -> Dict[str, Any]:
            name = p.name[len(pro.name) + 1 :]
            stamp, _, label = name.partition(_SEP)
            entry: Dict[str, Any] = {"id": i, "snapshot": p.name, "command": label or None}
            try:
                entry["time"] = datetime.strptime(stamp[:19], "%Y%m%d-%H%M%S-%f").isoformat(
                    timespec="seconds"
                )
            except ValueError:
                entry["time"] = stamp
            try:
                data = json.loads(p.read_text(encoding="utf-8"))
                classes = (data.get("net_settings") or {}).get("classes") or []
                entry["netClasses"] = len(classes)
                entry["sizeBytes"] = p.stat().st_size
            except (OSError, ValueError):
                entry["unreadable"] = True
            return entry

        def pick() -> Optional[Path]:
            ref = params.get("snapshot", params.get("id"))
            if ref is None:
                return snaps[0] if snaps else None
            if isinstance(ref, int) or (isinstance(ref, str) and ref.isdigit()):
                idx = int(ref)
                return snaps[idx] if 0 <= idx < len(snaps) else None
            return next((p for p in snaps if p.name == ref or p.name.endswith(str(ref))), None)

        if action == "list":
            limit = resolve_limit(params)
            shown = snaps if limit is None else snaps[:limit]
            classes = (current.get("net_settings") or {}).get("classes") or []
            return {
                "success": True,
                "projectFile": str(pro),
                "currentNetClasses": len(classes),
                "snapshotCount": len(snaps),
                "snapshots": [info(i, p) for i, p in enumerate(shown)],
                "message": f"{len(snaps)} snapshot(s) of {pro.name} in .mcp-backups/",
            }
        snap = pick()
        if snap is None:
            return {"success": False, "message": "snapshot not found (see action='list')"}
        data = json.loads(snap.read_text(encoding="utf-8"))
        if action == "diff":
            return {
                "success": True,
                "snapshot": snap.name,
                "differences": summarize_diff(data, current),
                "message": f"Differences from {snap.name} to the current {pro.name}",
            }
        if action != "restore":
            return {"success": False, "message": "action must be list, diff or restore"}
        if params.get("dryRun"):
            return {
                "success": True,
                "dryRun": True,
                "snapshot": snap.name,
                "differences": summarize_diff(current, data),
                "message": f"Would restore {snap.name}",
            }
        backup = write_backup(str(pro), pro.read_bytes(), "before-restore")
        write_project_json_atomic(str(pro), data)
        memory = []
        board = _loaded_board_of(self.iface, pro)
        if board is not None:
            try:
                rules = ((data.get("board") or {}).get("design_settings") or {}).get("rules")
                if isinstance(rules, dict):
                    apply_rules_to_board(board, rules)
                    memory.append("rules")
                from utils.project_netclasses import (
                    apply_net_classes_to_board,
                    load_project_net_classes,
                )

                settings = load_project_net_classes(str(pro))
                if settings:
                    apply_net_classes_to_board(board, settings)
                    memory.append("net classes")
            except Exception as exc:
                logger.warning("restored file, but not in memory: %s", exc)
        return {
            "success": True,
            "snapshot": snap.name,
            "backupOfReplaced": backup,
            "appliedToLoadedBoard": memory or None,
            "message": f"Restored {pro.name} from {snap.name}",
        }


def board_setup_routes(iface: Any) -> Dict[str, Any]:
    from commands.neck_down import NeckDownCommands

    cmds = BoardSetupCommands(iface)
    neck = NeckDownCommands(lambda: iface.board)
    return {
        "set_board_rules": cmds.set_board_rules,
        "copy_stackup_from": cmds.copy_stackup_from,
        "project_file_history": cmds.project_file_history,
        "set_neck_down": neck.set_neck_down,
    }
