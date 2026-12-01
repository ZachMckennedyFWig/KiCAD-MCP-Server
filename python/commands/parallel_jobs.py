"""``run_parallel``: run Code Mode programs / command lists on private board copies at once.

Each job gets its own backend process and its own copy of the board and project files
(``utils/worker_pool.py``, spec 3.7; the lab's ``par_worker.py`` / ``lab_host.py``), so N
experiments, e.g. four ``route_nets`` orderings, the top-2 global routes to finish, or
completion windows, cost one run of wall clock. The open board is never touched while
the jobs run. Results come back as one compact row per job: its state, the metrics its
program returned (``result = {...}``), the tail of what it printed, and the path of its
output board.

``apply`` writes one job's board into the open board (snapshot first): ``"<label>"`` or
``"best"`` (the first job by ``rankBy``). Without ``applyRegion`` the board file is
replaced and reloaded; with it, only the routing inside the region is merged
(``merge_routes``). With ``async: true`` the run is a background job (``job_status``
shows per-worker progress); its apply step is ``job_apply {jobId, label?}``.
"""

from __future__ import annotations

import logging
import os
import shutil
import tempfile
import threading
import time
from typing import Any, Dict, List, Optional, Sequence

from utils import worker_pool as wp

logger = logging.getLogger("kicad_interface")

MAX_JOBS = 64
DEFAULT_LIMIT = 20
OUTPUT_TAIL_CHARS = 300


def _fail(message: str, **extra: Any) -> Dict[str, Any]:
    return {"success": False, "message": message, **extra}


def _norm(path: Optional[str]) -> str:
    return os.path.normcase(os.path.abspath(path)) if path else ""


class _Progress:
    """Per-worker state for job_status while a pool runs (thread-safe)."""

    def __init__(self, labels: Sequence[str], ctx: Any = None) -> None:
        self.ctx = ctx
        self.total = len(labels)
        self.lock = threading.Lock()
        self.state: Dict[str, Dict[str, Any]] = {lbl: {"phase": "queued"} for lbl in labels}
        self.finished = 0

    def __call__(self, label: str, event: str, fields: Dict[str, Any]) -> None:
        with self.lock:
            st = self.state.setdefault(label, {})
            if event == "start":
                st.update(phase="starting", since=time.time())
            elif event == "opened":
                st["phase"] = "running"
            elif event == "command":
                st["phase"] = f"{fields.get('command')} ({int(fields.get('index', 0)) + 1}/" + (
                    f"{fields.get('total')})"
                )
            elif event == "program":
                st["phase"] = "program"
            elif event == "finished":
                st["phase"] = str(fields.get("state"))
                self.finished += 1
            running = [
                f"{lbl}: {s['phase']} {int(time.time() - s['since'])} s"
                for lbl, s in self.state.items()
                if s.get("since") and s["phase"] not in wp.JOB_STATES
            ]
            done = self.finished
        if self.ctx is None:
            return
        if event in ("start", "command", "program", "finished"):
            what = fields.get("command") or fields.get("state") or ""
            self.ctx.log(f"[{label}] {event} {what}".rstrip())
        message = f"{done}/{self.total} jobs done" + (
            "; running " + ", ".join(running[:6]) if running else ""
        )
        self.ctx.progress(done / max(1, self.total), message)


class ParallelCommands:
    """Handler of ``run_parallel``."""

    def __init__(self, iface: Any) -> None:
        self.iface = iface

    # ------------------------------------------------------------------ entry
    def run_parallel(self, params: Dict[str, Any]) -> Dict[str, Any]:
        from commands.code_mode import OPERATING_MODE_ENV, operating_mode

        mode = operating_mode()
        if mode != "write":
            return _fail(
                f"run_parallel is disabled in {mode} mode: job programs can change the "
                f"design. Set {OPERATING_MODE_ENV}=write to use it."
            )
        if os.environ.get(wp.POOL_CHILD_ENV):
            return _fail("run_parallel cannot be called inside a run_parallel job")
        try:
            cfg = self._config(params)
        except ValueError as exc:
            return _fail("Invalid run_parallel request", errorDetails=str(exc))

        root = tempfile.mkdtemp(prefix="kicad-mcp-parallel-")
        cfg["root"] = root
        try:
            source = self._stage(cfg, os.path.join(root, "source"))
        except Exception as exc:
            shutil.rmtree(root, ignore_errors=True)
            return _fail("Could not copy the board for the jobs", errorDetails=str(exc))
        jobs = [wp.PoolJob.from_dict(spec, board_path=source) for spec in cfg["jobSpecs"]]
        cfg["source"] = source

        if params.get("async"):
            return self._start_async(cfg, jobs)

        t0 = time.time()
        try:
            results = self._execute(cfg, jobs, _Progress([j.label for j in jobs]))
            reply = self._reply(cfg, results, time.time() - t0, params)
            if cfg["apply"] and reply.get("success"):
                applied = self._apply(cfg, results, cfg["apply"], {})
                written = applied.pop("_boardFileWritten", None)
                reply["applied"] = applied
                if written:
                    reply["_boardFileWritten"] = written
                if not applied.get("success"):
                    reply["success"] = False
                    reply["message"] = applied.get("message")
            return reply
        finally:
            if not cfg["keepOutputs"]:
                shutil.rmtree(root, ignore_errors=True)

    # ------------------------------------------------------------------ config
    def _config(self, params: Dict[str, Any]) -> Dict[str, Any]:
        specs = params.get("jobs")
        if not isinstance(specs, list) or not specs:
            raise ValueError("jobs must be a non-empty list of {label, program?|commands?}")
        if len(specs) > MAX_JOBS:
            raise ValueError(f"at most {MAX_JOBS} jobs per call")
        if not all(isinstance(spec, dict) for spec in specs):
            raise ValueError("each job must be an object {label, program?|commands?}")
        labels = [str(spec.get("label") or "").strip() for spec in specs]
        if len(set(labels)) != len(labels):
            raise ValueError("job labels must be unique")
        loaded = None
        try:
            loaded = self.iface._current_board_path()
        except Exception:
            loaded = None
        board_path = params.get("boardPath") or loaded
        if not board_path:
            raise ValueError("boardPath is required (no board is open)")
        board_path = os.path.abspath(os.path.expanduser(str(board_path)))
        if not os.path.isfile(board_path):
            raise ValueError(f"board not found: {board_path}")
        is_loaded = bool(loaded) and _norm(loaded) == _norm(board_path)
        regions = {
            str(spec.get("label")).strip(): spec.get("applyRegion")
            for spec in specs
            if spec.get("applyRegion") is not None
        }
        apply = params.get("apply")
        if apply is not None:
            names = [str(a) for a in apply] if isinstance(apply, list) else [str(apply)]
            if not names:
                raise ValueError("apply is an empty list")
            if not is_loaded:
                raise ValueError("apply needs the jobs to start from the open board")
            for name in names:
                if name != "best" and name not in labels:
                    raise ValueError(f"apply names no job: {name!r} (labels: {labels})")
            if len(names) > 1 and params.get("applyRegion") is None:
                missing = [n for n in names if n not in regions]
                if missing:
                    raise ValueError(
                        "applying several jobs merges each job's applyRegion in turn; "
                        f"these have none: {missing}"
                    )
            apply = names if isinstance(apply, list) else names[0]
        rank_by = params.get("rankBy") or []
        if isinstance(rank_by, str):
            rank_by = [rank_by]
        if not isinstance(rank_by, list) or not all(isinstance(k, str) for k in rank_by):
            raise ValueError("rankBy must be a list of metric names (prefix '-' for higher=better)")
        wants_best = apply == "best" or (isinstance(apply, list) and "best" in apply)
        if wants_best and not rank_by:
            raise ValueError("apply:'best' needs rankBy (the metrics that decide which is best)")
        workers = params.get("workers")
        threads = params.get("threadsPerWorker")
        try:
            workers = int(workers) if workers is not None else None
            threads = int(threads) if threads is not None else None
        except (TypeError, ValueError):
            raise ValueError("workers and threadsPerWorker must be integers")
        size = workers or min(len(specs), wp.default_pool_size())
        # validate every job now (labels, commands/program, timeout)
        for spec in specs:
            wp.PoolJob.from_dict(spec, board_path=board_path)
        return {
            "boardPath": board_path,
            "isLoaded": is_loaded,
            "jobSpecs": specs,
            "workers": max(1, min(size, wp.MAX_POOL_SIZE)),
            "threads": threads,
            "keepOutputs": bool(params.get("keepOutputs", False)),
            "apply": apply,
            "applyRegion": params.get("applyRegion"),
            "jobRegions": regions,
            "rankBy": list(rank_by),
            "detail": params.get("detail"),
            "limit": params.get("limit", DEFAULT_LIMIT),
        }

    def _stage(self, cfg: Dict[str, Any], dest: str) -> str:
        """Copy the source once (the in-memory board when it is the open one)."""
        from commands.autoroute_pipeline import file_sha256, serialize_board

        if cfg["isLoaded"] and getattr(self.iface, "board", None) is not None:
            staged = wp.stage_source(self.iface.board, cfg["boardPath"], dest)
        else:
            staged = wp.copy_project(cfg["boardPath"], dest)
        cfg["baselineHash"] = file_sha256(staged)
        cfg["diskHash"] = file_sha256(cfg["boardPath"])
        cfg["_serialize"] = serialize_board
        return staged

    # ------------------------------------------------------------------ run
    def _execute(
        self,
        cfg: Dict[str, Any],
        jobs: List[wp.PoolJob],
        progress: _Progress,
        cancel_check: Any = None,
    ) -> List[wp.PoolResult]:
        pool = wp.WorkerPool(
            size=cfg["workers"],
            threads_per_worker=cfg["threads"],
            work_root=os.path.join(cfg["root"], "jobs"),
            keep_outputs=True,  # the run's root folder is removed by the caller
            on_event=progress,
            cancel_check=cancel_check,
        )
        cfg["threadsUsed"] = pool.threads_per_worker
        cfg["workersUsed"] = pool.size
        try:
            return pool.run(jobs)
        finally:
            pool.shutdown()

    def _ranked(self, cfg: Dict[str, Any], results: List[wp.PoolResult]) -> List[wp.PoolResult]:
        return wp.rank_results(results, cfg["rankBy"]) if cfg["rankBy"] else []

    def _reply(
        self,
        cfg: Dict[str, Any],
        results: List[wp.PoolResult],
        elapsed: float,
        params: Dict[str, Any],
    ) -> Dict[str, Any]:
        detail = params.get("detail") == "full"
        try:
            limit = int(params.get("limit", DEFAULT_LIMIT))
        except (TypeError, ValueError):
            limit = DEFAULT_LIMIT
        states: Dict[str, int] = {}
        for r in results:
            states[r.state] = states.get(r.state, 0) + 1
        ranked = self._ranked(cfg, results)
        order = ranked + [r for r in results if r not in ranked]
        rows = []
        for r in order[: max(0, limit)]:
            row = r.summary(detail=detail)
            if not cfg["keepOutputs"] and not cfg.get("async"):
                row.pop("outputBoard", None)  # deleted when the call returns
            stdout = str((r.program or {}).get("stdout") or "").strip()
            if stdout and not detail:
                row["output"] = stdout[-OUTPUT_TAIL_CHARS:]
            if r.state in ("failed", "crashed", "timeout") and not detail and r.log_tail:
                row["logTail"] = r.log_tail[-3:]
            rows.append(row)
        ok = states.get("succeeded", 0)
        reply: Dict[str, Any] = {
            "success": ok > 0,
            "message": (
                f"{ok}/{len(results)} jobs succeeded on {cfg.get('workersUsed')} workers "
                f"in {elapsed:.0f} s"
            ),
            "jobs": len(results),
            "workers": cfg.get("workersUsed"),
            "threadsPerWorker": cfg.get("threadsUsed"),
            "states": states,
            "results": rows,
            "elapsedSec": round(elapsed, 1),
        }
        if len(order) > len(rows):
            reply["resultsTruncated"] = len(order)
        if ranked:
            reply["best"] = ranked[0].label
            reply["rankBy"] = cfg["rankBy"]
        if cfg["keepOutputs"]:
            reply["workDir"] = cfg["root"]
        if ok == 0:
            reply["message"] = f"all {len(results)} jobs failed"
        return reply

    # ------------------------------------------------------------------ apply
    def _pick(
        self, cfg: Dict[str, Any], results: List[wp.PoolResult], choice: Optional[str]
    ) -> Any:
        if choice in (None, "", "best"):
            ranked = self._ranked(cfg, results)
            if not ranked:
                return (
                    "no succeeded job to apply"
                    if cfg["rankBy"] or choice == "best"
                    else "name the job to apply (label), or start the run with rankBy"
                )
            return ranked[0]
        for r in results:
            if r.label == choice:
                return r if r.success else f"job {choice} did not succeed ({r.state})"
        return f"no job labelled {choice!r}"

    def _apply(
        self,
        cfg: Dict[str, Any],
        results: List[wp.PoolResult],
        choice: Any,
        options: Dict[str, Any],
    ) -> Dict[str, Any]:
        """Apply one job (label / "best") or several in sequence (a list of labels)."""
        choices = choice if isinstance(choice, list) else [choice]
        picked: List[wp.PoolResult] = []
        for name in choices:
            r = self._pick(cfg, results, name)
            if isinstance(r, str):
                return _fail(r)
            picked.append(r)
        steps = []
        for index, r in enumerate(picked):
            region = cfg["jobRegions"].get(r.label, cfg.get("applyRegion"))
            if region is None and cfg.get("async") and not options.get("importAnyway"):
                changed = self._board_changed(cfg)
                if changed:
                    return _fail(
                        changed + "; the job result was not applied so that change is not lost",
                        hint="Pass importAnyway=true to job_apply to replace the board anyway.",
                    )
            out = wp.apply_result(self.iface, r, region=region, snapshot=index == 0)
            if len(picked) == 1:
                return out
            written = out.pop("_boardFileWritten", None)
            steps.append(out)
            if not out.get("success"):
                return _fail(
                    f"applying {r.label} failed: {out.get('message')}",
                    applied=steps,
                    applied_count=len(steps) - 1,
                    **({"_boardFileWritten": written} if written else {}),
                )
        return {
            "success": True,
            "message": f"merged {len(steps)} job results in order: "
            + ", ".join(s.get("label", "?") for s in steps),
            "applied": steps,
            "snapshot": steps[0].get("snapshot") if steps else None,
        }

    def _board_changed(self, cfg: Dict[str, Any]) -> Optional[str]:
        from commands.autoroute_pipeline import file_sha256

        if file_sha256(cfg["boardPath"]) != cfg["diskHash"]:
            return "The board file changed on disk since the run started"
        board = getattr(self.iface, "board", None)
        if board is None:
            return None
        probe_dir = tempfile.mkdtemp(prefix="kicad-mcp-apply-")
        try:
            probe = os.path.join(probe_dir, "probe.kicad_pcb")
            if cfg["_serialize"](board, probe) and file_sha256(probe) != cfg["baselineHash"]:
                return "The board in memory changed since the run started"
        finally:
            shutil.rmtree(probe_dir, ignore_errors=True)
        return None

    # ------------------------------------------------------------------ async
    def _start_async(self, cfg: Dict[str, Any], jobs: List[wp.PoolJob]) -> Dict[str, Any]:
        from utils.jobs import JOBS

        cfg["async"] = True
        holder: Dict[str, Any] = {}
        call_params = {"detail": cfg.get("detail"), "limit": cfg.get("limit")}

        def work(ctx: Any) -> Dict[str, Any]:
            t0 = time.time()
            progress = _Progress([j.label for j in jobs], ctx)
            results = self._execute(cfg, jobs, progress, cancel_check=lambda: ctx.cancelled)
            holder["results"] = results
            reply = self._reply(cfg, results, time.time() - t0, call_params)
            if reply.get("success"):
                target = cfg["apply"] or ("best" if cfg["rankBy"] else None)
                reply["applyStep"] = (
                    f"call job_apply with this jobId to write {target!r} into the board "
                    "(label: another job)"
                    if target
                    else "call job_apply with this jobId and label to write a job's board"
                )
            return reply

        def apply_fn(job: Any, options: Dict[str, Any]) -> Dict[str, Any]:
            results = holder.get("results")
            if not results:
                return _fail("The run_parallel job has no results to apply")
            choice = options.get("label") or cfg["apply"]
            if choice is None and not cfg["rankBy"]:
                return _fail("Pass label (the job to apply) to job_apply")
            out = self._apply(cfg, results, choice, options)
            if out.get("success") and not cfg["keepOutputs"]:
                # The board was copied or merged: the run's folder is no longer needed.
                shutil.rmtree(cfg["root"], ignore_errors=True)
            return out

        def cleanup(job: Any) -> None:
            if not cfg["keepOutputs"]:
                shutil.rmtree(cfg["root"], ignore_errors=True)

        job = JOBS.start(
            "run_parallel",
            work,
            params={"boardPath": cfg["boardPath"], "jobs": [j.label for j in jobs]},
            apply_fn=apply_fn,
            cleanup_fn=cleanup,
        )
        return {
            "success": True,
            "async": True,
            "jobId": job.id,
            "state": job.state,
            "jobs": len(jobs),
            "workers": min(cfg["workers"], len(jobs)),
            "message": (
                f"run_parallel started {len(jobs)} jobs; follow job_status (per-worker "
                "progress), then job_apply {jobId, label?} to write a job's board"
            ),
            "_skipAutoSave": True,
        }
