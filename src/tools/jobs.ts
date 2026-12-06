/**
 * Background job tools (MCP_ISSUES principle 6, #5m).
 *
 * Two kinds of job answer to these tools:
 * - Python jobs (`<kind>-<hex>`, python/utils/jobs.py), e.g. autoroute with
 *   async:true, whose result is written by job_apply;
 * - background calls (`bg-<hex>`, src/background-calls.ts): any long tool
 *   called with async:true, or a call the HTTP transport deferred. Their result
 *   is the tool's own reply; there is nothing to apply.
 *
 * job_status can wait (waitSeconds) up to MAX_STATUS_WAIT_SECONDS, capped at the
 * deferral threshold when one is set (HTTP: every call must answer before Executor's
 * 30 s limit), and sends progress notifications while it waits when the request
 * carries a progressToken. notifyFile (background-calls.ts) avoids waiting altogether.
 */

import { McpServer } from "@modelcontextprotocol/sdk/server/mcp.js";
import { z } from "zod";
import {
  BACKGROUND_JOB_PREFIX,
  BackgroundCalls,
  DEFAULT_PROGRESS_INTERVAL_MS,
  MAX_STATUS_WAIT_SECONDS,
  statusWaitLimitSeconds,
} from "../background-calls.js";
import { ProgressReporter } from "../progress.js";
import { formatKicadResult } from "./tool-response.js";

const FINISHED = new Set(["succeeded", "failed", "cancelled"]);
const PYTHON_POLL_MS = 2_000;

function textReply(payload: Record<string, unknown>, isError = false) {
  return {
    content: [{ type: "text" as const, text: JSON.stringify(payload, null, 2) }],
    ...(isError ? { isError: true } : {}),
  };
}

export interface JobToolOptions {
  /**
   * The server's deferral threshold (KICAD_MCP_DEFER_AFTER_MS). When set, job_status waits
   * at most this long (statusWaitLimitSeconds); default: the BackgroundCalls store's value.
   */
  deferAfterMs?: number;
  /** How often job_status asks the worker about a Python job while waiting (default 2 s). */
  pythonPollMs?: number;
  /** Progress heartbeat interval while waiting for a background call (default 5 s). */
  progressIntervalMs?: number;
}

/** Resolve after `ms`, or at once when `signal` aborts. */
function sleep(ms: number, signal?: AbortSignal): Promise<void> {
  return new Promise((resolve) => {
    if (signal?.aborted) return resolve();
    const timer = setTimeout(done, ms);
    function done() {
      clearTimeout(timer);
      signal?.removeEventListener("abort", done);
      resolve();
    }
    signal?.addEventListener("abort", done, { once: true });
  });
}

export function registerJobTools(
  server: McpServer,
  callKicadScript: Function,
  calls: BackgroundCalls = new BackgroundCalls(),
  options: JobToolOptions = {},
) {
  const deferAfterMs = options.deferAfterMs ?? calls.deferAfterMs;
  const waitLimit = statusWaitLimitSeconds(deferAfterMs);
  const pythonPollMs = options.pythonPollMs ?? PYTHON_POLL_MS;
  const heartbeatMs = options.progressIntervalMs ?? DEFAULT_PROGRESS_INTERVAL_MS;
  const capRule =
    deferAfterMs > 0
      ? `This server answers every call within ${Math.round(deferAfterMs / 1000)} s ` +
        "(KICAD_MCP_DEFER_AFTER_MS, set for HTTP clients such as Executor, which cancels " +
        `calls after 30 s), so a longer wait is cut to ${waitLimit} s and the reply says so ` +
        "(waitCapped)."
      : `Use a wait your client allows (many stop a call after 60 s); over HTTP the wait is ` +
        "capped at the deferral threshold (KICAD_MCP_DEFER_AFTER_MS).";

  server.tool(
    "job_status",
    "State of a background job: one started by a long tool called with async:true, a call that " +
      "was still running when the server answered with a jobId, or autoroute's own async job. " +
      `Pass waitSeconds (up to ${MAX_STATUS_WAIT_SECONDS}) to wait for it to finish before ` +
      `answering, instead of polling in a tight loop. ${capRule} With a progressToken on the ` +
      "request, progress notifications (the job's fraction and message, or elapsed seconds) " +
      "are sent while waiting. To avoid polling altogether, pass notifyFile to the tool that " +
      "starts the job and wait for that file. For a background call (jobId bg-...) the " +
      "reply is {jobId, tool, state: running|succeeded|failed, elapsedSeconds, message} followed " +
      "by the tool's own reply once finished. For autoroute jobs: {jobId, kind, state: " +
      "queued|running|succeeded|failed|cancelled, progress 0..1, message, elapsedSeconds, " +
      "secondsSinceProgress, stalled, logTail, result, applyStep:{required, applied}}. Results " +
      "are summary-first: lists cut to `limit` (default 10) with truncatedLists; detail:'full' " +
      "for everything; a result over ~20 KB is saved to a file (fullResultFile). Never " +
      "changes the board.",
    {
      jobId: z.string().describe("Job id returned by the tool that started it"),
      waitSeconds: z
        .number()
        .min(0)
        .max(MAX_STATUS_WAIT_SECONDS)
        .optional()
        .describe(
          `Wait up to this many seconds (max ${MAX_STATUS_WAIT_SECONDS}) for the job to finish ` +
            "before answering (default 0: answer at once). When the server has a deferral " +
            "threshold (HTTP), the wait is capped at it and the reply has waitCapped.",
        ),
      logLines: z.number().optional().describe("Log lines to include (default 20, 0 for none)"),
      includeResult: z
        .boolean()
        .optional()
        .describe("Include the finished job's result (default true)"),
      detail: z
        .enum(["summary", "full"])
        .optional()
        .describe(
          "summary (default): every list in the result cut to `limit` items, with " +
            "truncatedLists giving the full lengths. full: the whole result. Either way a " +
            "result over ~20 KB is written to <project>/.mcp-reports/ (or " +
            "~/.kicad-mcp/reports) and returned as fullResultFile.",
        ),
      limit: z
        .number()
        .int()
        .min(0)
        .optional()
        .describe("Items kept per list in the summary view (default 10)"),
    },
    async (args: any, extra: any) => {
      const requested = Math.min(
        Math.max(Number(args.waitSeconds) || 0, 0),
        MAX_STATUS_WAIT_SECONDS,
      );
      const waitSeconds = Math.min(requested, waitLimit);
      const waitMs = waitSeconds * 1000;
      const capped =
        requested > waitSeconds
          ? {
              waitCapped: {
                requestedSeconds: requested,
                waitedUpToSeconds: waitSeconds,
                reason:
                  `Calls to this server must answer within ${Math.round(deferAfterMs / 1000)} s ` +
                  "(KICAD_MCP_DEFER_AFTER_MS; Executor cancels calls after 30 s). Call " +
                  "job_status again, or pass notifyFile to the tool that starts a job.",
              },
            }
          : {};
      const signal: AbortSignal | undefined = extra?.signal;
      const progress = waitMs > 0 ? ProgressReporter.from(extra) : undefined;
      const started = Date.now();
      const deadline = started + waitMs;

      if (String(args.jobId).startsWith(BACKGROUND_JOB_PREFIX)) {
        let job = calls.get(args.jobId);
        // Wait in slices so progress heartbeats go out while the call runs.
        while (job?.state === "running" && Date.now() < deadline && !signal?.aborted) {
          const slice = progress ? Math.min(heartbeatMs, deadline - Date.now()) : waitMs;
          await calls.wait(args.jobId, slice);
          job = calls.get(args.jobId);
          if (!progress) break;
          if (job?.state === "running") {
            const seconds = (Date.now() - job.startedAt) / 1000;
            await progress.elapsed(seconds, `${job.tool} running for ${Math.round(seconds)} s`);
          }
        }
        if (!job) {
          return textReply(
            {
              success: false,
              message: `Unknown job ${args.jobId}`,
              errorDetails:
                "Background calls are kept in memory (the newest 200 finished ones); a server " +
                "restart forgets them.",
            },
            true,
          );
        }
        return calls.statusReply(
          job,
          args.includeResult !== false,
          { detail: args.detail, limit: args.limit },
          capped,
        );
      }

      // A Python job: poll its status until it finishes or the wait runs out.
      const pythonArgs = { ...args };
      delete pythonArgs.waitSeconds;
      let result = await callKicadScript("job_status", pythonArgs);
      const report = async () => {
        if (!progress || result?.success === false) return;
        const message = [result?.kind, result?.state, result?.message].filter(Boolean).join(": ");
        if (typeof result?.progress === "number") {
          await progress.fraction(result.progress, message);
        } else {
          await progress.elapsed(Number(result?.elapsedSeconds) || undefined, message);
        }
      };
      while (
        waitMs > 0 &&
        result?.success !== false &&
        !FINISHED.has(String(result?.state)) &&
        Date.now() + pythonPollMs <= deadline &&
        !signal?.aborted
      ) {
        await report();
        await sleep(pythonPollMs, signal);
        result = await callKicadScript("job_status", pythonArgs);
      }
      if (result && typeof result === "object" && Object.keys(capped).length > 0) {
        result = { ...result, ...capped };
      }
      return formatKicadResult(result);
    },
  );

  server.tool(
    "job_list",
    "List background jobs known to this server process (newest last), without results or logs: " +
      "background calls (jobId bg-...) and autoroute jobs. Returns {count, jobs:[{jobId, kind, " +
      "tool?, state, elapsedSeconds, ...}]}. Jobs are kept in memory; a server restart forgets them.",
    {
      kind: z.string().optional().describe("Only jobs of this kind: call, or e.g. autoroute"),
      states: z
        .array(z.string())
        .optional()
        .describe("Only jobs in these states (queued, running, succeeded, failed, cancelled)"),
    },
    async (args: any) => {
      const states: string[] | undefined = args.states;
      let jobs = calls
        .summaries()
        .filter(
          (j) =>
            (!args.kind || args.kind === "call") && (!states || states.includes(String(j.state))),
        );
      const warnings: string[] = [];
      let pythonJobs: any[] = [];
      if (args.kind === "call") {
        // background calls only
      } else if (calls.running() > 0) {
        // The worker is busy with (or queued behind) a background call; asking
        // it would wait for that call to finish.
        warnings.push(
          "Autoroute jobs are not listed while a background call holds the KiCad worker; " +
            "call job_list again when it has finished.",
        );
      } else {
        const result = await callKicadScript("job_list", args);
        if (result?.success === false) return formatKicadResult(result);
        pythonJobs = Array.isArray(result?.jobs) ? result.jobs : [];
      }
      jobs = [...pythonJobs, ...jobs];
      return textReply({
        success: true,
        count: jobs.length,
        jobs,
        ...(warnings.length ? { warnings } : {}),
      });
    },
  );

  server.tool(
    "job_cancel",
    "Cancel a running autoroute job (kills its child processes). Cancelling never changes the " +
      "board: job results are only written by job_apply. On a finished job whose result was " +
      "never applied it discards that result (like job_discard). Background calls (jobId bg-...) cannot " +
      "be cancelled: the KiCad command runs to the end so no file is left half-written. Returns " +
      "{state}.",
    {
      jobId: z.string().describe("Job id"),
    },
    async (args: any) => {
      if (String(args.jobId).startsWith(BACKGROUND_JOB_PREFIX)) {
        const job = calls.get(args.jobId);
        return textReply(
          {
            success: false,
            message: job
              ? `${job.tool} (${args.jobId}) cannot be cancelled; it is ${job.state}`
              : `Unknown job ${args.jobId}`,
            errorDetails:
              "A background call is a KiCad command the worker runs to completion; interrupting " +
              "it could leave a half-written file. Wait for it with job_status.",
          },
          true,
        );
      }
      return formatKicadResult(await callKicadScript("job_cancel", args));
    },
  );

  server.tool(
    "job_discard",
    "Drop a worker job's result so it no longer waits for job_apply or blocks restart_worker " +
      "(cancels it first when it still runs). Nothing is written to the board. Use it for a " +
      "finished autoroute / complete_opens / route_board job whose result you do not want " +
      "(job_cancel on such a finished job does the same). Returns {state, discarded}.",
    {
      jobId: z.string().describe("Job id"),
    },
    async (args: any) => {
      if (String(args.jobId).startsWith(BACKGROUND_JOB_PREFIX)) {
        return textReply(
          {
            success: false,
            message: `${args.jobId} is a background call; its changes are already made and there is nothing to discard`,
          },
          true,
        );
      }
      return formatKicadResult(await callKicadScript("job_discard", args));
    },
  );

  server.tool(
    "job_apply",
    "Write a finished autoroute job's result into the board (replace the .kicad_pcb with the routed and evaluated copy, then reload it). Runs on the main command thread, so it never races another edit. Refuses when the board changed in memory or on disk since the job started, or when the job's importMode=if_better check rejected the result (pass importAnyway:true to override that check only). For a run_parallel job it writes one job's board (label) into the open board after a snapshot (replace, or merge_routes over the job's applyRegion). For a route_board job it writes the best finished candidate's board after a snapshot (refused if the board changed since the start unless importAnyway). Background calls (jobId bg-...) need no apply: their changes are already made. Returns {success, boardPath, kicad:{before, after}, decision}.",
    {
      jobId: z.string().describe("Job id of a succeeded job"),
      importAnyway: z
        .boolean()
        .optional()
        .describe("Apply even though the if_better evaluation rejected the result"),
      dedupeTracks: z
        .boolean()
        .optional()
        .describe(
          "autoroute jobs: merge duplicate/collinear track fragments after writing (default true)",
        ),
      label: z
        .string()
        .optional()
        .describe(
          "run_parallel jobs: the job whose board to apply (default: the run's apply, or the " +
            "best by rankBy)",
        ),
    },
    async (args: any) => {
      if (String(args.jobId).startsWith(BACKGROUND_JOB_PREFIX)) {
        return textReply(
          {
            success: false,
            message: `${args.jobId} is a background call; there is nothing to apply`,
            errorDetails:
              "A background call makes its changes itself, like the same call without async. " +
              "Read its result with job_status.",
          },
          true,
        );
      }
      return formatKicadResult(await callKicadScript("job_apply", args));
    },
  );
}
