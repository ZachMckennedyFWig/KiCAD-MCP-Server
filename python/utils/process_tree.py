"""Keep a child process and everything it starts together, so all of it can be killed.

A ``run_parallel`` worker (``utils/worker_pool.py``) hosts a whole backend, which may
start kicad-cli, Java (Freerouting) or another Python. Killing only the worker when it
times out would leave those running, orphaned. :class:`ProcessGroup` puts the worker in
a Windows *job object* created with ``JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE`` (every process
it starts joins the job), or in a new POSIX session, and :meth:`ProcessGroup.kill` ends
the whole tree. On Windows the job also ends the tree if this process dies first: the
handle is closed by the OS and the job kills its members.

Standard library only (``ctypes``); no window is ever involved.
"""

from __future__ import annotations

import os
import signal
import subprocess
import sys
from typing import Any, Dict, Optional

_IS_WINDOWS = sys.platform.startswith("win")

if _IS_WINDOWS:  # pragma: no cover - exercised on Windows only
    import ctypes
    from ctypes import wintypes

    _k32 = ctypes.WinDLL("kernel32", use_last_error=True)

    class _IoCounters(ctypes.Structure):
        _fields_ = [
            (name, ctypes.c_ulonglong)
            for name in (
                "ReadOperationCount",
                "WriteOperationCount",
                "OtherOperationCount",
                "ReadTransferCount",
                "WriteTransferCount",
                "OtherTransferCount",
            )
        ]

    class _BasicLimits(ctypes.Structure):
        _fields_ = [
            ("PerProcessUserTimeLimit", ctypes.c_int64),
            ("PerJobUserTimeLimit", ctypes.c_int64),
            ("LimitFlags", wintypes.DWORD),
            ("MinimumWorkingSetSize", ctypes.c_size_t),
            ("MaximumWorkingSetSize", ctypes.c_size_t),
            ("ActiveProcessLimit", wintypes.DWORD),
            ("Affinity", ctypes.c_size_t),
            ("PriorityClass", wintypes.DWORD),
            ("SchedulingClass", wintypes.DWORD),
        ]

    class _ExtendedLimits(ctypes.Structure):
        _fields_ = [
            ("BasicLimitInformation", _BasicLimits),
            ("IoInfo", _IoCounters),
            ("ProcessMemoryLimit", ctypes.c_size_t),
            ("JobMemoryLimit", ctypes.c_size_t),
            ("PeakProcessMemoryUsed", ctypes.c_size_t),
            ("PeakJobMemoryUsed", ctypes.c_size_t),
        ]

    _JOB_OBJECT_EXTENDED_LIMIT_INFORMATION = 9
    _JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x2000
    _PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
    _STILL_ACTIVE = 259

    _k32.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
    _k32.CreateJobObjectW.restype = wintypes.HANDLE
    _k32.SetInformationJobObject.argtypes = [
        wintypes.HANDLE,
        ctypes.c_int,
        ctypes.c_void_p,
        wintypes.DWORD,
    ]
    _k32.SetInformationJobObject.restype = wintypes.BOOL
    _k32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
    _k32.AssignProcessToJobObject.restype = wintypes.BOOL
    _k32.TerminateJobObject.argtypes = [wintypes.HANDLE, wintypes.UINT]
    _k32.TerminateJobObject.restype = wintypes.BOOL
    _k32.CloseHandle.argtypes = [wintypes.HANDLE]
    _k32.CloseHandle.restype = wintypes.BOOL
    _k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    _k32.OpenProcess.restype = wintypes.HANDLE
    _k32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
    _k32.GetExitCodeProcess.restype = wintypes.BOOL


def pid_alive(pid: int) -> bool:
    """Whether a process with this id is still running (never signals it)."""
    if not pid or pid <= 0:
        return False
    if _IS_WINDOWS:  # pragma: no cover - Windows only
        handle = _k32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
        if not handle:
            return False
        try:
            code = wintypes.DWORD()
            if not _k32.GetExitCodeProcess(handle, ctypes.byref(code)):
                return False
            return code.value == _STILL_ACTIVE
        finally:
            _k32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    try:  # a zombie child of ours counts as gone
        done, _ = os.waitpid(pid, os.WNOHANG)
        return done == 0
    except ChildProcessError:
        return True


class ProcessGroup:
    """One child process and its descendants, killed together.

    Usage::

        group = ProcessGroup()
        proc = subprocess.Popen(cmd, ..., **group.popen_kwargs())
        group.adopt(proc)
        ...
        group.kill()     # the child and everything it started
        group.close()    # always (Windows: closing the job kills what is left)
    """

    def __init__(self) -> None:
        self._job: Any = None
        self._proc: Optional[subprocess.Popen] = None
        self.contained = False

    def popen_kwargs(self) -> Dict[str, Any]:
        """Extra ``Popen`` arguments: a new session on POSIX (its own process group)."""
        if _IS_WINDOWS:
            return {}
        return {"start_new_session": True}

    def adopt(self, proc: subprocess.Popen) -> bool:
        """Put ``proc`` (just started) in the group. Returns whether its descendants are
        contained too (False: only ``proc`` itself can be killed)."""
        self._proc = proc
        if not _IS_WINDOWS:
            self.contained = True
            return True
        try:  # pragma: no cover - Windows only
            job = _k32.CreateJobObjectW(None, None)
            if not job:
                return False
            info = _ExtendedLimits()
            info.BasicLimitInformation.LimitFlags = _JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
            ok = _k32.SetInformationJobObject(
                job,
                _JOB_OBJECT_EXTENDED_LIMIT_INFORMATION,
                ctypes.byref(info),
                ctypes.sizeof(info),
            )
            handle = getattr(proc, "_handle", None)
            if ok and handle is not None and _k32.AssignProcessToJobObject(job, int(handle)):
                self._job = job
                self.contained = True
                return True
            _k32.CloseHandle(job)
        except Exception:
            pass
        return False

    def kill(self) -> None:
        """Kill the child and every process it started (best effort, never raises)."""
        proc = self._proc
        if _IS_WINDOWS and self._job is not None:  # pragma: no cover - Windows only
            try:
                _k32.TerminateJobObject(self._job, 1)
            except Exception:
                pass
        elif not _IS_WINDOWS and proc is not None:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except Exception:
                pass
        if proc is not None and proc.poll() is None:
            try:
                proc.kill()
            except Exception:
                pass

    def close(self) -> None:
        """Release the group. On Windows any member still running is killed with it."""
        job, self._job = self._job, None
        if _IS_WINDOWS and job is not None:  # pragma: no cover - Windows only
            try:
                _k32.CloseHandle(job)
            except Exception:
                pass
