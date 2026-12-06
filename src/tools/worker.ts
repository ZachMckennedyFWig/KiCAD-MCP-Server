/**
 * restart_worker: restart the Python KiCad worker from the TypeScript side (MCP_ISSUES #45).
 *
 * The tool never goes through the worker's command queue, so it works when the worker is
 * wedged on a command, broken (corrupted SWIG state), or down after the automatic
 * crash-loop budget ran out. It is always listed (code layout, toolbox mode, readonly).
 */

import type { McpServer } from "@modelcontextprotocol/sdk/server/mcp.js";
import { z } from "zod";
import type { WorkerControl } from "../worker-control.js";

const DESCRIPTION =
  "Restart the Python KiCad worker and, by default, re-open the board it held from disk. Use it " +
  "when the worker is broken (e.g. every call fails with 'SwigPyObject' object has no " +
  "attribute ...), wedged on a command, or down ('Python process ... is not running'). Works " +
  "even then: it does not wait for the worker. Edits that were only in memory are lost (the " +
  "reply says whether there were any); every other edit was auto-saved. Refuses when worker " +
  "jobs (autoroute async, a background call, a job whose result was not applied yet) or a " +
  "running call would be lost, and names them (job_discard drops an unwanted finished result; the " +
  "next reply repeats a refusal); force:true restarts anyway. A worker that " +
  "reports itself broken is restarted automatically; this tool is for the other cases. " +
  "Returns {success, message, previousWorker, reopened?, unsavedChanges, jobsLost?, warnings?}.";

function reply(payload: Record<string, unknown>) {
  return {
    content: [{ type: "text" as const, text: JSON.stringify(payload, null, 2) }],
    ...(payload.success === false ? { isError: true } : {}),
  };
}

export function registerWorkerTools(server: McpServer, worker: WorkerControl): void {
  server.tool(
    "restart_worker",
    DESCRIPTION,
    {
      reopen: z
        .boolean()
        .optional()
        .describe("Re-open the board the worker held, from disk (default true)"),
      force: z
        .boolean()
        .optional()
        .describe(
          "Restart even when worker jobs or a running call would be lost (they are named in " +
            "the refusal)",
        ),
    },
    async (args) => reply(await worker.restartWorker({ reopen: args.reopen, force: args.force })),
  );
}
