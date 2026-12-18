"""``design_audit``: one audit that runs every check the BC_Player boards taught us (wishlist #30).

Each line of the catalogue below exists because a board got further than it should have with
the problem unseen: DRC-clean boards full of same-net debris, a package called ready to order
that held two loose outlines, a month-old stock cache, CPL rotations 90 degrees off, an EasyEDA
footprint with two pads swapped, a panel that went stale after a part swap, a check run on a
copied board that silently used default rules. The checks already exist as separate tools;
what was missing was one call that knows which to run at which stage, what counts as a
failure there, what the project already accepted (baselines), and why each check is there.

Stages, in order (a stage runs every check of the stages before it, unless a check says
otherwise)::

    placement  parts placed, before routing time is spent
    routing    after a routing / repair pass
    preorder   the design is finished: everything that does not need JLC's pages
    order      preorder + the order-readiness gate on the board or panel that will be ordered

A finding is ``FAIL`` from the check's ``failFrom`` stage on and ``WARN`` before it. A check
whose counts may legitimately be non-zero (copper debris false positives, accepted current
necks, ERC warnings) compares with the project's **baseline** (``setBaseline:true`` records
the current counts after review): a rise above the baseline fails, the baseline itself warns.

Settings (``<project>.kicad_mcp.json`` key ``designAudit``)::

    {"params":   {check id: {tool params}},      # e.g. {"current": {"deltaT": 20}}
     "baseline": {check id: {count name: n}},    # written by setBaseline:true
     "panelPath": "build/panel/X_panel.kicad_pcb",
     "skip":     [check ids],
     "last":     {at, stage, verdict, lines}}    # the last run

Read-only for the design: the tools it calls are checks (DRC refills zones on a copy).
"""

from __future__ import annotations

import logging
import os
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from utils.subprocess_flags import windows_no_console_flags

logger = logging.getLogger("kicad_interface")

STAGES = ("placement", "routing", "preorder", "order")
SETTINGS_KEY = "designAudit"
STATUS_ORDER = {"FAIL": 0, "ERROR": 1, "WARN": 2, "INFO": 3, "PASS": 4, "SKIP": 5}


def _fail(message: str, details: Any = None) -> Dict[str, Any]:
    out: Dict[str, Any] = {"success": False, "message": message}
    if details is not None:
        out["errorDetails"] = details
    return out


def _stage_index(stage: str) -> int:
    return STAGES.index(stage)


@dataclass
class Outcome:
    status: str  # PASS / WARN / FAIL / INFO / SKIP / ERROR
    line: str
    counts: Dict[str, Any] = field(default_factory=dict)
    top: List[str] = field(default_factory=list)
    fix: Optional[str] = None


@dataclass
class Check:
    id: str
    title: str
    first: str  # first stage it runs at
    fail_from: Optional[str]  # stage from which a finding fails (None: never fails)
    lesson: str
    run: Callable[["Ctx"], Outcome]
    last: str = "order"  # last stage it runs at
    slow: bool = False  # skipped with quick:true
    baseline: bool = False  # its counts can be accepted with setBaseline


class Ctx:
    """What a check needs: the interface, the stage, paths, settings and a call cache."""

    def __init__(self, iface: Any, stage: str, params: Dict[str, Any], board_path: str) -> None:
        from utils import mcp_project_settings as settings

        self.iface = iface
        self.stage = stage
        self.params = params
        self.board_path = board_path
        self.project_dir = Path(board_path).parent
        self.settings = settings.load(board_path)
        self.audit_settings: Dict[str, Any] = dict(self.settings.get(SETTINGS_KEY) or {})
        self.baseline: Dict[str, Any] = dict(self.audit_settings.get("baseline") or {})
        self.check_params: Dict[str, Any] = dict(self.audit_settings.get("params") or {})
        for k, v in (params.get("params") or {}).items():
            self.check_params[k] = dict(self.check_params.get(k) or {}, **(v or {}))
        self.cache: Dict[str, Dict[str, Any]] = {}
        self.timings: Dict[str, float] = {}

    # -- calls -------------------------------------------------------------- #

    def call(
        self,
        name: str,
        params: Optional[Dict[str, Any]] = None,
        key: Optional[str] = None,
        check_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Run a tool through the interface (same guards as a client call), cached by key."""
        key = key or name
        if key in self.cache:
            return self.cache[key]
        p = dict(params or {})
        if check_id and self.check_params.get(check_id):
            p.update(self.check_params[check_id])
        t = time.time()
        try:
            r = self.iface.handle_command(name, p)
        except Exception as exc:  # a tool crash must not end the audit
            r = {"success": False, "message": f"{name}: {type(exc).__name__}: {exc}"}
        self.timings[key] = round(time.time() - t, 1)
        if not isinstance(r, dict):
            r = {"success": True, "value": r}
        self.cache[key] = r
        return r

    # -- helpers ------------------------------------------------------------ #

    def at_least(self, stage: Optional[str]) -> bool:
        return stage is not None and _stage_index(self.stage) >= _stage_index(stage)

    def schematic_path(self) -> Optional[str]:
        if self.params.get("schematicPath"):
            return str(self.params["schematicPath"])
        p = Path(self.board_path).with_suffix(".kicad_sch")
        return str(p) if p.is_file() else None

    def panel_path(self) -> Optional[str]:
        raw = self.params.get("panelPath") or self.audit_settings.get("panelPath")
        if not raw:
            return None
        p = Path(str(raw))
        if not p.is_absolute():
            p = self.project_dir / p
        return str(p)


def _bad(r: Dict[str, Any]) -> Optional[str]:
    if r.get("success") is False:
        return str(r.get("message") or "failed")[:200]
    return None


def _over_baseline(ctx: Ctx, check_id: str, counts: Dict[str, int]) -> Dict[str, Tuple[int, int]]:
    """{name: (now, baseline)} for counts above the recorded baseline (all, without one)."""
    base = ctx.baseline.get(check_id)
    out = {}
    for k, v in counts.items():
        if not isinstance(v, (int, float)):
            continue
        b = (base or {}).get(k, 0) if base is not None else 0
        if v > b:
            out[k] = (int(v), int(b))
    return out


def _severity(ctx: Ctx, check: Check, problem: bool) -> str:
    if not problem:
        return "PASS"
    return "FAIL" if ctx.at_least(check.fail_from) else "WARN"


def _baseline_outcome(
    ctx: Ctx,
    check: Check,
    counts: Dict[str, int],
    what: str,
    fix: Optional[str] = None,
    top: Optional[List[str]] = None,
    strict: bool = False,
) -> Outcome:
    """PASS (all zero, or at/under the accepted baseline), FAIL/WARN (above it). Without a
    baseline a finding WARNs, or (strict) counts as above it: FAIL from the fail stage."""
    nonzero = {k: v for k, v in counts.items() if v}
    if not nonzero:
        return Outcome("PASS", f"0 {what}", counts)
    over = _over_baseline(ctx, check.id, nonzero)
    text = ", ".join(f"{k} {v}" for k, v in nonzero.items())
    if not over:
        return Outcome("PASS", f"{text} (accepted: at or under the baseline)", counts, top or [])
    has_base = check.id in ctx.baseline
    rise = ", ".join(f"{k} {n} > {b}" for k, (n, b) in over.items())
    line = f"{text}; " + (f"above baseline: {rise}" if has_base else "no baseline recorded")
    status = _severity(ctx, check, True) if (has_base or strict) else "WARN"
    if not has_base:
        fix = (fix or "") + " Review them, then design_audit setBaseline:true to accept the rest."
    return Outcome(status, line, counts, top or [], fix)


# --------------------------------------------------------------------------- #
# The checks
# --------------------------------------------------------------------------- #


def c_session(ctx: Ctx) -> Outcome:
    from utils import stale_board

    notes = []
    try:
        unsaved = stale_board.unsaved_edits(ctx.iface)
    except Exception:
        unsaved = None
    try:
        disk = stale_board.disk_change(ctx.iface)
    except Exception:
        disk = None
    if unsaved:
        notes.append(
            "the board in memory has unsaved edits: DRC, exports and fab_package read the FILE"
        )
    if disk:
        notes.append(
            "the board file changed on disk since it was loaded (another tool, refill_zones, git?)"
        )
    if notes:
        return Outcome(
            "WARN", "; ".join(notes), fix="save_board, or reload the board, then re-run the audit"
        )
    return Outcome("PASS", "board in memory matches the file")


def c_rules_files(ctx: Ctx) -> Outcome:
    boards = [ctx.board_path] + ([ctx.panel_path()] if ctx.panel_path() else [])
    missing = []
    for b in boards:
        if not b or not Path(b).is_file():
            continue
        stem = Path(b).with_suffix("")
        if not Path(str(stem) + ".kicad_pro").is_file():
            missing.append(f"{Path(b).name}: no .kicad_pro beside it")
        design_dru = Path(ctx.board_path).with_suffix(".kicad_dru")
        if design_dru.is_file() and not Path(str(stem) + ".kicad_dru").is_file():
            missing.append(f"{Path(b).name}: no .kicad_dru beside it (the design has one)")
    if missing:
        return Outcome(
            "FAIL" if ctx.at_least("preorder") else "WARN",
            "; ".join(missing),
            fix="copy the project's .kicad_pro/.kicad_dru next to the board (renamed to its stem)",
        )
    return Outcome("PASS", f"project rules beside {len(boards)} board(s)")


def c_erc(ctx: Ctx) -> Outcome:
    sch = ctx.schematic_path()
    if not sch:
        return Outcome("SKIP", "no schematic next to the board (pass schematicPath)")
    r = ctx.call("run_erc", {"schematicPath": sch, "detail": "summary", "limit": 3}, check_id="erc")
    bad = _bad(r)
    if bad:
        return Outcome("ERROR", bad)
    sev = (r.get("counts") or r.get("summary") or {}).get("by_severity") or {}
    errors, warnings = int(sev.get("error") or 0), int(sev.get("warning") or 0)
    by_type = (r.get("counts") or {}).get("by_type") or {}
    if errors:
        return Outcome(
            _severity(ctx, CHECKS_BY_ID["erc"], True),
            f"{errors} errors, {warnings} warnings",
            {"errors": errors, "warnings": warnings},
            [f"{k} {v}" for k, v in by_type.items()][:5],
        )
    out = _baseline_outcome(ctx, CHECKS_BY_ID["erc"], {"warnings": warnings}, "warnings")
    out.line = "0 errors, " + out.line
    out.counts = {"errors": 0, "warnings": warnings}
    return out


def _drc(ctx: Ctx) -> Dict[str, Any]:
    return ctx.call(
        "run_drc",
        {"detail": "summary", "limit": 5, "schematicParity": True},
        key="run_drc",
        check_id="drc",
    )


def c_drc(ctx: Ctx) -> Outcome:
    r = _drc(ctx)
    bad = _bad(r)
    if bad:
        return Outcome("ERROR", bad)
    from utils.check_envelope import envelope

    env = envelope("run_drc", r) or {}
    errors = int(env.get("errors") or 0)
    warnings = int(env.get("warnings") or 0)
    top = [t.get("text", "") for t in (env.get("top") or [])][:5]
    by_type = env.get("errorsByType") or {}
    if errors:
        return Outcome(
            _severity(ctx, CHECKS_BY_ID["drc"], True),
            f"{errors} errors ({', '.join(f'{k} {v}' for k, v in list(by_type.items())[:4])}), "
            f"{warnings} warnings",
            {"errors": errors, "warnings": warnings},
            top,
            fix="fix or add_drc_exclusion with a reason",
        )
    out = _baseline_outcome(ctx, CHECKS_BY_ID["drc"], {"warnings": warnings}, "warnings")
    out.line = "0 errors, " + out.line
    out.counts = {"errors": 0, "warnings": warnings}
    return out


def c_opens(ctx: Ctx) -> Outcome:
    r = _drc(ctx)
    bad = _bad(r)
    if bad:
        return Outcome("ERROR", bad)
    s = r.get("summary") or {}
    real = int(s.get("realOpens") or 0)
    cross = int(s.get("crossesBoards") or 0)
    tail = f" ({cross} between board outlines, by design)" if cross else ""
    if real:
        return Outcome(
            _severity(ctx, CHECKS_BY_ID["opens"], True),
            f"{real} real opens{tail}",
            {"realOpens": real},
            fix="triage_opens / why_unconnected per net",
        )
    return Outcome("PASS", f"0 real opens{tail}", {"realOpens": 0, "crossBoard": cross})


def c_parity(ctx: Ctx) -> Outcome:
    r = ctx.call("project_status", {"detail": "summary"}, check_id="parity")
    bad = _bad(r)
    if bad:
        return Outcome("ERROR", bad)
    par = r.get("parity")
    if not isinstance(par, dict):
        return Outcome("SKIP", "no schematic/board pair to compare")
    ignore = [
        str(p).upper()
        for p in ((ctx.settings.get("fabPackage") or {}).get("parityIgnorePrefixes") or [])
    ]
    ignore += (
        ["H", "MB", "FID", "TP", "LOGO"] if ctx.params.get("parityIgnoreMechanical", True) else []
    )

    def keep(ref: str) -> bool:
        import re

        pre = re.match(r"[A-Za-z_]*", ref).group(0).upper()
        return pre not in ignore

    on_board = [x for x in par.get("missingOnBoard") or [] if keep(x)]
    in_sch = [x for x in par.get("missingInSchematic") or [] if keep(x)]
    if on_board or in_sch:
        parts = []
        if on_board:
            parts.append(f"{len(on_board)} not on the board ({', '.join(on_board[:6])})")
        if in_sch:
            parts.append(f"{len(in_sch)} not in the schematic ({', '.join(in_sch[:6])})")
        return Outcome(
            _severity(ctx, CHECKS_BY_ID["parity"], True),
            "; ".join(parts),
            {"missingOnBoard": len(on_board), "missingInSchematic": len(in_sch)},
            fix="sync_schematic_to_board, or annotate / delete the strays",
        )
    return Outcome("PASS", "schematic and board list the same parts")


def c_copper(ctx: Ctx) -> Outcome:
    r = ctx.call("audit_copper_geometry", {"detail": "summary", "limit": 3}, check_id="copper")
    bad = _bad(r)
    if bad:
        return Outcome("ERROR", bad)
    counts = {k: int(v) for k, v in (r.get("counts") or {}).items() if isinstance(v, (int, float))}
    nets = r.get("topNets") or {}
    return _baseline_outcome(
        ctx,
        CHECKS_BY_ID["copper"],
        counts,
        "same-net debris items",
        fix="normalize_copper(dryRun=true), then normalize_copper",
        top=[f"{n} {c}" for n, c in list(nets.items())[:5]],
    )


def c_bodies(ctx: Ctx) -> Outcome:
    r = ctx.call("check_placement_clearance", {}, check_id="bodies")
    bad = _bad(r)
    if bad:
        return Outcome("ERROR", bad)
    summary = {k: int(v) for k, v in (r.get("summary") or {}).items() if k != "text_overlap"}
    real = {k: v for k, v in summary.items() if v}
    tops = [
        f"{v.get('type')} {v.get('a')}/{v.get('b') or v.get('zone') or ''}"
        for v in (r.get("violations") or [])
        if v.get("type") != "text_overlap"
    ][:5]
    if real:
        return _baseline_outcome(
            ctx,
            CHECKS_BY_ID["bodies"],
            real,
            "body / pad / keep-out conflicts",
            fix="move the parts (or, when intended, accept them with setBaseline)",
            top=tops,
            strict=True,
        )
    return Outcome("PASS", "no body, pad or keep-out conflicts (silk text overlaps ignored)")


def c_courtyards(ctx: Ctx) -> Outcome:
    r = ctx.call("check_courtyard_overlaps", {}, check_id="courtyards")
    bad = _bad(r)
    if bad:
        return Outcome("ERROR", bad)
    ov = r.get("overlaps") or []
    if ov:
        tops = [f"{o.get('ref1') or o.get('a')}/{o.get('ref2') or o.get('b')}" for o in ov[:5]]
        return Outcome(
            _severity(ctx, CHECKS_BY_ID["courtyards"], True),
            f"{len(ov)} courtyard overlaps",
            {"overlaps": len(ov)},
            tops,
        )
    return Outcome(
        "PASS", "no courtyard overlaps (edge overhangs are judged by the mechanical check)"
    )


def c_mechanical(ctx: Ctx) -> Outcome:
    r = ctx.call("check_mechanical", {"detail": "summary", "limit": 5}, check_id="mechanical")
    bad = _bad(r)
    if bad:
        if "rule" in bad.lower():
            return Outcome(
                "WARN",
                "no mechanical rules saved (connectors facing their edges, overhangs)",
                fix="check_mechanical rules:[...] save:true",
            )
        return Outcome("ERROR", bad)
    n = int(r.get("violationsCount") or 0)
    if n:
        tops = [str(v.get("message") or v)[:120] for v in (r.get("violations") or [])[:5]]
        return Outcome(
            _severity(ctx, CHECKS_BY_ID["mechanical"], True),
            f"{n} mechanical rule violations",
            {"violations": n},
            tops,
        )
    return Outcome("PASS", str(r.get("message") or "mechanical rules pass")[:160])


def c_escapes(ctx: Ctx) -> Outcome:
    r = ctx.call("audit_escapes", {"detail": "summary"}, check_id="escapes")
    bad = _bad(r)
    if bad:
        return Outcome("ERROR", bad)
    boxed = int(r.get("boxed") or 0)
    short = r.get("shortSides") or []
    if boxed or short:
        return Outcome(
            _severity(ctx, CHECKS_BY_ID["escapes"], True),
            f"{boxed} boxed pins, {len(short)} short package sides",
            {"boxed": boxed},
            fix="re-place or unlock the walls before spending router time (route_tiers gates on this)",
        )
    return Outcome("PASS", "every fine-pitch pin has a way out")


def c_crystal(ctx: Ctx) -> Outcome:
    r = ctx.call("check_crystal", {"detail": "summary", "limit": 5}, check_id="crystal")
    bad = _bad(r)
    if bad:
        return Outcome("ERROR", bad)
    c = r.get("counts") or {}
    crossed, flagged = int(c.get("crossed") or 0), int(c.get("flagged") or 0)
    tops = [
        f"{x.get('ref')}: {'; '.join(x.get('problems') or [])}"
        for x in (r.get("crystals") or [])
        if x.get("problems")
    ][:5]
    if crossed:
        return Outcome(
            _severity(ctx, CHECKS_BY_ID["crystal"], True),
            f"{crossed} crystal(s) with crossed XI/XO",
            {"crossed": crossed, "flagged": flagged},
            tops,
            fix="turn the crystal 180 degrees",
        )
    if flagged:
        return _baseline_outcome(
            ctx, CHECKS_BY_ID["crystal"], {"flagged": flagged}, "crystals flagged", top=tops
        )
    return Outcome("PASS", f"{int(c.get('checked') or 0)} crystal(s) fine")


def c_decaps(ctx: Ctx) -> Outcome:
    r1 = ctx.call("check_decap_orientation", {"detail": "summary", "limit": 5}, check_id="decaps")
    r2 = ctx.call("check_support_proximity", {"detail": "summary", "limit": 5}, check_id="decaps")
    for r in (r1, r2):
        bad = _bad(r)
        if bad:
            return Outcome("ERROR", bad)
    counts = {
        "swapped": int((r1.get("counts") or {}).get("swapped") or 0),
        "tooFar": int(r2.get("tooFarCount") or 0),
    }
    tops = [str(s.get("fix") or "") for s in (r1.get("swapped") or [])[:3]]
    tops += [
        f"{t.get('part')} {t.get('distanceMm')} mm from {t.get('ic')}.{t.get('pin')}"
        for t in (r2.get("tooFar") or [])[:3]
    ]
    return _baseline_outcome(
        ctx,
        CHECKS_BY_ID["decaps"],
        counts,
        "support-part issues",
        top=tops,
        fix="rotate swapped caps; move far caps or waive them in standards.yaml",
    )


def c_standards(ctx: Ctx) -> Outcome:
    r = ctx.call("check_standards", {"detail": "summary", "limit": 5}, check_id="standards")
    bad = _bad(r)
    if bad:
        if "profile" in bad.lower():
            return Outcome("SKIP", "no standards profile (standards.yaml) for this project")
        return Outcome("ERROR", bad)
    sev = (r.get("counts") or {}).get("by_severity") or {}
    errors, warnings = int(sev.get("error") or 0), int(sev.get("warning") or 0)
    tops = [str(i.get("message"))[:120] for i in (r.get("items") or [])[:5]]
    waived = r.get("waived")
    if isinstance(waived, dict):
        waived = waived.get("count")
    elif isinstance(waived, list):
        waived = len(waived)
    tail = f", {waived} waived" if waived else ""
    if errors:
        return Outcome(
            _severity(ctx, CHECKS_BY_ID["standards"], True),
            f"{errors} errors, {warnings} warnings{tail}",
            {"errors": errors, "warnings": warnings},
            tops,
        )
    out = _baseline_outcome(
        ctx, CHECKS_BY_ID["standards"], {"warnings": warnings}, "warnings", top=tops
    )
    out.line = "0 errors, " + out.line + tail
    return out


def _paths_file(ctx: Ctx) -> Optional[str]:
    for name in ("power_paths.json", "power_paths.yaml"):
        p = ctx.project_dir / name
        if p.is_file():
            return str(p)
    return None


def c_current(ctx: Ctx) -> Outcome:
    params: Dict[str, Any] = {"detail": "summary", "limit": 5}
    paths = _paths_file(ctx)
    if paths:
        params["pathsFile"] = paths
    elif not ctx.check_params.get("current"):
        return Outcome(
            "SKIP",
            "no power_paths.json next to the project (and no designAudit params.current)",
            fix="list the high-current paths in power_paths.json",
        )
    r = ctx.call("check_current", params, check_id="current")
    bad = _bad(r)
    if bad:
        return Outcome("ERROR", bad)
    s = r.get("summary") or {}
    flagged = int(s.get("flagged") or 0)
    dt = float((r.get("settings") or {}).get("deltaT") or 10)
    tops = [
        str(p.get("hint"))[:140] for p in (r.get("paths") or []) if p.get("status") == "flagged"
    ][:5]
    out = _baseline_outcome(
        ctx,
        CHECKS_BY_ID["current"],
        {"flagged": flagged},
        "flagged",
        top=tops,
        fix="widen the bottleneck or add vias; or set designAudit params.current.deltaT",
    )
    out.line = f"{int(s.get('paths') or 0)} paths at {dt:g} C rise: " + out.line
    return out


def c_route_quality(ctx: Ctx) -> Outcome:
    r = ctx.call("route_audit", {"detail": "summary", "limit": 3}, check_id="route_quality")
    bad = _bad(r)
    if bad:
        return Outcome("ERROR", bad)
    uw = r.get("underWidth") or {}
    vip = r.get("viaInPad") or {}
    counts = {
        "underWidthSegments": int(uw.get("segments") or 0),
        "viaInPadOtherNet": int(vip.get("otherNet") or 0),
        "viaInPadDrillInside": int(vip.get("drillInside") or 0),
    }
    if counts["viaInPadOtherNet"]:
        return Outcome(
            _severity(ctx, CHECKS_BY_ID["route_quality"], True),
            f"{counts['viaInPadOtherNet']} vias in another net's pad",
            counts,
            fix="fix_via_in_pad",
        )
    out = _baseline_outcome(
        ctx,
        CHECKS_BY_ID["route_quality"],
        counts,
        "route-quality items",
        top=[f"{n} {mm} mm under width" for n, mm in list((uw.get("byNet") or {}).items())[:4]],
        fix="widen_class / neck-down rules; fix_via_in_pad for drill-inside vias",
    )
    return out


def c_models(ctx: Ctx) -> Outcome:
    r = ctx.call("check_3d_models", {"detail": "summary", "limit": 5}, check_id="models")
    bad = _bad(r)
    if bad:
        return Outcome("ERROR", bad)
    c = r.get("counts") or {}
    missing = int(c.get("missing") or 0)
    tops = [f"{m.get('refs')}: {m.get('footprint')}" for m in (r.get("missing") or [])[:4]]
    if missing:
        return Outcome(
            "WARN",
            f"{missing} footprint(s) with a missing 3D model file",
            {"missing": missing},
            tops,
            fix="localize_footprint / import the model; cosmetic for the PCB, but JLC's preview shows a box",
        )
    return Outcome(
        "PASS",
        f"{int(c.get('ok') or 0)} models resolve, {int(c.get('none') or 0)} footprints have none",
    )


def c_outline(ctx: Ctx) -> Outcome:
    from utils.board_outlines import board_outlines

    board = getattr(ctx.iface, "board", None)
    if board is None:
        return Outcome("SKIP", "no board in memory")
    try:
        n = len(board_outlines(board))
    except Exception as exc:
        return Outcome("ERROR", f"outline scan: {exc}")
    if n <= 1:
        return Outcome("PASS", "one board outline")
    panel = ctx.panel_path()
    if panel and Path(panel).is_file():
        return Outcome("PASS", f"{n} outlines; ordered as the panel {Path(panel).name}")
    return Outcome(
        "FAIL" if ctx.at_least("preorder") else "INFO",
        f"{n} separate board outlines and no panel recorded",
        {"outlines": n},
        fix="panelize (or order each outline as its own design), then pass panelPath",
    )


def c_panel(ctx: Ctx) -> Outcome:
    panel = ctx.panel_path()
    if not panel:
        return Outcome("SKIP", "no panel (designAudit panelPath)")
    if not Path(panel).is_file():
        return Outcome("FAIL", f"panel {panel} does not exist")
    try:
        from commands.panelize import panel_staleness

        st = panel_staleness(panel)
    except Exception as exc:
        return Outcome("ERROR", f"panel_staleness: {exc}")
    if not st:
        return Outcome(
            "WARN",
            "panel has no recorded sources: cannot tell whether it is stale",
            fix="rebuild it with panelize (it records its sources)",
        )
    if st.get("stale"):
        what = "; ".join(str(s)[:100] for s in (st.get("lines") or st.get("changed") or [])[:3])
        return Outcome(
            "FAIL", f"panel is older than its source board(s): {what}", fix="rebuild_panel"
        )
    return Outcome("PASS", f"panel {Path(panel).name} matches its sources")


def c_imported(ctx: Ctx) -> Outcome:
    from commands.pinmap_review import PinmapReview

    r = PinmapReview(ctx.iface).audit_imported_footprints(
        {"boardPath": ctx.board_path, "limit": 200}
    )
    ctx.cache["pinmap"] = r
    bad = _bad(r)
    if bad:
        return Outcome("ERROR", bad)
    c = r.get("counts") or {}
    open_n = int(c.get("unreviewed") or 0) + int(c.get("changed") or 0)
    total = sum(int(v) for v in c.values())
    if not total:
        return Outcome("PASS", "no imported footprints")
    tops = [
        f"{p['refs'][0]} {p['footprint']} {p['lcsc']}: {p['status']}"
        for p in r.get("parts") or []
        if p["status"] in ("unreviewed", "changed")
    ][:8]
    if open_n:
        return Outcome(
            _severity(ctx, CHECKS_BY_ID["imported"], True),
            f"{open_n} of {total} imported footprint(s) not reviewed against the maker's drawing",
            {"open": open_n},
            tops,
            fix="audit_imported_footprints datasheets:true, compare, record reviews",
        )
    issues = int(c.get("issue") or 0)
    bring = int(c.get("bringup") or 0)
    return Outcome(
        "PASS",
        f"{total} imported footprint(s) reviewed ({issues} known issue(s), {bring} for bring-up)",
        {"issues": issues, "bringup": bring},
    )


def c_bringup(ctx: Ctx) -> Outcome:
    r = ctx.cache.get("pinmap")
    if r is None:
        from commands.pinmap_review import PinmapReview

        r = PinmapReview(ctx.iface).audit_imported_footprints(
            {"boardPath": ctx.board_path, "limit": 200}
        )
    items = [
        f"{p['refs'][0]} ({p['status']}): {p.get('note', '')[:140]}"
        for p in r.get("parts") or []
        if p.get("status") in ("bringup", "issue")
    ]
    if not items:
        return Outcome("PASS", "nothing left for bring-up from the pin-map reviews")
    return Outcome(
        "INFO",
        f"{len(items)} item(s) to check or work around on the first board",
        {"items": len(items)},
        items[:10],
    )


def c_order(ctx: Ctx) -> Outcome:
    target = ctx.panel_path() or ctx.board_path
    r = ctx.call("order_check", {"boardPath": target}, check_id="order")
    bad = _bad(r)
    if bad:
        return Outcome("ERROR", bad)
    fails = [c.get("line", "") for c in r.get("conditions") or [] if not c.get("ok")]
    if r.get("ready"):
        return Outcome("PASS", f"READY TO ORDER ({Path(target).name})")
    return Outcome(
        "FAIL",
        f"{len(fails)} order condition(s) fail for {Path(target).name}",
        {"failing": len(fails)},
        [f[:160] for f in fails],
    )


def c_git(ctx: Ctx) -> Outcome:
    sch = ctx.schematic_path()
    files = [ctx.board_path] + ([sch] if sch else [])
    try:
        out = subprocess.run(
            ["git", "status", "--porcelain", "--", *files],
            cwd=str(ctx.project_dir),
            capture_output=True,
            text=True,
            timeout=15,
            stdin=subprocess.DEVNULL,
            creationflags=windows_no_console_flags(),
        )
    except (OSError, subprocess.SubprocessError):
        return Outcome("SKIP", "git not available")
    if out.returncode != 0:
        return Outcome("SKIP", "not a git repository")
    dirty = [line[3:] for line in out.stdout.splitlines() if line.strip()]
    if dirty:
        return Outcome(
            "INFO",
            f"uncommitted: {', '.join(Path(d).name for d in dirty[:4])}",
            fix="commit (or snapshot) before ordering, so the order matches a revision",
        )
    return Outcome("PASS", "board and schematic committed")


CHECKS: List[Check] = [
    Check(
        "session",
        "board in memory vs file",
        "placement",
        None,
        "kicad_execute save:false keeps edits in memory, but DRC, exports and fab_package read the file; "
        "refill_zones once wrote the file inside a save:false program (MCP_ISSUES #113/#114)",
        c_session,
    ),
    Check(
        "rules_files",
        "project rules beside every checked board",
        "placement",
        "preorder",
        "kicad-cli on a copied or panel board without its .kicad_pro/.kicad_dru silently uses default 0.2 mm "
        "rules (kicad-mcp-env)",
        c_rules_files,
    ),
    Check(
        "erc",
        "ERC",
        "placement",
        "placement",
        "ERC errors are wiring faults; warnings are baselined",
        c_erc,
        baseline=True,
    ),
    Check(
        "parity",
        "schematic/board parity",
        "placement",
        "placement",
        "parts missing on either side ship a board that does not match its schematic",
        c_parity,
    ),
    Check(
        "bodies",
        "exact body / pad / keep-out conflicts",
        "placement",
        "placement",
        "bounding-box checks gave 51 false overlaps on v3 (#124/#134); silk text overlaps are not conflicts",
        c_bodies,
        slow=False,
        baseline=True,
    ),
    Check(
        "courtyards",
        "courtyard overlaps",
        "placement",
        "placement",
        "exact courtyard polygons, as DRC sees them",
        c_courtyards,
    ),
    Check(
        "mechanical",
        "connectors at their edges, intentional overhangs",
        "placement",
        "placement",
        "jacks, USB and the BT antenna must face and overhang the right edge; the encoder slots were off (#135)",
        c_mechanical,
    ),
    Check(
        "escapes",
        "fine-pitch pin escapes",
        "placement",
        "routing",
        "on v3gg the power tier walled 27 of 40 boxed pins: no router time fixes that (#101)",
        c_escapes,
        last="routing",
    ),
    Check(
        "crystal",
        "crystal pad order and links",
        "placement",
        "placement",
        "the TUSB9261 crystal was routed 22 mm with two vias until it was turned 180 degrees",
        c_crystal,
        baseline=True,
    ),
    Check(
        "decaps",
        "decap orientation and support-part distance",
        "placement",
        None,
        "swapped decaps cross their links; far support parts lose their purpose (baselined)",
        c_decaps,
        baseline=True,
    ),
    Check(
        "imported",
        "imported footprints reviewed against the maker's drawing",
        "placement",
        "preorder",
        "v3 shipped an EasyEDA RGB LED with pads 3/4 swapped (#140) and an encoder with slots 0.75 mm off "
        "(#135); DRC, parity and JLC's preview all use the same footprint, so only the drawing shows it",
        c_imported,
    ),
    Check(
        "drc",
        "DRC",
        "routing",
        "routing",
        "kicad-cli DRC with the project's rules; warnings are baselined",
        c_drc,
        slow=True,
        baseline=True,
    ),
    Check(
        "opens",
        "real opens",
        "routing",
        "preorder",
        "cross-board cable nets are expected; anything else unconnected is an open",
        c_opens,
        slow=True,
    ),
    Check(
        "copper",
        "same-net copper debris",
        "routing",
        "routing",
        "DRC-clean v3 still had ~220 stubs, overshoots and doubled routes (#131); a rise above the baseline "
        "after a routing pass is new debris",
        c_copper,
        baseline=True,
    ),
    Check(
        "current",
        "current capacity of the power paths",
        "routing",
        "preorder",
        "narrow necks on charger/boost paths; accepted necks are baselined",
        c_current,
        baseline=True,
    ),
    Check(
        "route_quality",
        "under-width copper, vias in pads",
        "routing",
        "preorder",
        "widening passes and fan-outs left under-width necks and drill-inside vias",
        c_route_quality,
        slow=True,
        baseline=True,
    ),
    Check(
        "standards",
        "project standards profile",
        "routing",
        "preorder",
        "fab minimums, GND vias, decoupling distances, waivers with reasons",
        c_standards,
        baseline=True,
    ),
    Check(
        "models",
        "3D models resolve",
        "preorder",
        None,
        "a missing model is cosmetic on the PCB but shows as a box in JLC's preview",
        c_models,
    ),
    Check(
        "outline",
        "one orderable outline",
        "preorder",
        "preorder",
        "fab_package called a design with two loose outlines ready to order (#132)",
        c_outline,
    ),
    Check(
        "panel",
        "panel not older than its sources",
        "preorder",
        "preorder",
        "the MCU swap was edited into 4 files by hand; a stale panel would have shipped the old part (#139)",
        c_panel,
    ),
    Check(
        "bringup",
        "bring-up list",
        "preorder",
        None,
        "what a drawing could not prove goes to the first-board checks (slim SATA pin 1, G/B swap)",
        c_bringup,
    ),
    Check(
        "git",
        "design committed",
        "preorder",
        None,
        "an order should match a revision you can find again",
        c_git,
    ),
    Check(
        "order",
        "order-readiness gate",
        "order",
        "order",
        "live stock (#136), preview rotations (#137), fees, hand-solder sourcing, package freshness (#28)",
        c_order,
    ),
]
CHECKS_BY_ID = {c.id: c for c in CHECKS}


# --------------------------------------------------------------------------- #
# The tool
# --------------------------------------------------------------------------- #


class DesignAudit:
    def __init__(self, iface: Any) -> None:
        self.iface = iface

    def design_audit(self, params: Dict[str, Any]) -> Dict[str, Any]:
        from utils import mcp_project_settings as settings

        stage = str(params.get("stage") or "preorder").lower()
        if stage == "all":
            stage = "order"
        if stage not in STAGES:
            return _fail(f"stage must be one of {', '.join(STAGES)} (or all)")
        board_path = params.get("boardPath")
        if not board_path:
            try:
                board_path = self.iface._current_board_path()
            except Exception:
                board_path = None
        if not board_path or not Path(str(board_path)).is_file():
            return _fail("No board: open a project (open_project) or pass boardPath")
        board_path = str(board_path)
        schematic_path = params.get("schematicPath")
        if schematic_path and not Path(str(schematic_path)).is_file():
            return _fail(f"schematicPath not found: {schematic_path}")
        if params.get("list"):
            return {
                "success": True,
                "checks": [
                    {
                        "id": c.id,
                        "title": c.title,
                        "from": c.first,
                        "failsFrom": c.fail_from,
                        "until": c.last,
                        "lesson": c.lesson,
                    }
                    for c in CHECKS
                ],
            }

        ctx = Ctx(self.iface, stage, params, board_path)
        if params.get("panelPath"):
            ctx.audit_settings["panelPath"] = str(params["panelPath"])
        only = set(params.get("checks") or [])
        skip = set(params.get("skip") or []) | set(ctx.audit_settings.get("skip") or [])
        unknown = sorted((only | set(params.get("skip") or [])) - set(CHECKS_BY_ID))
        if unknown:
            return _fail(
                f"unknown check id(s): {', '.join(unknown)}; design_audit list:true lists them"
            )
        si = _stage_index(stage)
        started = time.time()
        budget = float(params.get("maxSeconds") or 0)
        results: List[Dict[str, Any]] = []
        for chk in CHECKS:
            in_stage = _stage_index(chk.first) <= si <= _stage_index(chk.last)
            if only and chk.id not in only:
                continue
            if not only and not in_stage:
                continue
            row: Dict[str, Any] = {"id": chk.id, "title": chk.title}
            if chk.id in skip:
                row.update(status="SKIP", line="skipped (designAudit skip / skip param)")
            elif params.get("quick") and chk.slow:
                row.update(status="SKIP", line="skipped (quick)")
            elif budget and time.time() - started > budget:
                row.update(status="SKIP", line=f"skipped (maxSeconds {budget:g} used up)")
            else:
                try:
                    oc = chk.run(ctx)
                except Exception as exc:  # one broken check must not hide the others
                    logger.exception(f"design_audit {chk.id}")
                    oc = Outcome("ERROR", f"{type(exc).__name__}: {exc}")
                row.update(status=oc.status, line=oc.line)
                if oc.counts:
                    row["counts"] = oc.counts
                if oc.top:
                    row["top"] = oc.top[: int(params.get("top") or 5)]
                if oc.fix and oc.status in ("FAIL", "WARN", "ERROR", "INFO"):
                    row["fix"] = oc.fix.strip()
                if oc.status in ("FAIL", "WARN") or params.get("detail") == "full":
                    row["why"] = chk.lesson
            results.append(row)

        statuses = [r["status"] for r in results]
        verdict = (
            "FAIL"
            if "FAIL" in statuses
            else "INCOMPLETE" if "ERROR" in statuses else "WARN" if "WARN" in statuses else "PASS"
        )
        lines = [
            f"{r['status']:<5} {r['id']}: {r['line']}"
            for r in sorted(
                results,
                key=lambda r: (
                    STATUS_ORDER.get(r["status"], 9),
                    CHECKS.index(CHECKS_BY_ID[r["id"]]),
                ),
            )
        ]
        tally = {s: statuses.count(s) for s in STATUS_ORDER if statuses.count(s)}
        head = (
            f"design_audit {stage}: {verdict} - "
            + ", ".join(f"{n} {s}" for s, n in tally.items())
            + f" ({time.time() - started:.0f} s, {Path(board_path).name})"
        )

        data = settings.load(board_path)
        audit = dict(data.get(SETTINGS_KEY) or {})
        if params.get("panelPath"):
            audit["panelPath"] = str(params["panelPath"])
        if params.get("persistParams") and params.get("params"):
            merged = dict(audit.get("params") or {})
            for k, v in params["params"].items():
                merged[k] = dict(merged.get(k) or {}, **(v or {}))
            audit["params"] = merged
        if params.get("setBaseline"):
            base = dict(audit.get("baseline") or {})
            for r in results:
                if (
                    CHECKS_BY_ID[r["id"]].baseline
                    and r.get("counts")
                    and r["status"] in ("PASS", "WARN", "FAIL")
                ):
                    base[r["id"]] = {
                        k: v for k, v in r["counts"].items() if isinstance(v, (int, float))
                    }
            audit["baseline"] = base
            audit["baselineAt"] = time.strftime("%Y-%m-%dT%H:%M")
        audit["last"] = {
            "at": time.strftime("%Y-%m-%dT%H:%M"),
            "stage": stage,
            "verdict": verdict,
            "lines": lines[:40],
        }
        data[SETTINGS_KEY] = audit
        try:
            settings.save(board_path, data)
        except OSError as exc:
            logger.warning(f"design_audit: settings not saved: {exc}")

        out: Dict[str, Any] = {
            "success": True,
            "verdict": verdict,
            "stage": stage,
            "message": head + "\n" + "\n".join(lines),
            "checks": results,
            "seconds": round(time.time() - started, 1),
        }
        if params.get("setBaseline"):
            out["baselineRecorded"] = sorted(audit.get("baseline") or {})
        if params.get("detail") == "full":
            out["timings"] = ctx.timings
        if params.get("reportPath"):
            out["reportPath"] = write_report(
                str(params["reportPath"]), board_path, stage, verdict, head, results
            )
        return out


def write_report(
    path: str,
    board_path: str,
    stage: str,
    verdict: str,
    head: str,
    results: Sequence[Dict[str, Any]],
) -> str:
    """A markdown report: the verdict, one table row per check, then details and lessons."""
    p = Path(path)
    if not p.is_absolute():
        p = Path(board_path).parent / p
    p.parent.mkdir(parents=True, exist_ok=True)
    rows = ["| Status | Check | Result |", "|---|---|---|"]
    for r in results:
        rows.append(f"| {r['status']} | {r['id']} | {str(r['line']).replace('|', '/')} |")
    details = []
    for r in results:
        if r["status"] in ("FAIL", "WARN", "ERROR", "INFO") and (
            r.get("top") or r.get("fix") or r.get("why")
        ):
            details.append(f"### {r['status']} {r['id']}: {r['title']}")
            for t in r.get("top") or []:
                details.append(f"- {t}")
            if r.get("fix"):
                details.append(f"- **Fix:** {r['fix']}")
            if r.get("why"):
                details.append(f"- **Why this check exists:** {r['why']}")
            details.append("")
    text = "\n".join(
        [
            f"# Design audit: {Path(board_path).name}, stage {stage}",
            "",
            f"**{verdict}**: {head}",
            "",
            *rows,
            "",
            "## Details",
            "",
            *details,
        ]
    )
    p.write_text(text + "\n", encoding="utf-8", newline="\n")
    return str(p)


def design_audit_routes(iface: Any) -> Dict[str, Any]:
    return {"design_audit": DesignAudit(iface).design_audit}
