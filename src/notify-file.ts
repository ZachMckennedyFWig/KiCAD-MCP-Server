/**
 * Completion files for background work (`notifyFile`).
 *
 * Without this the only way to learn that an async job finished was to call job_status
 * again and again; each call waits at most a few seconds, so a 20-minute route cost
 * about 60 tool calls. A caller that passes `notifyFile` (an absolute path whose folder
 * exists) gets a small JSON file there when the work ends, succeeded or failed, so a
 * shell watcher on the client side can block on the file instead:
 *
 *   { "jobId": "bg-1a2b3c4d5e", "tool": "run_drc", "state": "succeeded",
 *     "elapsedSeconds": 74.2, "finishedAt": "2026-11-28T14:03:11.402Z",
 *     "message": "...", "result": {...} | "resultFile": "<name>.result.json",
 *     "next": "Call job_status ..." }
 *
 * The file is written atomically (temporary file in the same folder, then a rename) with
 * LF line endings. Python's worker jobs (autoroute, route_nets) write the same format
 * (python/utils/notify_file.py).
 */
import { randomBytes } from "node:crypto";
import { existsSync, renameSync, rmSync, statSync, writeFileSync } from "node:fs";
import { dirname, extname, isAbsolute, normalize } from "node:path";
import { logger } from "./logger.js";

/** A result whose JSON is longer than this goes to `<name>.result.json` beside the file. */
export const INLINE_RESULT_MAX_CHARS = 4000;

export const NOTIFY_FILE_DESCRIPTION =
  "Absolute path of a file to write when the work ends (succeeded, failed or cancelled), " +
  "so a client can wait on the file instead of polling job_status. Its folder must exist. " +
  "The file is JSON {jobId, tool, state, elapsedSeconds, finishedAt, message, result or " +
  "resultFile, next}, written atomically (temp file + rename) with LF line endings; an " +
  "existing file is replaced. Jobs live in server memory: a restart forgets them, and no " +
  "file is written for them.";

/** Undefined when `value` is a usable notify path, else why it is not. */
export function notifyFileProblem(value: unknown): string | undefined {
  if (typeof value !== "string" || value.trim() === "") {
    return "notifyFile must be a file path (a non-empty string)";
  }
  const path = value.trim();
  if (!isAbsolute(path)) return `notifyFile must be an absolute path; got ${JSON.stringify(path)}`;
  const folder = dirname(normalize(path));
  try {
    if (!existsSync(folder) || !statSync(folder).isDirectory()) {
      return `notifyFile's folder does not exist: ${folder}`;
    }
    if (existsSync(path) && statSync(path).isDirectory()) {
      return `notifyFile names a folder, not a file: ${path}`;
    }
  } catch (error) {
    return `notifyFile cannot be used: ${error instanceof Error ? error.message : error}`;
  }
  return undefined;
}

/** Where a result too large to inline is written. */
export function resultFileFor(notifyPath: string): string {
  const ext = extname(notifyPath);
  const base = ext.toLowerCase() === ".json" ? notifyPath.slice(0, -ext.length) : notifyPath;
  return `${base}.result.json`;
}

/** Write JSON (LF) through a temporary file and a rename; retried briefly on Windows locks. */
export async function writeJsonAtomic(path: string, payload: unknown): Promise<void> {
  const tmp = `${path}.${process.pid}.${randomBytes(4).toString("hex")}.tmp`;
  writeFileSync(tmp, JSON.stringify(payload, null, 2) + "\n", "utf-8");
  let last: unknown;
  for (let attempt = 0; attempt < 10; attempt += 1) {
    try {
      renameSync(tmp, path);
      return;
    } catch (error) {
      // A watcher that has the old file open makes the rename fail for a moment.
      last = error;
      await new Promise((resolve) => setTimeout(resolve, 50 * (attempt + 1)));
    }
  }
  rmSync(tmp, { force: true });
  throw last;
}

type Content = Array<{ type?: string; text?: string; [key: string]: unknown }>;

/** The JSON of a reply's text blocks (images become a placeholder). */
function replyResult(content: Content | undefined): unknown {
  const blocks = (content ?? []).map((block) => {
    if (block?.type === "text" && typeof block.text === "string") {
      try {
        return JSON.parse(block.text);
      } catch {
        return block.text;
      }
    }
    return { type: block?.type ?? "unknown", omitted: true };
  });
  return blocks.length === 1 ? blocks[0] : blocks;
}

export interface NotifyInfo {
  jobId: string | null;
  tool: string;
  state: "succeeded" | "failed" | "cancelled";
  startedAt: number;
  finishedAt: number;
  /** The tool's reply content, when there is one. */
  content?: Content;
  error?: string;
  next?: string;
}

/** Build the notify payload (writing a large result to its own file) and write it. */
export async function writeNotifyFile(path: string, info: NotifyInfo): Promise<string | undefined> {
  try {
    const payload: Record<string, unknown> = {
      jobId: info.jobId,
      tool: info.tool,
      state: info.state,
      elapsedSeconds: Math.round((info.finishedAt - info.startedAt) / 100) / 10,
      finishedAt: new Date(info.finishedAt).toISOString(),
      message: "",
    };
    if (info.error) {
      payload.error = info.error;
      payload.message = `${info.tool} failed: ${info.error}`;
    }
    if (info.content) {
      const result = replyResult(info.content);
      if (result && typeof result === "object" && !Array.isArray(result)) {
        const message = (result as Record<string, unknown>).message;
        if (typeof message === "string") payload.message = message;
      }
      const text = JSON.stringify(result) ?? "null";
      if (text.length <= INLINE_RESULT_MAX_CHARS) {
        payload.result = result;
      } else {
        const target = resultFileFor(path);
        try {
          await writeJsonAtomic(target, result);
          payload.resultFile = target;
        } catch (error) {
          payload.resultFileError = error instanceof Error ? error.message : String(error);
        }
        payload.resultChars = text.length;
      }
    }
    if (info.next) payload.next = info.next;
    await writeJsonAtomic(path, payload);
    return undefined;
  } catch (error) {
    const message = error instanceof Error ? error.message : String(error);
    logger.warn(`Could not write notifyFile ${path}: ${message}`);
    return message;
  }
}
