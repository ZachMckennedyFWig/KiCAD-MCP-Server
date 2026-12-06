"""One result shape for every check tool, and gates (MCP_ISSUES #78, TOKEN_AUDIT T3/T9).

Every check tool names its findings differently (``run_drc`` ``items``/``byType``,
``decap_coverage`` ``pins``, ``check_courtyard_overlaps`` ``overlaps``/``boundary_violations``,
``check_mechanical`` ``violations``, ...), so a program that chains gates has to know every
shape. This module maps each reply onto one envelope, without touching the tools::

    {"ok": bool, "errors": int, "warnings": int,
     "top": [{"ref": str|None, "text": str, "x": float|None, "y": float|None}, ...],
     "errorsByType"?: {type: n}, "opens"?: int, "opensCapped"?: bool}

``ok`` is ``errors == 0`` (and no real opens for DRC). Adapters are registered per tool name
(:data:`ADAPTERS`); a tool without one gets :func:`generic_envelope` (common count and list keys),
so a new check tool works at once and gets a precise adapter later. Code Mode attaches the
envelope to a check reply as ``result["check"]``; :func:`gate_line` renders one line per gate::

    PASS courtyard: 0 errors
    FAIL drc: 3 errors (clearance 2, shorting_items 1), 5 opens, 40 warnings; worst: clearance C12 @ (10.2, 33.1)

Public API (stable)::

    envelope(name, result, top=5) -> dict | None   (None: not a check reply / failed call)
    ADAPTERS: {tool name: adapter(result, top) -> dict}
    GATE_ALIASES: {"drc": "run_drc", "courtyard": "check_courtyard_overlaps", ...}
    resolve_gate(spec) -> (label, tool name, params)
    gate_line(label, env) -> str
"""

from __future__ import annotations

import json
import os
import re
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Tuple

#: kicad-cli stops listing unconnected items at this many (MCP_ISSUES #104).
UNCONNECTED_REPORT_CAP = 499

Envelope = Dict[str, Any]
Adapter = Callable[[Dict[str, Any], int], Envelope]

GATE_ALIASES: Dict[str, str] = {
    "drc": "run_drc",
    "erc": "run_erc",
    "courtyard": "check_courtyard_overlaps",
    "courtyards": "check_courtyard_overlaps",
    "placement": "check_placement_clearance",
    "clearance": "check_placement_clearance",
    "mechanical": "check_mechanical",
    "decap": "decap_coverage",
    "decaps": "decap_coverage",
    "decap_orientation": "check_decap_orientation",
    "route": "route_audit",
    "escapes": "audit_escapes",
    "current": "check_current",
    "vias": "via_in_pad",
    "connectivity": "assert_connectivity",
}

_REF = re.compile(r"\b(?:of|on)\s+([A-Z]{1,4}\d+[A-Z]?)\b|\b([A-Z]{1,4}\d+)\.(?:\w+)\b")
_NET = re.compile(r"\[([^\]]+)\]")


def _num(value: Any) -> Optional[float]:
    try:
        return round(float(value), 3)
    except (TypeError, ValueError):
        return None


def _int(value: Any, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _item(ref: Any, text: str, x: Any = None, y: Any = None) -> Dict[str, Any]:
    return {
        "ref": str(ref) if ref not in (None, "") else None,
        "text": " ".join(str(text).split())[:160],
        "x": _num(x),
        "y": _num(y),
    }


def _bbox_centre(bbox: Any) -> Tuple[Optional[float], Optional[float]]:
    """Centre of a box: {x1,y1,x2,y2} (courtyards), {min_x,..,max_y} (placement clearance),
    {minX,..} or [x1, y1, x2, y2]."""
    if isinstance(bbox, (list, tuple)) and len(bbox) >= 4:
        corners: List[Any] = list(bbox[:4])
    elif isinstance(bbox, dict):
        corners = [
            next((bbox[k] for k in keys if k in bbox), None)
            for keys in (
                ("x1", "min_x", "minX"),
                ("y1", "min_y", "minY"),
                ("x2", "max_x", "maxX"),
                ("y2", "max_y", "maxY"),
            )
        ]
    else:
        return None, None
    try:
        x1, y1, x2, y2 = (float(v) for v in corners)
    except (TypeError, ValueError):
        return None, None
    return round((x1 + x2) / 2, 3), round((y1 + y2) / 2, 3)


def _at(value: Any) -> Tuple[Optional[float], Optional[float]]:
    if isinstance(value, (list, tuple)) and len(value) >= 2:
        return value[0], value[1]
    if isinstance(value, dict):
        return value.get("x"), value.get("y")
    return None, None


def ref_of(descriptions: Iterable[str]) -> Optional[str]:
    """The first footprint reference named in DRC item descriptions ("Pad 2 [GND] of C411")."""
    for text in descriptions:
        m = _REF.search(str(text))
        if m:
            return m.group(1) or m.group(2)
    for text in descriptions:
        m = _NET.search(str(text))
        if m:
            return m.group(1)
    return None


def _finish(env: Envelope) -> Envelope:
    env.setdefault("warnings", 0)
    env["ok"] = env.get("errors", 0) == 0 and not env.get("opens")
    return env


# --------------------------------------------------------------------------- #
# DRC / ERC
# --------------------------------------------------------------------------- #


def _read_violations(path: Any) -> Optional[List[Dict[str, Any]]]:
    if not isinstance(path, str) or not os.path.isfile(path):
        return None
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return None
    found = data.get("violations") if isinstance(data, dict) else data
    return found if isinstance(found, list) else None


def _is_unconnected(v: Dict[str, Any]) -> bool:
    return v.get("type") == "unconnected_items" or v.get("category") == "unconnected_items"


def _violation_item(v: Dict[str, Any]) -> Dict[str, Any]:
    items = v.get("items") or []
    descs = [it.get("description", "") if isinstance(it, dict) else str(it) for it in items]
    x, y = _at(v.get("location"))
    if x is None:
        for it in items:
            if isinstance(it, dict) and isinstance(it.get("pos"), dict):
                x, y = _at(it["pos"])
                break
    text = f"{v.get('type', '?')}: " + ("; ".join(descs) if descs else str(v.get("message", "")))
    return _item(ref_of(descs), text, x, y)


def drc_envelope(result: Dict[str, Any], top: int = 5) -> Envelope:
    """Errors by type first (unconnected items counted as ``opens``), warnings as one number."""
    violations = _read_violations(result.get("violationsFile"))
    if violations is None:
        violations = [v for v in result.get("items") or [] if isinstance(v, dict)]
    by_type: Dict[str, int] = {}
    warnings = 0
    first: List[Dict[str, Any]] = []
    unconnected = 0
    for v in violations:
        if _is_unconnected(v):
            unconnected += 1
            continue
        severity = v.get("severity", "error")
        if severity == "error":
            t = str(v.get("type", "unknown"))
            by_type[t] = by_type.get(t, 0) + 1
            if len(first) < top:
                first.append(_violation_item(v))
        elif severity == "warning":
            warnings += 1
    counts = result.get("counts") or result.get("summary") or {}
    severities = counts.get("by_severity") or {}
    if not violations and severities:
        # No list to read: the counts alone (types unknown).
        warnings = _int(severities.get("warning"))
        by_type_counts = counts.get("by_type") or {}
        unconnected = _int(by_type_counts.get("unconnected_items"))
        errors = max(0, _int(severities.get("error")) - unconnected)
        if errors:
            by_type = {"error": errors}
    summary = result.get("summary") or {}
    opens = summary.get("realOpens")
    if opens is None:
        opens = (result.get("unconnected") or {}).get("realOpens")
    if opens is None:
        opens = unconnected
    env: Envelope = {
        "errors": sum(by_type.values()),
        "errorsByType": dict(sorted(by_type.items(), key=lambda kv: (-kv[1], kv[0]))),
        "warnings": warnings,
        "opens": _int(opens),
        "top": first,
    }
    if unconnected >= UNCONNECTED_REPORT_CAP or summary.get("unconnectedCapped"):
        env["opensCapped"] = True
        board_count = summary.get("boardUnconnected")
        if isinstance(board_count, int):
            env["opens"] = max(env["opens"], board_count - _int(summary.get("crossesBoards")))
    if len(first) < top:
        for v in violations:
            if _is_unconnected(v) and len(env["top"]) < top:
                env["top"].append(_violation_item(v))
    return _finish(env)


def erc_envelope(result: Dict[str, Any], top: int = 5) -> Envelope:
    counts = result.get("counts") or result.get("summary") or {}
    sev = counts.get("by_severity") or {}
    items = [v for v in result.get("items") or [] if isinstance(v, dict)]
    errors_first = sorted(items, key=lambda v: v.get("severity") != "error")
    by_type: Dict[str, int] = {}
    for v in items:
        if v.get("severity", "error") == "error":
            t = str(v.get("type", "unknown"))
            by_type[t] = by_type.get(t, 0) + 1
    env: Envelope = {
        "errors": _int(sev.get("error"), sum(by_type.values())),
        "warnings": _int(sev.get("warning")),
        "top": [_violation_item(v) for v in errors_first[:top]],
    }
    if by_type:
        env["errorsByType"] = by_type
    return _finish(env)


# --------------------------------------------------------------------------- #
# Placement and board checks
# --------------------------------------------------------------------------- #


def courtyard_envelope(result: Dict[str, Any], top: int = 5) -> Envelope:
    overlaps = result.get("overlaps") or []
    boundary = result.get("boundary_violations") or []
    summary = result.get("summary") or {}
    out: List[Dict[str, Any]] = []
    for o in overlaps:
        x, y = _bbox_centre(o.get("bbox"))
        area = o.get("overlap_area_mm2")
        out.append(
            _item(
                f"{o.get('a')}/{o.get('b')}",
                f"courtyards overlap {o.get('a')}-{o.get('b')}"
                + (f" {area} mm2" if area is not None else ""),
                x,
                y,
            )
        )
    for b in boundary:
        x, y = _bbox_centre(b.get("bbox"))
        out.append(
            _item(b.get("ref"), f"{b.get('ref')} outside the board {b.get('exceeds')}", x, y)
        )
    errors = _int(summary.get("overlap_count"), len(overlaps)) + _int(
        summary.get("boundary_violation_count"), len(boundary)
    )
    return _finish({"errors": errors, "warnings": 0, "top": out[:top]})


#: check_placement_clearance types that only warn (cosmetic).
_PLACEMENT_WARN_TYPES = {"text_overlap"}


def placement_clearance_envelope(result: Dict[str, Any], top: int = 5) -> Envelope:
    summary = result.get("summary") or {}
    violations = [v for v in result.get("violations") or [] if isinstance(v, dict)]
    errors = sum(_int(n) for t, n in summary.items() if t not in _PLACEMENT_WARN_TYPES)
    warnings = sum(_int(n) for t, n in summary.items() if t in _PLACEMENT_WARN_TYPES)
    if not summary:
        errors = sum(1 for v in violations if v.get("type") not in _PLACEMENT_WARN_TYPES)
        warnings = len(violations) - errors
    ordered = sorted(violations, key=lambda v: v.get("type") in _PLACEMENT_WARN_TYPES)
    out = []
    for v in ordered[:top]:
        x, y = _bbox_centre(v.get("bbox"))
        pair = "/".join(str(r) for r in (v.get("a"), v.get("b")) if r)
        out.append(_item(pair or v.get("ref"), f"{v.get('type')}: {pair}", x, y))
    env: Envelope = {"errors": errors, "warnings": warnings, "top": out}
    by_type = {t: _int(n) for t, n in summary.items() if t not in _PLACEMENT_WARN_TYPES and _int(n)}
    if by_type:
        env["errorsByType"] = by_type
    return _finish(env)


def mechanical_envelope(result: Dict[str, Any], top: int = 5) -> Envelope:
    violations = [v for v in result.get("violations") or [] if isinstance(v, dict)]
    out = []
    for v in violations[:top]:
        extra = f" ({v.get('overhangMm')} mm)" if v.get("overhangMm") is not None else ""
        x, y = _at(v.get("at"))
        out.append(_item(v.get("ref"), f"{v.get('ref')}: {v.get('problem')}{extra}", x, y))
    return _finish(
        {
            "errors": _int(result.get("violationsCount"), len(violations)),
            "warnings": 0,
            "top": out,
        }
    )


def decap_coverage_envelope(result: Dict[str, Any], top: int = 5) -> Envelope:
    pins = [p for p in result.get("pins") or [] if isinstance(p, dict)]
    limit = result.get("maxDecapDistanceMm")
    out = []
    for p in pins[:top]:
        where = f"{p.get('ic')}.{p.get('pin')} {p.get('net')}"
        if p.get("cap"):
            text = f"{where}: nearest cap {p.get('cap')} at {p.get('distanceMm')} mm"
        else:
            text = f"{where}: no same-net cap within {limit} mm"
        out.append(_item(p.get("ic"), text))
    return _finish(
        {"errors": _int(result.get("uncoveredCount"), len(pins)), "warnings": 0, "top": out}
    )


def decap_orientation_envelope(result: Dict[str, Any], top: int = 5) -> Envelope:
    swapped = [s for s in result.get("swapped") or [] if isinstance(s, dict)]
    out = [
        _item(s.get("cap"), f"{s.get('cap')} swapped at {s.get('ic')}: {s.get('fix', '')}")
        for s in swapped[:top]
    ]
    return _finish(
        {"errors": _int(result.get("swappedCount"), len(swapped)), "warnings": 0, "top": out}
    )


def route_audit_envelope(result: Dict[str, Any], top: int = 5) -> Envelope:
    ro = result.get("realOpens")
    opens = ro.get("realOpens") if isinstance(ro, dict) else ro
    by_type: Dict[str, Any] = (
        result["drcErrors"] if isinstance(result.get("drcErrors"), dict) else {}
    )
    vip = result.get("viaInPad") or {}
    uw = result.get("underWidth") or {}
    out: List[Dict[str, Any]] = []
    for t, n in list(by_type.items())[:top]:
        out.append(_item(None, f"DRC {t}: {n}"))
    if isinstance(ro, dict):
        for net, n in list((ro.get("byNet") or {}).items())[: max(0, top - len(out))]:
            out.append(_item(net, f"{net}: {n} real open(s)"))
    for v in (vip.get("first") or [])[: max(0, top - len(out))]:
        if isinstance(v, dict):
            x, y = _at(v.get("at"))
            out.append(_item(v.get("pad"), f"via in pad {v.get('pad')} ({v.get('net')})", x, y))
    env: Envelope = {
        "errors": _int(result.get("drcErrorCount"), sum(_int(n) for n in by_type.values())),
        "warnings": _int(vip.get("count")) + _int(uw.get("segments")),
        "opens": _int(opens),
        "top": out,
    }
    if by_type:
        env["errorsByType"] = dict(by_type)
    if isinstance(ro, dict) and ro.get("capped"):
        env["opensCapped"] = True
    return _finish(env)


def escapes_envelope(result: Dict[str, Any], top: int = 5) -> Envelope:
    out = []
    for ref, info in (result.get("refs") or {}).items():
        if not isinstance(info, dict):
            continue
        for pin in info.get("boxedPins") or []:
            name = pin.get("pin") if isinstance(pin, dict) else pin
            blockers = pin.get("blockers") if isinstance(pin, dict) else None
            text = f"{ref}.{name} boxed" if not str(name).startswith(ref) else f"{name} boxed"
            if blockers:
                text += f" by {blockers}"
            out.append(_item(ref, text))
    short = result.get("shortSides") or []
    for s in short[: max(0, top - len(out))]:
        out.append(_item(s.get("ref") if isinstance(s, dict) else None, f"side short: {s}"))
    return _finish(
        {"errors": _int(result.get("boxed"), len(out)), "warnings": len(short), "top": out[:top]}
    )


def current_envelope(result: Dict[str, Any], top: int = 5) -> Envelope:
    summary = result.get("summary") or {}
    flagged = [p for p in result.get("paths") or [] if isinstance(p, dict)]
    flagged = [p for p in flagged if p.get("status") == "flagged"]
    out = [
        _item(
            p.get("net"),
            f"{p.get('net')} {p.get('from')}->{p.get('to')} {p.get('amps')} A: "
            + ", ".join(p.get("flags") or [])
            + (f" ({p.get('reason')})" if p.get("reason") else ""),
        )
        for p in flagged[:top]
    ]
    return _finish(
        {"errors": _int(summary.get("flagged"), len(flagged)), "warnings": 0, "top": out}
    )


def via_in_pad_envelope(result: Dict[str, Any], top: int = 5) -> Envelope:
    counts = result.get("counts") or {}
    items = [i for i in result.get("items") or [] if isinstance(i, dict)]
    out = []
    for i in items[:top]:
        x, y = _at(i.get("at"))
        out.append(
            _item(
                str(i.get("pad", "")).split(".")[0] or None,
                f"via {i.get('via')} in {i.get('pad')} ({i.get('net')}, {i.get('class')})",
                x,
                y,
            )
        )
    return _finish({"errors": _int(counts.get("flagged"), len(items)), "warnings": 0, "top": out})


def connectivity_envelope(result: Dict[str, Any], top: int = 5) -> Envelope:
    out: List[Dict[str, Any]] = []
    errors = 0
    for key, label in (
        ("mismatches", "mismatch"),
        ("missing", "missing"),
        ("singlePinNets", "single-pin net"),
        ("unexpectedNoConnects", "unexpected no-connect"),
    ):
        entries = [e for e in result.get(key) or [] if isinstance(e, dict)]
        errors += _int(result.get(f"{key}Count"), len(entries))
        for e in entries:
            if len(out) >= top:
                break
            pin = f"{e.get('ref')}.{e.get('pin')}" if e.get("pin") else str(e.get("ref"))
            detail = (
                f"expected {e.get('expected')}, got {e.get('actual')}"
                if "expected" in e and "actual" in e
                else (e.get("reason") or e.get("net") or "")
            )
            out.append(_item(e.get("ref"), f"{label} {pin}: {detail}"))
    return _finish({"errors": errors, "warnings": 0, "top": out})


# --------------------------------------------------------------------------- #
# Generic fallback
# --------------------------------------------------------------------------- #

_COUNT_KEYS = ("violationCount", "violationsCount", "errorCount", "issueCount", "flagged", "count")
_LIST_KEYS = ("violations", "errors", "issues", "problems", "items", "findings")


def generic_envelope(result: Dict[str, Any], top: int = 5) -> Envelope:
    """Common count/list keys of a check reply (any tool without its own adapter)."""
    entries: List[Any] = []
    for key in _LIST_KEYS:
        value = result.get(key)
        if isinstance(value, list):
            entries = value
            break
    errors: Optional[int] = None
    for key in _COUNT_KEYS:
        if isinstance(result.get(key), int) and not isinstance(result.get(key), bool):
            errors = result[key]
            break
    if errors is None:
        passed = result.get("passed", result.get("clear"))
        errors = len(entries) if passed is None else (0 if passed else max(1, len(entries)))
    out = []
    for e in entries[:top]:
        if isinstance(e, dict):
            x, y = _at(e.get("at") or e.get("location") or e.get("pos"))
            if x is None:
                x, y = _bbox_centre(e.get("bbox"))
            ref = e.get("ref") or e.get("reference") or e.get("a") or e.get("net")
            text = e.get("message") or e.get("problem") or e.get("type") or json.dumps(e)[:120]
            out.append(_item(ref, str(text), x, y))
        else:
            out.append(_item(None, str(e)))
    return _finish({"errors": int(errors), "warnings": 0, "top": out, "generic": True})


ADAPTERS: Dict[str, Adapter] = {
    "run_drc": drc_envelope,
    "kicad_run_drc": drc_envelope,
    "run_erc": erc_envelope,
    "check_courtyard_overlaps": courtyard_envelope,
    "check_placement_clearance": placement_clearance_envelope,
    "check_mechanical": mechanical_envelope,
    "decap_coverage": decap_coverage_envelope,
    "check_decap_orientation": decap_orientation_envelope,
    "route_audit": route_audit_envelope,
    "audit_escapes": escapes_envelope,
    "escape_audit": escapes_envelope,
    "check_current": current_envelope,
    "via_in_pad": via_in_pad_envelope,
    "assert_connectivity": connectivity_envelope,
}

#: Tools treated as checks without an adapter of their own (generic envelope).
GENERIC_CHECKS = ("check_", "audit_", "lint_", "validate_")
#: ``check_*`` tools that are not design checks (environment probes).
NOT_CHECKS = {"check_freerouting", "check_kicad_ui"}


def is_check(name: str) -> bool:
    return name in ADAPTERS or (name.startswith(GENERIC_CHECKS) and name not in NOT_CHECKS)


def envelope(name: str, result: Any, top: int = 5) -> Optional[Envelope]:
    """The common envelope of a check reply, or None (not a check / the call failed)."""
    if not isinstance(result, dict) or result.get("success") is False or not is_check(name):
        return None
    adapter = ADAPTERS.get(name, generic_envelope)
    try:
        return adapter(result, top)
    except Exception as exc:  # an unexpected shape must not break the caller
        return {"ok": None, "errors": None, "warnings": None, "top": [], "error": str(exc)}


# --------------------------------------------------------------------------- #
# Gates
# --------------------------------------------------------------------------- #


def resolve_gate(spec: Any) -> Tuple[str, str, Dict[str, Any]]:
    """``"drc"`` / ``"check_mechanical"`` / ``("decap", {...})`` / ``{"op", "params", "label"}``
    -> (label, tool name, params)."""
    params: Dict[str, Any] = {}
    label: Optional[str] = None
    if isinstance(spec, dict):
        name = spec.get("op") or spec.get("name") or spec.get("tool")
        params = dict(spec.get("params") or {})
        label = spec.get("label")
    elif isinstance(spec, (list, tuple)) and spec:
        name = spec[0]
        if len(spec) > 1 and isinstance(spec[1], dict):
            params = dict(spec[1])
    else:
        name = spec
    if not isinstance(name, str) or not name:
        raise ValueError(f"gate {spec!r}: give a check name, (name, params) or {{op, params}}")
    tool = GATE_ALIASES.get(name, name)
    return label or name, tool, params


def gate_line(label: str, env: Optional[Envelope], failure: Optional[str] = None) -> str:
    """One line: ``PASS name: 0 errors`` / ``FAIL name: ...; worst: ...``."""
    if failure is not None:
        return f"ERROR {label}: {failure}"
    if env is None:
        return f"ERROR {label}: not a check reply"
    if env.get("ok") is None:
        return f"ERROR {label}: {env.get('error', 'unreadable reply')}"
    parts = [f"{env.get('errors', 0)} errors"]
    by_type = env.get("errorsByType") or {}
    if by_type and env.get("errors"):
        shown = list(by_type.items())[:4]
        parts[0] += " (" + ", ".join(f"{t} {n}" for t, n in shown)
        parts[0] += ", ...)" if len(by_type) > 4 else ")"
    if env.get("opens") is not None and "opens" in env:
        parts.append(f"{env['opens']}{'+ (capped)' if env.get('opensCapped') else ''} opens")
    if env.get("warnings"):
        parts.append(f"{env['warnings']} warnings")
    line = f"{'PASS' if env['ok'] else 'FAIL'} {label}: " + ", ".join(parts)
    worst = (env.get("top") or [None])[0]
    if worst and not env["ok"]:
        where = (
            f" @ ({worst['x']:g}, {worst['y']:g})"
            if worst.get("x") is not None and worst.get("y") is not None
            else ""
        )
        ref = worst.get("ref")
        text = str(worst.get("text", ""))
        if ref and str(ref) not in text:
            text = f"{ref} {text}"
        line += f"; worst: {text}{where}"
    return line


def summarize_gates(lines: Sequence[str]) -> str:
    failed = sum(1 for line in lines if not line.startswith("PASS"))
    return f"{len(lines) - failed}/{len(lines)} gates pass" + (f", {failed} fail" if failed else "")
