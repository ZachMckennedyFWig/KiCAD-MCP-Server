/**
 * run_parallel: a server-side worker pool (MCP upgrade spec 3.7, wishlist "parallel job
 * workers").
 *
 * Each job runs in its own hidden backend process on its own copy of the board and project
 * files (python/utils/worker_pool.py, python/pool_worker.py), so N experiments cost one run
 * of wall clock. The open board is untouched until a job's board is applied (apply, or
 * job_apply {jobId, label} after async:true).
 */

import { McpServer } from "@modelcontextprotocol/sdk/server/mcp.js";
import { z } from "zod";
import { rectBox, RECT_SPELLINGS } from "./rect-schema.js";
import { formatKicadResult } from "./tool-response.js";

type CommandFunction = (command: string, params: Record<string, unknown>) => Promise<any>;

const point = z.array(z.number()).length(2).describe("[x, y] in mm");
const region = z
  .union([z.array(point).min(3), rectBox])
  .describe(`Box ${RECT_SPELLINGS} or polygon [[x, y], ...] (mm)`);

export const RUN_PARALLEL_DESCRIPTION =
  "Run several jobs at once, each in its own hidden backend process on a private copy of the " +
  "board and project files (a worker pool; the open board is not touched while they run). A " +
  "job is a Code Mode program (kicad.<name>(**params), as in kicad_execute) and/or a list of " +
  "commands, e.g. try 4 orderings of route_nets, finish the 2 best global routes, or route " +
  "completion windows side by side, then keep the best. A program reports its metrics by " +
  "setting result = {...} (or ending with an expression); what it prints is returned too. " +
  "rankBy orders the jobs by those metrics (ascending; '-name' for higher is better). apply " +
  "writes one job's board into the open board after a snapshot: a label, 'best' (first by " +
  "rankBy), or a list of labels merged in order (each job's applyRegion). Without a region " +
  "the board file is replaced and reloaded; with applyRegion only the routing inside it is " +
  "merged (merge_routes). A crashed or timed-out job is killed with every process it started " +
  "and reported (state crashed / timeout). workers defaults to cores/4 (KICAD_MCP_POOL_WORKERS); " +
  "each worker gets cores/workers threads (Freerouting inside a job uses that share). " +
  "async:true returns a jobId: job_status shows per-worker progress, job_apply {jobId, " +
  "label?} applies. Returns {jobs, workers, states, results:[{label, state, success, " +
  "metrics, output, outputBoard?, seconds, error?}], best?, applied?}.";

export function registerParallelTools(server: McpServer, callKicadScript: CommandFunction) {
  server.tool(
    "run_parallel",
    RUN_PARALLEL_DESCRIPTION,
    {
      boardPath: z
        .string()
        .optional()
        .describe(
          "Board the jobs start from (default: the open board, with its unsaved edits). " +
            "apply needs the open board",
        ),
      jobs: z
        .array(
          z.object({
            label: z.string().describe("Unique name of the job"),
            program: z
              .string()
              .optional()
              .describe(
                "Code Mode program run on the job's copy (kicad.<name>(**params), board, " +
                  "print); set result = {...} to report metrics",
              ),
            commands: z
              .array(
                z.object({
                  command: z.string().describe("Operation name, e.g. route_nets"),
                  params: z.record(z.string(), z.any()).optional().describe("Its parameters"),
                }),
              )
              .optional()
              .describe("Operations run in order before the program"),
            timeout: z
              .number()
              .positive()
              .optional()
              .describe("Seconds before the job is killed (default 1800, max 21600)"),
            stopOnError: z
              .boolean()
              .optional()
              .describe("Stop the job at the first failed command (default true)"),
            applyRegion: region
              .optional()
              .describe("This job's window: applying it merges only the routing inside"),
          }),
        )
        .min(1)
        .describe("The jobs (at most 64)"),
      workers: z
        .number()
        .int()
        .positive()
        .optional()
        .describe("Worker processes at once (default min(jobs, cores/4))"),
      threadsPerWorker: z
        .number()
        .int()
        .positive()
        .optional()
        .describe("Threads per worker (default cores/workers); sizes Freerouting in a job"),
      keepOutputs: z
        .boolean()
        .optional()
        .describe("Keep every job's folder (board copy, log) and return their paths"),
      rankBy: z
        .array(z.string())
        .optional()
        .describe("Metric names that order the results; '-name' when higher is better"),
      apply: z
        .union([z.string(), z.array(z.string())])
        .optional()
        .describe(
          "Write a job's board into the open board (snapshot first): a label, 'best', or " +
            "labels merged in order (each needs an applyRegion)",
        ),
      applyRegion: region
        .optional()
        .describe("Merge only the routing inside this region when applying (merge_routes)"),
      async: z
        .boolean()
        .optional()
        .describe(
          "Run as a background job: the reply is {jobId}; job_status shows per-worker " +
            "progress; job_apply {jobId, label?} writes a job's board",
        ),
      detail: z
        .enum(["summary", "full"])
        .optional()
        .describe("full: per-job command timings, program stdout and log tail"),
      limit: z.number().int().min(0).optional().describe("Jobs listed (default 20)"),
    },
    async (args: any) => formatKicadResult(await callKicadScript("run_parallel", args)),
  );
}
