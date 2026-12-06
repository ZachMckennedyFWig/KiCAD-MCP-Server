"""Notice a worker whose SWIG state is corrupted and ask the bridge to restart it (MCP_ISSUES #45).

KiCad 10's SWIG bindings can be damaged for the rest of the process: a ``board.Remove()``
whose item is then freed by Python (see ``utils/board_items.py``) leaves pcbnew handing
back bare ``SwigPyObject``s, so every later call fails (``'SwigPyObject' object has no
attribute 'NetsByName'``), ``open_project`` included. Reloading the pcbnew module in the
same process does not repair it. Before, the worker stayed broken until the whole MCP
server was restarted by hand.

After every top-level command the stdin loop (``kicad_interface.main``) calls
:meth:`WorkerHealth.after_command`. It

* probes the loaded board and the objects it hands back (net info, a footprint, a track):
  a bare ``SwigPyObject`` there means the process is damaged;
* honours a restart already requested by the command itself (:func:`request_restart`,
  e.g. ``open_project`` whose freshly loaded board came back dehydrated);
* then adds ``workerRestartRequired: {reason, boardPath, unsavedChanges}`` to the reply,
  with a warning that says what happened and what to do. The TypeScript bridge restarts
  the worker when it sees the flag and re-opens ``boardPath`` from disk; nothing is
  re-run for the caller;
* reports the board the session holds as the private ``_workerBoard: {boardPath}``
  whenever it changes (open_project, open_board, a ``boardPath`` switch, close_project,
  or a program calling ``kicad.open_project``), so the bridge knows what to re-open even
  when the worker can no longer say it.
"""

from __future__ import annotations

import logging
import re
from typing import Any, Dict, List, Optional

logger = logging.getLogger("kicad_interface")

RESTART_FLAG_ATTR = "_worker_restart_required"
REPLY_KEY = "workerRestartRequired"
BOARD_REPORT_KEY = "_workerBoard"

# What a reply says when a SWIG proxy came back without its Python class.
SWIG_SYMPTOM = re.compile(
    r"'SwigPyObject' object (?:has no attribute|is not iterable|is not subscriptable)"
    r"|SWIG proxy is dehydrated|dehydrated SWIG proxy",
    re.IGNORECASE,
)

_UNSET = object()


def request_restart(iface: Any, reason: str) -> None:
    """Mark the worker as needing a restart (the first reason wins)."""
    if getattr(iface, RESTART_FLAG_ATTR, None):
        return
    logger.error(f"KiCad worker needs a restart: {reason}")
    try:
        setattr(iface, RESTART_FLAG_ATTR, reason)
    except Exception:  # a frozen test double: the reply flag below still goes out
        pass


def restart_reason(iface: Any) -> Optional[str]:
    reason = getattr(iface, RESTART_FLAG_ATTR, None)
    return str(reason) if reason else None


def _first(items: Any) -> Any:
    try:
        return next(iter(items), None)
    except TypeError:
        return None


def probe_board(board: Any) -> Optional[str]:
    """``None`` when ``board`` and the objects it hands back dispatch normally, else
    what is broken. Best-effort: a getter the object does not have is skipped, so
    test doubles and IPC stand-ins are not reported as broken."""
    if board is None:
        return None
    try:
        for name in ("GetDesignSettings", "GetFileName"):
            if not hasattr(board, name):
                return f"the BOARD proxy lost its methods ({name} is missing)"
        get_netinfo = getattr(board, "GetNetInfo", None)
        if callable(get_netinfo):
            netinfo = get_netinfo()
            if netinfo is not None and not hasattr(netinfo, "NetsByName"):
                return "the board's net list came back as a bare SwigPyObject"
        for getter, method, what in (
            ("GetFootprints", "GetPosition", "footprint"),
            ("GetTracks", "GetStart", "track"),
        ):
            fn = getattr(board, getter, None)
            if not callable(fn):
                continue
            first = _first(fn())
            if first is not None and not hasattr(first, method):
                return f"a {what} the board returned is a bare SwigPyObject"
            if what == "footprint" and first is not None and callable(getattr(first, "Pads", None)):
                # The damage is per SWIG type: a footprint can be fine while its pad list
                # comes back bare (``'SwigPyObject' object is not iterable``).
                pad = _first(first.Pads())
                if pad is not None and not hasattr(pad, "GetNumber"):
                    return "a pad the board returned is a bare SwigPyObject"
    except Exception as exc:  # iteration itself failing is the damage looked for
        return f"probing the board raised {type(exc).__name__}: {exc}"
    return None


def _reply_text(response: Dict[str, Any]) -> str:
    parts: List[str] = []
    for key in ("message", "errorDetails"):
        value = response.get(key)
        if isinstance(value, str):
            parts.append(value)
    error = response.get("error")
    if isinstance(error, dict):
        parts.extend(str(error.get(k, "")) for k in ("message", "traceback"))
    elif isinstance(error, str):
        parts.append(error)
    return "\n".join(parts)


def unsaved_changes(iface: Any) -> Optional[bool]:
    """Whether the in-memory board holds edits that are not on disk, as far as the
    worker knows: True after a refused auto-save or a ``save:false`` program, None
    when the last save failed, else False (every edit was auto-saved)."""
    status = getattr(iface, "_last_auto_save_status", None)
    if not isinstance(status, dict):
        return False
    if status.get("memChangesUnsaved"):
        return True
    if status.get("saved") is False and status.get("error"):
        return None
    return False


def _unsaved_text(unsaved: Optional[bool]) -> str:
    if unsaved is True:
        return "The board had edits in memory that were not saved; they are lost."
    if unsaved is None:
        return "The last save of the board failed, so in-memory edits may be lost."
    return "Every board edit had been saved, so nothing is lost."


def _job_summaries() -> List[Dict[str, Any]]:
    """Worker jobs a restart would lose: queued/running ones, and finished ones whose
    result has not been applied yet."""
    try:
        from utils.jobs import JOBS
    except Exception:
        return []
    out = []
    for job in JOBS.list():
        try:
            snap = job.snapshot(log_lines=0, include_result=False)
        except Exception:
            continue
        state = snap.get("state")
        apply_step = snap.get("applyStep") or {}
        pending_apply = (
            state == "succeeded" and apply_step.get("required") and not apply_step.get("applied")
        )
        if state in ("queued", "running") or pending_apply:
            out.append(
                {
                    "jobId": snap.get("jobId"),
                    "kind": snap.get("kind"),
                    "state": state,
                    **({"notApplied": True, "discardWith": "job_discard"} if pending_apply else {}),
                    "elapsedSeconds": snap.get("elapsedSeconds"),
                }
            )
    return out


class WorkerHealth:
    """Per-process state for the checks the stdin loop runs after each command."""

    def __init__(self) -> None:
        # The bridge starts out knowing no board, so nothing is reported until one opens.
        self._reported: Any = None
        self.known_board_path: Optional[str] = None

    # -- board tracking --------------------------------------------------- #

    def _current_path(self, iface: Any, broken: bool) -> Optional[str]:
        if broken:
            return self.known_board_path
        board = getattr(iface, "board", None)
        try:
            getter = getattr(iface, "_authoritative_board_path", None)
            path = getter() if callable(getter) else None
        except Exception:
            path = None
        if path is None and board is not None:
            # A board is loaded but cannot name its file right now: keep the last known.
            return self.known_board_path
        return path

    def track(self, iface: Any, response: Dict[str, Any], broken: bool) -> None:
        path = self._current_path(iface, broken)
        self.known_board_path = path
        if path != self._reported:
            response[BOARD_REPORT_KEY] = {"boardPath": path}
            self._reported = path

    # -- the check -------------------------------------------------------- #

    def diagnose(self, iface: Any, response: Dict[str, Any]) -> Optional[str]:
        """The reason the worker must be restarted, or None."""
        reason = restart_reason(iface)
        if reason:
            return reason
        board = getattr(iface, "board", None)
        problem = probe_board(board)
        if problem:
            request_restart(iface, problem)
            return problem
        symptom = SWIG_SYMPTOM.search(_reply_text(response))
        if symptom:
            # The damage is per SWIG type, so the probe above can miss it (a footprint
            # list fine, its pad list bare); a reply naming a bare proxy is evidence enough.
            reason = f"a SWIG proxy came back without its Python class ({symptom.group(0)})"
            request_restart(iface, reason)
            return reason
        return None

    def after_command(self, iface: Any, command: Optional[str], response: Any) -> Any:
        """Add ``workerRestartRequired`` and ``_workerBoard`` to a top-level reply."""
        if not isinstance(response, dict):
            return response
        try:
            reason = self.diagnose(iface, response)
            self.track(iface, response, broken=bool(reason))
            if reason:
                self.mark(iface, command, response, reason)
        except Exception as exc:  # the health check must never cost the reply
            logger.warning(f"worker health check after {command} failed: {exc}")
        return response

    def mark(self, iface: Any, command: Optional[str], response: Dict[str, Any], reason: str):
        unsaved = unsaved_changes(iface)
        board_path = self.known_board_path
        response[REPLY_KEY] = {
            "reason": reason,
            "boardPath": board_path,
            "unsavedChanges": unsaved,
        }
        reopen = (
            f"re-opens {board_path} from disk" if board_path else "starts it with no board open"
        )
        warning = (
            f"The KiCad worker's SWIG state is corrupted ({reason}; MCP_ISSUES #45) and "
            f"cannot be repaired inside this process. The MCP server restarts the worker and "
            f"{reopen}. {_unsaved_text(unsaved)} Retry the call after the restart (the next "
            "call waits for it); if this call changed the board, check the board first "
            "instead of repeating it."
        )
        warnings = response.get("warnings")
        if isinstance(warnings, list):
            warnings.append(warning)
        else:
            response["warnings"] = [warning] if warnings is None else [str(warnings), warning]
        if response.get("success") is False:
            message = str(response.get("message") or f"{command} failed")
            response["message"] = (
                f"{message} (the KiCad worker is broken and is being restarted: see "
                f"{REPLY_KEY})"
            )

    # -- _session_state --------------------------------------------------- #

    def session_state(self, iface: Any) -> Dict[str, Any]:
        """What restart_worker needs to know before it restarts this worker."""
        reason = restart_reason(iface) or probe_board(getattr(iface, "board", None))
        path = self._current_path(iface, broken=bool(reason))
        if path:
            self.known_board_path = path
        return {
            "success": True,
            "boardPath": path,
            "sessionBackend": getattr(iface, "session_backend", None),
            "unsavedChanges": unsaved_changes(iface),
            "healthy": not reason,
            **({"restartReason": reason} if reason else {}),
            "jobs": _job_summaries(),
        }
