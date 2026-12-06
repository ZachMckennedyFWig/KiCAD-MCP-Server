/**
 * route_power_tree (Workflow speed plan #8): route one power net as a trunk plus branches,
 * each edge at the IPC-2221 width of the current downstream of it.
 * Python side: python/commands/power_tree.py (plan + route_connection calls).
 *
 * Units are mm and amps. Replies are summary-first.
 */

import { McpServer } from "@modelcontextprotocol/sdk/server/mcp.js";
import { z } from "zod";
import { formatKicadResult } from "./tool-response.js";

type CommandFunction = (command: string, params: Record<string, unknown>) => Promise<any>;

const pads = z
  .union([z.string(), z.array(z.string())])
  .describe("Pad 'REF.PAD', part 'REF' (all its pads on the net) or a list of them");

export function registerPowerTreeTools(server: McpServer, callKicadScript: CommandFunction) {
  server.tool(
    "route_power_tree",
    "Route one power net as a tree (Long-running: use async on big nets). The source is the " +
      "`from` pad of the net's heaviest current path (paths, pathsFile, the project's " +
      "power_paths file, else inferred from power_out pins, as check_current). The trunk runs " +
      "from the source to the load with the most amps x distance; every other pad (nearest " +
      "first) attaches to the nearest pad of the tree or taps the nearest point of a planned " +
      "edge; pads already connected cost nothing. Each edge is sized for the current " +
      "downstream of it (a path's amps split over its `to` pads, other pads pinAmps): IPC-2221 " +
      "width clamped to [minWidth, trunkWidth]. Edges are routed one at a time with " +
      "route_connection (A*, keepIf fewerUnconnected), widest first, each to the nearest point " +
      "of the copper already joined to the tree on a track at least as wide; a branch that " +
      "finds no path is retried once at minWidth. Stops at maxSeconds. dryRun returns the " +
      "planned tree and writes nothing. Returns {net, source, totalAmps, trunkWidth, minWidth, " +
      "opens: {before, after}, counts: {routed, narrowed, alreadyConnected, failed, skipped}, " +
      "edges: [{label, to, tap?, role: trunk|branch, amps, width, lengthMm, status, " +
      "landedOn?, routedMm?, reason?}]} (dryRun: plan instead of edges) or {jobId} with async.",
    {
      net: z.string().describe("The power net to route, e.g. '+5V'"),
      paths: z
        .array(
          z.object({
            net: z.string().optional().describe("Net (default: the net of the first `from` pad)"),
            from: pads,
            to: pads,
            amps: z.number().positive().optional().describe("Current in A (default: defaultAmps)"),
          }),
        )
        .optional()
        .describe(
          "Current paths of the net; the heaviest path's first `from` pad is the source. " +
            "Default: power_paths.yaml/.yml/.json next to the board, else inferred",
        ),
      pathsFile: z.string().optional().describe("Path file to read instead of the project's"),
      amps: z
        .union([z.number().positive(), z.record(z.string(), z.number().positive())])
        .optional()
        .describe("Current of inferred paths: one value or {net: A}"),
      defaultAmps: z
        .number()
        .positive()
        .optional()
        .describe("Current of a path that names none (default 1 A)"),
      pinAmps: z
        .number()
        .min(0)
        .optional()
        .describe("Current drawn by a pad no path names (default 0.05 A)"),
      trunkWidth: z
        .number()
        .positive()
        .max(20)
        .optional()
        .describe("Widest track in mm (default: the IPC width of the net's total current)"),
      minWidth: z
        .number()
        .positive()
        .max(20)
        .optional()
        .describe("Narrowest track in mm and the neck-down / retry width (default: net class)"),
      layers: z
        .array(z.string())
        .optional()
        .describe("Copper layers the router may use (default: route_connection's)"),
      dryRun: z.boolean().optional().describe("Return the planned tree; write nothing"),
      maxSeconds: z
        .number()
        .positive()
        .max(7200)
        .optional()
        .describe("Time budget in seconds; edges left are skipped (default 300)"),
      async: z
        .boolean()
        .optional()
        .describe(
          "Run in a background job on a copy of the board: the reply is {jobId}; job_status " +
            "shows progress; job_apply writes the finished board",
        ),
    },
    async (args: any) => formatKicadResult(await callKicadScript("route_power_tree", args)),
  );
}
