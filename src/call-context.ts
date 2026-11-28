/**
 * Per-call options that reach the Python worker without each tool handler passing them on.
 *
 * background-calls.ts adds a few parameters to many tools at once (`allowStale` and
 * `saveFirst` on tools that read the board file, `notifyFile` on tools whose own `async`
 * starts a Python job). Their handlers were written before these existed, and several
 * build a fresh parameter object for the worker (export_gerber, get_drc_violations), so
 * the wrapper keeps the options in an AsyncLocalStorage context for the duration of the
 * call, and the bridge's callKicadScript merges them into the worker command they belong
 * to (mergeCallOptions). The worker takes them out again before the handler runs
 * (python/utils/call_options.py).
 */
import { AsyncLocalStorage } from "node:async_hooks";
import { isStaleGuardedCommand } from "./stale-board.js";

export interface CallOptions {
  /** The MCP tool being called. */
  tool: string;
  /** allowStale / saveFirst: merged into any guarded worker command the tool runs. */
  stale?: Record<string, unknown>;
  /** notifyFile: merged into the worker command named like the tool (its Python job). */
  notifyFile?: string;
}

const storage = new AsyncLocalStorage<CallOptions>();

/** Run `fn` with `options` visible to every worker call it makes (also after awaits). */
export function runWithCallOptions<T>(options: CallOptions, fn: () => T): T {
  return storage.run(options, fn);
}

/** `params` plus the current call's options that belong to `command` (handler keys win). */
export function mergeCallOptions(command: string, params: unknown): unknown {
  const options = storage.getStore();
  if (!options || typeof params !== "object" || params === null || Array.isArray(params)) {
    return params;
  }
  const extra: Record<string, unknown> = {};
  if (options.stale && isStaleGuardedCommand(command)) Object.assign(extra, options.stale);
  if (options.notifyFile && command === options.tool) extra.notifyFile = options.notifyFile;
  if (Object.keys(extra).length === 0) return params;
  return { ...extra, ...(params as Record<string, unknown>) };
}
