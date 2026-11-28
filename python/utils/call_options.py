"""Per-call options the dispatcher handles for every command.

``KiCADInterface.handle_command`` runs each command through :func:`run_with_call_options`,
which takes these keys out of the parameters before the handler sees them:

* ``notifyFile``  an absolute path; when the command starts a worker job (its reply is
  ``{"async": true, "jobId": ...}``), the job writes a completion file there when it ends
  (``utils/jobs.py``, format in ``utils/notify_file.py``). Validated before the command
  runs: absolute, and its folder must exist.
* ``allowStale`` / ``saveFirst``  what to do when a command that reads the board file
  (``utils/stale_board.py``) is called while the loaded board has unsaved edits.

The TypeScript bridge passes them on for the tools that take them (``src/call-context.ts``),
and ``kicad_execute`` programs pass them like any other parameter.
"""

from __future__ import annotations

from typing import Any, Callable, Dict

from utils.notify_file import NOTIFY_FILE_PARAM, validate_notify_path

from utils import stale_board

CALL_OPTION_KEYS = (
    NOTIFY_FILE_PARAM,
    stale_board.ALLOW_STALE_PARAM,
    stale_board.SAVE_FIRST_PARAM,
)


def _add_warning(result: Dict[str, Any], note: str) -> None:
    warnings = result.get("warnings")
    if isinstance(warnings, list):
        warnings.append(note)
    elif warnings:
        result["warnings"] = [warnings, note]
    else:
        result["warnings"] = [note]


def run_with_call_options(
    iface: Any,
    command: str,
    params: Any,
    run: Callable[[Dict[str, Any]], Any],
) -> Any:
    """Apply the call options around ``run(params_without_them)``."""
    options: Dict[str, Any] = {}
    if isinstance(params, dict) and any(key in params for key in CALL_OPTION_KEYS):
        params = dict(params)
        options = {key: params.pop(key) for key in CALL_OPTION_KEYS if key in params}

    notify_path = None
    if options.get(NOTIFY_FILE_PARAM) is not None:
        notify_path, problem = validate_notify_path(options[NOTIFY_FILE_PARAM])
        if problem:
            return {
                "success": False,
                "message": f"{command} not started: invalid notifyFile",
                "errorDetails": problem,
            }

    refusal, note = stale_board.check(
        iface,
        command,
        params if isinstance(params, dict) else {},
        allow_stale=options.get(stale_board.ALLOW_STALE_PARAM),
        save_first=options.get(stale_board.SAVE_FIRST_PARAM),
    )
    if refusal is not None:
        return refusal

    result = run(params)

    if isinstance(result, dict):
        if note:
            _add_warning(result, note)
        if notify_path and result.get("async") is True and result.get("jobId"):
            from utils.jobs import JOBS

            job = JOBS.set_notify_file(str(result["jobId"]), notify_path)
            if job is not None:
                result["notifyFile"] = notify_path
            else:
                _add_warning(result, f"notifyFile ignored: job {result['jobId']} is not known")
    return result
