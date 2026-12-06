"""Background jobs for long-running tools (MCP_ISSUES principle 6, #5m).

A tool that can take minutes (autorouting, a database download, a fab package)
should not hold the single command channel open past the bridge's timeout.
Instead it starts a job and returns ``{"jobId": ...}`` at once; the caller then
polls ``job_status`` and, for jobs that change the board, calls ``job_apply``.

Design
------
* A job is a Python callable run in a daemon thread of this worker process. The
  callable gets a :class:`JobContext` to report progress, append log lines,
  check for cancellation and register child processes (killed on cancel).
* Jobs never touch the in-memory board. Board work (pcbnew) is done in child
  processes on *copies* of the board file, because SWIG/pcbnew is not
  thread-safe and the main command loop keeps using the board while the job
  runs. Anything that must change the user's board is returned as a pending
  *apply step*: ``job.apply_fn`` is called by ``job_apply`` on the main command
  thread, so it is serialised with every other board mutation without a lock.
* ``stalled`` is reported (and, if the job asks for it, enforced) when the job
  has made no *progress* for ``stall_timeout`` seconds. Progress means a call
  to ``ctx.progress(...)`` (the job decides what counts), not merely output.
* Jobs live in memory. A worker restart loses them (a running child process is
  killed with its parent's process group where the OS allows; otherwise it
  finishes on its own and its output is discarded).

Reusing it
----------
::

    from utils.jobs import JOBS

    def work(ctx):
        ctx.progress(0.1, "downloading")
        rc = run_process(ctx, ["curl", ...], cwd=tmp)       # streams to ctx.log
        if ctx.cancelled: return {"cancelled": True}
        return {"path": out}                                  # becomes job.result

    job = JOBS.start("fab_package", work, params={"board": path}, stall_timeout=120)
    return {"success": True, "async": True, "jobId": job.id, "state": job.state}

    # optional main-thread completion step (e.g. swapping a routed board in):
    job = JOBS.start("autoroute", work, apply_fn=lambda job, params: {...})

``job_status`` / ``job_list`` / ``job_cancel`` / ``job_apply`` are exposed as
MCP tools by ``commands/job_commands.py`` and work for every job kind.

Completion files
----------------
``JOBS.set_notify_file(job_id, path)`` (the dispatcher calls it for any command
called with ``notifyFile`` whose reply is ``{"async": true, "jobId": ...}``, see
``utils/call_options.py``) makes the job write a small JSON file at ``path`` when it
ends, so a client can wait on the file instead of polling ``job_status``. The format
is in ``utils/notify_file.py``.
"""

from __future__ import annotations

import collections
import logging
import os
import subprocess
import threading
import time
import uuid
from typing import Any, Callable, Deque, Dict, List, Optional, Sequence

from utils.foreground import busy as foreground_busy
from utils.subprocess_flags import windows_no_console_flags

logger = logging.getLogger("kicad_interface")

JOB_STATES = ("queued", "running", "succeeded", "failed", "cancelled")
FINISHED_STATES = ("succeeded", "failed", "cancelled")

# Finished jobs kept for job_status / job_list before the oldest are dropped.
MAX_FINISHED_JOBS = 50
LOG_LINES_KEPT = 400


class JobCancelled(Exception):
    """Raised by :meth:`JobContext.check_cancelled` inside a cancelled job."""


class Job:
    """State of one background job. Mutated only under ``Job.lock``."""

    def __init__(
        self,
        kind: str,
        params: Optional[Dict[str, Any]] = None,
        stall_timeout: Optional[float] = None,
        apply_fn: Optional[Callable[["Job", Dict[str, Any]], Dict[str, Any]]] = None,
    ) -> None:
        self.id = f"{kind}-{uuid.uuid4().hex[:10]}"
        self.kind = kind
        self.params = dict(params or {})
        self.state = "queued"
        self.created_at = time.time()
        self.started_at: Optional[float] = None
        self.finished_at: Optional[float] = None
        self.progress: Optional[float] = None
        self.message = ""
        self.result: Optional[Dict[str, Any]] = None
        self.error: Optional[str] = None
        self.log: Deque[str] = collections.deque(maxlen=LOG_LINES_KEPT)
        self.last_progress_at = self.created_at
        self.last_output_at = self.created_at
        self.stall_timeout = stall_timeout
        self.apply_fn = apply_fn
        self.applied: Optional[Dict[str, Any]] = None
        self.cancel_event = threading.Event()
        self.processes: List[subprocess.Popen] = []
        # ids of processes that stop by themselves when asked (not killed on cancel)
        self.soft_stop_processes: set = set()
        self.lock = threading.RLock()
        self.thread: Optional[threading.Thread] = None
        # Completion file (notifyFile): written once when the job ends.
        self.notify_file: Optional[str] = None
        self.notified = False
        self.notify_error: Optional[str] = None
        # Board path + rule fingerprint at the start (utils.rule_fingerprint, MCP_ISSUES #86).
        self.rules: Optional[str] = None
        # job_discard / job_cancel of a finished job: its result was dropped (MCP_ISSUES #122).
        self.discarded = False

    # -- read side -------------------------------------------------------
    def elapsed(self) -> float:
        start = self.started_at or self.created_at
        end = self.finished_at or time.time()
        return round(end - start, 1)

    def seconds_since_progress(self) -> float:
        return round(time.time() - self.last_progress_at, 1)

    def is_stalled(self) -> bool:
        if self.state != "running" or not self.stall_timeout:
            return False
        return self.seconds_since_progress() > float(self.stall_timeout)

    def snapshot(self, log_lines: int = 20, include_result: bool = True) -> Dict[str, Any]:
        with self.lock:
            out: Dict[str, Any] = {
                "jobId": self.id,
                "kind": self.kind,
                "state": self.state,
                "progress": self.progress,
                "message": self.message,
                "elapsedSeconds": self.elapsed(),
                "secondsSinceProgress": (
                    self.seconds_since_progress() if self.state == "running" else None
                ),
                "stalled": self.is_stalled(),
                "stallTimeout": self.stall_timeout,
                "createdAt": _iso(self.created_at),
                "finishedAt": _iso(self.finished_at) if self.finished_at else None,
                "params": self.params,
            }
            if self.rules:
                out["rules"] = self.rules
            if self.discarded:
                out["discarded"] = True
            if log_lines:
                out["logTail"] = list(self.log)[-int(log_lines) :]
            if self.error:
                out["error"] = self.error
            if self.apply_fn is not None and not self.discarded:
                out["applyStep"] = {
                    "required": True,
                    "applied": self.applied is not None,
                    "hint": (
                        "Call job_apply with this jobId to write the result into the board"
                        if self.applied is None and self.state == "succeeded"
                        else None
                    ),
                }
            if include_result and self.result is not None:
                out["result"] = self.result
            if self.applied is not None:
                out["applyResult"] = self.applied
            if self.notify_file:
                out["notifyFile"] = self.notify_file
                out["notified"] = self.notified
                if self.notify_error:
                    out["notifyError"] = self.notify_error
            return out


class JobContext:
    """Handle given to a job function to report progress and honour cancel."""

    def __init__(self, job: Job) -> None:
        self._job = job

    @property
    def job_id(self) -> str:
        return self._job.id

    @property
    def cancelled(self) -> bool:
        return self._job.cancel_event.is_set()

    def check_cancelled(self) -> None:
        if self.cancelled:
            raise JobCancelled()

    def resume_after_cancel(self) -> None:
        """Clears a cancel request the job has handled by stopping early with a usable result
        (e.g. Freerouting's best board so far): the remaining steps then run normally and the
        job can succeed. A later cancel request stops it again."""
        self._job.cancel_event.clear()

    def log(self, line: str) -> None:
        with self._job.lock:
            self._job.log.append(str(line).rstrip("\r\n"))
            self._job.last_output_at = time.time()

    def progress(self, fraction: Optional[float] = None, message: Optional[str] = None) -> None:
        """Record progress. This is what resets the stall clock."""
        with self._job.lock:
            if fraction is not None:
                self._job.progress = max(0.0, min(1.0, float(fraction)))
            if message is not None:
                self._job.message = message
            self._job.last_progress_at = time.time()

    def set_message(self, message: str) -> None:
        """Change the status message without counting as progress."""
        with self._job.lock:
            self._job.message = message

    def stalled_for(self) -> float:
        return self._job.seconds_since_progress()

    def register_process(self, proc: subprocess.Popen, soft_stop: bool = False) -> None:
        """``soft_stop``: the process stops by itself when asked (see ``run_process(stop_file)``),
        so cancelling the job must not kill it (it would lose the result it is about to write)."""
        with self._job.lock:
            self._job.processes.append(proc)
            if soft_stop:
                self._job.soft_stop_processes.add(id(proc))

    def unregister_process(self, proc: subprocess.Popen) -> None:
        with self._job.lock:
            if proc in self._job.processes:
                self._job.processes.remove(proc)
            self._job.soft_stop_processes.discard(id(proc))


class JobManager:
    """Process-wide registry of jobs."""

    def __init__(self) -> None:
        self._jobs: "collections.OrderedDict[str, Job]" = collections.OrderedDict()
        self._lock = threading.Lock()
        # (kind, params) -> first log line of every job (board path + rule fingerprint,
        # utils.rule_fingerprint; MCP_ISSUES #86). Runs on the starting (main) thread.
        self._start_note: Optional[Callable[[str, Dict[str, Any]], Optional[str]]] = None

    def set_start_note(
        self, provider: Optional[Callable[[str, Dict[str, Any]], Optional[str]]]
    ) -> None:
        """Install the provider of every job's first log line (None removes it)."""
        self._start_note = provider

    def start(
        self,
        kind: str,
        fn: Callable[[JobContext], Optional[Dict[str, Any]]],
        *,
        params: Optional[Dict[str, Any]] = None,
        stall_timeout: Optional[float] = None,
        apply_fn: Optional[Callable[[Job, Dict[str, Any]], Dict[str, Any]]] = None,
        cleanup_fn: Optional[Callable[[Job], None]] = None,
    ) -> Job:
        """Run ``fn(ctx)`` in a daemon thread and return the job at once.

        ``fn`` returns the job's result dict (or raises). A result containing
        ``"success": False`` marks the job ``failed`` (with the result kept).
        ``apply_fn(job, params)`` is the optional main-thread completion step,
        run by :meth:`apply`. ``cleanup_fn(job)`` runs when the job is
        forgotten (pruned), e.g. to delete a staging directory.
        """
        job = Job(kind, params=params, stall_timeout=stall_timeout, apply_fn=apply_fn)
        job._cleanup_fn = cleanup_fn  # type: ignore[attr-defined]
        ctx = JobContext(job)
        if self._start_note is not None:
            try:
                note = self._start_note(kind, dict(params or {}))
            except Exception:  # a log line never stops a job
                note = None
            if note:
                job.rules = note
                ctx.log(note)

        def runner() -> None:
            with job.lock:
                job.state = "running"
                job.started_at = time.time()
                job.last_progress_at = job.started_at
            state, result, error = "succeeded", None, None
            try:
                with foreground_busy():  # the symbol warm-up yields while a job runs
                    result = fn(ctx)
                if job.cancel_event.is_set():
                    state = "cancelled"
                elif isinstance(result, dict) and result.get("success") is False:
                    state = "failed"
                    error = result.get("message") or "job reported failure"
            except JobCancelled:
                state = "cancelled"
            except Exception as exc:  # pragma: no cover - defensive
                logger.exception(f"Job {job.id} crashed")
                state, error = "failed", f"{type(exc).__name__}: {exc}"
            finally:
                _kill_all(job)
            with job.lock:
                job.state = state
                job.result = result
                job.error = error
                job.finished_at = time.time()
                if state == "succeeded":
                    job.progress = 1.0
            _notify(job)
            if state != "succeeded" and cleanup_fn is not None:
                # Nothing can be applied from a failed/cancelled job: free its files now.
                try:
                    cleanup_fn(job)
                except Exception:
                    pass
            self._prune()

        thread = threading.Thread(target=runner, name=f"job-{job.id}", daemon=True)
        job.thread = thread
        with self._lock:
            self._jobs[job.id] = job
        thread.start()
        return job

    def get(self, job_id: str) -> Optional[Job]:
        with self._lock:
            return self._jobs.get(job_id)

    def list(self, kind: Optional[str] = None, states: Optional[Sequence[str]] = None) -> List[Job]:
        with self._lock:
            jobs = list(self._jobs.values())
        if kind:
            jobs = [j for j in jobs if j.kind == kind]
        if states:
            jobs = [j for j in jobs if j.state in states]
        return jobs

    def cancel(self, job_id: str) -> Optional[Job]:
        job = self.get(job_id)
        if job is None:
            return None
        job.cancel_event.set()
        _kill_all(job)
        return job

    def discard(self, job_id: str) -> Optional[Job]:
        """Drop a finished job's result so nothing waits for its job_apply (MCP_ISSUES #122).

        A queued or running job is cancelled first (call :meth:`wait` before discarding when
        its processes must be gone). The job stays listed (state unchanged, ``discarded``) so
        a later job_status still explains what happened; its staging files are freed.
        """
        job = self.get(job_id)
        if job is None:
            return None
        if job.state not in FINISHED_STATES:
            self.cancel(job_id)
        with job.lock:
            job.discarded = True
            job.result = None
        cleanup = getattr(job, "_cleanup_fn", None)
        if cleanup and job.state in FINISHED_STATES:
            try:
                cleanup(job)
            except Exception:
                pass
        return job

    def set_notify_file(self, job_id: str, path: str) -> Optional[Job]:
        """Write a completion file at ``path`` when the job ends (at once if it has ended).

        ``path`` must already be validated (``notify_file.validate_notify_path``).
        """
        job = self.get(job_id)
        if job is None:
            return None
        with job.lock:
            job.notify_file = path
            job.notified = False
            job.notify_error = None
            finished = job.state in FINISHED_STATES and job.finished_at is not None
        if finished:
            _notify(job)
        return job

    def wait(self, job_id: str, timeout: Optional[float] = None) -> Optional[Job]:
        """Block until the job finishes (used by the synchronous code paths and tests)."""
        job = self.get(job_id)
        if job is not None and job.thread is not None:
            job.thread.join(timeout)
        return job

    def apply(self, job_id: str, params: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        """Run a finished job's completion step on the calling (main) thread."""
        job = self.get(job_id)
        if job is None:
            return {"success": False, "message": f"Unknown job {job_id}"}
        if job.apply_fn is None:
            return {"success": False, "message": f"Job {job_id} ({job.kind}) has no apply step"}
        if job.discarded:
            return {
                "success": False,
                "message": f"Job {job_id} was discarded (job_discard); its result is gone",
            }
        if job.state != "succeeded":
            return {
                "success": False,
                "message": f"Job {job_id} is {job.state}; only a succeeded job can be applied",
                "state": job.state,
            }
        if job.applied is not None and job.applied.get("success"):
            return {
                "success": False,
                "message": f"Job {job_id} was already applied",
                "applyResult": job.applied,
            }
        result = job.apply_fn(job, dict(params or {}))
        with job.lock:
            # Keep a copy without private dispatcher keys for later status calls.
            job.applied = {k: v for k, v in result.items() if not k.startswith("_")}
        return result

    def _prune(self) -> None:
        with self._lock:
            finished = [j for j in self._jobs.values() if j.state in FINISHED_STATES]
            excess = len(finished) - MAX_FINISHED_JOBS
            for job in finished[: max(0, excess)]:
                self._jobs.pop(job.id, None)
                cleanup = getattr(job, "_cleanup_fn", None)
                if cleanup:
                    try:
                        cleanup(job)
                    except Exception:
                        pass


def _notify(job: Job) -> None:
    """Write the job's completion file, once (no-op without a notify file)."""
    from utils.notify_file import build_notification, write_notification

    with job.lock:
        path = job.notify_file
        if not path or job.notified or job.state not in FINISHED_STATES:
            return
        job.notified = True
        result = job.result
        state = job.state
        message = job.message
        if isinstance(result, dict) and result.get("message"):
            message = str(result.get("message"))
        if state == "succeeded" and job.apply_fn is not None:
            next_step = (
                f"Call job_apply with jobId {job.id} to write the result into the board "
                "(job_status shows the full result)."
            )
        elif state == "succeeded":
            next_step = f"Call job_status with jobId {job.id} for the full reply."
        else:
            next_step = f"Call job_status with jobId {job.id} for the log and details."
        payload = build_notification(
            job_id=job.id,
            tool=job.kind,
            state=state,
            elapsed_seconds=job.elapsed(),
            finished_at=_iso(job.finished_at),
            message=message,
            result=result,
            error=job.error,
            next_step=next_step,
            notify_path=path,
        )
    error = write_notification(path, payload)
    if error:
        with job.lock:
            job.notify_error = error


def _kill_all(job: Job) -> None:
    with job.lock:
        procs = [p for p in job.processes if id(p) not in job.soft_stop_processes]
    for proc in procs:
        if proc.poll() is None:
            try:
                proc.kill()
            except Exception:
                pass


def _iso(ts: Optional[float]) -> Optional[str]:
    if ts is None:
        return None
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(ts))


def run_process(
    ctx: JobContext,
    cmd: List[str],
    *,
    cwd: Optional[str] = None,
    env: Optional[Dict[str, str]] = None,
    timeout: Optional[float] = None,
    stall_timeout: Optional[float] = None,
    on_line: Optional[Callable[[str], None]] = None,
    log_prefix: str = "",
    stop_file: Optional[str] = None,
    stop_grace: float = 90.0,
) -> Dict[str, Any]:
    """Run ``cmd``, streaming its merged stdout/stderr into the job log.

    ``stop_file``: a process that stops gracefully when this file appears (Freerouting's
    ``-Dfreerouting.stop_file``). On cancel, timeout or stall the file is created first and the
    process gets ``stop_grace`` seconds to finish and write its result before it is killed;
    cancelling the job does not kill it directly.

    ``on_line(line)`` sees every output line and is where a caller decides what
    counts as progress (``ctx.progress``). The process is killed when the job
    is cancelled, when ``timeout`` seconds pass, or when ``stall_timeout``
    seconds pass without ``ctx.progress`` being called.

    Returns ``{"returncode", "reason": "exited"|"timeout"|"stalled"|"cancelled",
    "elapsed", "tail": [last lines]}``.
    """
    proc = subprocess.Popen(
        cmd,
        cwd=cwd,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        stdin=subprocess.DEVNULL,
        text=True,
        encoding="utf-8",
        errors="replace",
        bufsize=1,
        creationflags=windows_no_console_flags(),
    )
    ctx.register_process(proc, soft_stop=bool(stop_file))
    tail: Deque[str] = collections.deque(maxlen=60)

    def reader() -> None:
        assert proc.stdout is not None
        for line in proc.stdout:
            line = line.rstrip("\r\n")
            tail.append(line)
            ctx.log(log_prefix + line)
            if on_line is not None:
                try:
                    on_line(line)
                except Exception:  # pragma: no cover - parser bugs must not kill the job
                    pass

    t = threading.Thread(target=reader, daemon=True)
    t.start()
    start = time.time()
    ctx.progress()  # starting the process is progress
    reason = "exited"
    while True:
        try:
            proc.wait(timeout=0.5)
            break
        except subprocess.TimeoutExpired:
            pass
        now = time.time()
        if ctx.cancelled:
            reason = "cancelled"
        elif timeout and now - start > float(timeout):
            reason = "timeout"
        elif stall_timeout and ctx.stalled_for() > float(stall_timeout):
            reason = "stalled"
        if reason != "exited":
            if stop_file:
                try:
                    with open(stop_file, "w", encoding="utf-8", newline="\n") as fh:
                        fh.write(reason)
                    ctx.log(f"{log_prefix}stop requested ({reason}); waiting for the result")
                    proc.wait(timeout=stop_grace)
                    break
                except Exception:
                    pass  # did not stop in time: killed below
            try:
                proc.kill()
            except Exception:
                pass
            try:
                proc.wait(timeout=10)
            except Exception:
                pass
            break
    t.join(timeout=5)
    ctx.unregister_process(proc)
    if reason == "exited" and ctx.cancelled:
        reason = "cancelled"  # JobManager.cancel killed it before the loop noticed
    graceful = bool(stop_file) and reason != "exited" and os.path.isfile(stop_file)
    return {
        "returncode": proc.returncode,
        "reason": reason,
        "elapsed": round(time.time() - start, 1),
        "tail": list(tail),
        "stoppedGracefully": graceful and proc.returncode is not None,
    }


JOBS = JobManager()
