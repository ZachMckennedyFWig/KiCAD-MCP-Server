"""Server-side worker pool: independent backend processes on private board copies (spec 3.7).

The routing lab ran 4-20 backend processes side by side, each on its own copy of the
project (``tools/lab_host.py``, ``par_worker.py``, ``par_launch.sh``): best-of-N global
routes, completion windows and experiment sweeps then cost one run of wall clock instead
of N. :class:`WorkerPool` does that inside the server:

* a **job** (:class:`PoolJob`) names a source board, a list of worker ``commands``
  (``{command, params}``, run one at a time like the server's own worker does) and/or a
  Code Mode ``program`` (run through ``kicad_execute`` in the job's process), and a
  ``timeout``;
* each job runs in a **fresh process** (``pool_worker.py``) hosting
  ``KiCADInterface().handle_command()`` under the server's interpreter, started hidden
  with ``stdin=DEVNULL`` and the server's ``sys.path`` (``utils/py_subprocess.py``,
  MCP_ISSUES #68), on its **own copy** of the project files (:func:`copy_project`);
  at most ``size`` jobs run at once;
* the job's process tree is contained (``utils/process_tree.py``): a job that crashes,
  times out or is cancelled is killed with everything it started (kicad-cli, Java), and
  reported as ``crashed`` / ``timeout`` / ``cancelled``;
* :meth:`WorkerPool.submit` returns a :class:`PoolFuture`; its :class:`PoolResult`
  carries the per-command replies, the program's reply and returned metrics, the path of
  the job's output board, timings and the log.

Merging is the caller's job and happens **in sequence** on the main command thread:
:func:`apply_result` writes one kept result into the open board, either by replacing the
board file (snapshot first, then reload) or, for a windowed job, with ``merge_routes``
over the window. Nothing here touches the server's in-memory board, so a pool can run
inside a background job thread (``run_parallel`` with ``async: true``).

Process start-up (importing pcbnew and the backend) takes a few seconds per job, which is
small next to the minutes-long jobs a pool is for. A fresh process per job also means a
job never inherits another job's SWIG damage.

Example (best of four ``route_nets`` orderings)::

    with WorkerPool(size=4) as pool:
        futures = [pool.submit(PoolJob(label=f"order{i}", board_path=src, program=prog % i))
                   for i in range(4)]
        results = [f.result() for f in futures]
    best = min((r for r in results if r.success), key=lambda r: r.metrics.get("opens", 1e9))
"""

from __future__ import annotations

import collections
import json
import logging
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Deque, Dict, Iterable, List, Mapping, Optional, Sequence, Union

from utils.process_tree import ProcessGroup
from utils.py_subprocess import PACKAGE_ROOT, python_command, python_env
from utils.subprocess_flags import windows_no_console_flags

logger = logging.getLogger("kicad_interface")

#: Pool size (worker processes); default ``cpu_count // 4`` (at least 1).
POOL_SIZE_ENV = "KICAD_MCP_POOL_WORKERS"
#: Threads each worker may use (exported to the job as KICAD_MCP_WORKER_THREADS, which
#: sizes Freerouting's thread pool); default ``cpu_count // size``.
POOL_THREADS_ENV = "KICAD_MCP_POOL_THREADS"
#: Set in every pool worker's environment; a worker refuses to start a nested pool.
POOL_CHILD_ENV = "KICAD_MCP_POOL_CHILD"
WORKER_THREADS_ENV = "KICAD_MCP_WORKER_THREADS"

WORKER_SCRIPT = os.path.join(PACKAGE_ROOT, "pool_worker.py")
EVENT_PREFIX = "@@pool "
DEFAULT_JOB_TIMEOUT = 1800.0
MAX_JOB_TIMEOUT = 6 * 3600.0
MAX_POOL_SIZE = 32
LOG_TAIL_LINES = 40
#: A worker that has not opened its board copy after this long is treated as wedged.
STARTUP_TIMEOUT = 180.0

#: Final states of a pool job.
JOB_STATES = ("succeeded", "failed", "timeout", "crashed", "cancelled")

#: Project files copied next to the board copy (same stem as the board).
_PROJECT_SUFFIXES = (".kicad_pro", ".kicad_dru", ".kicad_prl", ".kicad_mcp.json")
_LIB_TABLES = ("fp-lib-table", "sym-lib-table")


def cpu_count() -> int:
    return max(1, os.cpu_count() or 1)


def _env_int(name: str) -> Optional[int]:
    try:
        value = int(os.environ.get(name, ""))
    except ValueError:
        return None
    return value if value > 0 else None


def default_pool_size() -> int:
    """``KICAD_MCP_POOL_WORKERS``, else ``cpu_count // 4`` (at least 1)."""
    return min(MAX_POOL_SIZE, _env_int(POOL_SIZE_ENV) or max(1, cpu_count() // 4))


def default_threads_per_worker(size: int) -> int:
    """``KICAD_MCP_POOL_THREADS``, else the cores shared out between ``size`` workers."""
    return _env_int(POOL_THREADS_ENV) or max(1, cpu_count() // max(1, size))


def _slug(text: str) -> str:
    return re.sub(r"[^A-Za-z0-9_.-]+", "_", text).strip("_")[:40] or "job"


# --------------------------------------------------------------------------- copies


def copy_project(source_board: str, dest_dir: str, *, schematics: bool = True) -> str:
    """Copy a board and the project files a backend needs into ``dest_dir``.

    Copied: the ``.kicad_pcb``; the same-stem ``.kicad_pro``, ``.kicad_dru``,
    ``.kicad_prl`` and ``.kicad_mcp.json``; ``fp-lib-table`` / ``sym-lib-table`` with
    ``${KIPRJMOD}`` replaced by the source folder (so project libraries still resolve);
    with ``schematics``, the ``.kicad_sch`` files beside the board. Returns the path of
    the board copy.
    """
    source_board = os.path.abspath(source_board)
    src_dir = os.path.dirname(source_board)
    stem = os.path.splitext(os.path.basename(source_board))[0]
    os.makedirs(dest_dir, exist_ok=True)
    dest_board = os.path.join(dest_dir, stem + ".kicad_pcb")
    shutil.copyfile(source_board, dest_board)
    for suffix in _PROJECT_SUFFIXES:
        src = os.path.join(src_dir, stem + suffix)
        if os.path.isfile(src):
            shutil.copyfile(src, os.path.join(dest_dir, stem + suffix))
    prj_mod = src_dir.replace("\\", "/")
    for table in _LIB_TABLES:
        src = os.path.join(src_dir, table)
        if os.path.isfile(src):
            with open(src, "r", encoding="utf-8") as fh:
                text = fh.read()
            text = text.replace("${KIPRJMOD}", prj_mod).replace("$(KIPRJMOD)", prj_mod)
            with open(os.path.join(dest_dir, table), "w", encoding="utf-8", newline="") as fh:
                fh.write(text)
    if schematics:
        for name in os.listdir(src_dir):
            if name.endswith(".kicad_sch"):
                shutil.copyfile(os.path.join(src_dir, name), os.path.join(dest_dir, name))
    return dest_board


def stage_source(board: Any, board_path: str, dest_dir: str) -> str:
    """Write the **in-memory** board (unsaved edits included) and its project files to
    ``dest_dir`` as the source of a pool run. Main command thread only (pcbnew).
    Returns the staged board path."""
    from commands.autoroute_pipeline import serialize_board

    staged = copy_project(board_path, dest_dir)
    if board is not None and not serialize_board(board, staged):
        logger.warning("worker pool: in-memory board not serialised; using the saved file")
    return staged


# --------------------------------------------------------------------------- jobs


@dataclass
class PoolJob:
    """One unit of work for a pool worker.

    ``commands``: ``[{"command": name, "params": {...}}]``, run in order with the backend's
    ``handle_command``; ``stop_on_error`` stops at the first failed reply. ``program``: a
    Code Mode program (``kicad.<name>(**params)``) run after the commands; whatever it
    returns (``result = {...}`` or a last expression) becomes the job's ``metrics`` when it
    is a dict. ``timeout`` bounds the whole process (start-up included) in seconds.
    """

    label: str
    board_path: str
    commands: List[Dict[str, Any]] = field(default_factory=list)
    program: Optional[str] = None
    timeout: float = DEFAULT_JOB_TIMEOUT
    stop_on_error: bool = True
    env: Dict[str, str] = field(default_factory=dict)
    copy_schematics: bool = True

    @classmethod
    def from_dict(cls, spec: Mapping[str, Any], board_path: Optional[str] = None) -> "PoolJob":
        """From ``{label, boardPath?, commands?, program?, timeout?, stopOnError?}``."""
        label = str(spec.get("label") or "").strip()
        if not label:
            raise ValueError("every job needs a label")
        commands = spec.get("commands") or []
        if not isinstance(commands, list):
            raise ValueError(f"job {label}: commands must be a list of {{command, params}}")
        norm: List[Dict[str, Any]] = []
        for entry in commands:
            if not isinstance(entry, Mapping) or not entry.get("command"):
                raise ValueError(f"job {label}: each command needs a 'command' name")
            params = entry.get("params") or {}
            if not isinstance(params, Mapping):
                raise ValueError(f"job {label}: params of {entry.get('command')} must be an object")
            norm.append({"command": str(entry["command"]), "params": dict(params)})
        program = spec.get("program")
        if program is not None and not isinstance(program, str):
            raise ValueError(f"job {label}: program must be Python source text")
        if not norm and not (program and program.strip()):
            raise ValueError(f"job {label}: give a program and/or commands")
        path = spec.get("boardPath") or board_path
        if not path:
            raise ValueError(f"job {label}: no board (boardPath)")
        timeout = spec.get("timeout")
        return cls(
            label=label,
            board_path=str(path),
            commands=norm,
            program=program or None,
            timeout=_clamp_timeout(timeout),
            stop_on_error=spec.get("stopOnError", True) is not False,
        )


def _clamp_timeout(value: Any) -> float:
    try:
        t = float(value) if value is not None else DEFAULT_JOB_TIMEOUT
    except (TypeError, ValueError):
        raise ValueError(f"timeout must be a number of seconds, got {value!r}")
    return max(10.0, min(t, MAX_JOB_TIMEOUT))


@dataclass
class PoolResult:
    """What a pool job produced. ``state`` is one of :data:`JOB_STATES`."""

    label: str
    state: str
    work_dir: str
    output_board: Optional[str] = None
    replies: List[Dict[str, Any]] = field(default_factory=list)
    program: Optional[Dict[str, Any]] = None
    metrics: Dict[str, Any] = field(default_factory=dict)
    error: Optional[str] = None
    timings: Dict[str, float] = field(default_factory=dict)
    log_file: Optional[str] = None
    log_tail: List[str] = field(default_factory=list)
    returncode: Optional[int] = None
    #: the worker's own process id (as it reported it) and the process the pool started
    #: (they differ when the interpreter is a venv launcher that starts the real Python)
    pid: Optional[int] = None
    process_pid: Optional[int] = None
    warnings: List[str] = field(default_factory=list)

    @property
    def success(self) -> bool:
        return self.state == "succeeded"

    def summary(self, *, metrics_limit: int = 12, detail: bool = False) -> Dict[str, Any]:
        """Compact JSON view: label, state, metrics (scalars), output path, seconds, error."""
        out: Dict[str, Any] = {"label": self.label, "state": self.state, "success": self.success}
        scalars = {
            k: v
            for k, v in self.metrics.items()
            if isinstance(v, (int, float, str, bool)) or v is None
        }
        if scalars:
            out["metrics"] = dict(list(scalars.items())[:metrics_limit])
        if self.error:
            out["error"] = self.error[:500]
        if self.output_board and os.path.isfile(self.output_board):
            out["outputBoard"] = self.output_board
        out["seconds"] = self.timings.get("totalSec")
        if detail:
            out["timings"] = self.timings
            out["commands"] = [
                {
                    "command": r.get("command"),
                    "success": (r.get("reply") or {}).get("success", True) is not False,
                    "seconds": r.get("seconds"),
                    "message": str((r.get("reply") or {}).get("message") or "")[:200] or None,
                }
                for r in self.replies
            ]
            if self.program is not None:
                prog = self.program
                out["program"] = {
                    k: prog.get(k)
                    for k in ("success", "calls", "elapsedSec", "stdout", "message", "error")
                    if prog.get(k) is not None
                }
            if self.state in ("failed", "crashed", "timeout"):
                out["logTail"] = self.log_tail[-12:]
            if self.log_file:
                out["logFile"] = self.log_file
            if self.warnings:
                out["warnings"] = self.warnings
        return out


class PoolFuture:
    """Handle of a submitted job: ``result()``, ``done()``, ``running()``, ``cancel()``."""

    def __init__(self, label: str, inner: "Future[PoolResult]", cancel_event: threading.Event):
        self.label = label
        self._inner = inner
        self._cancel = cancel_event

    def result(self, timeout: Optional[float] = None) -> PoolResult:
        if self._inner.cancelled():
            return PoolResult(label=self.label, state="cancelled", work_dir="", error="cancelled")
        return self._inner.result(timeout)

    def done(self) -> bool:
        return self._inner.done()

    def running(self) -> bool:
        return self._inner.running()

    def cancel(self) -> bool:
        """Cancel a queued job, or kill a running one (its result is then ``cancelled``)."""
        self._cancel.set()
        if self._inner.cancel():
            return True
        return not self._inner.done()

    def add_done_callback(self, fn: Callable[["PoolFuture"], None]) -> None:
        self._inner.add_done_callback(lambda _f: fn(self))


# --------------------------------------------------------------------------- the pool

#: on_event(label, event, fields): "queued", "start", "opened", "command", "program",
#: "done" (from the worker) and "finished" (state, from the pool).
EventCallback = Callable[[str, str, Dict[str, Any]], None]


class WorkerPool:
    """At most ``size`` concurrent worker processes, one board copy per job.

    ``size``: default :func:`default_pool_size`. ``threads_per_worker``: exported to each
    job as ``KICAD_MCP_WORKER_THREADS`` (Freerouting's thread count in that job); default
    :func:`default_threads_per_worker`. ``work_root``: where job folders go (default: a
    new temp folder). ``keep_outputs``: leave job folders on :meth:`shutdown`.
    ``python``: interpreter for the workers (default: the server's). ``on_event``: called
    from pool threads with progress events. ``cancel_check``: polled while jobs run; when
    it returns True every job is cancelled (e.g. ``lambda: ctx.cancelled`` in a job).
    """

    def __init__(
        self,
        size: Optional[int] = None,
        threads_per_worker: Optional[int] = None,
        *,
        work_root: Optional[str] = None,
        keep_outputs: bool = False,
        python: Optional[str] = None,
        on_event: Optional[EventCallback] = None,
        cancel_check: Optional[Callable[[], bool]] = None,
    ) -> None:
        if os.environ.get(POOL_CHILD_ENV):
            raise RuntimeError("a worker pool cannot be started inside a pool worker")
        self.size = max(1, min(int(size or default_pool_size()), MAX_POOL_SIZE))
        self.threads_per_worker = max(
            1, int(threads_per_worker or default_threads_per_worker(self.size))
        )
        self._own_root = work_root is None
        self.work_root = os.path.abspath(work_root or tempfile.mkdtemp(prefix="kicad-mcp-pool-"))
        os.makedirs(self.work_root, exist_ok=True)
        self.keep_outputs = keep_outputs
        self.python = python
        self.on_event = on_event
        self.cancel_check = cancel_check
        self._executor = ThreadPoolExecutor(max_workers=self.size, thread_name_prefix="pool")
        self._lock = threading.Lock()
        self._futures: List[PoolFuture] = []
        self._groups: Dict[str, ProcessGroup] = {}
        self._labels: set = set()
        self._closed = False
        self._seq = 0

    # -- context manager ----------------------------------------------------
    def __enter__(self) -> "WorkerPool":
        return self

    def __exit__(self, *exc: Any) -> None:
        self.shutdown()

    # -- submit / run -------------------------------------------------------
    def submit(self, job: Union[PoolJob, Mapping[str, Any]]) -> PoolFuture:
        """Queue ``job`` (a :class:`PoolJob` or its dict form); labels must be unique."""
        if not isinstance(job, PoolJob):
            job = PoolJob.from_dict(job)
        with self._lock:
            if self._closed:
                raise RuntimeError("the pool is shut down")
            if job.label in self._labels:
                raise ValueError(f"duplicate job label {job.label!r}")
            self._labels.add(job.label)
            self._seq += 1
            work_dir = os.path.join(self.work_root, f"{self._seq:02d}_{_slug(job.label)}")
        cancel = threading.Event()
        inner = self._executor.submit(self._run, job, work_dir, cancel)
        future = PoolFuture(job.label, inner, cancel)
        with self._lock:
            self._futures.append(future)
        self._event(job.label, "queued", {})
        return future

    def run(self, jobs: Iterable[Union[PoolJob, Mapping[str, Any]]]) -> List[PoolResult]:
        """Submit every job and wait; results in submission order."""
        futures = [self.submit(j) for j in jobs]
        return [f.result() for f in futures]

    def cancel_all(self) -> None:
        with self._lock:
            futures = list(self._futures)
        for f in futures:
            f.cancel()

    def running_labels(self) -> List[str]:
        with self._lock:
            return [f.label for f in self._futures if f.running()]

    def shutdown(self, wait: bool = True, keep_outputs: Optional[bool] = None) -> None:
        """Cancel what is still queued or running, wait for the workers to be gone and
        delete the work folder (unless ``keep_outputs``)."""
        with self._lock:
            self._closed = True
        self.cancel_all()
        self._executor.shutdown(wait=wait)
        keep = self.keep_outputs if keep_outputs is None else keep_outputs
        if not keep and self._own_root:
            shutil.rmtree(self.work_root, ignore_errors=True)

    @staticmethod
    def discard(result: PoolResult) -> None:
        """Delete one job's folder (its board copy and log)."""
        if result.work_dir:
            shutil.rmtree(result.work_dir, ignore_errors=True)

    # -- internals ----------------------------------------------------------
    def _event(self, label: str, event: str, fields: Dict[str, Any]) -> None:
        if self.on_event is None:
            return
        try:
            self.on_event(label, event, fields)
        except Exception:  # pragma: no cover - a progress hook must not kill a job
            logger.debug("worker pool on_event failed", exc_info=True)

    def _cancel_requested(self, cancel: threading.Event) -> bool:
        if cancel.is_set():
            return True
        if self.cancel_check is not None:
            try:
                if self.cancel_check():
                    cancel.set()
                    return True
            except Exception:
                pass
        return False

    def _run(self, job: PoolJob, work_dir: str, cancel: threading.Event) -> PoolResult:
        started = time.time()
        result = PoolResult(label=job.label, state="failed", work_dir=work_dir)
        if self._cancel_requested(cancel):
            result.state, result.error = "cancelled", "cancelled before it started"
            self._event(job.label, "finished", {"state": result.state})
            return result
        try:
            board_copy = copy_project(job.board_path, work_dir, schematics=job.copy_schematics)
        except Exception as exc:
            result.error = f"could not copy the project: {type(exc).__name__}: {exc}"
            result.timings["totalSec"] = round(time.time() - started, 2)
            self._event(job.label, "finished", {"state": result.state})
            return result
        result.output_board = board_copy
        stem = os.path.splitext(board_copy)[0]
        project = stem + ".kicad_pro"
        spec = {
            "label": job.label,
            "boardPath": board_copy,
            "projectPath": project if os.path.isfile(project) else None,
            "commands": job.commands,
            "program": job.program,
            "timeout": job.timeout,
            "stopOnError": job.stop_on_error,
            "resultPath": os.path.join(work_dir, "result.json"),
        }
        job_file = os.path.join(work_dir, "job.json")
        with open(job_file, "w", encoding="utf-8", newline="") as fh:
            json.dump(spec, fh)
        log_path = os.path.join(work_dir, "worker.log")
        result.log_file = log_path
        env = python_env(
            extra={
                POOL_CHILD_ENV: "1",
                WORKER_THREADS_ENV: str(self.threads_per_worker),
                "KICAD_BACKEND": "swig",  # never drive the live KiCad GUI from a copy
                "KICAD_MCP_OPERATING_MODE": "write",  # the job program runs kicad_execute
                "KICAD_MCP_AUTO_SNAPSHOT": "0",
                "KICAD_SKIP_SYMBOL_WARMUP": "1",
                "KICAD_MCP_HIDE_CONSOLE_WINDOWS": os.environ.get(
                    "KICAD_MCP_HIDE_CONSOLE_WINDOWS", "1"
                ),
                **job.env,
            }
        )
        cmd = python_command(WORKER_SCRIPT, [job_file], python=self.python)
        group = ProcessGroup()
        tail: Deque[str] = collections.deque(maxlen=LOG_TAIL_LINES)
        log_fh = open(log_path, "w", encoding="utf-8", newline="", buffering=1)
        try:
            proc = subprocess.Popen(
                cmd,
                cwd=work_dir,
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
                creationflags=windows_no_console_flags(),
                **group.popen_kwargs(),
            )
        except Exception as exc:
            log_fh.close()
            result.state = "crashed"
            result.error = f"could not start the worker: {type(exc).__name__}: {exc}"
            result.timings["totalSec"] = round(time.time() - started, 2)
            self._event(job.label, "finished", {"state": result.state})
            return result
        group.adopt(proc)
        result.pid = result.process_pid = proc.pid
        with self._lock:
            self._groups[job.label] = group

        opened = threading.Event()

        def handle(line: str) -> None:
            try:
                log_fh.write(line + "\n")
            except Exception:
                pass
            if not line.startswith(EVENT_PREFIX):
                tail.append(line)
                return
            try:
                ev = json.loads(line[len(EVENT_PREFIX) :])
            except ValueError:
                return
            name = str(ev.pop("event", "?"))
            if name == "start" and isinstance(ev.get("pid"), int):
                result.pid = ev["pid"]
            elif name == "opened":
                opened.set()
            self._event(job.label, name, ev)

        def reader() -> None:
            # Keep draining whatever happens: a worker blocked on a full pipe would hang.
            assert proc.stdout is not None
            for line in proc.stdout:
                try:
                    handle(line.rstrip("\r\n"))
                except Exception:  # pragma: no cover - defensive
                    pass

        thread = threading.Thread(target=reader, name=f"pool-log-{job.label}", daemon=True)
        thread.start()
        reason = "exited"
        try:
            while True:
                try:
                    proc.wait(timeout=0.25)
                    break
                except subprocess.TimeoutExpired:
                    pass
                if self._cancel_requested(cancel):
                    reason = "cancelled"
                elif time.time() - started > job.timeout:
                    reason = "timeout"
                elif not opened.is_set() and time.time() - started > STARTUP_TIMEOUT:
                    reason = "startup"
                if reason != "exited":
                    group.kill()
                    try:
                        proc.wait(timeout=15)
                    except Exception:
                        pass
                    break
        finally:
            if reason != "exited" or proc.poll() is None:
                group.kill()
            group.close()  # Windows: anything the worker left running dies with the job
            with self._lock:
                self._groups.pop(job.label, None)
            thread.join(timeout=10)
            try:
                log_fh.close()
            except Exception:
                pass
        result.returncode = proc.returncode
        result.log_tail = list(tail)
        result.timings["totalSec"] = round(time.time() - started, 2)
        self._read_result(result, spec["resultPath"], reason, job)
        self._event(job.label, "finished", {"state": result.state})
        return result

    @staticmethod
    def _read_result(result: PoolResult, path: str, reason: str, job: PoolJob) -> None:
        data: Optional[Dict[str, Any]] = None
        try:
            with open(path, "r", encoding="utf-8") as fh:
                data = json.load(fh)
        except Exception:
            data = None
        if data:
            result.replies = list(data.get("replies") or [])
            result.program = data.get("program")
            prog_value = (result.program or {}).get("result")
            if isinstance(prog_value, dict):
                result.metrics = prog_value
            for key, value in (data.get("timings") or {}).items():
                if key != "totalSec":
                    result.timings[key] = value
            result.warnings = list(data.get("warnings") or [])
        if reason == "timeout":
            result.state = "timeout"
            result.error = f"killed after the job timeout ({job.timeout:g} s)"
        elif reason == "startup":
            result.state = "timeout"
            result.error = (
                f"killed: the worker had not opened its board copy after {STARTUP_TIMEOUT:g} s"
            )
        elif reason == "cancelled":
            result.state = "cancelled"
            result.error = "cancelled"
        elif data is None:
            result.state = "crashed"
            result.error = f"the worker process exited ({result.returncode}) without a result" + (
                ": " + result.log_tail[-1] if result.log_tail else ""
            )
        elif data.get("ok"):
            result.state = "succeeded"
        else:
            result.state = "failed"
            result.error = str(data.get("error") or "the job failed")


# --------------------------------------------------------------------------- merge back


def apply_result(
    iface: Any,
    result: Union[PoolResult, str],
    *,
    region: Any = None,
    snapshot: bool = True,
    merge_params: Optional[Mapping[str, Any]] = None,
    label: Optional[str] = None,
) -> Dict[str, Any]:
    """Write one kept pool result into the board open in ``iface`` (main thread only).

    Without ``region`` the job's output board **replaces** the board file (the file is
    snapshotted first with ``snapshot``; the reply carries ``_boardFileWritten: disk`` so
    the dispatcher reloads it). With ``region`` (a rectangle or polygon, mm) only the
    routing inside it is copied with ``merge_routes`` (``merge_params`` adds its options,
    e.g. ``includeZones``), and the board is saved. Apply several results by calling this
    once per result, in order.
    """
    source = result.output_board if isinstance(result, PoolResult) else result
    name = label or (result.label if isinstance(result, PoolResult) else None) or "pool job"
    if not source or not os.path.isfile(source):
        return {"success": False, "message": f"{name}: its output board is gone"}
    board = getattr(iface, "board", None)
    board_path = None
    try:
        board_path = iface._current_board_path()
    except Exception:
        board_path = board.GetFileName() if board is not None else None
    if not board_path:
        return {"success": False, "message": "No board is open to apply the result to"}
    out: Dict[str, Any] = {"success": True, "label": name, "boardPath": board_path}
    if snapshot:
        try:
            from commands.snapshots import create_snapshot

            pdir = os.path.dirname(os.path.abspath(board_path))
            snap = create_snapshot(
                Path(pdir),
                files=[os.path.basename(board_path)],
                label=f"before applying {name}",
                kind="safety",
                tool="run_parallel",
            )
            out["snapshot"] = snap["id"]
        except Exception as exc:
            return {"success": False, "message": f"snapshot before apply failed: {exc}"}
    if region is None:
        tmp = board_path + ".mcp-pool.tmp"
        shutil.copyfile(source, tmp)
        os.replace(tmp, board_path)
        out["mode"] = "replace"
        out["message"] = f"{name}: board replaced by the job's copy and reloaded"
        out["_boardFileWritten"] = {"mode": "disk", "path": board_path}
        return out
    handler = getattr(iface, "command_routes", {}).get("merge_routes")
    if handler is None:
        return {"success": False, "message": "merge_routes is not available"}
    params = dict(merge_params or {})
    params.update({"fromBoard": source, "region": region})
    merged = handler(params)
    if not isinstance(merged, dict) or not merged.get("success"):
        msg = merged.get("message") if isinstance(merged, dict) else merged
        return {"success": False, "message": f"{name}: merge_routes failed: {msg}", **out}
    # merge_routes leaves the save to the dispatcher's auto-save, which does not run for
    # the command calling this: save here (guarded save when the interface has one).
    saver = getattr(iface, "_auto_save_board", None)
    status: Dict[str, Any] = {}
    try:
        if callable(saver):
            status = saver() or {}
        else:
            iface.board.Save(board_path)
            status = {"saved": True}
            out["_boardFileWritten"] = {"mode": "memory", "path": board_path}
    except Exception as exc:
        status = {"saved": False, "error": str(exc)}
    if not status.get("saved"):
        out.setdefault("warnings", []).append(
            "board not saved after the merge: "
            + str(status.get("warning") or status.get("error") or status.get("skipped"))
        )
    out["mode"] = "merge"
    out["merge"] = {
        "removed": (merged.get("removed") or {}).get("count"),
        "added": (merged.get("added") or {}).get("count"),
        "uuidConflicts": merged.get("uuidConflicts"),
    }
    out["message"] = f"{name}: routing inside the region merged from the job's copy"
    return out


def rank_results(results: Sequence[PoolResult], rank_by: Sequence[str]) -> List[PoolResult]:
    """Succeeded results ordered by their metrics: each key ascending (``-key``:
    descending); a missing or non-numeric metric sorts last."""

    def key(r: PoolResult) -> tuple:
        parts = []
        for name in rank_by:
            desc = name.startswith("-")
            value = r.metrics.get(name.lstrip("-+"))
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                parts.append((1, 0.0))
            else:
                parts.append((0, -float(value) if desc else float(value)))
        return tuple(parts)

    return sorted((r for r in results if r.success), key=key)
