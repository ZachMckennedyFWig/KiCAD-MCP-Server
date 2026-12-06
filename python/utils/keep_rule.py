"""The keep rule: measure the board, decide whether a finishing step made it better (spec 1).

Every finishing step is transactional: snapshot, try, measure, keep or revert. The measure is
KiCad's own: DRC with refilled zones on a saved copy of the in-memory board, with the cable gaps
of a panel taken out of the unconnected count::

    better(after, before) :=
        after.realOpens <  before.realOpens and after.drcErrors <= before.drcErrors  # completion
        after.realOpens <= before.realOpens and after.drcErrors <= before.drcErrors  # quality
    realOpens = unconnected items from KiCad DRC (refilled zones), minus pairs whose pads are in
                different board outlines

Public API (stable; other modules build on it)::

    measure(board, board_path=None, nets=None, timeout=600, drc=True, min_len=0.6,
            classes=None, open_nets_limit=10) -> metrics dict:
        {"realOpens", "unconnected", "crossesBoards", "drcErrors": {type: n},
         "drcErrorCount", "underWidthMm", "viaInPad", "vias", "trackMm",
         "openNets": {net: n} (first open_nets_limit; 0 = all), "seconds", "zonesRefilled"}
        (``drc=False`` skips kicad-cli: realOpens / drcErrors are then None)
    better(after, before, kind="completion"|"quality", secondary=None) -> bool
    verdict(after, before, kind="completion", secondary=None) -> {"kept", "reason", "delta"}
    SECONDARY_METRICS: the lower-is-better metric names ``secondary`` may name

``secondary`` (quality steps only; completion steps are judged by the spec rule alone): the
name of a lower-is-better metric (``underWidthMm``, ``viaInPad``, ``vias``, ``trackMm``) or a
callable ``(after, before) -> bool``. With it, a quality step is kept only when the rule holds,
the metric did not get worse, and something improved (fewer opens or DRC errors, or a lower
metric): a no-op step is reverted. Without it the spec's rule is applied exactly.

``drcErrors`` counts DRC entries of severity "error" except unconnected items and schematic
parity, by type; comparisons use the total.
"""

from __future__ import annotations

import time
from typing import Any, Callable, Dict, Iterable, Optional, Union

from utils import route_audit

SECONDARY_METRICS = ("underWidthMm", "viaInPad", "vias", "trackMm")
KINDS = ("completion", "quality")

Secondary = Union[None, str, Callable[[Dict[str, Any], Dict[str, Any]], bool]]


def measure(
    board: Any,
    board_path: Optional[str] = None,
    nets: Optional[Iterable[str]] = None,
    timeout: float = 600,
    drc: bool = True,
    min_len: float = route_audit.DEFAULT_MIN_LEN_MM,
    classes: Optional[Iterable[str]] = None,
    open_nets_limit: int = 10,
) -> Dict[str, Any]:
    """The keep-rule metrics of the in-memory board (see module docstring). ``openNets`` lists
    the first ``open_nets_limit`` nets with real opens (0: every one)."""
    t0 = time.time()
    out: Dict[str, Any] = {
        "realOpens": None,
        "unconnected": None,
        "crossesBoards": None,
        "drcErrors": None,
        "drcErrorCount": None,
    }
    if drc:
        report, info = route_audit.drc_report_for_board(board, board_path, timeout=timeout)
        out["zonesRefilled"] = info.get("zonesRefilled")
        if report is None:
            out["error"] = info.get("error") or "DRC failed"
        else:
            violations = route_audit.report_violations(report)
            ro = route_audit.real_opens(
                violations, board, board_path, limit=max(0, int(open_nets_limit))
            )
            errors = route_audit.errors_by_type(violations)
            out.update(
                realOpens=ro["realOpens"],
                unconnected=ro["unconnected"],
                crossesBoards=ro["crossesBoards"],
                drcErrors=errors,
                drcErrorCount=sum(errors.values()),
                openNets=ro["byNet"],
            )
            if ro.get("capped"):
                # kicad-cli stopped at 499 unconnected items (#104): realOpens came from the
                # board connectivity when that was larger
                out["capped"] = True
                out["realOpensSource"] = ro.get("realOpensSource")
    wanted = list(nets) if nets is not None else None
    uw = route_audit.under_width(board, wanted, min_len, classes)
    out["underWidthMm"] = uw["mm"]
    try:
        out["viaInPad"] = route_audit.via_in_pad(board, wanted, limit=0)["count"]
    except Exception:
        out["viaInPad"] = None
    tl = route_audit.track_per_layer(board, wanted)
    out["vias"] = tl["vias"]
    out["trackMm"] = tl["trackMm"]
    out["seconds"] = round(time.time() - t0, 2)
    return out


def _errors(m: Dict[str, Any]) -> Optional[int]:
    n = m.get("drcErrorCount")
    if isinstance(n, int):
        return n
    e = m.get("drcErrors")
    if isinstance(e, dict):
        return sum(int(v) for v in e.values())
    if isinstance(e, int):
        return e
    return None


def verdict(
    after: Dict[str, Any],
    before: Dict[str, Any],
    kind: str = "completion",
    secondary: Secondary = None,
) -> Dict[str, Any]:
    """``{"kept": bool, "reason": str, "delta": {...}}`` by the keep rule."""
    if kind not in KINDS:
        raise ValueError(f'kind must be "completion" or "quality" (got {kind!r})')
    if isinstance(secondary, str) and secondary not in SECONDARY_METRICS:
        raise ValueError(f"secondary must be one of {SECONDARY_METRICS} or a callable")
    oa, ob = after.get("realOpens"), before.get("realOpens")
    ea, eb = _errors(after), _errors(before)
    delta: Dict[str, Any] = {}
    if oa is not None and ob is not None:
        delta["realOpens"] = oa - ob
    if ea is not None and eb is not None:
        delta["drcErrors"] = ea - eb
    if oa is None or ob is None or ea is None or eb is None:
        return {"kept": False, "reason": "not measured (no DRC result on one side)", "delta": delta}
    if ea > eb:
        return {"kept": False, "reason": f"DRC errors rose {eb} -> {ea}", "delta": delta}
    if kind == "completion":
        if oa < ob:
            return {"kept": True, "reason": f"real opens {ob} -> {oa}", "delta": delta}
        return {"kept": False, "reason": f"real opens not fewer ({ob} -> {oa})", "delta": delta}
    if oa > ob:
        return {"kept": False, "reason": f"real opens rose {ob} -> {oa}", "delta": delta}
    if secondary is None:
        return {"kept": True, "reason": "no more opens or DRC errors", "delta": delta}
    if callable(secondary):
        ok = bool(secondary(after, before))
        return {
            "kept": ok,
            "reason": "secondary check " + ("passed" if ok else "failed"),
            "delta": delta,
        }
    sa, sb = after.get(secondary), before.get(secondary)
    if sa is None or sb is None:
        return {"kept": False, "reason": f"{secondary} not measured", "delta": delta}
    delta[secondary] = round(sa - sb, 3)
    if sa > sb + 1e-9:
        return {"kept": False, "reason": f"{secondary} rose {sb} -> {sa}", "delta": delta}
    improved = sa < sb - 1e-9 or oa < ob or ea < eb
    if not improved:
        return {"kept": False, "reason": f"nothing improved ({secondary} {sb})", "delta": delta}
    return {"kept": True, "reason": f"{secondary} {sb} -> {sa}", "delta": delta}


def better(
    after: Dict[str, Any],
    before: Dict[str, Any],
    kind: str = "completion",
    secondary: Secondary = None,
) -> bool:
    """The keep rule (see module docstring)."""
    return bool(verdict(after, before, kind, secondary)["kept"])
