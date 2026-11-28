/**
 * Summary-first view of a large tool reply (mirror of python/utils/reply_digest.py).
 *
 * job_status returns a finished background call's reply. Some replies grow with the
 * design (sync_schematic_to_board listed 1420 pad-net changes, 117 KB). By default every
 * list in a JSON reply is cut to `limit` items, with `truncatedLists` recording the
 * original lengths by path; a reply over ~20 KB is also written to a report file
 * (`<project>/.mcp-reports/` or `~/.kicad-mcp/reports/`) whose path is returned as
 * `fullResultFile`. `detail: "full"` returns the reply unchanged while it is small enough.
 */
import { existsSync, mkdirSync, renameSync, statSync, writeFileSync } from "node:fs";
import { homedir } from "node:os";
import { dirname, extname, join } from "node:path";

export const DEFAULT_DIGEST_LIMIT = 10;
export const INLINE_MAX_BYTES = 20_000;
const MAX_STRING = 1_500;
const MAX_DICT_KEYS = 40;
export const REPORT_DIRNAME = ".mcp-reports";

const PATH_KEYS = [
  "projectPath",
  "boardPath",
  "pcbPath",
  "schematicPath",
  "board",
  "schematic",
  "outputDir",
  "project",
  "path",
  "filePath",
];
const KICAD_SUFFIXES = new Set([".kicad_pro", ".kicad_pcb", ".kicad_sch"]);

export interface DigestOptions {
  detail?: string;
  limit?: number;
}

/** Shortened copy of a JSON value plus {path: original length} for each cut list. */
export function digestValue(
  value: unknown,
  limit = DEFAULT_DIGEST_LIMIT,
): { value: unknown; truncated: Record<string, number> } {
  const truncated: Record<string, number> = {};
  const walk = (v: unknown, path: string, depth: number): unknown => {
    if (depth > 12) return v;
    if (Array.isArray(v)) {
      let seq = v;
      if (seq.length > limit) {
        truncated[path || "."] = seq.length;
        seq = seq.slice(0, limit);
      }
      return seq.map((item, i) => walk(item, `${path}[${i}]`, depth + 1));
    }
    if (v !== null && typeof v === "object") {
      let entries = Object.entries(v as Record<string, unknown>);
      if (entries.length > MAX_DICT_KEYS) {
        truncated[path || "."] = entries.length;
        entries = entries.slice(0, MAX_DICT_KEYS);
      }
      const out: Record<string, unknown> = {};
      for (const [k, val] of entries) out[k] = walk(val, path ? `${path}.${k}` : k, depth + 1);
      return out;
    }
    if (typeof v === "string" && v.length > MAX_STRING) {
      return `${v.slice(0, MAX_STRING)}... (${v.length} chars)`;
    }
    return v;
  };
  return { value: walk(value, "", 0), truncated };
}

function projectDirFrom(value: unknown): string | undefined {
  if (typeof value !== "string" || !value.trim()) return undefined;
  const p = value.trim().replace(/^~(?=$|[\\/])/, homedir());
  try {
    if (KICAD_SUFFIXES.has(extname(p).toLowerCase())) {
      return existsSync(dirname(p)) ? dirname(p) : undefined;
    }
    if (existsSync(p) && statSync(p).isDirectory()) return p;
    if (extname(p) && existsSync(dirname(p))) return dirname(p);
  } catch {
    // unreadable path: no hint
  }
  return undefined;
}

/** First project directory named by a path-ish key of any source (KiCad files first). */
export function findProjectDir(...sources: unknown[]): string | undefined {
  const candidates: unknown[] = [];
  for (const src of sources) {
    if (src !== null && typeof src === "object" && !Array.isArray(src)) {
      for (const k of PATH_KEYS) candidates.push((src as Record<string, unknown>)[k]);
    } else {
      candidates.push(src);
    }
  }
  const isKicad = (c: unknown) =>
    typeof c === "string" && KICAD_SUFFIXES.has(extname(c).toLowerCase());
  const ordered = [...candidates.filter(isKicad), ...candidates.filter((c) => !isKicad(c))];
  for (const c of ordered) {
    const dir = projectDirFrom(c);
    if (dir) return dir;
  }
  return undefined;
}

/** Write `payload` as JSON under the project's .mcp-reports (or ~/.kicad-mcp/reports). */
export function writeReport(
  payload: unknown,
  name: string,
  ...hints: unknown[]
): string | undefined {
  const project = findProjectDir(...hints);
  const dirs = [
    ...(project ? [join(project, REPORT_DIRNAME)] : []),
    join(homedir(), ".kicad-mcp", "reports"),
  ];
  const stamp = new Date().toISOString().replace(/[-:]/g, "").replace("T", "-").replace(/\..*/, "");
  const slug = name.replace(/[^A-Za-z0-9_.-]+/g, "_") || "report";
  const text = JSON.stringify(payload, null, 1);
  for (const dir of dirs) {
    const file = join(dir, `${slug}-${stamp}-${Date.now() % 1000}.json`);
    try {
      mkdirSync(dir, { recursive: true });
      const tmp = `${file}.${process.pid}.tmp`;
      writeFileSync(tmp, text, "utf-8");
      renameSync(tmp, file);
      return file;
    } catch {
      // try the next location
    }
  }
  return undefined;
}

const wantsFull = (opts: DigestOptions) =>
  ["full", "all"].includes(String(opts.detail ?? "").toLowerCase());

/**
 * Summary-first form of a JSON reply object (see the module comment). Returns the object
 * itself when nothing needed cutting.
 */
export function digestReply(
  result: Record<string, unknown>,
  opts: DigestOptions = {},
  name = "result",
  hints: unknown[] = [],
): Record<string, unknown> {
  const fullText = JSON.stringify(result) ?? "";
  const size = Buffer.byteLength(fullText, "utf-8");
  if (wantsFull(opts) && size <= INLINE_MAX_BYTES) return result;
  const limit =
    opts.limit !== undefined && Number.isFinite(Number(opts.limit))
      ? Math.max(0, Math.floor(Number(opts.limit)))
      : DEFAULT_DIGEST_LIMIT;
  const { value, truncated } = digestValue(result, limit);
  const cut = Object.keys(truncated).length > 0;
  if (!cut && size <= INLINE_MAX_BYTES) return result;
  const short = value as Record<string, unknown>;
  for (const key of ["success", "message"]) if (key in result) short[key] = result[key];
  if (cut) short.truncatedLists = truncated;
  let file: string | undefined;
  if (size > INLINE_MAX_BYTES) {
    file = writeReport(result, name, result, ...hints);
    if (file) short.fullResultFile = file;
  }
  short.detailHint =
    `Lists are cut to the first ${limit} items (truncatedLists has the full lengths). ` +
    (file
      ? "The full result is in fullResultFile."
      : "Pass detail:'full' or a larger limit for more.");
  return short;
}

/**
 * Digest the JSON text blocks of an MCP reply; other blocks (images) pass through.
 * A non-JSON text block over the inline limit is written to a file and clipped.
 */
export function digestContent(
  content: any[],
  opts: DigestOptions,
  name: string,
  hints: unknown[] = [],
): any[] {
  return content.map((block) => {
    if (block?.type !== "text" || typeof block.text !== "string") return block;
    let parsed: unknown;
    try {
      parsed = JSON.parse(block.text);
    } catch {
      parsed = undefined;
    }
    if (parsed !== null && typeof parsed === "object" && !Array.isArray(parsed)) {
      const short = digestReply(parsed as Record<string, unknown>, opts, name, hints);
      return short === parsed ? block : { ...block, text: JSON.stringify(short) };
    }
    if (Buffer.byteLength(block.text, "utf-8") > INLINE_MAX_BYTES) {
      const file = writeReport({ text: block.text }, name, ...hints);
      return {
        ...block,
        text:
          block.text.slice(0, MAX_STRING) +
          `\n... (${block.text.length} chars${file ? `; full text in ${file}` : ""})`,
      };
    }
    return block;
  });
}
