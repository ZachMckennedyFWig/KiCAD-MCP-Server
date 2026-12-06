"""Which design rules a board is checked and routed with (MCP_ISSUES #86, TOKEN_AUDIT T8).

A board opened outside its project folder (``build/states/R3.kicad_pcb``) has no
``.kicad_pro`` / ``.kicad_dru`` of its own; KiCad then creates a default project next to it and
every later save, DRC and routing job runs on KiCad's default rules (min track 0.2, min via 0.5,
no net classes). On BC_Player v3 a 68-minute complete_opens job judged every window against
~1000 phantom DRC errors that way, and no reply said which rules were active.

Public API (stable; other modules build on it)::

    rule_fingerprint(board_path, board=None) -> dict
        {"boardPath", "project": ".kicad_pro path or None", "dru": path or None,
         "minTrackMm", "minViaMm", "minDrillMm", "minClearanceMm", "netclasses",
         "druRules", "druHash", "source": "project" | "board" | "kicad-defaults"}
    fingerprint_line(fp) -> str      one line: board, min track/via/clearance, classes, dru hash
    board_rules_line(board) -> str   fingerprint_line(rule_fingerprint(<board file>, board))
    open_board_report(new_path, previous_path=None, board=None) -> dict
        {"rules": fp, "rulesLine": str, "warnings": [...]}   (empty warnings when all is well)
    project_files_missing(board_path) -> bool    no .kicad_pro next to the board (check BEFORE
                                                LoadBoard: KiCad creates a default one)

Long jobs log :func:`board_rules_line` as their first line (``install_job_start_note`` hooks
``utils.jobs``), so a job that runs on the wrong rules says so at once.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
from typing import Any, Callable, Dict, List, Optional

logger = logging.getLogger("kicad_interface")

# KiCad 10's defaults for a project without rules (what a fresh .kicad_pro carries).
KICAD_DEFAULTS = {"minTrackMm": 0.2, "minViaMm": 0.5, "minClearanceMm": 0.0}

_RULE_HEAD = re.compile(r"\(rule\s")


def _num(value: Any) -> Optional[float]:
    try:
        return round(float(value), 4)
    except (TypeError, ValueError):
        return None


def _sibling(board_path: str, suffix: str) -> str:
    return os.path.splitext(board_path)[0] + suffix


def project_files_missing(board_path: Optional[str]) -> bool:
    """True when the board has no ``.kicad_pro`` next to it (KiCad will run it on defaults)."""
    if not board_path:
        return False
    return not os.path.isfile(_sibling(str(board_path), ".kicad_pro"))


def _file_hash(path: Optional[str]) -> Optional[str]:
    if not path or not os.path.isfile(path):
        return None
    try:
        with open(path, "rb") as fh:
            data = fh.read().replace(b"\r\n", b"\n")
    except OSError:
        return None
    return hashlib.sha1(data).hexdigest()[:8]


def _project_rules(pro_path: str) -> Dict[str, Any]:
    try:
        with open(pro_path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return {}
    rules = ((data.get("board") or {}).get("design_settings") or {}).get("rules") or {}
    net = data.get("net_settings") or {}
    classes = net.get("classes") or []
    out: Dict[str, Any] = {
        "minTrackMm": _num(rules.get("min_track_width")),
        "minViaMm": _num(rules.get("min_via_diameter")),
        "minDrillMm": _num(rules.get("min_through_hole_diameter")),
        "minClearanceMm": _num(rules.get("min_clearance")),
        "netclasses": len(classes) if isinstance(classes, list) else None,
        "netclassPatterns": len(net.get("netclass_patterns") or []),
    }
    return out


def _board_rules(board: Any) -> Dict[str, Any]:
    """The rules the in-memory board carries (what pcbnew loaded with it)."""
    out: Dict[str, Any] = {}
    try:
        ds = board.GetDesignSettings()
    except Exception:
        return out
    for key, attr in (
        ("minTrackMm", "m_TrackMinWidth"),
        ("minViaMm", "m_ViasMinSize"),
        ("minDrillMm", "m_MinThroughDrill"),
        ("minClearanceMm", "m_MinClearance"),
    ):
        try:
            out[key] = round(float(getattr(ds, attr)) / 1e6, 4)
        except Exception:
            pass
    try:
        out["netclasses"] = len(ds.m_NetSettings.GetNetclasses()) + 1  # + Default
    except Exception:
        pass
    return out


def rule_fingerprint(board_path: Optional[str], board: Any = None) -> Dict[str, Any]:
    """Board path and the rules it runs with (see module docstring)."""
    path = str(board_path) if board_path else None
    if not path and board is not None:
        try:
            path = board.GetFileName() or None
        except Exception:
            path = None
    fp: Dict[str, Any] = {"boardPath": path, "project": None, "dru": None}
    pro = _sibling(path, ".kicad_pro") if path else None
    dru = _sibling(path, ".kicad_dru") if path else None
    values: Dict[str, Any] = {}
    if pro and os.path.isfile(pro):
        fp["project"] = pro
        values = _project_rules(pro)
        fp["source"] = "project"
    elif board is not None:
        values = _board_rules(board)
        fp["source"] = "board"
    else:
        fp["source"] = "kicad-defaults"
        values = dict(KICAD_DEFAULTS)
    fp.update({k: v for k, v in values.items() if v is not None})
    if dru and os.path.isfile(dru):
        fp["dru"] = dru
        fp["druHash"] = _file_hash(dru)
        try:
            with open(dru, "r", encoding="utf-8") as fh:
                fp["druRules"] = len(_RULE_HEAD.findall(fh.read()))
        except OSError:
            fp["druRules"] = None
    else:
        fp["druRules"] = 0
        fp["druHash"] = None
    if fp.get("project"):
        fp["projectHash"] = _file_hash(fp["project"])
    return fp


def _fmt(value: Any) -> str:
    return "?" if value is None else f"{value:g}"


def fingerprint_line(fp: Dict[str, Any]) -> str:
    """``board X | rules: track>=0.1 via>=0.45 drill>=0.3 clr>=0.1, 7 classes, dru 3 rules
    #ab12cd34 (BC.kicad_pro)``."""
    board = os.path.basename(fp.get("boardPath") or "") or "?"
    dru = (
        f"dru {fp.get('druRules')} rules #{fp.get('druHash')}" if fp.get("dru") else "no .kicad_dru"
    )
    source = (
        os.path.basename(fp["project"])
        if fp.get("project")
        else ("NO .kicad_pro: KiCad default rules" if fp.get("source") != "board" else "board")
    )
    return (
        f"board {board} | rules: track>={_fmt(fp.get('minTrackMm'))} "
        f"via>={_fmt(fp.get('minViaMm'))} drill>={_fmt(fp.get('minDrillMm'))} "
        f"clr>={_fmt(fp.get('minClearanceMm'))}, {fp.get('netclasses', '?')} classes, {dru} "
        f"({source})"
    )


def board_rules_line(board: Any, board_path: Optional[str] = None) -> Optional[str]:
    """:func:`fingerprint_line` of a loaded board, or None without a board."""
    if board is None and not board_path:
        return None
    try:
        return fingerprint_line(rule_fingerprint(board_path, board))
    except Exception as exc:  # never fail the caller for a log line
        logger.debug(f"rule fingerprint failed: {exc}")
        return None


def _differences(a: Dict[str, Any], b: Dict[str, Any]) -> List[str]:
    out = []
    for key, label in (
        ("minTrackMm", "min track"),
        ("minViaMm", "min via"),
        ("minDrillMm", "min drill"),
        ("minClearanceMm", "min clearance"),
        ("netclasses", "net classes"),
        ("druRules", ".kicad_dru rules"),
    ):
        if a.get(key) != b.get(key):
            out.append(f"{label} {_fmt(b.get(key))} -> {_fmt(a.get(key))}")
    if a.get("druHash") != b.get("druHash") and a.get("druRules") == b.get("druRules"):
        out.append(".kicad_dru content differs")
    return out


def open_board_report(
    new_path: str,
    previous_path: Optional[str] = None,
    board: Any = None,
    had_project: Optional[bool] = None,
) -> Dict[str, Any]:
    """What open_board should tell the caller about the rules of the board it just opened.

    ``had_project``: whether a ``.kicad_pro`` existed next to ``new_path`` before the load
    (KiCad writes a default one when it did not). Warns loudly when the board runs on default
    rules, or when it sits outside the previous board's folder and its rules differ from that
    project's (a state copy opened directly: restore_state writes it over the project board
    instead).
    """
    fp = rule_fingerprint(new_path, board)
    warnings: List[str] = []
    line = fingerprint_line(fp)
    if had_project is False:
        fp["source"] = "kicad-defaults"
        warnings.append(
            f"RULES: {os.path.basename(new_path)} had no .kicad_pro next to it, so KiCad runs it on "
            "its DEFAULT rules (no net classes, no .kicad_dru): DRC, routing and saves now use "
            "them. To go back to a saved state of the project, use restore_state (writes the "
            "state over the project board) instead of opening the copy."
        )
    if previous_path and os.path.normcase(os.path.abspath(previous_path)) != os.path.normcase(
        os.path.abspath(new_path)
    ):
        prev_dir = os.path.dirname(os.path.abspath(previous_path))
        new_dir = os.path.dirname(os.path.abspath(new_path))
        if os.path.normcase(prev_dir) != os.path.normcase(new_dir):
            prev = rule_fingerprint(previous_path)
            if prev.get("project"):
                diff = _differences(fp, prev)
                if diff:
                    warnings.append(
                        f"RULES DIFFER from the project the session was on "
                        f"({os.path.basename(prev['project'])}): {', '.join(diff)}. Active: "
                        f"{line}"
                    )
    return {"rules": fp, "rulesLine": line, "warnings": warnings}


# --------------------------------------------------------------------------- #
# Long jobs: the first log line
# --------------------------------------------------------------------------- #


def install_job_start_note(iface: Any) -> None:
    """Make every worker job log the board path and rule fingerprint first (#86, T8)."""
    try:
        from utils.jobs import JOBS
    except Exception:  # pragma: no cover - jobs always import
        return

    def note(kind: str, params: Dict[str, Any]) -> Optional[str]:
        board = getattr(iface, "board", None)
        path = None
        for key in ("boardPath", "pcbPath"):
            if isinstance(params.get(key), str) and params[key]:
                path = params[key]
                break
        if path is None and board is not None:
            current = getattr(iface, "_current_board_path", None)
            try:
                path = current() if callable(current) else None
            except Exception:
                path = None
        return board_rules_line(board if path is None else board, path)

    setter: Optional[Callable[[Any], None]] = getattr(JOBS, "set_start_note", None)
    if callable(setter):
        setter(note)
