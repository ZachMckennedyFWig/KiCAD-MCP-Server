/**
 * Background calls: long tools answer with a job id instead of holding the
 * client's request open.
 *
 * Many MCP clients give up on a tool call long before a KiCad command is done:
 * Executor cancels an upstream call after 30 s by default, and other clients
 * often stop at 60 s. Autoroute, DRC, zone refill, Gerber export and the batch
 * schematic tools routinely run for minutes. Two mechanisms keep those calls
 * usable:
 *
 * - **`async: true`.** Every long-running tool (see `isLongRunningTool`) gains
 *   an optional `async` parameter. With it the call returns
 *   `{jobId, state: "running"}` at once, and `job_status` returns the tool's
 *   own reply when it is done. `autoroute` keeps its own `async` (the
 *   orchestrated pipeline with `job_apply`); it is left alone.
 * - **Deferral.** With `deferAfterMs` set (the HTTP transport sets it by
 *   default), any call still running after that long is answered with a job
 *   id too, and finishes in the background.
 *
 * The work is not interrupted either way: the Python worker runs commands one
 * at a time, so a later call simply queues behind it. Jobs belong to the
 * process, not to an MCP session, because some clients (Executor) open a new
 * session for every call.
 *
 * Learning that a job finished without a job_status call every few seconds:
 *
 * - **`notifyFile`** (every tool with `async`, its own or added): a JSON file
 *   written atomically when the work ends (notify-file.ts). For a tool whose own
 *   `async` starts a Python job (autoroute, route_nets) the path goes to the
 *   worker, which writes the file when its job ends (python/utils/notify_file.py).
 * - **`job_status {waitSeconds}`** up to `MAX_STATUS_WAIT_SECONDS` (600), capped
 *   at the deferral threshold when one is set (`statusWaitLimitSeconds`): over
 *   HTTP every call must answer before Executor's 30 s call limit.
 * - **Progress notifications** (progress.ts) while job_status waits, and while a
 *   long call runs inline, when the request carries `_meta.progressToken`.
 *
 * Tools that read the board file from disk also gain `allowStale` / `saveFirst`
 * (stale-board.ts). Like `notifyFile` for Python jobs, they reach the worker
 * through call-context.ts, whatever the tool's handler does with its arguments.
 */
import { randomBytes } from "node:crypto";
import type { McpServer } from "@modelcontextprotocol/sdk/server/mcp.js";
import { z } from "zod";
import { runWithCallOptions } from "./call-context.js";
import { computeCommandTimeout, LONG_COMMAND_TIMEOUT_MS } from "./command-timeout.js";
import { NOTIFY_FILE_DESCRIPTION, notifyFileProblem, writeNotifyFile } from "./notify-file.js";
import { ProgressReporter } from "./progress.js";
import { staleOptionShape, takesStaleOptions } from "./stale-board.js";
import { flagFailure } from "./tools/failure-as-error.js";
import { digestContent, type DigestOptions } from "./utils/reply-digest.js";

/** Background-call job ids start with this; Python's own jobs are `<kind>-<hex>`. */
export const BACKGROUND_JOB_PREFIX = "bg-";

/**
 * Longest single wait job_status accepts, for clients that allow long calls. With a
 * deferral threshold set (HTTP), the wait is capped at the threshold instead
 * (statusWaitLimitSeconds).
 */
export const MAX_STATUS_WAIT_SECONDS = 600;

/** Default deferral threshold for the HTTP transport (below Executor's 30 s). */
export const DEFAULT_HTTP_DEFER_AFTER_MS = 20_000;

/** Heartbeat interval of progress notifications for work without a known fraction. */
export const DEFAULT_PROGRESS_INTERVAL_MS = 5_000;

/**
 * The longest job_status wait this server honours. Every call has to answer before the
 * deferral threshold when one is set (KICAD_MCP_DEFER_AFTER_MS; the HTTP default of 20 s
 * keeps calls under Executor's 30 s limit), so the wait is capped there; without one
 * (stdio) it is MAX_STATUS_WAIT_SECONDS.
 */
export function statusWaitLimitSeconds(deferAfterMs: number): number {
  if (!(deferAfterMs > 0)) return MAX_STATUS_WAIT_SECONDS;
  return Math.min(MAX_STATUS_WAIT_SECONDS, Math.max(1, Math.floor(deferAfterMs / 1000)));
}

/** Tools never deferred or given `async`: they report on jobs, and must answer. */
const NEVER_BACKGROUND = new Set([
  "job_status",
  "job_list",
  "job_cancel",
  "job_discard",
  "job_apply",
]);

type Reply = { content: any[]; isError?: boolean; [key: string]: unknown };

export type BackgroundState = "running" | "succeeded" | "failed";

export interface BackgroundJob {
  jobId: string;
  tool: string;
  state: BackgroundState;
  /** True when the job began as a normal call that ran past the deferral threshold. */
  deferred: boolean;
  startedAt: number;
  finishedAt?: number;
  reply?: Reply;
  error?: string;
  /** The call's arguments (only used to find the project folder for report files). */
  args?: unknown;
  /** Completion file written when the job finishes (notify-file.ts). */
  notifyFile?: string;
  /** Set once the completion file was written (or failed to be). */
  notified?: boolean;
  notifyError?: string;
}

/**
 * Whether `tool` gets an `async` parameter: its command timeout (with default
 * parameters) is the long allowance or more. Tool names are the Python
 * command names, which command-timeout.ts keys on.
 */
export function isLongRunningTool(tool: string): boolean {
  if (NEVER_BACKGROUND.has(tool)) return false;
  return computeCommandTimeout(tool, {}, {}) >= LONG_COMMAND_TIMEOUT_MS;
}

function textReply(payload: Record<string, unknown>): Reply {
  return { content: [{ type: "text", text: JSON.stringify(payload, null, 2) }] };
}

/** The process-wide store of background calls. */
export class BackgroundCalls {
  private jobs = new Map<string, BackgroundJob>();
  /** Waiters per job, resolved when it finishes. */
  private waiters = new Map<string, Array<() => void>>();
  /** Completion files still being written (tests and shutdown can wait for them). */
  private pendingNotifies = new Set<Promise<void>>();

  /**
   * The deferral threshold of the server using this store (enableBackgroundCalls sets it):
   * it caps job_status waits, and the replies say so.
   */
  deferAfterMs = 0;

  constructor(private readonly keepFinished = 200) {}

  /** The longest job_status wait honoured (see statusWaitLimitSeconds). */
  get waitLimitSeconds(): number {
    return statusWaitLimitSeconds(this.deferAfterMs);
  }

  /** Track `work` as a background job for `tool`. */
  track(
    tool: string,
    work: Promise<unknown>,
    deferred: boolean,
    args?: unknown,
    notifyFile?: string,
  ): BackgroundJob {
    const job: BackgroundJob = {
      jobId: `${BACKGROUND_JOB_PREFIX}${randomBytes(5).toString("hex")}`,
      tool,
      state: "running",
      deferred,
      startedAt: Date.now(),
      args,
      ...(notifyFile ? { notifyFile } : {}),
    };
    this.jobs.set(job.jobId, job);
    work.then(
      (reply) => {
        const flagged = flagFailure(reply as Reply);
        job.reply = flagged;
        job.state = flagged?.isError === true ? "failed" : "succeeded";
        this.finish(job);
      },
      (error: unknown) => {
        job.error = error instanceof Error ? error.message : String(error);
        job.state = "failed";
        this.finish(job);
      },
    );
    return job;
  }

  get(jobId: string): BackgroundJob | undefined {
    return this.jobs.get(jobId);
  }

  list(): BackgroundJob[] {
    return [...this.jobs.values()];
  }

  /** Number of jobs still running (they hold, or are queued for, the worker). */
  running(): number {
    let n = 0;
    for (const job of this.jobs.values()) if (job.state === "running") n += 1;
    return n;
  }

  /** Resolve when the job finishes or `timeoutMs` passes, whichever is first. */
  async wait(jobId: string, timeoutMs: number): Promise<void> {
    const job = this.jobs.get(jobId);
    if (!job || job.state !== "running" || timeoutMs <= 0) return;
    await new Promise<void>((resolve) => {
      const timer = setTimeout(done, timeoutMs);
      function done() {
        clearTimeout(timer);
        resolve();
      }
      const list = this.waiters.get(jobId) ?? [];
      list.push(done);
      this.waiters.set(jobId, list);
    });
  }

  /** Resolve when every completion file started so far has been written. */
  async notifiesWritten(): Promise<void> {
    await Promise.all([...this.pendingNotifies]);
  }

  /** The reply a tool gives when it hands its work to the background. */
  startedReply(job: BackgroundJob, deferAfterMs?: number): Reply {
    const follow =
      `call job_status with this jobId (waitSeconds up to ${this.waitLimitSeconds}) until ` +
      "state is succeeded or failed; the result is the tool's normal reply." +
      (job.notifyFile ? ` ${job.notifyFile} is written when it ends.` : "");
    const message = job.deferred
      ? `${job.tool} is still running after ${Math.round((deferAfterMs ?? 0) / 1000)} s and ` +
        `continues in the background. Do not call it again: ${follow}`
      : `Started ${job.tool} in the background. ${follow[0].toUpperCase()}${follow.slice(1)}`;
    return textReply({
      success: true,
      async: true,
      deferred: job.deferred,
      jobId: job.jobId,
      tool: job.tool,
      state: job.state,
      ...(job.notifyFile ? { notifyFile: job.notifyFile } : {}),
      message,
    });
  }

  /**
   * job_status's reply for a background call: status first, then the tool's own content,
   * summary-first (lists cut to `digest.limit`, default 10) unless `digest.detail` is "full".
   * `extra` is merged into the status (e.g. waitCapped).
   */
  statusReply(
    job: BackgroundJob,
    includeResult = true,
    digest: DigestOptions = {},
    extra: Record<string, unknown> = {},
  ): Reply {
    const elapsed = ((job.finishedAt ?? Date.now()) - job.startedAt) / 1000;
    const status: Record<string, unknown> = {
      success: true,
      jobId: job.jobId,
      kind: "call",
      tool: job.tool,
      state: job.state,
      deferred: job.deferred,
      elapsedSeconds: Math.round(elapsed * 10) / 10,
      ...(job.notifyFile
        ? {
            notifyFile: job.notifyFile,
            notified: job.notified === true,
            ...(job.notifyError ? { notifyError: job.notifyError } : {}),
          }
        : {}),
      ...extra,
    };
    if (job.state === "running") {
      status.message =
        `${job.tool} is still running. Call job_status again ` +
        `(waitSeconds up to ${this.waitLimitSeconds}); other tool calls queue behind it.`;
      return textReply(status);
    }
    if (job.error !== undefined) {
      status.error = job.error;
      status.message = `${job.tool} failed: ${job.error}`;
      return textReply(status);
    }
    status.message =
      job.state === "failed"
        ? `${job.tool} finished and reported failure; its reply follows.`
        : `${job.tool} finished; its reply follows.`;
    if (!includeResult || !job.reply) return textReply(status);
    // The tool's own content blocks (JSON text, images) follow the status, so
    // nothing is lost by running the call in the background.
    const content = digestContent(job.reply.content ?? [], digest, `job-${job.tool}-${job.jobId}`, [
      job.args,
    ]);
    return {
      content: [{ type: "text", text: JSON.stringify(status, null, 2) }, ...content],
    };
  }

  /** job_list entries (no results). */
  summaries(): Array<Record<string, unknown>> {
    return this.list().map((job) => ({
      jobId: job.jobId,
      kind: "call",
      tool: job.tool,
      state: job.state,
      deferred: job.deferred,
      elapsedSeconds:
        Math.round((((job.finishedAt ?? Date.now()) - job.startedAt) / 1000) * 10) / 10,
      ...(job.notifyFile ? { notifyFile: job.notifyFile } : {}),
    }));
  }

  private finish(job: BackgroundJob): void {
    job.finishedAt = Date.now();
    if (job.notifyFile) {
      const pending: Promise<void> = writeNotifyFile(job.notifyFile, {
        jobId: job.jobId,
        tool: job.tool,
        state: job.state === "failed" ? "failed" : "succeeded",
        startedAt: job.startedAt,
        finishedAt: job.finishedAt,
        content: job.reply?.content,
        error: job.error,
        next: `Call job_status with jobId ${job.jobId} for the full reply.`,
      }).then((error) => {
        job.notified = true;
        if (error) job.notifyError = error;
        this.pendingNotifies.delete(pending);
      });
      this.pendingNotifies.add(pending);
    }
    for (const done of this.waiters.get(job.jobId) ?? []) done();
    this.waiters.delete(job.jobId);
    // Keep the newest finished jobs; a running job is never dropped.
    const finished = this.list().filter((j) => j.state !== "running");
    for (const old of finished.slice(0, Math.max(0, finished.length - this.keepFinished))) {
      this.jobs.delete(old.jobId);
    }
  }
}

export interface BackgroundPolicy {
  /** Defer a call still running after this many ms; 0 never defers. */
  deferAfterMs: number;
  /** Progress heartbeat interval while a long call runs inline (default 5 s). */
  progressIntervalMs?: number;
}

/** Sentence appended to the description of a tool that gains `async`. */
const ASYNC_HINT =
  " Long-running (can take minutes): pass async:true to get a jobId at once, then call " +
  "job_status with waitSeconds until it finishes (or pass notifyFile and wait for that file); " +
  "the result is this tool's normal reply.";

/** For a long tool with its own `async` (autoroute): the parameter says what it does. */
const OWN_ASYNC_HINT =
  " Long-running (can take minutes): pass async:true to get a jobId at once, then follow it " +
  "with job_status (waitSeconds) or wait for notifyFile.";

/**
 * Description of the `async` parameter this module adds. The marker phrase
 * "job_status returns this tool's reply" identifies it (the Python schema
 * generator drops the parameter, which only the TypeScript bridge serves).
 */
export const ASYNC_PARAM_DESCRIPTION =
  "Run in the background: return {jobId} at once; job_status returns this tool's reply when " +
  "done (recommended: this tool can take minutes)";

/** Parameters the wrapper takes out of a call before the tool's handler sees it. */
const WRAPPER_PARAMS = ["notifyFile", "allowStale", "saveFirst"] as const;

function isZodShape(value: unknown): value is Record<string, unknown> {
  if (typeof value !== "object" || value === null || Array.isArray(value)) return false;
  const entries = Object.values(value);
  return (
    entries.length === 0 ||
    entries.every((v) => typeof (v as { safeParse?: unknown } | null)?.safeParse === "function")
  );
}

function errorReply(payload: Record<string, unknown>): Reply {
  return { ...textReply(payload), isError: true };
}

/** The JSON of a reply's first text block, if it is an object. */
function replyJson(reply: unknown): Record<string, unknown> | undefined {
  const first = (reply as Reply | undefined)?.content?.[0];
  if (first?.type !== "text" || typeof first.text !== "string") return undefined;
  try {
    const parsed = JSON.parse(first.text);
    return parsed && typeof parsed === "object" && !Array.isArray(parsed) ? parsed : undefined;
  } catch {
    return undefined;
  }
}

/**
 * True when a reply hands its work to a Python job (autoroute / route_nets with their own
 * async): the worker writes notifyFile when that job ends (python/utils/call_options.py),
 * so the bridge must not write it now.
 */
function startedPythonJob(reply: unknown): boolean {
  const json = replyJson(reply);
  return (
    json?.async === true &&
    typeof json.jobId === "string" &&
    !json.jobId.startsWith(BACKGROUND_JOB_PREFIX)
  );
}

/**
 * Wrap `server.tool` / `server.registerTool` so every tool registered
 * afterwards supports background calls. Install it after
 * flagBackendFailuresAsErrors (so the started reply is not flagged) and
 * before any tool is registered.
 */
export function enableBackgroundCalls(
  server: McpServer,
  calls: BackgroundCalls,
  policy: BackgroundPolicy,
): void {
  calls.deferAfterMs = policy.deferAfterMs;
  const target = server as unknown as Record<string, unknown>;
  for (const method of ["tool", "registerTool"]) {
    const original = target[method];
    if (typeof original !== "function") continue;
    target[method] = (...args: unknown[]) => {
      const name = args[0];
      const last = args.length - 1;
      const handler = args[last];
      if (typeof name !== "string" || typeof handler !== "function" || NEVER_BACKGROUND.has(name)) {
        return (original as (...a: unknown[]) => unknown).apply(server, args);
      }

      // The tool's zod shape (server.tool: an argument; registerTool: inputSchema).
      let shape: Record<string, unknown> | undefined;
      let setShape: (next: Record<string, unknown>) => void = () => undefined;
      if (method === "tool") {
        const shapeIndex = args.findIndex((a, i) => i > 0 && i < last && isZodShape(a));
        if (shapeIndex > 0) {
          shape = args[shapeIndex] as Record<string, unknown>;
          setShape = (next) => {
            args[shapeIndex] = next;
          };
        }
      } else if (typeof args[1] === "object" && args[1] !== null) {
        const config = args[1] as { inputSchema?: unknown };
        if (isZodShape(config.inputSchema)) {
          shape = config.inputSchema;
          setShape = (next) => {
            config.inputSchema = next;
          };
        }
      }
      const ownAsync = shape !== undefined && "async" in shape;
      const long = isLongRunningTool(name);

      // Give long tools an `async` parameter, unless they already have one; every tool
      // that can become a job takes notifyFile; disk-reading tools take the stale options.
      const added: Record<string, unknown> = {};
      const addsAsync = long && shape !== undefined && !ownAsync;
      if (addsAsync) added.async = z.boolean().optional().describe(ASYNC_PARAM_DESCRIPTION);
      const takesNotify =
        (addsAsync || ownAsync) && shape !== undefined && !("notifyFile" in shape);
      if (takesNotify) added.notifyFile = z.string().optional().describe(NOTIFY_FILE_DESCRIPTION);
      const takesStale = shape !== undefined && takesStaleOptions(name);
      if (takesStale) {
        for (const [key, field] of Object.entries(staleOptionShape())) {
          if (!(key in (shape as Record<string, unknown>))) added[key] = field;
        }
      }
      if (shape !== undefined && Object.keys(added).length > 0) setShape({ ...shape, ...added });
      if (long) {
        const hint = addsAsync ? ASYNC_HINT : OWN_ASYNC_HINT;
        if (method === "tool" && typeof args[1] === "string") {
          args[1] = args[1] + hint;
        } else if (method !== "tool" && typeof args[1] === "object" && args[1] !== null) {
          const config = args[1] as { description?: string };
          if (typeof config.description === "string") config.description += hint;
        }
      }

      const wrapsArgs = addsAsync || takesNotify || takesStale;
      args[last] = async (...callArgs: unknown[]) => {
        let toolArgs = callArgs[0];
        let background = false;
        let notifyFile: string | undefined;
        let stale: Record<string, unknown> | undefined;
        if (wrapsArgs && typeof toolArgs === "object" && toolArgs !== null) {
          const rest = { ...(toolArgs as Record<string, unknown>) };
          if (addsAsync && "async" in rest) {
            background = rest.async === true;
            delete rest.async;
          }
          for (const key of WRAPPER_PARAMS) {
            if (!(key in rest)) continue;
            const value = rest[key];
            if (key === "notifyFile" ? !takesNotify : !takesStale) continue;
            delete rest[key];
            if (value === undefined) continue;
            if (key === "notifyFile") {
              const problem = notifyFileProblem(value);
              if (problem) {
                return errorReply({
                  success: false,
                  message: `${name} not started: invalid notifyFile`,
                  errorDetails: problem,
                });
              }
              notifyFile = String(value).trim();
            } else {
              stale = { ...stale, [key]: value };
            }
          }
          toolArgs = rest;
        }
        const run = () =>
          runWithCallOptions(
            // A Python job (the tool's own async) writes notifyFile itself.
            { tool: name, stale, notifyFile: ownAsync ? notifyFile : undefined },
            () =>
              Promise.resolve(
                (handler as (...a: unknown[]) => unknown)(toolArgs, ...callArgs.slice(1)),
              ),
          );
        if (background) {
          return calls.startedReply(
            calls.track(name, run(), false, toolArgs, notifyFile),
            policy.deferAfterMs,
          );
        }

        const startedAt = Date.now();
        const work = run();
        // Progress while the call runs inline (the request is still open).
        const progress = long ? ProgressReporter.from(callArgs[1]) : undefined;
        const heartbeat = progress
          ? setInterval(() => {
              const seconds = (Date.now() - startedAt) / 1000;
              void progress.elapsed(seconds, `${name} running for ${Math.round(seconds)} s`);
            }, policy.progressIntervalMs ?? DEFAULT_PROGRESS_INTERVAL_MS)
          : undefined;
        let timer: NodeJS.Timeout | undefined;
        const DEFERRED = Symbol("deferred");
        try {
          const waits: Array<Promise<unknown>> = [work];
          if (policy.deferAfterMs) {
            waits.push(
              new Promise<typeof DEFERRED>((resolve) => {
                timer = setTimeout(() => resolve(DEFERRED), policy.deferAfterMs);
              }),
            );
          }
          const first = await Promise.race(waits);
          if (first !== DEFERRED) {
            if (notifyFile && !startedPythonJob(first)) {
              // Finished inline: the file is written all the same, so a watcher started
              // for it does not wait forever.
              const flagged = flagFailure(first as Reply);
              await writeNotifyFile(notifyFile, {
                jobId: null,
                tool: name,
                state: flagged?.isError === true ? "failed" : "succeeded",
                startedAt,
                finishedAt: Date.now(),
                content: flagged?.content,
                next: "The call finished inline; this is its reply.",
              });
            }
            return first;
          }
        } catch (error) {
          if (notifyFile) {
            await writeNotifyFile(notifyFile, {
              jobId: null,
              tool: name,
              state: "failed",
              startedAt,
              finishedAt: Date.now(),
              error: error instanceof Error ? error.message : String(error),
            });
          }
          throw error;
        } finally {
          clearTimeout(timer);
          if (heartbeat) clearInterval(heartbeat);
        }
        const job = calls.track(name, work, true, toolArgs, notifyFile);
        job.startedAt = startedAt;
        return calls.startedReply(job, policy.deferAfterMs);
      };
      return (original as (...a: unknown[]) => unknown).apply(server, args);
    };
  }
}
