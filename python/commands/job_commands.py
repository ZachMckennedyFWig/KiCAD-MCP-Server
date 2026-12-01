"""MCP tools over the background-job registry (``utils/jobs.py``).

``job_status``, ``job_list`` and ``job_cancel`` only read or signal job state.
``job_apply`` runs a finished job's completion step (for ``autoroute``: write
the routed copy over the board file and reload it) on the main command thread,
so it never races another board mutation.
"""

from typing import Any, Dict

from utils.jobs import FINISHED_STATES, JOBS
from utils.reply_digest import digest_reply, wants_full


def shape_job_snapshot(
    snap: Dict[str, Any], params: Dict[str, Any], job_params: Dict[str, Any]
) -> Dict[str, Any]:
    """Summary-first job status: the result's long lists cut to ``limit`` (default 10).

    ``detail: "full"`` keeps the whole result (and the job's own params); a result over ~20 KB is
    written to ``<project>/.mcp-reports/`` (or ``~/.kicad-mcp/reports``) and its path returned
    as ``result.fullResultFile`` either way.
    """
    full = wants_full(params)
    if not full:
        # The caller's own inputs: never echoed back in the default view.
        snap.pop("params", None)
    result = snap.get("result")
    if isinstance(result, dict):
        name = f"job-{snap.get('kind', 'job')}-{snap.get('jobId', '')}"
        snap["result"] = digest_reply(result, params, name=name, hints=[job_params])
    return snap


class JobCommands:
    """Handlers for job_status / job_list / job_cancel / job_apply."""

    def job_status(self, params: Dict[str, Any]) -> Dict[str, Any]:
        job_id = params.get("jobId")
        if not job_id:
            return {"success": False, "message": "jobId is required"}
        job = JOBS.get(str(job_id))
        if job is None:
            return {
                "success": False,
                "message": f"Unknown job {job_id}",
                "errorDetails": (
                    "Jobs live in the Python worker's memory; a worker restart forgets them. "
                    "Use job_list to see known jobs."
                ),
            }
        try:
            log_lines = int(params.get("logLines", 20))
        except (TypeError, ValueError):
            log_lines = 20
        include_result = bool(params.get("includeResult", True))
        snap = job.snapshot(max(0, log_lines), include_result)
        return {"success": True, **shape_job_snapshot(snap, params, job.params)}

    def job_list(self, params: Dict[str, Any]) -> Dict[str, Any]:
        states = params.get("states")
        if isinstance(states, str):
            states = [states]
        jobs = JOBS.list(kind=params.get("kind"), states=states)
        return {
            "success": True,
            "count": len(jobs),
            "jobs": [job.snapshot(log_lines=0, include_result=False) for job in jobs],
        }

    def job_cancel(self, params: Dict[str, Any]) -> Dict[str, Any]:
        job_id = params.get("jobId")
        if not job_id:
            return {"success": False, "message": "jobId is required"}
        job = JOBS.get(str(job_id))
        if job is None:
            return {"success": False, "message": f"Unknown job {job_id}"}
        if job.state in FINISHED_STATES:
            return {
                "success": True,
                "message": f"Job {job_id} already finished ({job.state}); nothing to cancel",
                "state": job.state,
            }
        JOBS.cancel(str(job_id))
        JOBS.wait(str(job_id), timeout=15)
        return {
            "success": True,
            "message": f"Cancel requested for {job_id}",
            "state": job.state,
            "note": "Cancelling never changes the board: results are only written by job_apply.",
        }

    def job_apply(self, params: Dict[str, Any]) -> Dict[str, Any]:
        job_id = params.get("jobId")
        if not job_id:
            return {"success": False, "message": "jobId is required"}
        # Options understood by apply steps (autoroute: importAnyway overrides the
        # importMode=if_better rejection; run_parallel: label picks the job to apply and
        # importAnyway overrides the board-changed check).
        options: Dict[str, Any] = {"importAnyway": bool(params.get("importAnyway", False))}
        if params.get("label"):
            options["label"] = str(params.get("label"))
        result = JOBS.apply(str(job_id), options)
        if isinstance(result, dict):
            # An autoroute result's SES debris is merged by the interface afterwards
            # (dedupe_tracks) unless dedupeTracks is false.
            result["_dedupeAfterImport"] = params.get("dedupeTracks", True) is not False
        return result
