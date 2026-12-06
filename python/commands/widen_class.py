"""``widen_tracks {toClassWidth: true}``: power copper up to its class width, reverted by DRC
(MCP_UPGRADE_SPEC 3.1, lab E17 ``tools/e17_widen.py``).

Routers leave power copper below its class width (Freerouting's neck-down, the A* class bug,
short neck-downs between fine-pitch pins). This mode brings it back up wherever KiCad's DRC
allows:

1. **Candidates**: straight segments of power-class nets (``utils.route_audit.power_classes``:
   classes wider than Default, impedance classes left out; or the ``classes`` given), longer
   than ``minLen`` (shorter ones are pad neck-downs and stay) and narrower than the net's class
   width (``utils.netclass_match``, KiCad's pattern semantics). Locked segments, arcs and
   segments within the fine-pitch guard (MCP_ISSUES #44) are skipped.
2. **Per factor** of ``retryFactors`` (default ``[1.0, 0.75]``) each pending segment gets
   ``old + factor * (classWidth - old)``, clipped by the per-neighbour clearance model
   (``track_cleanup.CopperModel``), rounded down to ``stepMm``. ``keepIf: noNewUnconnected``
   (default) refills the nearby zones in memory and reverts the changes that cut a pad off.
3. **DRC** (one kicad-cli run on a staged copy, zones refilled): every widened segment named in
   a *new* error of a ``drc_delta.REVERT_TYPES`` type, or lying within 1.5 mm of a new real
   open, goes back to its old width; up to ``drcRounds`` DRC runs per factor until no widened
   segment is named. The reverted ones are retried at the next factor.
4. **Keep rule** (quality): kept only if real opens and DRC errors did not rise against the
   DRC before; otherwise every width goes back.

Segments are always looked up again by UUID before a width is set or put back (the lab's first
E17 kept 12 clearance errors because stale handles silently dropped the revert).
"""

from __future__ import annotations

import logging
import math
import time
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

from commands.cleanup_guards import fine_pitch_guard, keep_if_mode, keep_if_no_new_unconnected
from utils import drc_delta, keep_rule, route_audit
from utils.clearance_model import own_clearance_mm
from utils.summarize import group_counts, resolve_limit, summarize_items

from utils import copper_geometry as cg
from utils import poly2d as g

logger = logging.getLogger("kicad_interface")

DEFAULT_FACTORS = (1.0, 0.75)
DEFAULT_DRC_ROUNDS = 2
OPEN_RADIUS_MM = 1.5
WIDTH_TOL_MM = 1e-3


def _r(v: float, nd: int = 4) -> float:
    return round(float(v), nd)


def _uuid(item: Any) -> str:
    try:
        u = item.m_Uuid.AsString()
        return u if isinstance(u, str) else ""
    except Exception:
        return ""


def _factors(params: Dict[str, Any]) -> List[float]:
    raw = params.get("retryFactors")
    if raw is None:
        return list(DEFAULT_FACTORS)
    if isinstance(raw, (int, float)) and not isinstance(raw, bool):
        raw = [raw]
    if not isinstance(raw, (list, tuple)) or not raw or len(raw) > 5:
        raise ValueError("retryFactors must be a list of 1-5 numbers in (0, 1]")
    out = []
    for f in raw:
        if isinstance(f, bool) or not isinstance(f, (int, float)) or not 0 < f <= 1:
            raise ValueError("retryFactors must be numbers in (0, 1] (1.0 = the class width)")
        out.append(float(f))
    return out


def _num(params: Dict[str, Any], key: str, default: float, lo: float, hi: float) -> float:
    raw = params.get(key)
    if raw is None:
        return default
    if isinstance(raw, bool) or not isinstance(raw, (int, float)) or not lo <= raw <= hi:
        raise ValueError(f"{key} must be a number in [{lo}, {hi}]")
    return float(raw)


def tracks_by_uuid(board: Any) -> Dict[str, Any]:
    """Fresh uuid -> track map (never reuse handles across a DRC or a reload)."""
    return {_uuid(t): t for t in board.GetTracks()}


def target_width(old: float, need: float, factor: float, step: float) -> float:
    """``old + factor * (need - old)``, rounded down to ``step`` but never below ``old``
    when the factor is 1 (the class width itself is kept exactly)."""
    if factor >= 1.0 - 1e-9:
        return _r(need, 6)
    raw = old + factor * (need - old)
    return _r(max(old, math.floor((raw + 1e-9) / step) * step), 6)


def _set_widths(board: Any, pcbnew: Any, widths_nm: Dict[str, int]) -> int:
    """Set widths by uuid on a fresh lookup; returns how many were found."""
    hit = 0
    for u, t in tracks_by_uuid(board).items():
        if u in widths_nm:
            t.SetWidth(int(widths_nm[u]))
            hit += 1
    return hit


def widen_to_class(board: Any, params: Dict[str, Any]) -> Dict[str, Any]:
    """See the module docstring. Returns the reply; the caller commits / saves."""
    import pcbnew

    from commands.track_cleanup import (
        CopperModel,
        _allowed_width,
        _net_filter,
        _region,
        escape_reach,
        off_path,
        power_path_filter,
    )
    from utils.netclass_match import NetclassResolver

    t0 = time.time()
    factors = _factors(params)
    min_len = _num(params, "minLen", route_audit.DEFAULT_MIN_LEN_MM, 0.0, 50.0)
    step = _num(params, "stepMm", 0.005, 1e-4, 0.1)
    rounds = int(_num(params, "drcRounds", DEFAULT_DRC_ROUNDS, 1, 6))
    revert_on_drc = params.get("revertOnDrc", True) is not False
    include_locked = bool(params.get("includeLocked", False))
    dry = bool(params.get("dryRun", False))
    limit = resolve_limit(params)
    keep_mode = keep_if_mode(params)
    region = _region(params)
    layer_names = params.get("layers")
    if isinstance(layer_names, str):
        layer_names = [layer_names]

    resolver = NetclassResolver.from_board(board)
    classes = params.get("classes")
    if isinstance(classes, str):
        classes = [classes]
    if classes:
        unknown = [c for c in classes if c not in resolver.classes]
        if unknown:
            raise ValueError(
                f"unknown net class(es) {unknown}; board has {sorted(resolver.classes)}"
            )
        power = sorted(set(classes))
    else:
        power = route_audit.power_classes(resolver)
    wanted = _net_filter(board, params) if params.get("nets") else None

    reach_esc = escape_reach(params)
    on_path = power_path_filter(board, params)
    model = CopperModel(board, pcbnew, reach_esc)
    if layer_names:
        unknown_layers = [n for n in layer_names if n not in model.cu_ids]
        if unknown_layers:
            raise ValueError(
                f"unknown copper layer(s) {unknown_layers}; board has {list(model.cu_ids)}"
            )
    guard = fine_pitch_guard(board, pcbnew, model.cu_names, params, model.rules)

    uw_nets = sorted(wanted) if wanted is not None else None
    uw_before = route_audit.under_width(board, uw_nets, min_len, power, resolver)

    # ---------------------------------------------------------------- candidates
    need_of: Dict[str, Optional[float]] = {}
    info: Dict[str, Dict[str, Any]] = {}
    skipped: List[Dict[str, Any]] = []
    for t in board.GetTracks():
        if t.GetClass() == "PCB_VIA":
            continue
        net = t.GetNetname()
        if not net or (wanted is not None and net not in wanted):
            continue
        if net not in need_of:
            names = resolver.class_names(net)
            cw = float(resolver.rules_for(net).get("track_width") or 0.0)
            need_of[net] = cw if any(n in power for n in names) and cw > 0 else None
        need = need_of[net]
        if need is None:
            continue
        width = cg.mm(t.GetWidth())
        length = cg.mm(t.GetLength())
        if width >= need - WIDTH_TOL_MM or length <= min_len:
            continue
        layer = model.cu_names.get(t.GetLayer())
        if layer is None or (layer_names and layer not in layer_names):
            continue
        a = (cg.mm(t.GetStart().x), cg.mm(t.GetStart().y))
        b = (cg.mm(t.GetEnd().x), cg.mm(t.GetEnd().y))
        if region is not None and not (
            g.point_in_polygon(a, region) or g.point_in_polygon(b, region)
        ):
            continue
        uid = _uuid(t)
        row = {
            "uuid": uid[:8],
            "net": net,
            "layer": layer,
            "width": _r(width),
            "classWidth": _r(need),
            "lengthMm": _r(length, 2),
        }
        if t.GetClass() == "PCB_ARC":
            skipped.append({**row, "reason": "arc"})
            continue
        if t.IsLocked() and not include_locked:
            skipped.append({**row, "reason": "locked"})
            continue
        if off_path(on_path, net, uid):
            skipped.append({**row, "reason": "offPath"})
            continue
        near_pad = guard.near(a, b, layer, net) if guard else None
        if near_pad:
            skipped.append({**row, "reason": "nearFinePitch", "nearPad": near_pad})
            continue
        info[uid] = {
            "net": net,
            "layer": layer,
            "layerId": t.GetLayer(),
            "a": a,
            "b": b,
            "old": width,
            "oldNm": int(t.GetWidth()),
            "need": need,
            "own": own_clearance_mm(t, t.GetLayer()),
            "row": row,
        }

    # ---------------------------------------------------------------- plan / apply
    def plan(pending: Sequence[str], factor: float, mdl: Any) -> Tuple[List[Dict[str, Any]], int]:
        changes: List[Dict[str, Any]] = []
        blocked_now = 0
        live = tracks_by_uuid(board)
        for u in pending:
            c = info[u]
            t = live.get(u)
            if t is None:
                continue
            want = target_width(c["old"], c["need"], factor, step)
            reach = want / 2 + mdl.max_clearance + 0.2
            hmax, why = mdl.max_half_width(
                c["a"], c["b"], c["layer"], c["net"], c["own"], [u], reach
            )
            allowed = _allowed_width(hmax, want, step)
            if allowed <= c["old"] + 1e-6:
                c["blockedBy"] = why
                blocked_now += 1
                continue
            changes.append(
                {
                    "item": t,
                    "uuid": u,
                    "a": c["a"],
                    "b": c["b"],
                    "layerId": c["layerId"],
                    "net": c["net"],
                    "old": c["old"],
                    "new": allowed,
                    "oldNm": c["oldNm"],
                    "group": u,
                    "factor": factor,
                    "limitedBy": why if allowed < want - 1e-6 else None,
                }
            )
            mdl.replace_track(u, c["a"], c["b"], c["layer"], c["net"], allowed / 2, c["own"])
        return changes, blocked_now

    if dry:
        changes, _n = plan(list(info), factors[0], model)
        rows = [_planned_row(info, c) for c in changes]
        blocked_rows = [
            {**info[u]["row"], "blockedBy": info[u].get("blockedBy")}
            for u in info
            if "blockedBy" in info[u]
        ]
        out: Dict[str, Any] = {
            "success": True,
            "dryRun": True,
            "mode": "classWidth",
            "message": (
                f"Would widen {len(rows)} of {len(info)} under-width power segment(s) toward "
                f"their class width ({len(blocked_rows)} blocked by clearance); DRC not run"
            ),
            "powerClasses": power,
            "counts": {
                "candidates": len(info),
                "planned": len(rows),
                "blocked": len(blocked_rows),
                "skipped": len(skipped),
            },
            "underWidth": {"before": uw_before["mm"], "segmentsBefore": uw_before["segments"]},
            "skippedByReason": group_counts(skipped, lambda r: r["reason"]),
            **summarize_items(rows, limit, "planned"),
            **summarize_items(blocked_rows, limit, "blocked"),
        }
        if guard:
            out["nearFinePitch"] = guard.describe()
        _escape_note(out, info)
        return out

    board_path = None
    try:
        board_path = str(board.GetFileName() or "") or None
    except Exception:
        pass
    drc_runs = 0
    before_v: Optional[List[Dict[str, Any]]] = None
    if revert_on_drc and info:
        before_v, dinfo = drc_delta.board_violations(board, board_path)
        drc_runs += 1
        if before_v is None:
            raise RuntimeError(
                f"revertOnDrc needs a DRC run, which failed: {dinfo.get('error')}. Pass "
                "revertOnDrc: false to widen by the clearance model alone"
            )

    applied: Dict[str, Dict[str, Any]] = {}  # uuid -> change (kept so far)
    reverted: List[Dict[str, Any]] = []
    by_factor: Dict[str, int] = {}
    keep_reports: List[Dict[str, Any]] = []
    last_v = before_v
    pending = list(info)
    for fi, factor in enumerate(factors):
        if not pending:
            break
        mdl = model if fi == 0 else CopperModel(board, pcbnew, reach_esc)
        changes, _blocked = plan(pending, factor, mdl)
        retry: List[str] = []
        if keep_mode and changes:
            lost, rep = keep_if_no_new_unconnected(board, pcbnew, changes, True)
            keep_reports.append(rep)
            for c in changes:
                if c["group"] in lost:
                    reverted.append(_rev_row(info, c, "costsConnection (keepIf)"))
                    retry.append(c["uuid"])
            changes = [c for c in changes if c["group"] not in lost]
        # (keepIf may already have set them; setting again by uuid is idempotent)
        _set_widths(board, pcbnew, {c["uuid"]: pcbnew.FromMM(c["new"]) for c in changes})
        now = {c["uuid"]: c for c in changes}
        applied.update(now)
        if now:
            last_v = None
        if revert_on_drc and now:
            for _rnd in range(rounds):
                v, dinfo = drc_delta.board_violations(board, board_path)
                drc_runs += 1
                if v is None:
                    raise RuntimeError(f"DRC failed during widen_tracks: {dinfo.get('error')}")
                last_v = v
                bad = _named_bad(before_v or [], v, now, applied, board, board_path)
                if not bad:
                    break
                _set_widths(board, pcbnew, {u: applied[u]["oldNm"] for u in bad})
                for u, why in bad.items():
                    c = applied.pop(u)
                    now.pop(u, None)
                    reverted.append(_rev_row(info, c, why))
                    if c["factor"] == factor:
                        retry.append(u)
                last_v = None
        by_factor[_fkey(factor)] = len(now)
        pending = retry

    # ---------------------------------------------------------------- keep rule
    verdict: Optional[Dict[str, Any]] = None
    m_before = m_after = None
    if revert_on_drc and applied:
        if last_v is None:
            last_v, dinfo = drc_delta.board_violations(board, board_path)
            drc_runs += 1
            if last_v is None:
                _set_widths(board, pcbnew, {u: c["oldNm"] for u, c in applied.items()})
                raise RuntimeError(f"DRC failed during widen_tracks: {dinfo.get('error')}")
        m_before = drc_delta.metrics(before_v or [], board, board_path)
        m_after = drc_delta.metrics(last_v, board, board_path)
        verdict = keep_rule.verdict(m_after, m_before, "quality")
        if not verdict["kept"]:
            _set_widths(board, pcbnew, {u: c["oldNm"] for u, c in applied.items()})
            applied = {}
    elif revert_on_drc and before_v is not None:
        m_before = m_after = drc_delta.metrics(before_v, board, board_path)

    uw_after = route_audit.under_width(board, uw_nets, min_len, power, resolver)
    widened_rows = [_planned_row(info, c, factor=True) for c in applied.values()]
    blocked_rows = [
        {**info[u]["row"], "blockedBy": info[u].get("blockedBy")}
        for u in info
        if "blockedBy" in info[u] and u not in applied
    ]
    kept = verdict["kept"] if verdict is not None else bool(applied)
    msg = (
        f"Widened {len(applied)} of {len(info)} under-width power segment(s) "
        f"(per factor {by_factor}); under width {uw_before['mm']} -> {uw_after['mm']} mm"
    )
    if reverted:
        msg += f"; {len(reverted)} revert(s) by DRC/keepIf"
    if verdict is not None and not verdict["kept"]:
        msg = f"Reverted everything: {verdict['reason']} (under width stays {uw_before['mm']} mm)"
    out = {
        "success": True,
        "dryRun": False,
        "mode": "classWidth",
        "message": msg,
        "powerClasses": power,
        "counts": {
            "candidates": len(info),
            "widened": len(applied),
            "reverted": len(reverted),
            "blocked": len(blocked_rows),
            "skipped": len(skipped),
        },
        "widenedByFactor": by_factor,
        "underWidth": {
            "before": uw_before["mm"],
            "after": uw_after["mm"],
            "segmentsBefore": uw_before["segments"],
            "segmentsAfter": uw_after["segments"],
        },
        "revertedByReason": group_counts(reverted, lambda r: r["reason"].split(":")[0]),
        "skippedByReason": group_counts(skipped, lambda r: r["reason"]),
        **summarize_items(reverted, limit, "reverted"),
        **summarize_items(widened_rows, limit, "widened"),
        **summarize_items(blocked_rows, limit, "blocked"),
        "seconds": round(time.time() - t0, 1),
    }
    if revert_on_drc:
        out["drc"] = {
            "before": drc_delta.short_metrics(m_before),
            "after": drc_delta.short_metrics(m_after),
            "runs": drc_runs,
        }
        if verdict is not None:
            out["keepRule"] = {"kept": verdict["kept"], "reason": verdict["reason"]}
    else:
        out["hint"] = "revertOnDrc was off: refill zones (refill_zones), then run_drc"
    if keep_reports:
        out["keepIf"] = {
            "checks": len(keep_reports),
            "reverted": sum(int(r.get("reverted") or 0) for r in keep_reports),
        }
    if guard:
        out["nearFinePitch"] = guard.describe()
    _escape_note(out, info)
    out["_changed"] = bool(applied) and kept
    return out


def _escape_note(out: Dict[str, Any], info: Dict[str, Dict[str, Any]]) -> None:
    """``escapeLimited``: segments kept narrow (or capped) by a bare pin's escape corridor."""
    n = sum(1 for c in info.values() if str(c.get("blockedBy") or "").startswith("escape "))
    if n:
        out["escapeLimited"] = n


def _fkey(f: float) -> str:
    return f"{f:g}" if f != 1 else "1.0"


def _planned_row(
    info: Dict[str, Dict[str, Any]], c: Dict[str, Any], factor: bool = False
) -> Dict[str, Any]:
    row = dict(info[c["uuid"]]["row"])
    row["newWidth"] = _r(c["new"])
    if factor:
        row["factor"] = c["factor"]
    if c.get("limitedBy"):
        row["limitedBy"] = c["limitedBy"]
    return row


def _rev_row(info: Dict[str, Dict[str, Any]], c: Dict[str, Any], why: str) -> Dict[str, Any]:
    row = dict(info[c["uuid"]]["row"])
    row.update({"triedWidth": _r(c["new"]), "factor": c["factor"], "reason": why})
    return row


def _named_bad(
    before: Sequence[Dict[str, Any]],
    after: Sequence[Dict[str, Any]],
    now: Dict[str, Dict[str, Any]],
    applied: Dict[str, Dict[str, Any]],
    board: Any,
    board_path: Optional[str],
) -> Dict[str, str]:
    """Widened segments to revert: named in a new revert-type error (this factor's first; an
    error naming only earlier ones reverts those), or within OPEN_RADIUS_MM of a new open."""
    bad: Dict[str, str] = {}
    for v in drc_delta.new_errors(before, after, drc_delta.REVERT_TYPES):
        ids = drc_delta.named([v])
        hit: Set[str] = ids & set(now) or ids & set(applied)
        for u in hit:
            bad.setdefault(u, f"{v.get('type')}: {str(v.get('message', ''))[:80]}")
    pts = drc_delta.new_open_points(before, after, board, board_path)
    if pts:
        for u, c in now.items():
            if u in bad:
                continue
            if any(
                cg.seg_point_dist(px, py, c["a"][0], c["a"][1], c["b"][0], c["b"][1])
                <= OPEN_RADIUS_MM
                for px, py in pts
            ):
                bad[u] = "newOpen: within 1.5 mm of a new unconnected item"
    return bad
