"""One ``run_parallel`` / :class:`utils.worker_pool.WorkerPool` job, in its own process.

Started (hidden, stdin = DEVNULL, through ``utils/py_subprocess.py`` so it gets the
server's ``sys.path``) by the pool as::

    python pool_worker.py <job.json>

It hosts a private backend, ``KiCADInterface().handle_command()``, on its own copy of the
project (the lab's ``tools/lab_host.py`` pattern), opens the board copy, runs the job's
``commands`` one at a time, then its Code Mode ``program`` (through ``kicad_execute``, so
the program sees the usual ``kicad.<name>(**params)`` names and its changes are saved once
at the end), saves the board copy and writes ``result.json``. It never sees the server's
own board or worker.

Progress goes to stdout as ``@@pool {json}`` lines, which the pool turns into job
progress; every other line (pcbnew's own output) only reaches the job's ``worker.log``.

Debugging a wedged worker: with ``KICAD_MCP_POOL_DEBUG_DUMP=<seconds>`` in the server's
environment every worker writes all its threads' stacks to ``stacks.txt`` in its job folder
every that many seconds (``faulthandler``).
"""

from __future__ import annotations

import json
import os
import sys
import time
import traceback
from typing import Any, Dict, List

EVENT_PREFIX = "@@pool "
_MAX_REPLY_CHARS = 200_000


def emit(event: str, **fields: Any) -> None:
    line = EVENT_PREFIX + json.dumps({"event": event, "t": round(time.time(), 2), **fields})
    try:
        sys.stdout.write(line + "\n")
        sys.stdout.flush()
    except Exception:
        pass


def _clean(reply: Any) -> Any:
    """A reply without image payloads or private keys, JSON-safe and bounded."""
    if isinstance(reply, dict):
        out = {}
        for key, value in reply.items():
            if key.startswith("_") or key in ("imageData", "images", "image"):
                continue
            out[key] = _clean(value)
        return out
    if isinstance(reply, list):
        return [_clean(v) for v in reply]
    return reply


def _jsonable(value: Any) -> Any:
    text = json.dumps(value, default=str)
    if len(text) > _MAX_REPLY_CHARS:
        return {"truncated": True, "chars": len(text), "head": text[:2000]}
    return json.loads(text)


def main(job_path: str) -> int:
    with open(job_path, "r", encoding="utf-8") as fh:
        job = json.load(fh)
    started = time.time()
    deadline = started + float(job.get("timeout") or 3600)
    result: Dict[str, Any] = {
        "ok": False,
        "label": job.get("label"),
        "replies": [],
        "timings": {},
        "pid": os.getpid(),
    }

    def finish(code: int) -> int:
        result["timings"]["totalSec"] = round(time.time() - started, 2)
        tmp = job["resultPath"] + ".tmp"
        with open(tmp, "w", encoding="utf-8", newline="") as fh:
            json.dump(_jsonable(result), fh)
        os.replace(tmp, job["resultPath"])
        emit("done", ok=bool(result.get("ok")))
        return code

    emit("start", pid=os.getpid())
    if os.environ.get("KICAD_MCP_POOL_DEBUG_DUMP"):
        import faulthandler

        dump = open(os.path.join(os.path.dirname(job_path), "stacks.txt"), "w", newline="")
        faulthandler.dump_traceback_later(
            float(os.environ["KICAD_MCP_POOL_DEBUG_DUMP"]), repeat=True, file=dump
        )
    try:
        import logging

        from kicad_interface import KiCADInterface

        # The worker's file log is per process; keep these quieter than the server.
        logging.getLogger("kicad_interface").setLevel(logging.WARNING)
        iface = KiCADInterface()
    except BaseException as exc:
        result["error"] = f"backend failed to start: {type(exc).__name__}: {exc}"
        result["traceback"] = traceback.format_exc()[-4000:]
        return finish(3)
    result["timings"]["startupSec"] = round(time.time() - started, 2)

    board = job["boardPath"]
    project = job.get("projectPath")
    if project and os.path.isfile(project):
        opened = iface.handle_command("open_project", {"filename": project})
    else:
        opened = iface.handle_command("open_board", {"boardPath": board})
    if not (isinstance(opened, dict) and opened.get("success")):
        result["error"] = "could not open the board copy: " + str(
            (opened or {}).get("message") if isinstance(opened, dict) else opened
        )
        return finish(3)
    emit("opened", board=board)

    commands: List[Dict[str, Any]] = list(job.get("commands") or [])
    stop_on_error = job.get("stopOnError", True) is not False
    failed = False
    for index, entry in enumerate(commands):
        name = str(entry.get("command") or "")
        params = dict(entry.get("params") or {})
        emit("command", index=index, total=len(commands), command=name)
        t0 = time.time()
        try:
            reply = iface.handle_command(name, params)
        except BaseException as exc:  # handle_command catches; be safe anyway
            reply = {"success": False, "message": f"{type(exc).__name__}: {exc}"}
        if not isinstance(reply, dict):
            reply = {"success": True, "value": reply}
        seconds = round(time.time() - t0, 2)
        result["replies"].append({"command": name, "seconds": seconds, "reply": _clean(reply)})
        if reply.get("success") is False:
            failed = True
            if stop_on_error:
                result["error"] = f"{name} failed: {reply.get('message') or 'no message'}"
                break

    program = job.get("program")
    if program and not (failed and stop_on_error):
        remaining = max(1.0, deadline - time.time() - 5.0)
        emit("program", timeoutSec=round(remaining))
        from commands import code_mode

        # The pool's own job timeout bounds the program; kicad_execute's 30 min cap
        # is for interactive calls.
        code_mode.MAX_TIMEOUT_SEC = max(code_mode.MAX_TIMEOUT_SEC, int(remaining) + 1)
        t0 = time.time()
        reply = iface.handle_command(
            "kicad_execute",
            {
                "code": program,
                "timeoutSec": remaining,
                "maxResultChars": int(job.get("maxResultChars") or 20000),
                "maxImages": 0,
            },
        )
        result["timings"]["programSec"] = round(time.time() - t0, 2)
        result["program"] = _clean(reply if isinstance(reply, dict) else {"value": reply})
        if not (isinstance(reply, dict) and reply.get("success")):
            failed = True
            result["error"] = "program failed: " + str(
                (reply or {}).get("message") if isinstance(reply, dict) else reply
            )

    # Save the copy (commands auto-save; this catches anything left in memory).
    try:
        if getattr(iface, "board", None) is not None:
            saved = iface.handle_command("save_board", {})
            if isinstance(saved, dict) and saved.get("success") is False:
                result.setdefault("warnings", []).append(
                    "final save failed: " + str(saved.get("message"))
                )
    except BaseException as exc:
        result.setdefault("warnings", []).append(f"final save failed: {exc}")
    result["boardPath"] = board
    result["ok"] = not failed
    return finish(0 if not failed else 2)


if __name__ == "__main__":
    if len(sys.argv) != 2:
        sys.stderr.write("usage: pool_worker.py <job.json>\n")
        sys.exit(64)
    sys.exit(main(sys.argv[1]))
