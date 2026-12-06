"""``route_board``: the routing pipeline as one async job (MCP_UPGRADE_SPEC 3.6, section 1).

Stage B (global routing) and Stage C (finishing, keep-if-better per step) of the lab's
``tools/finish_chain.sh`` as one background job with a progress log:

1. **Stage** (main thread): the in-memory board is written to ``<workDir>/source``.
2. **Stage B** (``skipGlobal`` false): ``autoroute`` runs as its own async job on the whole
   board (``attempts`` real Freerouting runs side by side, ``budgetGlobal`` seconds each,
   graded by real opens -> DRC -> under-width, ``signalLayers``) with ``keepAttemptBoards``,
   so the ``finishTopK`` best attempts' boards come back. ``skipGlobal`` finishes the current
   routing instead (one candidate).
3. **Stage C**: every candidate is finished **in parallel** on the worker pool
   (``utils.worker_pool``: one hidden backend process per candidate, on its own copy). In
   each process :func:`run_candidate` runs the ``finish`` stages in order; each stage takes a
   checkpoint, runs its tool through the dispatcher by name, measures the board once
   (``utils.keep_rule.measure``: KiCad DRC with refilled zones; the "after" is the next
   stage's "before") and keeps or reverts it by the keep rule (completion stages need fewer
   real opens, quality stages no more opens or DRC errors). A stage whose tool is missing from
   this build is skipped with a note; a stage that raises is reverted and logged, and the chain
   goes on. One JSONL line per stage ``{run, candidate, stage, before, after, kept, reason,
   seconds}`` goes to the candidate's log, which the job copies into ``logFile``; with
   ``keepStates`` the board after every kept stage is saved under ``<workDir>/states``.
4. **Pick**: the candidate with the fewest real opens, then DRC errors, then under-width mm,
   then vias. Its final board is written into the open board by ``job_apply`` (snapshot
   first, refused when the board changed since the start unless ``importAnyway``).

``job_cancel`` stops between stages: the candidates finish the stage they are in (a candidate
still busy ``CANCEL_GRACE_SEC`` later is killed with its process tree) and the job ends with
the best state so far, which ``job_apply`` can still write. Cancelling during Stage B stops
Freerouting early and keeps its best route unfinished.

Stage -> tool (``STAGES``)::

    slivers       repair_slivers
    targeted      plan_escapes {onlyBare, fixedAll, commit} (when the build has it), then
                  route_connection per open net (keepIf fewerUnconnected, up to 6 tries),
                  then route_nets on what is left; cable nets excluded (lab e6.targeted_finish)
    cableNets     the same A* on the open cable nets: each board's own piece (cross-board
                  pairs are skipped by the A* tools; lab e12_cable.py)
    completeOpens complete_opens {rounds: 2, corridor: true}
    corridors     the corridor windows for long opens: covered by completeOpens' corridor
                  option (a no-op with a note), else complete_opens {corridor: true}. These are
                  not the power corridors (powerFinish).
    boxedPins     resolve_boxed_pins {sourceBoard: templateSource}
    widen         widen_tracks {toClassWidth: true}
    viaInPad      fix_via_in_pad {mode: 'auto'}
    powerFinish   power_finish {pathsFile|paths: powerPaths} (always last: spec A9)
"""

from __future__ import annotations

import fnmatch
import hashlib
import json
import logging
import os
import re
import shutil
import sys
import tempfile
import time
from datetime import datetime
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

logger = logging.getLogger("kicad_interface")

# --------------------------------------------------------------------------- stages

STAGE_ORDER = (
    "slivers",
    "targeted",
    "cableNets",
    "completeOpens",
    "corridors",
    "boxedPins",
    "widen",
    "viaInPad",
    "powerFinish",
    "normalize",
)
DEFAULT_FINISH = [
    "slivers",
    "targeted",
    "cableNets",
    "completeOpens",
    "corridors",
    "boxedPins",
    "slivers",
    "widen",
    "viaInPad",
    "powerFinish",
]
#: The tool each stage needs (its availability decides whether the stage runs).
STAGE_TOOLS = {
    "slivers": "repair_slivers",
    "targeted": "route_connection",
    "cableNets": "route_connection",
    "completeOpens": "complete_opens",
    "corridors": "complete_opens",
    "boxedPins": "resolve_boxed_pins",
    "widen": "widen_tracks",
    "viaInPad": "fix_via_in_pad",
    "powerFinish": "power_finish",
    "normalize": "normalize_copper",
}
#: Stages judged by the completion rule (fewer real opens); the rest are quality stages.
COMPLETION_STAGES = {"targeted", "cableNets", "completeOpens", "corridors", "boxedPins"}
#: Quality stages that must also improve this metric (else a no-op change is reverted).
SECONDARY = {"widen": "underWidthMm", "viaInPad": "viaInPad"}

DEFAULT_BUDGET_GLOBAL = 7200.0
DEFAULT_ATTEMPTS = 4
DEFAULT_TOP_K = 2
#: Finishing time per candidate; no new stage starts after it (the job is killed 30 min later).
DEFAULT_FINISH_BUDGET = 4 * 3600.0
FINISH_KILL_MARGIN = 1800.0
#: After job_cancel, how long a candidate may finish its current stage before it is killed.
CANCEL_GRACE_SEC = 600.0
POLL_SEC = 2.0
MAX_TOP_K = 8

#: Default hot-loop nets for the final audit: switch nodes and bootstrap nets (in a power class
#: when the board has power classes).
HOT_NET_RE = re.compile(r"(?i)(^|[_/.\-])(SW|LX|PH|PHASE|BST|BTST|BOOT)\d*$")
MAX_HOT_NETS = 12

_METRIC_KEYS = ("realOpens", "drcErrorCount", "underWidthMm", "viaInPad", "vias", "trackMm")


def _fail(message: str, **extra: Any) -> Dict[str, Any]:
    return {"success": False, "message": message, **extra}


def _num(v: Any) -> float:
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        return float("inf")
    return float(v)


def brief_metrics(m: Optional[Mapping[str, Any]]) -> Optional[Dict[str, Any]]:
    """The keep-rule metrics of a measure, compact (for log lines and replies)."""
    if not m:
        return None
    out = {k: m.get(k) for k in _METRIC_KEYS if m.get(k) is not None}
    if m.get("crossesBoards"):
        out["crossesBoards"] = m["crossesBoards"]
    if m.get("error"):
        out["error"] = str(m["error"])[:200]
    return out


def rank_key(final: Optional[Mapping[str, Any]]) -> Tuple[float, ...]:
    """Candidate order (lower is better): real opens, DRC errors, under-width mm, vias."""
    f = final or {}
    return (
        _num(f.get("realOpens")),
        _num(f.get("drcErrorCount")),
        _num(f.get("underWidthMm")),
        _num(f.get("vias")),
    )


def _reply_brief(reply: Any, keys: Sequence[str] = ()) -> Dict[str, Any]:
    """success / message (and a few named keys) of a tool reply."""
    if not isinstance(reply, dict):
        return {"value": str(reply)[:200]}
    out: Dict[str, Any] = {"success": reply.get("success", True) is not False}
    msg = reply.get("message")
    if msg:
        out["message"] = str(msg)[:240]
    for key in keys:
        if reply.get(key) is not None:
            out[key] = reply[key]
    if not out["success"] and reply.get("errorDetails"):
        out["errorDetails"] = str(reply["errorDetails"])[:240]
    return out


# --------------------------------------------------------------------------- config


def _stage_params(cfg: Mapping[str, Any], stage: str) -> Dict[str, Any]:
    return dict((cfg.get("stages") or {}).get(stage) or {})


def parse_config(params: Mapping[str, Any], board_path: str) -> Dict[str, Any]:
    """Validated route_board options (raises ValueError)."""
    board_path = os.path.abspath(board_path)
    board_dir = os.path.dirname(board_path)
    stem = os.path.splitext(os.path.basename(board_path))[0]
    warnings: List[str] = []

    def number(key: str, default: float, minimum: float = 0.0) -> float:
        value = params.get(key)
        if value is None:
            return float(default)
        try:
            out = float(value)
        except (TypeError, ValueError):
            raise ValueError(f"{key} must be a number")
        if out <= minimum:
            raise ValueError(f"{key} must be > {minimum:g}")
        return out

    def integer(key: str, default: int, lo: int, hi: int) -> int:
        value = params.get(key)
        if value is None:
            return default
        if isinstance(value, bool):
            raise ValueError(f"{key} must be an integer")
        try:
            out = int(value)
        except (TypeError, ValueError):
            raise ValueError(f"{key} must be an integer")
        if out < lo or out > hi:
            raise ValueError(f"{key} must be between {lo} and {hi}")
        return out

    finish = params.get("finish")
    if finish is None:
        finish = list(DEFAULT_FINISH)
    if not isinstance(finish, list) or not all(isinstance(s, str) for s in finish):
        raise ValueError("finish must be a list of stage names")
    unknown = [s for s in finish if s not in STAGE_TOOLS]
    if unknown:
        raise ValueError(f"unknown finish stages {unknown}; known: {list(STAGE_ORDER)}")
    if "powerFinish" in finish and finish[-1] != "powerFinish":
        finish = [s for s in finish if s != "powerFinish"] + ["powerFinish"]
        warnings.append(
            "powerFinish moved to the end of finish: power corridors must be poured last, after "
            "every rip-and-reroute stage (spec A9)"
        )
    stages = params.get("stages") or {}
    if not isinstance(stages, dict):
        raise ValueError("stages must be an object {stage: {param: value}}")
    for key, value in stages.items():
        if key not in STAGE_TOOLS and key != "global":
            raise ValueError(f"stages: unknown stage {key!r} (stages or 'global')")
        if not isinstance(value, dict):
            raise ValueError(f"stages.{key} must be an object of parameters")
    signal_layers = params.get("signalLayers", "auto")
    if signal_layers in (None, "auto"):
        signal_layers = None
    elif not isinstance(signal_layers, list) or not all(
        isinstance(x, str) and x for x in signal_layers
    ):
        raise ValueError("signalLayers must be 'auto' or a list of copper layer names")
    power_paths = params.get("powerPaths")
    if power_paths is not None:
        if isinstance(power_paths, str):
            pp = power_paths if os.path.isabs(power_paths) else os.path.join(board_dir, power_paths)
            if not os.path.isfile(pp):
                raise ValueError(f"powerPaths file not found: {pp}")
            power_paths = os.path.abspath(pp)
        elif not isinstance(power_paths, list):
            raise ValueError("powerPaths must be a path file or a list of paths")
    else:
        # power_finish looks beside the board, which in a candidate is a private copy
        from commands.power_paths import POWER_PATH_FILES

        for name in POWER_PATH_FILES:
            if os.path.isfile(os.path.join(board_dir, name)):
                power_paths = os.path.join(board_dir, name)
                break
    template = params.get("templateSource")
    if template is not None:
        if not isinstance(template, str) or not template:
            raise ValueError("templateSource must be a .kicad_pcb path")
        tp = template if os.path.isabs(template) else os.path.join(board_dir, template)
        if not os.path.isfile(tp):
            raise ValueError(f"templateSource not found: {tp}")
        template = os.path.abspath(tp)
    hot = params.get("hotNets")
    if hot is not None and (not isinstance(hot, list) or not all(isinstance(n, str) for n in hot)):
        raise ValueError("hotNets must be a list of net names or globs")
    if params.get("async") is False:
        warnings.append("route_board always runs as a background job (async: false ignored)")
    skip_global = bool(params.get("skipGlobal", False))
    top_k = integer("finishTopK", DEFAULT_TOP_K, 1, MAX_TOP_K)
    attempts = integer("attempts", DEFAULT_ATTEMPTS, 1, 32)
    if not skip_global and top_k > attempts:
        warnings.append(f"finishTopK {top_k} > attempts {attempts}: at most {attempts} finished")
        top_k = attempts
    if skip_global and params.get("finishTopK") not in (None, 1):
        warnings.append("skipGlobal: the current routing is the only candidate (finishTopK 1)")
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    work_dir = params.get("workDir")
    if work_dir:
        work_dir = os.path.abspath(str(work_dir))
    else:
        work_dir = os.path.join(board_dir, "route_board", f"{stem}_{stamp}")
    log_file = params.get("logFile")
    if log_file:
        log_file = str(log_file)
        if not os.path.isabs(log_file):
            log_file = os.path.join(board_dir, log_file)
    else:
        log_file = os.path.join(board_dir, f"{stem}.route_board.jsonl")
    if not os.path.isdir(os.path.dirname(os.path.abspath(log_file))):
        raise ValueError(f"logFile folder does not exist: {os.path.dirname(log_file)}")
    return {
        "boardPath": board_path,
        "stem": stem,
        "run": f"{stem}_{stamp}",
        "budgetGlobal": number("budgetGlobal", DEFAULT_BUDGET_GLOBAL),
        "attempts": attempts,
        "signalLayers": signal_layers,
        "finish": finish,
        "powerPaths": power_paths,
        "templateSource": template,
        "finishTopK": 1 if skip_global else top_k,
        "skipGlobal": skip_global,
        "stages": stages,
        "keepStates": params.get("keepStates", True) is not False,
        "logFile": os.path.abspath(log_file),
        "dryRun": bool(params.get("dryRun", False)),
        "workDir": work_dir,
        "finishBudget": number("finishBudget", DEFAULT_FINISH_BUDGET),
        "hotNets": hot,
        "warnings": warnings,
    }


def _corridors_covered(cfg: Mapping[str, Any]) -> bool:
    return (
        "completeOpens" in (cfg.get("finish") or [])
        and _stage_params(cfg, "completeOpens").get("corridor", True) is not False
    )


def stage_plan(cfg: Mapping[str, Any], has: Callable[..., bool]) -> List[Dict[str, Any]]:
    """What each finish stage will run, with availability notes (``has(tool, param=None)``)."""
    rows = []
    for stage in cfg["finish"]:
        tool = STAGE_TOOLS[stage]
        row: Dict[str, Any] = {
            "stage": stage,
            "tool": tool,
            "kind": "completion" if stage in COMPLETION_STAGES else "quality",
        }
        if not has(tool):
            row["skip"] = f"{tool} is not in this build"
        elif stage == "corridors" and _corridors_covered(cfg) and has("complete_opens", "corridor"):
            row["skip"] = (
                "covered by completeOpens {corridor: true} (corridor windows for long opens)"
            )
        if stage == "targeted":
            row["escapes"] = (
                "plan_escapes" if has("plan_escapes") else "skipped: plan_escapes not in build"
            )
        if stage == "boxedPins":
            row["mode"] = "template" if cfg.get("templateSource") else "joint planner"
        if stage == "powerFinish":
            row["paths"] = (
                "inferred per board"
                if cfg.get("powerPaths") is None
                else (cfg["powerPaths"] if isinstance(cfg["powerPaths"], str) else "given")
            )
        rows.append(row)
    return rows


# --------------------------------------------------------------------------- the chain (worker)


class ChainEnv:
    """What :func:`run_chain` needs from the backend it runs in (a pool worker's Code Mode,
    or a fake in tests). File bookkeeping (stop file, status) lives here."""

    def __init__(self, cfg: Mapping[str, Any]) -> None:
        self.cfg = cfg
        self._cable: Optional[set] = None

    # -- backend ---------------------------------------------------------
    def has(self, tool: str) -> bool:  # pragma: no cover - interface
        raise NotImplementedError

    def call(self, tool: str, params: Dict[str, Any]) -> Dict[str, Any]:  # pragma: no cover
        raise NotImplementedError

    def checkpoint(self, label: str) -> str:  # pragma: no cover
        raise NotImplementedError

    def revert(self, key: str) -> None:  # pragma: no cover
        raise NotImplementedError

    def measure(self) -> Dict[str, Any]:  # pragma: no cover
        raise NotImplementedError

    def fingerprint(self) -> Optional[str]:
        return None

    def save_board(self, path: str) -> bool:  # pragma: no cover
        raise NotImplementedError

    def cross_board_nets(self) -> set:
        return set()

    def final_audit(self, hot_nets: Optional[List[str]]) -> Dict[str, Any]:
        return {}

    # -- files -----------------------------------------------------------
    def cable_nets(self) -> set:
        if self._cable is None:
            try:
                self._cable = set(self.cross_board_nets())
            except Exception as exc:  # pragma: no cover - defensive
                logger.debug(f"route_board: cable nets unavailable: {exc}")
                self._cable = set()
        return self._cable

    def stop_requested(self) -> bool:
        path = self.cfg.get("stopFile")
        return bool(path) and os.path.exists(str(path))

    def status(self, info: Dict[str, Any]) -> None:
        path = self.cfg.get("statusFile")
        if not path:
            return
        try:
            tmp = str(path) + ".tmp"
            with open(tmp, "w", encoding="utf-8", newline="") as fh:
                json.dump({**info, "t": round(time.time(), 1)}, fh)
            os.replace(tmp, str(path))
        except OSError:
            pass


def _append_jsonl(path: Optional[str], row: Mapping[str, Any]) -> None:
    if not path:
        return
    with open(path, "a", encoding="utf-8", newline="") as fh:
        fh.write(json.dumps(row, default=str) + "\n")


def _open_nets(before: Mapping[str, Any]) -> List[str]:
    return [n for n in (before.get("openNets") or {}) if n and n != "?"]


def _layers(cfg: Mapping[str, Any]) -> Dict[str, Any]:
    return {"layersAllowed": list(cfg["signalLayers"])} if cfg.get("signalLayers") else {}


def _astar_nets(
    env: ChainEnv, nets: List[str], cfg: Mapping[str, Any], stage: str, defaults: Dict[str, Any]
) -> Dict[str, Any]:
    """route_connection per net (keepIf, up to ``tries`` connections each) until the net has no
    board-local missing connection or a try fails, then route_nets on the nets left."""
    sp = _stage_params(cfg, stage)
    conn = {**defaults, **_layers(cfg), **dict(sp.get("routeConnection") or {})}
    tries = int(sp.get("tries", 6))
    budget = float(sp.get("budget", 1800 if stage == "targeted" else 1200))
    t_end = time.time() + budget
    routed, closed, left = 0, [], []
    budget_hit = False
    failures: Dict[str, str] = {}
    for net in nets:
        if time.time() > t_end or env.stop_requested():
            budget_hit = budget_hit or time.time() > t_end
            left.append(net)
            continue
        done = False
        for _ in range(max(1, tries)):
            r = env.call("route_connection", {"net": net, **conn})
            if r.get("alreadyConnected"):
                done = True
                break
            if r.get("success") is False:
                why = str(r.get("errorDetails") or r.get("message") or "failed")
                failures[net] = why.strip().splitlines()[0][:120]
                break
            routed += 1
        (closed if done else left).append(net)
    info: Dict[str, Any] = {
        "nets": len(nets),
        "connectionsRouted": routed,
        "netsClosed": len(closed),
    }
    if left:
        info["netsLeft"] = left[:10]
        info["netsLeftCount"] = len(left)
    if failures:
        info["failures"] = dict(list(failures.items())[:10])
        timed = sum(1 for why in failures.values() if "time limit" in why)
        if timed:
            info["timeLimited"] = timed  # raise routeConnection.maxSeconds
    if budget_hit:
        info["budgetHit"] = f"{budget:g} s"
    rn = sp.get("routeNets", {})
    if left and rn is not False and env.has("route_nets") and not env.stop_requested():
        params = {
            "nets": left,
            "keepIf": "fewerUnconnected",
            "maxSeconds": 600,
            "iterations": 10,
            **_layers(cfg),
            **dict(rn or {}),
        }
        info["routeNets"] = _reply_brief(env.call("route_nets", params))
    return info


def _run_targeted(env: ChainEnv, before: Mapping[str, Any], cfg: Mapping[str, Any]) -> Dict:
    sp = _stage_params(cfg, "targeted")
    info: Dict[str, Any] = {}
    esc = sp.get("planEscapes", {})
    if esc is not False:
        if env.has("plan_escapes"):
            params = {"onlyBare": True, "fixedAll": True, "commit": True, **dict(esc or {})}
            info["planEscapes"] = _reply_brief(env.call("plan_escapes", params))
        else:
            info["planEscapes"] = "skipped: plan_escapes is not in this build"
    cable = env.cable_nets()
    nets = [n for n in _open_nets(before) if n not in cable]
    info.update(
        _astar_nets(
            env,
            nets,
            cfg,
            "targeted",
            {"maxSeconds": 30, "gridStep": 0.05, "keepIf": "fewerUnconnected"},
        )
    )
    if cable:
        info["cableNetsLeftOut"] = len([n for n in _open_nets(before) if n in cable])
    return info


def _run_cable(env: ChainEnv, before: Mapping[str, Any], cfg: Mapping[str, Any]) -> Dict:
    cable = env.cable_nets()
    nets = [n for n in _open_nets(before) if n in cable]
    return _astar_nets(
        env,
        nets,
        cfg,
        "cableNets",
        {"maxSeconds": 60, "gridStep": 0.05, "keepIf": "fewerUnconnected"},
    )


def _schema_params(tool: str) -> Optional[set]:
    """The parameter names this build's schema declares for ``tool`` (None: tool unknown)."""
    from commands.autoroute_pipeline import _schema_has

    if not _schema_has(tool):
        return None
    path = os.path.join(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
        "schemas",
        "generated_tool_schemas.json",
    )
    try:
        with open(path, "r", encoding="utf-8") as fh:
            entry = json.load(fh).get(tool) or {}
    except (OSError, ValueError):
        return None
    return set(((entry.get("inputSchema") or {}).get("properties") or {}).keys())


def _supported(tool: str, defaults: Dict[str, Any]) -> Dict[str, Any]:
    """Drop the default options this build's ``tool`` does not declare (a newer or older tool
    version must not fail on an option route_board passes for convenience)."""
    known = _schema_params(tool)
    if known is None:
        return dict(defaults)
    return {k: v for k, v in defaults.items() if k in known}


def _tool_stage(tool: str, defaults: Callable[[Mapping[str, Any]], Dict[str, Any]], keys=()):
    def run(env: ChainEnv, before: Mapping[str, Any], cfg: Mapping[str, Any]) -> Dict:
        stage = cfg["_stage"]
        base = _supported(tool, defaults(cfg))
        own = _stage_params(cfg, stage)
        params = {**base, **own}
        if "maxSeconds" in base and "maxSeconds" in own:
            # finishBudget still cuts the stage when the stage asks for more time
            try:
                params["maxSeconds"] = min(float(base["maxSeconds"]), float(own["maxSeconds"]))
            except (TypeError, ValueError):
                pass
        reply = env.call(tool, params)
        info = _reply_brief(reply, keys)
        if info.get("success") is False:
            info["_error"] = f"{tool} failed: {info.get('message') or 'no message'}"
        return info

    return run


def _power_defaults(cfg: Mapping[str, Any]) -> Dict[str, Any]:
    pp = cfg.get("powerPaths")
    if isinstance(pp, str):
        return {"pathsFile": pp}
    if isinstance(pp, list):
        return {"paths": pp}
    return {}


def _window_defaults(
    cfg: Mapping[str, Any], log_name: str, parallel: bool = True
) -> Dict[str, Any]:
    """Options of the window tools (complete_opens, resolve_boxed_pins) inside a pool worker:
    synchronous (a pool worker cannot start a nested pool), the run's signal layers, and their
    own window log next to the candidate's stage log. MCP_ISSUES #95: each window's
    Freerouting log under ``<candidate>/windows/``, a state after every kept window under the
    candidate's states folder, the stop file (job_cancel ends the stage at the next window) and
    the time left of finishBudget (the stage ends at the next window boundary after it).
    MCP_ISSUES #93: windows a candidate reverted are listed in ``<workDir>/reverted_windows.txt``
    and skipped by the others."""
    out: Dict[str, Any] = {"parallel": False} if parallel else {}
    if cfg.get("signalLayers"):
        out["signalLayers"] = list(cfg["signalLayers"])
    if cfg.get("stageLog"):
        cdir = os.path.dirname(str(cfg["stageLog"]))
        out["logFile"] = os.path.join(cdir, log_name)
        out["windowLogDir"] = os.path.join(cdir, "windows")
    if cfg.get("statesDir") and cfg.get("keepStates"):
        out["stateDir"] = str(cfg["statesDir"])
        out["statePrefix"] = f"{int(cfg.get('_index') or 0):02d}_{cfg.get('_stage') or 'window'}"
    if cfg.get("stopFile"):
        out["stopFile"] = str(cfg["stopFile"])
    if cfg.get("workDir"):
        out["skipWindowsFile"] = os.path.join(str(cfg["workDir"]), "reverted_windows.txt")
    deadline = cfg.get("deadline")
    if deadline:
        out["maxSeconds"] = max(10.0, float(deadline) - time.time())
    return out


def _complete_defaults(cfg: Mapping[str, Any]) -> Dict[str, Any]:
    return {"rounds": 2, "corridor": True, **_window_defaults(cfg, "complete_opens.jsonl")}


def _corridor_defaults(cfg: Mapping[str, Any]) -> Dict[str, Any]:
    return {"rounds": 1, "corridor": True, **_window_defaults(cfg, "corridors.jsonl")}


def _boxed_defaults(cfg: Mapping[str, Any]) -> Dict[str, Any]:
    out = _window_defaults(cfg, "resolve_boxed_pins.jsonl", parallel=False)
    if cfg.get("templateSource"):
        out["sourceBoard"] = cfg["templateSource"]
    return out


RUNNERS: Dict[str, Callable[[ChainEnv, Mapping[str, Any], Mapping[str, Any]], Dict]] = {
    "slivers": _tool_stage("repair_slivers", lambda c: {}, ("kept", "fixed", "repaired")),
    "targeted": _run_targeted,
    "cableNets": _run_cable,
    "completeOpens": _tool_stage(
        "complete_opens", _complete_defaults, ("kept", "windows", "openNets")
    ),
    "corridors": _tool_stage("complete_opens", _corridor_defaults, ("kept", "windows")),
    "boxedPins": _tool_stage(
        "resolve_boxed_pins", _boxed_defaults, ("kept", "jobs", "corridors", "openNets")
    ),
    "widen": _tool_stage("widen_tracks", lambda c: {"toClassWidth": True}, ("kept", "underWidth")),
    "viaInPad": _tool_stage("fix_via_in_pad", lambda c: {"mode": "auto"}, ("kept", "needsPofv")),
    "powerFinish": _tool_stage("power_finish", _power_defaults, ("kept", "current", "flags")),
    "normalize": _tool_stage(
        "normalize_copper", lambda c: {"limit": 5}, ("changed", "netsTouched", "netsRolledBack")
    ),
}


def _skip_reason(
    env: ChainEnv, stage: str, before: Mapping[str, Any], cfg: Mapping[str, Any]
) -> Optional[str]:
    tool = STAGE_TOOLS[stage]
    if not env.has(tool):
        return f"{tool} is not in this build"
    if stage == "corridors" and _corridors_covered(cfg):
        return "covered by completeOpens {corridor: true}: its corridor windows handle long opens"
    if stage in COMPLETION_STAGES and before.get("realOpens") == 0:
        return "no real opens"
    if stage == "targeted" and not [n for n in _open_nets(before) if n not in env.cable_nets()]:
        return "no open nets outside the cable nets"
    if stage == "cableNets":
        cable = env.cable_nets()
        if not cable:
            return "no cable nets (one board outline)"
        if not [n for n in _open_nets(before) if n in cable]:
            return "no open cable nets"
    if stage == "slivers" and before.get("drcErrorCount") == 0:
        return "no DRC errors"
    if stage == "widen" and before.get("underWidthMm") == 0:
        return "no power copper under class width"
    if stage == "viaInPad" and before.get("viaInPad") == 0:
        return "no vias in SMD pads"
    return None


def _current_flags(info: Mapping[str, Any], kept: bool) -> Optional[Dict[str, Any]]:
    cur = info.get("current") if isinstance(info, Mapping) else None
    if not isinstance(cur, Mapping):
        return None
    side = cur.get("after") if kept else cur.get("before")
    if not isinstance(side, Mapping):
        return None
    out: Dict[str, Any] = {"paths": side.get("paths"), "flagged": side.get("flagged")}
    if kept and info.get("flags"):
        out["flags"] = [
            {k: f.get(k) for k in ("net", "from", "to", "status", "flags", "hint") if k in f}
            for f in list(info["flags"])[:5]
            if isinstance(f, Mapping)
        ]
    return out


def run_chain(env: ChainEnv, cfg: Mapping[str, Any]) -> Dict[str, Any]:
    """Run the finish stages on the board ``env`` hosts (see module docstring). Returns the
    candidate's summary (also written to ``cfg['chainFile']``)."""
    cfg = dict(cfg)
    t_start = time.time()
    label = cfg.get("label") or "candidate"
    stages = list(cfg.get("finish") or [])
    deadline = cfg.get("deadline")
    log_path = cfg.get("stageLog")
    states = cfg.get("statesDir") if cfg.get("keepStates") else None
    if states:
        os.makedirs(states, exist_ok=True)
    best_board = cfg.get("bestBoard")
    base = {"run": cfg.get("run"), "candidate": label}
    rows: List[Dict[str, Any]] = []
    out: Dict[str, Any] = {"label": label, "stages": rows}

    def write(row: Dict[str, Any]) -> None:
        rows.append(row)
        _append_jsonl(log_path, {**base, **row})

    def save(name: Optional[str]) -> Optional[str]:
        saved = None
        if best_board:
            # Never write the kept board in place: a kill mid-save must leave the old one.
            tmp = str(best_board) + ".tmp"
            if env.save_board(tmp):
                os.replace(tmp, best_board)
        if states and name:
            saved = os.path.join(states, name + ".kicad_pcb")
            if not env.save_board(saved):
                saved = None
        return saved

    env.status({"stage": "measure", "index": 0, "of": len(stages)})
    before = env.measure()
    out["start"] = brief_metrics(before)
    if before.get("realOpens") is None:
        out["error"] = "the start board could not be measured: " + str(
            before.get("error") or "no DRC result"
        )
        save(None)
        write({"stage": "start", "after": brief_metrics(before), "error": out["error"]})
        return _finish_chain(env, cfg, out, before, None, t_start)
    state0 = save("00_start")
    write(
        {
            "stage": "start",
            "after": brief_metrics(before),
            "seconds": before.get("seconds"),
            **({"state": state0} if state0 else {}),
        }
    )
    current_flags: Optional[Dict[str, Any]] = None
    stopped = None
    for i, stage in enumerate(stages, 1):
        if env.stop_requested():
            stopped = "cancelled"
            break
        if deadline and time.time() > float(deadline):
            stopped = "finishBudget"
            break
        env.status({"stage": stage, "index": i, "of": len(stages)})
        t0 = time.time()
        kind = "completion" if stage in COMPLETION_STAGES else "quality"
        row: Dict[str, Any] = {"stage": stage, "index": i, "kind": kind}
        skip = _skip_reason(env, stage, before, cfg)
        if skip:
            row.update(kept=None, skipped=skip, before=brief_metrics(before))
            row["seconds"] = round(time.time() - t0, 1)
            write(row)
            continue
        try:
            cp = env.checkpoint(f"route_board {label} {i:02d} {stage}")
        except Exception as exc:
            row.update(kept=False, reason=f"checkpoint failed: {exc}", before=brief_metrics(before))
            row["seconds"] = round(time.time() - t0, 1)
            write(row)
            continue
        fp0 = env.fingerprint()
        info: Dict[str, Any] = {}
        error = None
        try:
            info = dict(RUNNERS[stage](env, before, {**cfg, "_stage": stage, "_index": i}) or {})
            error = info.pop("_error", None)
        except Exception as exc:
            error = f"{type(exc).__name__}: {exc}"
            logger.warning(f"route_board {label} {stage} raised: {error}")
        row["before"] = brief_metrics(before)
        if info:
            row["info"] = info
        if error:
            row.update(kept=False, reason=f"error: {error}", after=None)
            try:
                env.revert(cp)
                row["reverted"] = True
            except Exception as exc:
                row["reverted"] = False
                row["reason"] += f"; revert failed: {exc}"
                stopped = "revert failed"
        else:
            fp1 = env.fingerprint()
            if fp0 is not None and fp0 == fp1:
                row.update(kept=False, reason="the stage changed nothing", unchanged=True)
                row["after"] = brief_metrics(before)
            else:
                after = env.measure()
                from utils.keep_rule import verdict

                v = verdict(after, before, kind, SECONDARY.get(stage))
                row.update(kept=bool(v["kept"]), reason=v["reason"], after=brief_metrics(after))
                if v["kept"]:
                    before = after
                    state = save(f"{i:02d}_{stage}")
                    if state:
                        row["state"] = state
                else:
                    try:
                        env.revert(cp)
                        row["reverted"] = True
                    except Exception as exc:
                        row["reverted"] = False
                        row["reason"] += f"; revert failed: {exc}"
                        stopped = "revert failed"
            if stage == "powerFinish":
                # power_finish reports the flags of the board it leaves; when this keep rule
                # reverted its change, the flags before it apply
                on_board = bool(row.get("kept") or row.get("unchanged"))
                flags = _current_flags(info, on_board)
                if flags is None and info.get("message"):
                    flags = {"note": str(info["message"])[:200]}
                current_flags = flags or current_flags
        row["seconds"] = round(time.time() - t0, 1)
        write(row)
        if stopped:
            break
    if stopped:
        out["stopped"] = stopped
    return _finish_chain(env, cfg, out, before, current_flags, t_start)


def _finish_chain(
    env: ChainEnv,
    cfg: Mapping[str, Any],
    out: Dict[str, Any],
    current: Mapping[str, Any],
    current_flags: Optional[Dict[str, Any]],
    t_start: float,
) -> Dict[str, Any]:
    env.status({"stage": "audit", "index": len(cfg.get("finish") or []), "of": None})
    final = brief_metrics(current) or {}
    if current.get("drcErrors"):
        final["drcErrors"] = current["drcErrors"]
    if current.get("openNets"):
        final["openNets"] = dict(list((current.get("openNets") or {}).items())[:10])
    try:
        final.update(env.final_audit(cfg.get("hotNets")) or {})
    except Exception as exc:
        final["auditError"] = f"{type(exc).__name__}: {exc}"
    if current_flags is not None:
        final["currentFlags"] = current_flags
    elif "powerFinish" not in (cfg.get("finish") or []):
        final["currentFlags"] = "not checked (add powerFinish, or run check_current)"
    out["final"] = final
    out["bestBoard"] = cfg.get("bestBoard")
    out["kept"] = [r["stage"] for r in out.get("stages", []) if r.get("kept")]
    out["seconds"] = round(time.time() - t_start, 1)
    path = cfg.get("chainFile")
    if path:
        tmp = str(path) + ".tmp"
        with open(tmp, "w", encoding="utf-8", newline="") as fh:
            json.dump(out, fh, default=str)
        os.replace(tmp, str(path))
    env.status({"stage": "done", "index": len(cfg.get("finish") or []), "of": None})
    return out


# --------------------------------------------------------------------------- Code Mode env


_SHEET_FILE_RE = re.compile(r'\(property\s+"Sheet ?file"\s+"((?:[^"\\]|\\.)*)"')


def copy_schematic_tree(src_dir: str, stem: str, dst_dir: str) -> int:
    """Copy ``<stem>.kicad_sch`` and every sheet file it references (kept at its relative
    path) beside a candidate's board copy, so tools that read pin roles from the schematic
    (power_finish's inferred paths) see it. Sheets outside the project folder are skipped."""
    root = os.path.abspath(src_dir)
    todo, seen = [stem + ".kicad_sch"], set()
    while todo:
        rel = os.path.normpath(todo.pop())
        src = os.path.join(root, rel)
        if rel in seen or rel.startswith("..") or os.path.isabs(rel) or not os.path.isfile(src):
            continue
        seen.add(rel)
        dst = os.path.join(dst_dir, rel)
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        shutil.copyfile(src, dst)
        with open(src, "r", encoding="utf-8", errors="replace") as fh:
            for name in _SHEET_FILE_RE.findall(fh.read()):
                todo.append(os.path.join(os.path.dirname(rel), name))
    return len(seen)


def _hot_nets(board: Any, patterns: Optional[List[str]], board_path: Optional[str]) -> List[str]:
    names = []
    try:
        names = [str(n) for n in board.GetNetsByName().keys()]
    except Exception:
        try:
            names = sorted({t.GetNetname() for t in board.GetTracks()})
        except Exception:
            names = []
    names = [n for n in names if n]
    if patterns:
        return [n for n in names if any(fnmatch.fnmatchcase(n, p) for p in patterns)][
            : MAX_HOT_NETS * 4
        ]
    hits = [n for n in names if HOT_NET_RE.search(n)]
    if not hits:
        return []
    try:
        from utils.netclass_match import NetclassResolver
        from utils.route_audit import power_classes

        resolver = NetclassResolver.from_board(board, board_path)
        power = set(power_classes(resolver))
        if power:
            hits = [n for n in hits if power & set(resolver.class_names(n))]
    except Exception:
        pass
    return hits[:MAX_HOT_NETS]


def net_copper(board: Any, nets: Sequence[str]) -> Dict[str, Dict[str, Any]]:
    """Per net: track mm, vias, length-weighted mean and minimum width (lab e4.net_copper)."""
    wanted = set(nets)
    acc: Dict[str, Dict[str, float]] = {n: {"L": 0.0, "W": 0.0, "v": 0, "min": 0.0} for n in nets}
    for t in board.GetTracks():
        try:
            n = t.GetNetname()
            if n not in wanted:
                continue
            a = acc[n]
            if t.GetClass() == "PCB_VIA":
                a["v"] += 1
                continue
            length = t.GetLength() / 1e6
            width = t.GetWidth() / 1e6
            a["L"] += length
            a["W"] += length * width
            a["min"] = width if not a["min"] else min(a["min"], width)
        except Exception:
            continue
    return {
        n: {
            "mm": round(a["L"], 2),
            "vias": int(a["v"]),
            "wMean": round(a["W"] / a["L"], 3) if a["L"] else None,
            "wMin": round(a["min"], 3) if a["min"] else None,
        }
        for n, a in acc.items()
    }


class CodeModeEnv(ChainEnv):
    """:class:`ChainEnv` over a pool worker's Code Mode namespace: ``kicad`` (the program's
    ``kicad`` object) and ``board_getter`` (``lambda: board``, which follows reloads)."""

    def __init__(self, kicad: Any, board_getter: Callable[[], Any], cfg: Mapping[str, Any]):
        super().__init__(cfg)
        self.kicad = kicad
        self.board_getter = board_getter
        self._tools: Optional[set] = None
        # In the job folder (the pool worker's cwd), which the pool runner deletes even when
        # this process is killed.
        self._tmp = tempfile.mkdtemp(prefix="route-board-fp-", dir=os.getcwd())

    @property
    def board(self) -> Any:
        return self.board_getter()

    def _path(self) -> Optional[str]:
        try:
            return self.board.GetFileName() or None
        except Exception:
            return None

    def has(self, tool: str) -> bool:
        if self._tools is None:
            try:
                self._tools = set(self.kicad.commands())
            except Exception:
                self._tools = set()
        return tool in self._tools

    def call(self, tool: str, params: Dict[str, Any]) -> Dict[str, Any]:
        reply = self.kicad.call(tool, dict(params), check=False, images=False)
        return reply if isinstance(reply, dict) else {"success": True, "value": reply}

    def checkpoint(self, label: str) -> str:
        return str(self.kicad.checkpoint(label)["id"])

    def revert(self, key: str) -> None:
        self.kicad.revert(key)

    def measure(self) -> Dict[str, Any]:
        from utils.keep_rule import measure

        return measure(self.board, self._path(), open_nets_limit=0)

    def fingerprint(self) -> Optional[str]:
        path = os.path.join(self._tmp, "fp.kicad_pcb")
        try:
            if not self.save_board(path):
                return None
            with open(path, "rb") as fh:
                return hashlib.sha256(fh.read()).hexdigest()
        except OSError:
            return None

    def save_board(self, path: str) -> bool:
        from commands.autoroute_pipeline import serialize_board

        try:
            return bool(serialize_board(self.board, path))
        except Exception:
            return False

    def cross_board_nets(self) -> set:
        from utils.board_outlines import cross_board_nets

        return set(cross_board_nets(self.board, board_path=self._path()))

    def final_audit(self, hot_nets: Optional[List[str]]) -> Dict[str, Any]:
        from utils import route_audit

        board = self.board
        a = route_audit.audit(board, detail="summary", limit=5, board_path=self._path())
        out: Dict[str, Any] = {
            "underWidth": a.get("underWidth"),
            "viaInPadDetail": a.get("viaInPad"),
            "trackPerLayer": a.get("trackPerLayer"),
        }
        nets = _hot_nets(board, hot_nets, self._path())
        if nets:
            out["hotLoops"] = net_copper(board, nets)
        return out

    def close(self) -> None:
        shutil.rmtree(self._tmp, ignore_errors=True)


def run_candidate(kicad: Any, board_getter: Callable[[], Any], cfg: Mapping[str, Any]) -> Dict:
    """Pool-worker entry point (the Code Mode program calls it): the finish chain on this
    worker's board copy. Returns a compact summary; the full one is in ``cfg['chainFile']``."""
    previous = sys.gettrace()
    # Run untraced: kicad_execute's line tracer (its deadline check) would slow the audits
    # down; the pool's job timeout and cfg['deadline'] bound the run instead.
    sys.settrace(None)
    env = CodeModeEnv(kicad, board_getter, cfg)
    try:
        here = env._path()
        if here and cfg.get("projectDir"):
            copy_schematic_tree(
                str(cfg["projectDir"]),
                os.path.splitext(os.path.basename(here))[0],
                os.path.dirname(os.path.abspath(here)),
            )
        out = run_chain(env, cfg)
    finally:
        env.close()
        sys.settrace(previous)
    return {
        "label": out.get("label"),
        "final": brief_metrics(out.get("final")),
        "kept": out.get("kept"),
        "stopped": out.get("stopped"),
        "error": out.get("error"),
        "seconds": out.get("seconds"),
    }


PROGRAM = (
    "import json\n"
    "from commands.route_board import run_candidate\n"
    "result = run_candidate(kicad, lambda: board, json.loads({cfg!r}))\n"
)


# --------------------------------------------------------------------------- the job (server)


class StageLogTail:
    """Copies the candidates' stage lines into ``logFile`` and the job log as they appear."""

    def __init__(self, log_file: Optional[str], ctx: Any = None) -> None:
        self.log_file = log_file
        self.ctx = ctx
        self.offsets: Dict[str, int] = {}
        self.lines: Dict[str, List[Dict[str, Any]]] = {}

    def write(self, row: Mapping[str, Any]) -> None:
        _append_jsonl(self.log_file, row)

    def poll(self, cands: Sequence[Mapping[str, Any]]) -> None:
        for cand in cands:
            path = cand.get("stageLog")
            if not path or not os.path.isfile(path):
                continue
            try:
                with open(path, "r", encoding="utf-8") as fh:
                    fh.seek(self.offsets.get(path, 0))
                    chunk = fh.read()
                    pos = fh.tell()
            except OSError:
                continue
            if not chunk:
                continue
            complete, _, rest = chunk.rpartition("\n")
            if not complete and not chunk.endswith("\n"):
                continue
            self.offsets[path] = pos - len(rest.encode("utf-8"))
            for line in complete.splitlines():
                try:
                    row = json.loads(line)
                except ValueError:
                    continue
                self.lines.setdefault(cand["label"], []).append(row)
                self.write(row)
                if self.ctx is not None:
                    self.ctx.log(stage_line(row))


def _pair(row: Mapping[str, Any], key: str) -> Optional[List[Any]]:
    b = (row.get("before") or {}).get(key)
    a = (row.get("after") or {}).get(key)
    if b is None and a is None:
        return None
    return [b, a]


def stage_line(row: Mapping[str, Any]) -> str:
    """One human line for the job log."""
    head = f"[{row.get('candidate')}] {row.get('stage')}"
    if row.get("skipped"):
        return f"{head}: skipped ({row['skipped']})"
    if row.get("stage") == "start":
        a = row.get("after") or {}
        return f"{head}: real opens {a.get('realOpens')}, DRC {a.get('drcErrorCount')}"
    if row.get("unchanged"):
        return f"{head}: no change ({row.get('seconds')} s)"
    verdict = "kept" if row.get("kept") else "reverted"
    o, d = _pair(row, "realOpens"), _pair(row, "drcErrorCount")
    extra = ""
    metric = SECONDARY.get(str(row.get("stage")))
    pair = _pair(row, metric) if metric else None
    if pair and pair[1] is not None:
        extra = f", {metric} {pair[0]}->{pair[1]}"
    return (
        f"{head}: {verdict} - opens {o[0] if o else '?'}->{o[1] if o else '?'}, "
        f"DRC {d[0] if d else '?'}->{d[1] if d else '?'}{extra} ({row.get('seconds')} s; "
        f"{row.get('reason')})"
    )


def compact_rows(rows: Sequence[Mapping[str, Any]]) -> List[Dict[str, Any]]:
    """The per-stage delta table of the reply: [before, after] pairs of the metrics."""
    out = []
    for r in rows:
        if r.get("stage") == "start":
            continue
        row: Dict[str, Any] = {"stage": r.get("stage"), "kept": r.get("kept")}
        if r.get("skipped"):
            row["skipped"] = r["skipped"]
            out.append(row)
            continue
        for key, name in (
            ("realOpens", "opens"),
            ("drcErrorCount", "drc"),
            ("underWidthMm", "underWidthMm"),
            ("viaInPad", "viaInPad"),
            ("vias", "vias"),
        ):
            pair = _pair(r, key)
            if pair is not None and (key in ("realOpens", "drcErrorCount") or pair[0] != pair[1]):
                row[name] = pair
        row["s"] = r.get("seconds")
        if r.get("reason"):
            row["reason"] = str(r["reason"])[:160]
        out.append(row)
    return out


class PoolRunner:
    """Runs one finish chain per candidate on the worker pool (one process each)."""

    def __init__(self, cfg: Mapping[str, Any], ctx: Any = None) -> None:
        self.cfg = cfg
        self.ctx = ctx
        self.pool: Any = None
        self.futures: Dict[str, Any] = {}
        self.root = tempfile.mkdtemp(prefix="kicad-mcp-route-board-")

    def start(self, cands: Sequence[Mapping[str, Any]]) -> None:
        from utils import worker_pool as wp

        self.pool = wp.WorkerPool(size=len(cands), work_root=self.root, keep_outputs=False)
        timeout = min(float(self.cfg["finishBudget"]) + FINISH_KILL_MARGIN, wp.MAX_JOB_TIMEOUT)
        for cand in cands:
            chain_cfg = cand["chainCfg"]
            job = wp.PoolJob(
                label=cand["label"],
                board_path=cand["board"],
                program=PROGRAM.format(cfg=json.dumps(chain_cfg, default=str)),
                timeout=timeout,
                copy_schematics=False,
            )
            self.futures[cand["label"]] = self.pool.submit(job)

    def done(self) -> bool:
        return all(f.done() for f in self.futures.values())

    def kill(self) -> None:
        if self.pool is not None:
            self.pool.cancel_all()

    def results(self) -> Dict[str, Dict[str, Any]]:
        out: Dict[str, Dict[str, Any]] = {}
        for label, fut in self.futures.items():
            try:
                res = fut.result(timeout=0) if fut.done() else None
            except Exception as exc:
                out[label] = {"state": "crashed", "error": str(exc)}
                continue
            if res is None:
                out[label] = {"state": "running"}
                continue
            out[label] = {
                "state": res.state,
                "error": res.error,
                "metrics": res.metrics,
                "logTail": res.log_tail[-5:] if not res.success else None,
            }
        return out

    def close(self) -> None:
        if self.pool is not None:
            self.pool.shutdown(wait=True)
        shutil.rmtree(self.root, ignore_errors=True)


def _read_json(path: Optional[str]) -> Optional[Dict[str, Any]]:
    if not path or not os.path.isfile(path):
        return None
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


def _outcome(cand: Mapping[str, Any], runner_res: Mapping[str, Any], rows: List[Dict]) -> Dict:
    """A candidate's result: its chain.json, or (killed / crashed) what its stage log shows."""
    chain = _read_json(cand.get("chainFile"))
    state = (runner_res or {}).get("state")
    if chain is None:
        last = None
        for r in rows:
            if r.get("stage") == "start" or r.get("kept"):
                last = r.get("after") or last
        chain = {
            "label": cand["label"],
            "stages": rows,
            "final": dict(last or {}),
            "bestBoard": cand.get("bestBoard"),
            "stopped": "killed" if state in ("cancelled", "timeout") else state,
        }
        if (runner_res or {}).get("error"):
            chain["error"] = runner_res["error"]
    chain["state"] = state
    if chain.get("stopped") or chain.get("error"):
        _adopt_window_state(cand, chain)
    if not chain.get("bestBoard") or not os.path.isfile(str(chain.get("bestBoard"))):
        chain["bestBoard"] = None
    return chain


def _adopt_window_state(cand: Mapping[str, Any], chain: Dict[str, Any]) -> None:
    """MCP_ISSUES #95: a candidate stopped (job_cancel, killed, finishBudget) inside a window
    stage still saved the board after every kept window (``<states>/windows.jsonl``). When the
    newest of those ranks better than what the chain finished with, it becomes the
    candidate's best board."""
    states = (cand.get("chainCfg") or {}).get("statesDir")
    path = os.path.join(str(states), "windows.jsonl") if states else None
    if not path or not os.path.isfile(path):
        return
    best = None
    try:
        with open(path, "r", encoding="utf-8") as fh:
            for line in fh:
                try:
                    row = json.loads(line)
                except ValueError:
                    continue
                if not os.path.isfile(str(row.get("state") or "")):
                    continue
                if best is None or rank_key(row.get("after")) <= rank_key(best.get("after")):
                    best = row
    except OSError:
        return
    if best is None:
        return
    current = chain.get("final") or {}
    if rank_key(best.get("after")) >= rank_key(current) and chain.get("bestBoard"):
        return
    target = cand.get("bestBoard") or chain.get("bestBoard")
    if not target:
        return
    try:
        shutil.copyfile(str(best["state"]), str(target))
    except OSError:
        return
    final = dict(current)
    final.update({k: v for k, v in (best.get("after") or {}).items() if v is not None})
    chain["final"] = final
    chain["bestBoard"] = target
    chain["fromWindowState"] = {"state": best["state"], "window": best.get("window")}


def _progress_message(cands: Sequence[Mapping[str, Any]]) -> Tuple[float, str]:
    parts, done, total = [], 0.0, 0.0
    for cand in cands:
        st = _read_json(cand.get("statusFile")) or {}
        n = len(cand["chainCfg"].get("finish") or []) + 1
        total += n
        stage = st.get("stage") or "starting"
        if stage == "done":
            done += n
        elif isinstance(st.get("index"), int):
            done += st["index"]
        parts.append(
            f"{cand['label']}: {stage}"
            + (f" ({st['index']}/{st['of']})" if st.get("of") and stage not in ("done",) else "")
        )
    return (done / total if total else 0.0), "finishing: " + "; ".join(parts)


def _make_candidates(cfg: Mapping[str, Any], boards: Sequence[Mapping[str, Any]]) -> List[Dict]:
    """Copy each candidate board into ``<workDir>/candidates/<label>/`` with the project files,
    and build its chain config."""
    from utils.worker_pool import copy_project

    out = []
    deadline = time.time() + float(cfg["finishBudget"])
    for b in boards:
        label = b["label"]
        cdir = os.path.join(cfg["workDir"], "candidates", label)
        board = copy_project(cfg["source"], cdir, schematics=False)
        if os.path.abspath(b["board"]) != os.path.abspath(board):
            shutil.copyfile(b["board"], board)
        for name in ("STOP", "chain.json", "status.json", "stages.jsonl"):
            try:
                os.remove(os.path.join(cdir, name))
            except OSError:
                pass
        chain_cfg = {
            "label": label,
            "run": cfg["run"],
            "finish": list(cfg["finish"]),
            "stages": cfg.get("stages") or {},
            "signalLayers": cfg.get("signalLayers"),
            "powerPaths": cfg.get("powerPaths"),
            "templateSource": cfg.get("templateSource"),
            "hotNets": cfg.get("hotNets"),
            "projectDir": os.path.dirname(cfg["boardPath"]),
            "keepStates": cfg.get("keepStates"),
            "statesDir": os.path.join(cfg["workDir"], "states", label),
            "bestBoard": os.path.join(cdir, f"{cfg['stem']}.final.kicad_pcb"),
            "stageLog": os.path.join(cdir, "stages.jsonl"),
            "statusFile": os.path.join(cdir, "status.json"),
            "stopFile": os.path.join(cdir, "STOP"),
            "chainFile": os.path.join(cdir, "chain.json"),
            "deadline": deadline,
            "workDir": cfg["workDir"],
        }
        out.append(
            {
                "label": label,
                "board": board,
                "dir": cdir,
                "attempt": b.get("attempt"),
                "globalGrade": b.get("grade"),
                "chainCfg": chain_cfg,
                **{
                    k: chain_cfg[k]
                    for k in ("stageLog", "statusFile", "stopFile", "chainFile", "bestBoard")
                },
            }
        )
    return out


def _wait_global(ctx: Any, cfg: Mapping[str, Any]) -> Dict[str, Any]:
    """Wait for the autoroute job, mirroring its progress; job_cancel stops it early."""
    from utils.jobs import JOBS

    job = JOBS.get(cfg["globalJobId"])
    if job is None:
        return {"error": f"the autoroute job {cfg['globalJobId']} is gone"}
    cancel_sent = False
    while True:
        thread = job.thread
        if thread is None or not thread.is_alive():
            break
        if ctx.cancelled and not cancel_sent:
            JOBS.cancel(job.id)
            cancel_sent = True
            ctx.log("job_cancel: Freerouting is stopped early; its best route so far is kept")
        with job.lock:
            frac, msg = job.progress, job.message
        ctx.progress(0.4 * float(frac or 0.0), f"global routing: {msg}")
        if thread is not None:
            thread.join(POLL_SEC)
        else:  # pragma: no cover - a job always has its thread
            time.sleep(POLL_SEC)
    snap = job.snapshot(log_lines=0)
    return {
        "job": job,
        "state": snap.get("state"),
        "result": snap.get("result") or {},
        "error": snap.get("error"),
        "cancelled": cancel_sent,
    }


def copper_hash(path: str) -> Optional[str]:
    """Hash of a board file's tracks, vias and arcs (uuids dropped, order ignored): two
    attempts that routed the same copper hash the same."""
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            text = fh.read()
    except OSError:
        return None
    items = []
    for m in re.finditer(r"\n\t\((segment|via|arc)\b(.*?)\n\t\)", text, re.S):
        body = re.sub(r"\(uuid [^)]*\)", "", m.group(2))
        items.append(m.group(1) + " ".join(body.split()))
    if not items:
        return None
    return hashlib.sha256("\n".join(sorted(items)).encode("utf-8")).hexdigest()


def _grade_key(grade: Any) -> Optional[Tuple[Any, ...]]:
    if not isinstance(grade, Mapping):
        return None
    keys = ("realOpens", "drcErrors", "underWidthMm", "viaInPad", "vias", "trackMm")
    vals = tuple(grade.get(k) for k in keys)
    return None if all(v is None for v in vals) else vals


def _global_boards(
    cfg: Mapping[str, Any], result: Mapping[str, Any], notes: Optional[List[str]] = None
) -> List[Dict[str, Any]]:
    """The finishTopK best distinct global attempts (MCP_ISSUES #80): an attempt with the same
    grade metrics or the same copper as a better one is dropped (two candidates would follow
    one trajectory), and the next distinct attempt takes its place."""
    rows = list(result.get("attemptBoards") or [])
    if not rows and result.get("routedCopy"):
        best = next((a for a in result.get("attempts") or [] if a.get("best")), {})
        rows = [{"attempt": best.get("attempt"), "rank": 1, "board": result["routedCopy"]}]
    out: List[Dict[str, Any]] = []
    seen_grade: Dict[Any, Any] = {}
    seen_hash: Dict[str, Any] = {}
    dropped = []
    for r in rows:
        if len(out) >= int(cfg["finishTopK"]):
            break
        if not (r.get("board") and os.path.isfile(r["board"])):
            continue
        gk = _grade_key(r.get("grade"))
        hk = copper_hash(r["board"])
        same = seen_hash.get(hk) if hk else None
        if same is None and gk is not None:
            same = seen_grade.get(gk)
        if same is not None:
            why = "same copper" if hk and hk in seen_hash else "same metrics"
            dropped.append(f"attempt {r.get('attempt')} ({why} as attempt {same})")
            continue
        if gk is not None:
            seen_grade[gk] = r.get("attempt")
        if hk:
            seen_hash[hk] = r.get("attempt")
        out.append({**r, "label": f"cand{len(out) + 1}"})
    if notes is not None:
        if dropped:
            notes.append("finishTopK: dropped duplicate global attempts: " + "; ".join(dropped[:6]))
        if len(out) < int(cfg["finishTopK"]) and dropped:
            notes.append(
                f"finishTopK {cfg['finishTopK']}: only {len(out)} distinct global route(s) to finish"
            )
    return out


def same_attempts_warning(result: Mapping[str, Any]) -> Optional[str]:
    """MCP_ISSUES #80: every global attempt graded the same (the seed / pass schedule had no
    effect), so best-of-N bought nothing."""
    rows = [a for a in result.get("attempts") or [] if a.get("ok", True)]
    if len(rows) < 2:
        return None
    keys = {
        tuple(a.get(k) for k in ("realOpens", "drcErrors", "underWidthMm", "viaInPad"))
        for a in rows
    }
    if len(keys) == 1 and next(iter(keys)) != (None, None, None, None):
        return (
            f"all {len(rows)} global attempts returned the same result: the attempts' seed / "
            "pass schedule had no effect (try passSchedule or routerSettings in stages.global)"
        )
    return None


def route_board_job(
    ctx: Any,
    cfg: Dict[str, Any],
    runner_factory: Optional[Callable[[Mapping[str, Any], Any], Any]] = None,
) -> Dict[str, Any]:
    """Background body of route_board (see module docstring)."""
    t0 = time.time()
    warnings: List[str] = list(cfg.get("warnings") or [])
    notes: List[str] = []
    tail = StageLogTail(cfg["logFile"], ctx)
    out: Dict[str, Any] = {"success": True, "workDir": cfg["workDir"], "logFile": cfg["logFile"]}
    global_info: Dict[str, Any] = {}
    cancelled_global = False
    g: Dict[str, Any] = {}

    # Stage B -------------------------------------------------------------------------
    if cfg["skipGlobal"]:
        boards = [{"label": "current", "board": cfg["source"]}]
        tail.write({"run": cfg["run"], "stage": "global", "skipped": "skipGlobal"})
        span = (0.0, 1.0)
    else:
        ctx.progress(0.0, "global routing (autoroute)")
        g0 = time.time()
        g = _wait_global(ctx, cfg)
        res = g.get("result") or {}
        global_info = {
            "jobId": cfg["globalJobId"],
            "attempts": res.get("attempts"),
            "seconds": round(time.time() - g0, 1),
        }
        if res.get("layers"):
            global_info["layers"] = res["layers"]
        kicad_after = (res.get("kicad") or {}).get("after") or {}
        if kicad_after:
            global_info["after"] = {
                "realOpens": kicad_after.get("realOpens"),
                "drcErrors": kicad_after.get("drcErrors"),
            }
        if g.get("error") and not res:
            return _fail(f"global routing failed: {g['error']}", **{"global": global_info})
        if g.get("state") != "succeeded" or not res.get("success"):
            return _fail(
                "global routing failed: "
                + str(res.get("message") or g.get("error") or g.get("state")),
                **{"global": global_info},
            )
        boards = _global_boards(cfg, res, notes)
        same = same_attempts_warning(res)
        if same:
            warnings.append(same)
        if not boards:
            return _fail("global routing produced no board to finish", **{"global": global_info})
        before = (res.get("kicad") or {}).get("before") or {}
        after = (res.get("kicad") or {}).get("after") or {}
        tail.write(
            {
                "run": cfg["run"],
                "stage": "global",
                "before": {
                    "realOpens": before.get("realOpens"),
                    "drcErrorCount": before.get("drcErrors"),
                },
                "after": {
                    "realOpens": after.get("realOpens"),
                    "drcErrorCount": after.get("drcErrors"),
                },
                "attempts": res.get("attempts"),
                "candidates": [{"label": b["label"], "attempt": b.get("attempt")} for b in boards],
                "seconds": global_info["seconds"],
            }
        )
        cancelled_global = bool(g.get("cancelled"))
        span = (0.4, 1.0)
    cands = _make_candidates(cfg, boards)
    if not cfg["skipGlobal"]:
        job = g.get("job")
        cleanup = getattr(job, "_cleanup_fn", None)
        if cleanup is not None:
            try:  # the attempt boards are copied: free the autoroute stage folder
                cleanup(job)
            except Exception:
                pass

    if cancelled_global or ctx.cancelled:
        # Stopped during global routing: the best global route, unfinished, is the result.
        ctx.resume_after_cancel()
        best = cands[0]
        shutil.copyfile(best["board"], best["bestBoard"])
        out.update(
            stoppedEarly="cancelled",
            message="Cancelled during global routing: the best route so far (unfinished) can be "
            "applied with job_apply",
            best=best["label"],
            bestBoard=best["bestBoard"],
            candidates=[{"label": c["label"], "attempt": c.get("attempt")} for c in cands],
            elapsedSeconds=round(time.time() - t0, 1),
        )
        out["global"] = global_info
        if warnings:
            out["warnings"] = warnings
        return out

    # Stage C -------------------------------------------------------------------------
    runner = (runner_factory or PoolRunner)(cfg, ctx)
    stop_sent: Optional[float] = None
    killed = False
    try:
        runner.start(cands)
        while not runner.done():
            tail.poll(cands)
            frac, msg = _progress_message(cands)
            ctx.progress(span[0] + (span[1] - span[0]) * frac, msg)
            if ctx.cancelled and stop_sent is None:
                stop_sent = time.time()
                for cand in cands:
                    with open(cand["stopFile"], "w", encoding="utf-8", newline="") as fh:
                        fh.write("cancel\n")
                ctx.log("job_cancel: the candidates stop after their current stage")
            if (
                stop_sent is not None
                and not killed
                and time.time() - stop_sent > float(cfg.get("cancelGrace", CANCEL_GRACE_SEC))
            ):
                ctx.log("job_cancel: a candidate did not stop in time; killing it")
                runner.kill()
                killed = True
            time.sleep(float(cfg.get("pollSec", POLL_SEC)))
        tail.poll(cands)
        results = runner.results()
    finally:
        runner.close()

    outcomes = []
    for cand in cands:
        oc = _outcome(cand, results.get(cand["label"]) or {}, tail.lines.get(cand["label"], []))
        oc["attempt"] = cand.get("attempt")
        oc["globalGrade"] = cand.get("globalGrade")
        outcomes.append(oc)
    usable = [o for o in outcomes if o.get("bestBoard")]
    if not usable:
        errs = "; ".join(f"{o['label']}: {o.get('error') or o.get('state')}" for o in outcomes)
        return _fail(f"no candidate produced a finished board ({errs})", **{"global": global_info})
    winner = min(usable, key=lambda o: rank_key(o.get("final")))
    if stop_sent is not None:
        ctx.resume_after_cancel()
        out["stoppedEarly"] = "cancelled"
    elif any(o.get("stopped") == "finishBudget" for o in outcomes):
        out["stoppedEarly"] = "finishBudget"
    final = dict(winner.get("final") or {})
    start = next(
        (r.get("after") for r in winner.get("stages") or [] if r.get("stage") == "start"), None
    )
    out.update(
        message=_message(winner, start, final, out.get("stoppedEarly")),
        best=winner["label"],
        bestBoard=winner["bestBoard"],
        final=final,
        stages=compact_rows(winner.get("stages") or []),
        candidates=[_candidate_row(o) for o in outcomes],
        states=os.path.join(cfg["workDir"], "states") if cfg.get("keepStates") else None,
        applyStep="job_apply {jobId} writes the best candidate's final board into the open "
        "board (snapshot first)",
        elapsedSeconds=round(time.time() - t0, 1),
    )
    if global_info:
        out["global"] = global_info
    if warnings:
        out["warnings"] = warnings
    if notes:
        out["notes"] = notes
    ctx.progress(1.0, out["message"])
    tail.write(
        {
            "run": cfg["run"],
            "stage": "result",
            "best": winner["label"],
            "final": brief_metrics(final),
            "stoppedEarly": out.get("stoppedEarly"),
            "seconds": out["elapsedSeconds"],
        }
    )
    return out


def _message(winner: Mapping, start: Optional[Mapping], final: Mapping, stopped: Any) -> str:
    s = start or {}
    head = f"route_board: best candidate {winner['label']}"
    if winner.get("attempt"):
        head += f" (global attempt {winner['attempt']})"
    msg = (
        f"{head}: real opens {s.get('realOpens')} -> {final.get('realOpens')}, DRC errors "
        f"{s.get('drcErrorCount')} -> {final.get('drcErrorCount')}, vias {final.get('vias')}, "
        f"track {final.get('trackMm')} mm, under-width {final.get('underWidthMm')} mm, "
        f"vias in pads {final.get('viaInPad')}"
    )
    if stopped:
        msg += f" (stopped early: {stopped})"
    return msg + "; call job_apply to write it into the board"


def _candidate_row(o: Mapping[str, Any]) -> Dict[str, Any]:
    stages = o.get("stages") or []
    start = next((r.get("after") for r in stages if r.get("stage") == "start"), None)
    row: Dict[str, Any] = {
        "label": o.get("label"),
        "attempt": o.get("attempt"),
        "start": start,
        "final": brief_metrics(o.get("final")),
        "kept": [r["stage"] for r in stages if r.get("kept")],
        "seconds": o.get("seconds"),
    }
    for key in ("stopped", "error", "state"):
        if o.get(key) and not (key == "state" and o[key] == "succeeded"):
            row[key] = o[key]
    return row


# --------------------------------------------------------------------------- the command


class RouteBoardCommands:
    """Handler of ``route_board``."""

    def __init__(self, iface: Any) -> None:
        self.iface = iface

    def route_board(self, params: Dict[str, Any]) -> Dict[str, Any]:
        from commands.autoroute_pipeline import _schema_has, file_sha256
        from commands.code_mode import OPERATING_MODE_ENV, operating_mode
        from utils import worker_pool as wp
        from utils.jobs import JOBS

        mode = operating_mode()
        if mode != "write":
            return _fail(
                f"route_board is disabled in {mode} mode: it changes the board. Set "
                f"{OPERATING_MODE_ENV}=write to use it."
            )
        if os.environ.get(wp.POOL_CHILD_ENV):
            return _fail("route_board cannot run inside a worker-pool job")
        if getattr(self.iface, "session_backend", None) == "ipc":
            return _fail("route_board needs the worker's own board (SWIG), not the KiCad GUI's")
        board = getattr(self.iface, "board", None)
        try:
            board_path = self.iface._current_board_path() if board is not None else None
        except Exception:
            board_path = None
        if board is None or not board_path:
            return _fail("No board is loaded (open a project first)")
        try:
            cfg = parse_config(params, board_path)
        except ValueError as exc:
            return _fail("Invalid route_board request", errorDetails=str(exc))
        plan = stage_plan(cfg, _schema_has)
        try:
            # MCP_ISSUES #84: a class too wide for the fine-pitch pins it lands on
            from utils.neck_preflight import neck_down_preflight

            neck = neck_down_preflight(board, board_path)
            cfg.setdefault("warnings", []).extend(neck.get("warnings") or [])
        except Exception as exc:
            logger.debug(f"route_board: neck-down preflight skipped: {exc}")
        global_params = self._global_params(cfg)
        if cfg["dryRun"]:
            return {
                "success": True,
                "dryRun": True,
                "message": "dry run: nothing started (the plan of each stage is below)",
                "plan": plan,
                "global": None if cfg["skipGlobal"] else {"autoroute": global_params},
                "finishTopK": cfg["finishTopK"],
                "workDir": cfg["workDir"],
                "logFile": cfg["logFile"],
                **({"warnings": cfg["warnings"]} if cfg["warnings"] else {}),
                "_skipAutoSave": True,
            }
        try:
            os.makedirs(cfg["workDir"], exist_ok=True)
            cfg["source"] = wp.stage_source(
                board, board_path, os.path.join(cfg["workDir"], "source")
            )
        except Exception as exc:
            return _fail("Could not stage the board for route_board", errorDetails=str(exc))
        cfg["baselineHash"] = file_sha256(cfg["source"])
        cfg["diskHash"] = file_sha256(board_path)
        if not cfg["skipGlobal"]:
            handler = getattr(self.iface, "command_routes", {}).get("autoroute")
            if handler is None:
                return _fail("autoroute is not available in this build")
            started = handler(dict(global_params))
            if not (isinstance(started, dict) and started.get("success") and started.get("jobId")):
                msg = started.get("message") if isinstance(started, dict) else started
                return _fail(
                    f"global routing could not start: {msg}",
                    errorDetails=(
                        (started or {}).get("errorDetails") if isinstance(started, dict) else None
                    ),
                )
            cfg["globalJobId"] = started["jobId"]
        job = JOBS.start(
            "route_board",
            lambda ctx: route_board_job(ctx, cfg),
            params={
                "boardPath": board_path,
                "finish": cfg["finish"],
                "finishTopK": cfg["finishTopK"],
                "skipGlobal": cfg["skipGlobal"],
                "workDir": cfg["workDir"],
            },
            apply_fn=self._apply_fn(cfg),
        )
        reply: Dict[str, Any] = {
            "success": True,
            "async": True,
            "jobId": job.id,
            "state": job.state,
            "message": (
                "route_board started: follow job_status (stage and before/after per stage; "
                f"lines also in {cfg['logFile']}), then job_apply {{jobId}} to write the best "
                "finished board. job_cancel stops between stages and keeps the best so far."
            ),
            "plan": plan,
            "workDir": cfg["workDir"],
            "logFile": cfg["logFile"],
            "_skipAutoSave": True,
        }
        if cfg.get("globalJobId"):
            reply["globalJobId"] = cfg["globalJobId"]
        if cfg["warnings"]:
            reply["warnings"] = cfg["warnings"]
        return reply

    @staticmethod
    def _global_params(cfg: Mapping[str, Any]) -> Dict[str, Any]:
        params: Dict[str, Any] = {
            "async": True,
            "attempts": cfg["attempts"],
            "timeout": cfg["budgetGlobal"],
            "importMode": "always",
            "keepAttemptBoards": cfg["finishTopK"],
        }
        if cfg.get("signalLayers"):
            params["signalLayers"] = list(cfg["signalLayers"])
        params.update(_stage_params(cfg, "global"))
        params["async"] = True
        # MCP_ISSUES #80: spares, so a duplicate attempt can be replaced by the next distinct one
        params["keepAttemptBoards"] = max(
            int(params.get("keepAttemptBoards") or 0),
            min(int(cfg["attempts"]), 2 * int(cfg["finishTopK"])),
        )
        return params

    def _apply_fn(self, cfg: Dict[str, Any]):
        def apply_fn(job: Any, options: Dict[str, Any]) -> Dict[str, Any]:
            from utils.worker_pool import apply_result

            res = job.result or {}
            if not res.get("success") or not res.get("bestBoard"):
                return _fail("route_board has no finished board to apply")
            if not os.path.isfile(res["bestBoard"]):
                return _fail(f"the finished board is gone: {res['bestBoard']}")
            if not options.get("importAnyway"):
                changed = self._board_changed(cfg)
                if changed:
                    return _fail(
                        changed + "; the route_board result was not applied so that change is "
                        "not lost",
                        hint="Pass importAnyway=true to job_apply to replace the board anyway.",
                    )
            out = apply_result(self.iface, res["bestBoard"], label=f"route_board {res.get('best')}")
            if out.get("success"):
                out["final"] = res.get("final")
                out["best"] = res.get("best")
            return out

        return apply_fn

    def _board_changed(self, cfg: Mapping[str, Any]) -> Optional[str]:
        from commands.autoroute_pipeline import file_sha256, serialize_board

        if file_sha256(cfg["boardPath"]) != cfg.get("diskHash"):
            return "The board file changed on disk since route_board started"
        board = getattr(self.iface, "board", None)
        if board is None:
            return None
        probe_dir = tempfile.mkdtemp(prefix="kicad-mcp-apply-")
        try:
            probe = os.path.join(probe_dir, "probe.kicad_pcb")
            if serialize_board(board, probe) and file_sha256(probe) != cfg.get("baselineHash"):
                return "The board in memory changed since route_board started"
        finally:
            shutil.rmtree(probe_dir, ignore_errors=True)
        return None


__all__ = [
    "DEFAULT_FINISH",
    "STAGE_TOOLS",
    "ChainEnv",
    "CodeModeEnv",
    "RouteBoardCommands",
    "parse_config",
    "rank_key",
    "route_board_job",
    "run_candidate",
    "run_chain",
    "stage_plan",
]
