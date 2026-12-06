/**
 * Code Mode: two tools instead of ~300 (after Cloudflare's "Code Mode" for MCP).
 *
 *   kicad_search   finds worker operations and shows them as Python signatures
 *   kicad_execute  runs a short Python program in the KiCad worker that calls
 *                  them as kicad.<name>(**params), loops, checks results and
 *                  prints a summary: one call instead of a long tool-call chain
 *
 * The Python side is python/commands/code_mode.py. Every other tool stays
 * registered; the layout decides which ones a client sees:
 *
 *   KICAD_MCP_LAYOUT=code (default)  the code-mode tools, job tools, the two
 *                                    view tools and check_kicad_ui, plus the
 *                                    toolbox controls; open_toolbox (or
 *                                    KICAD_MCP_TOOLBOXES) adds a category's
 *                                    tools directly
 *   KICAD_MCP_LAYOUT=classic         every tool, as before (KICAD_MCP_TOOLBOXES
 *                                    works as documented in toolboxes.ts)
 *
 * kicad_execute can change the design, so outside write mode (operating-mode.ts)
 * the layout falls back to classic.
 */

import type { McpServer } from "@modelcontextprotocol/sdk/server/mcp.js";
import { z } from "zod";
import type { OperatingMode } from "./operating-mode.js";
import { formatKicadResult } from "./tool-response.js";

export const LAYOUT_ENV = "KICAD_MCP_LAYOUT";

export type ToolLayout = "code" | "classic";

/** Visible in the code layout whatever toolboxes are open. */
export const CODE_LAYOUT_TOOLS: ReadonlySet<string> = new Set([
  "kicad_search",
  "kicad_execute",
  "job_status",
  "job_cancel",
  "job_discard",
  "job_apply",
  "get_board_2d_view",
  "get_schematic_view",
  "check_kicad_ui",
  // Restarts a broken or wedged worker, which kicad_execute itself needs (#45).
  "restart_worker",
]);

export interface LayoutSetting {
  layout: ToolLayout;
  /** The raw value when it was not recognised (the layout is then the default). */
  unrecognised?: string;
}

/** Read a KICAD_MCP_LAYOUT value; unset means code. */
export function parseLayout(raw: string | undefined): LayoutSetting {
  const value = (raw ?? "").trim().toLowerCase();
  if (value === "") return { layout: "code" };
  if (value === "code" || value === "codemode" || value === "code_mode") return { layout: "code" };
  if (value === "classic" || value === "all" || value === "tools") return { layout: "classic" };
  return { layout: "code", unrecognised: raw };
}

/** The layout in effect: code needs write mode, where kicad_execute is allowed. */
export function effectiveLayout(layout: ToolLayout, mode: OperatingMode): ToolLayout {
  return layout === "code" && mode === "write" ? "code" : "classic";
}

type CallKicad = (command: string, params: Record<string, unknown>) => Promise<any>;

type Content = { type: "text"; text: string } | { type: "image"; data: string; mimeType: string };

const SEARCH_DESCRIPTION = [
  "Find KiCad operations to call from kicad_execute. ",
  'query: words matched against operation names, categories and descriptions (e.g. "route net", "drc", "move footprint"); ',
  "replies with one Python signature per operation. ",
  'names: exact operation names; detail:"full" adds every parameter with its description, ',
  'detail:"shape" the reply shape (observed replies plus the documented Returns). ',
  'since: "2.10.0" or "2026-11-20" lists what changed since that release or date (query narrows). ',
  'No arguments: the categories and a short guide to kicad_execute; query:"guide" the rest of it.',
].join("");

const EXECUTE_DESCRIPTION = [
  "Run a short Python program in the KiCad worker that chains many operations in one call ",
  "(find them with kicad_search first). In the program:\n",
  "- kicad.<operation>(**params) runs an operation and returns its result dict; a failure raises ",
  "KicadToolError (kicad.call(name, params, check=False) returns the failure dict instead). ",
  "Parameter names that are Python keywords take a trailing underscore: from_=...\n",
  "- board is the live pcbnew BOARD, pcbnew the module; mm(1.2) -> internal units, to_mm(v), ",
  "footprint('U1'), save(). kicad.wait(jobId) waits for a worker job; kicad.search('words').\n",
  "- print() output comes back (trimmed to maxResultChars); assign result = ... (or end with an ",
  "expression) to return a value as JSON. Images from view operations are returned as images.\n",
  "- Board changes are saved once at the end (save:false keeps them in memory only) and ",
  "automatically before operations that read the file (run_drc, exports, renders, reloads). ",
  "With save:false, run_drc, kicad-cli exports, fab_package and autoroute refuse to run on the ",
  "stale file: pass saveFirst=True (save first) or allowStale=True (use the saved file).\n",
  "- async:true (with notifyFile) runs the whole program in the background (see job_status).\n",
  "- file: a .py program on disk instead of code (args: values the program sees as args).\n",
  "- Check operations' replies carry check = {ok, errors, warnings, top:[{ref,text,x,y}]}; ",
  "kicad.gates(['drc','courtyard',...]) prints one PASS/FAIL line per gate; ",
  "kicad.report(name, data, summary) writes <project>/.mcp-reports/<name>.json.\n",
  "- Delete board items with kicad.remove_items(uuids=[...]) (8-character uuid prefixes work), ",
  "never board.Remove(item): in KiCad 10 it corrupts the worker for the rest of the session ",
  "(inside a program it only detaches, with a warning). A broken or wedged worker is restarted ",
  "with the restart_worker tool.\n",
  "Example, route nets and collect failures:\n",
  "failed = {}\n",
  "for net in ['SDA', 'SCL', 'INT']:\n",
  "    r = kicad.call('route_connection', {'net': net}, check=False)\n",
  "    if not r['success']: failed[net] = r['message']\n",
  "result = {'failed': failed}\n",
  "Example, DRC summarised by net:\n",
  "d = kicad.run_drc(detail='items')\n",
  "nets = collections.Counter(n for v in d['items'] for it in v.get('items', []) ",
  "for n in re.findall(r'\\[([^\\]]+)\\]', it))\n",
  "result = {'byType': d['summary']['by_type'], 'topNets': nets.most_common(8)}\n",
  "The program runs with full access to the worker process (like run_pcbnew_script); ",
  "only available in write mode.",
].join("");

/** The MCP reply for a kicad_execute result: JSON summary, stdout, traceback, images. */
export function executeReply(result: any): { content: Content[]; isError?: boolean } {
  if (!result || typeof result !== "object") {
    return {
      content: [{ type: "text", text: JSON.stringify(result) }],
      isError: true,
    };
  }
  const { images, stdout, _backend, _realtime, ...rest } = result as Record<string, any>;
  void _backend;
  void _realtime;
  const error = rest.error && typeof rest.error === "object" ? { ...rest.error } : undefined;
  const trace = error?.traceback;
  if (error) {
    delete error.traceback;
    rest.error = error;
  }
  const content: Content[] = [{ type: "text", text: JSON.stringify(rest) }];
  if (typeof stdout === "string" && stdout.length > 0) {
    content.push({ type: "text", text: `stdout:\n${stdout}` });
  }
  if (typeof trace === "string" && trace.length > 0) {
    content.push({ type: "text", text: `traceback:\n${trace}` });
  }
  if (Array.isArray(images)) {
    for (const image of images) {
      if (image && typeof image.data === "string") {
        content.push({
          type: "image",
          data: image.data,
          mimeType: typeof image.mimeType === "string" ? image.mimeType : "image/png",
        });
      }
    }
  }
  // A failed program that changed the board is a partial success (applied_count,
  // see failure-as-error.ts): not flagged, so the agent does not retry the whole run.
  const failed = rest.success === false && !(rest.applied_count > 0);
  return failed ? { content, isError: true } : { content };
}

export function registerCodeModeTools(server: McpServer, callKicadScript: CallKicad): void {
  server.tool(
    "kicad_search",
    SEARCH_DESCRIPTION,
    {
      query: z
        .string()
        .optional()
        .describe('Words to find, e.g. "route net" or "export gerber"; omit for an overview'),
      names: z
        .array(z.string())
        .optional()
        .describe("Exact operation names to describe (no query needed)"),
      detail: z
        .enum(["brief", "full", "shape"])
        .optional()
        .describe(
          "brief (default): one signature line each; full: every parameter documented; " +
            "shape: the reply shape",
        ),
      limit: z
        .number()
        .int()
        .positive()
        .optional()
        .describe("Maximum matches (default 10; with since, entries, default 40)"),
      since: z
        .string()
        .optional()
        .describe(
          'Changelog entries newer than a version ("2.10.0") or a date ("2026-11-20"), ' +
            "one line each; query keeps the matching ones",
        ),
    },
    async (args) => {
      const result = await callKicadScript("kicad_search", args);
      if (result?.success && typeof result.text === "string") {
        return { content: [{ type: "text" as const, text: result.text }] };
      }
      return {
        content: [{ type: "text" as const, text: JSON.stringify(result) }],
        isError: true,
      };
    },
  );

  server.tool(
    "kicad_execute",
    EXECUTE_DESCRIPTION,
    {
      code: z
        .string()
        .min(1)
        .optional()
        .describe("Python source to run (see the tool description); or give file"),
      file: z
        .string()
        .optional()
        .describe(
          "Path of a .py program to run instead of code (relative: also tried next to the " +
            "loaded board)",
        ),
      args: z
        .record(z.any())
        .optional()
        .describe("Values for the program, available in it as the dict args"),
      timeoutSec: z
        .number()
        .positive()
        .max(1800)
        .optional()
        .describe("Stop the program after this many seconds (default 120, max 1800)"),
      save: z
        .boolean()
        .optional()
        .describe(
          "Save board changes at the end (default true); false keeps them in memory, and then " +
            "operations that read the board file refuse unless given saveFirst or allowStale",
        ),
      maxResultChars: z
        .number()
        .int()
        .positive()
        .optional()
        .describe("Trim stdout and the JSON result to this many characters each (default 6000)"),
      maxImages: z
        .number()
        .int()
        .min(0)
        .max(10)
        .optional()
        .describe("Most images returned from view operations (default 4)"),
    },
    async (args) => {
      if (Boolean(args.code) === Boolean(args.file)) {
        return executeReply({
          success: false,
          message: "Give exactly one of code (Python source) or file (a .py path)",
        });
      }
      return executeReply(await callKicadScript("kicad_execute", args));
    },
  );

  registerSessionTools(server, callKicadScript);
}

/** Session helpers: also callable as kicad.project_brief() etc. inside kicad_execute. */
function registerSessionTools(server: McpServer, callKicadScript: CallKicad): void {
  server.tool(
    "project_brief",
    "One-screen summary of the open design (~1k tokens) to start a session from: parts by " +
      "prefix and the key ICs, schematic blocks, net and net-class counts with their widths, " +
      "board size/layers/tracks/vias/zones/unrouted, the active rules line, the last DRC/ERC " +
      "and unsaved state. Read-only. Returns {text, lines, parts, partsByPrefix, nets, " +
      "netClasses, board, rules, lastDrc?, lastErc?}.",
    {
      projectPath: z
        .string()
        .optional()
        .describe("Project directory or file (default: the loaded board's project)"),
      boardPath: z.string().optional().describe("Board file (default: the loaded board)"),
      limit: z
        .number()
        .int()
        .positive()
        .optional()
        .describe("Most entries per list line (default 12)"),
    },
    async (args: Record<string, unknown>) =>
      formatKicadResult(await callKicadScript("project_brief", args)),
  );

  server.tool(
    "net_class",
    "Effective net-class values of one or more nets, read from the project's net settings " +
      "(never through pcbnew NETCLASS objects, which KiCad 10 returns as bare SWIG pointers, " +
      "MCP_ISSUES #108): trackWidth, clearance, viaDiameter, viaDrill, uvia and diff-pair " +
      "values in mm, the class name, and neckDown when set_neck_down wrote a rule for the " +
      "class. Read-only. Returns {net, netClass, trackWidth, clearance, ...} or {nets: {...}}.",
    {
      net: z.string().optional().describe("Net name"),
      nets: z.array(z.string()).optional().describe("Several net names"),
    },
    async (args: Record<string, unknown>) =>
      formatKicadResult(await callKicadScript("net_class", args)),
  );

  server.tool(
    "restore_state",
    "Write a saved board state over the project board and reload it (e.g. name 'baseline' " +
      "finds build/states/baseline.kicad_pcb, states/, build/, a path, or a snapshot id). " +
      "A safety snapshot of the current board is taken first; refuses while the loaded board " +
      "has unsaved edits unless force. The project's .kicad_pro/.kicad_dru stay (rules of the " +
      "project apply: see the rules line). Returns {restoredFrom, foundAs, rules, " +
      "safetySnapshot}.",
    {
      name: z.string().describe("State name, file path or snapshot id"),
      boardPath: z.string().optional().describe("Board to overwrite (default: the loaded board)"),
      force: z.boolean().optional().describe("Discard unsaved in-memory board edits"),
      dryRun: z.boolean().optional().describe("Only report which file would be restored"),
    },
    async (args: Record<string, unknown>) =>
      formatKicadResult(await callKicadScript("restore_state", args)),
  );
}
