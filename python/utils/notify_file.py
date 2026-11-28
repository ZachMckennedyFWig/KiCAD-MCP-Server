"""Completion files for background jobs (``notifyFile``).

Without this, the only way to learn that a job finished was to call ``job_status``
again and again: a 20-minute autoroute cost about 60 tool calls. A caller that passes
``notifyFile`` (an absolute path whose folder exists) with a job-starting call gets a
small JSON file at that path when the job ends, whether it succeeded, failed or was
cancelled. A shell watcher on the client side can block on the file instead of polling
the MCP server.

The file is written atomically (a temporary file in the same folder, then a rename), so a
watcher never reads half a file, and with LF line endings::

    {
      "jobId": "autoroute-1a2b3c4d5e",
      "tool": "autoroute",
      "state": "succeeded",            # succeeded | failed | cancelled
      "elapsedSeconds": 812.4,
      "finishedAt": "2026-11-28T14:03:11",
      "message": "...",
      "result": {...}                  # when small; else "resultFile": "<notify>.result.json"
      "next": "Call job_apply ..."     # what to do now
    }

The Node bridge writes the same format for its own background calls
(``src/notify-file.ts``); this module covers the Python worker's jobs
(``utils/jobs.py``: autoroute, route_nets with ``async:true``).
"""

from __future__ import annotations

import json
import logging
import os
import time
import uuid
from typing import Any, Dict, Optional, Tuple

logger = logging.getLogger("kicad_interface")

NOTIFY_FILE_PARAM = "notifyFile"
# A result whose JSON is longer than this goes to a separate file next to the notify file.
INLINE_RESULT_MAX_CHARS = 4000


def validate_notify_path(value: Any) -> Tuple[Optional[str], Optional[str]]:
    """``(path, None)`` for a usable notify path, else ``(None, reason)``.

    The path must be absolute (the worker's working folder is not the caller's) and its
    folder must exist (nothing is created on the caller's behalf). An existing file is
    replaced when the job ends.
    """
    if not isinstance(value, str) or not value.strip():
        return None, "notifyFile must be a file path (a non-empty string)"
    path = value.strip()
    if not os.path.isabs(path):
        return None, f"notifyFile must be an absolute path; got {path!r}"
    path = os.path.normpath(path)
    parent = os.path.dirname(path)
    if not parent or not os.path.isdir(parent):
        return None, f"notifyFile's folder does not exist: {parent or path}"
    if os.path.isdir(path):
        return None, f"notifyFile names a folder, not a file: {path}"
    return path, None


def result_file_for(notify_path: str) -> str:
    """Where a result too large to inline is written: ``<name>.result.json`` beside it."""
    base, ext = os.path.splitext(notify_path)
    return (base if ext.lower() == ".json" else notify_path) + ".result.json"


def write_json_atomic(path: str, payload: Any) -> None:
    """Write ``payload`` as JSON (LF) to ``path`` through a temp file and a rename.

    The rename is retried briefly: on Windows a watcher that has the old file open
    makes ``os.replace`` fail with a sharing violation for a moment.
    """
    text = json.dumps(payload, indent=2, default=str) + "\n"
    tmp = f"{path}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp"
    with open(tmp, "w", encoding="utf-8", newline="") as fh:
        fh.write(text)
    last: Optional[OSError] = None
    for attempt in range(10):
        try:
            os.replace(tmp, path)
            return
        except OSError as exc:  # pragma: no cover - timing dependent (Windows sharing)
            last = exc
            time.sleep(0.05 * (attempt + 1))
    try:
        os.remove(tmp)
    except OSError:
        pass
    if last is not None:
        raise last


def build_notification(
    *,
    job_id: Optional[str],
    tool: str,
    state: str,
    elapsed_seconds: Optional[float],
    finished_at: Optional[str],
    message: str = "",
    result: Any = None,
    error: Optional[str] = None,
    next_step: Optional[str] = None,
    notify_path: Optional[str] = None,
) -> Dict[str, Any]:
    """The notify file's content; a large result is written to its own file."""
    payload: Dict[str, Any] = {
        "jobId": job_id,
        "tool": tool,
        "state": state,
        "elapsedSeconds": elapsed_seconds,
        "finishedAt": finished_at,
        "message": message or "",
    }
    if error:
        payload["error"] = error
    if result is not None:
        try:
            text = json.dumps(result, default=str)
        except (TypeError, ValueError):
            text = json.dumps(str(result))
        if len(text) <= INLINE_RESULT_MAX_CHARS or not notify_path:
            payload["result"] = result
        else:
            target = result_file_for(notify_path)
            try:
                write_json_atomic(target, result)
                payload["resultFile"] = target
            except OSError as exc:
                payload["resultFileError"] = str(exc)
            payload["resultChars"] = len(text)
    if next_step:
        payload["next"] = next_step
    return payload


def write_notification(path: str, payload: Dict[str, Any]) -> Optional[str]:
    """Write a notification; returns an error message instead of raising."""
    try:
        write_json_atomic(path, payload)
        return None
    except OSError as exc:
        logger.warning(f"Could not write notifyFile {path}: {exc}")
        return str(exc)
