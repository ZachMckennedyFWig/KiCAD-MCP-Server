/**
 * Power finishing (MCP_UPGRADE_SPEC 3.3; MCP_ISSUES #75; MCP_WISHLIST "v2 audit"):
 * check_current (read-only), add_parallel_vias, power_corridors and power_finish.
 * Python side: python/commands/power_finishing.py (board) and power_paths.py (geometry).
 *
 * Units are mm and amps, board coordinates. Current paths {net, from, to, amps} come from
 * `paths`, else a power_paths.yaml / .yml / .json next to the board, else they are inferred
 * per board (power_out pins -> power_in pins on the same net). Replies are summary-first.
 */

import { McpServer } from "@modelcontextprotocol/sdk/server/mcp.js";
import { z } from "zod";
import { rectBox } from "./rect-schema.js";
import { formatKicadResult } from "./tool-response.js";

type CommandFunction = (command: string, params: Record<string, unknown>) => Promise<any>;

const pads = z
  .union([z.string(), z.array(z.string())])
  .describe("Pad 'REF.PAD', part 'REF' (all its pads on the net) or a list of them");

const pathSpec = z.object({
  net: z.string().optional().describe("Net (default: the net of the first `from` pad)"),
  from: pads,
  to: pads,
  amps: z.number().positive().optional().describe("Current in A (default: defaultAmps)"),
});

const pathParams = {
  paths: z
    .array(pathSpec)
    .optional()
    .describe(
      "Current paths. Default: power_paths.yaml/.yml/.json next to the board ({paths: [{net, " +
        "from, to, amps}]}), else inferred: each part's power_out pins feed every other part's " +
        "power_in pins on the net (pin types from the pads or the schematic)",
    ),
  pathsFile: z.string().optional().describe("Path file to read instead of the project's"),
  nets: z
    .array(z.string())
    .optional()
    .describe(
      "Only these nets (names/globs). For inference, a listed net without a power_out pin is " +
        "fed from its connector (J/P/CN/USB) or inductor/ferrite (L/FB) pads",
    ),
  amps: z
    .union([z.number().positive(), z.record(z.string(), z.number().positive())])
    .optional()
    .describe("Current of inferred paths: one value or {net: A}"),
  defaultAmps: z
    .number()
    .positive()
    .optional()
    .describe("Current of a path that names none (default 1 A)"),
  deltaT: z.number().positive().optional().describe("Allowed temperature rise in C (default 10)"),
  copperOz: z
    .object({ outer: z.number().positive().optional(), inner: z.number().positive().optional() })
    .optional()
    .describe("Copper weight in oz (default outer 1, inner 0.5)"),
  spreadMm: z
    .number()
    .min(0)
    .optional()
    .describe("Copper within this distance of a pad or via is never the bottleneck (default 0.6)"),
  tolerance: z
    .number()
    .positive()
    .optional()
    .describe("A bottleneck passes at this fraction of the IPC width (default 0.95)"),
  maxNeckMm: z
    .number()
    .min(0)
    .optional()
    .describe(
      "Copper under the IPC width for at most this length (a neck at a pin) is reported as " +
        "shortNeck, not flagged (default 1.0)",
    ),
};

const listing = {
  limit: z.number().int().min(0).optional().describe("Max items per list (default 10)"),
  detail: z
    .enum(["summary", "items", "full"])
    .optional()
    .describe("summary: flagged paths only; items: every path; full: no limit, all fields"),
};

export function registerPowerFinishingTools(server: McpServer, callKicadScript: CommandFunction) {
  server.tool(
    "check_current",
    "Read-only current-capacity check of power paths. Per path {net, from pads, to pads, amps}: " +
      "the narrowest copper the current must pass (bottleneck width and where it is), through " +
      "tracks, filled pours and parallel copper, with layers joined at vias, plated holes and " +
      "plane islands; a track crossing a same-net pad counts as connected (#75). Binary search " +
      "on r: erode each layer's copper by r, add back pads and vias plus spreadMm, union-find " +
      "across vias, test source <-> sink; bottleneck = 2r. Compared with the IPC-2221 width for " +
      "the amps (outer/inner, deltaT, copperOz). Every layer change lists its via group and " +
      "capacity ('2x = 3.0 A', drill 0.4 = 1.5 A, 0.3 = 1 A, 0.25 = 0.8 A, 0.2 = 0.6 A); parallel " +
      "groups add up (max flow). Flags: narrow (under width for more than maxNeckMm), via (layer " +
      "changes carry too little), noPath, badPads. Zones of the checked nets are refilled in " +
      "memory for the check and the old fills put back (refill:false uses the fills as they " +
      "are). Returns {summary: {paths, flagged, byFlag}, pathSource, paths: [{net, from, to, " +
      "amps, status, flags, bottleneckMm, bottleneckAt, carriesA, needMm, narrowMm?, " +
      "viaCapacityA?, layerChanges?, hint}] (flagged first)}.",
    {
      ...pathParams,
      refill: z
        .boolean()
        .optional()
        .describe("Refill the checked nets' zones in memory first (default true)"),
      ...listing,
    },
    async (args: any) => formatKicadResult(await callKicadScript("check_current", args)),
  );

  server.tool(
    "add_parallel_vias",
    "At each layer change on a current path whose via group carries too little (check_current " +
      "flag 'via'), add vias of the net's class size (net class via, e.g. 0.8/0.4) within " +
      "searchMm of the group, with a stub of the class track width from an existing via on both " +
      "layers (none where the net's pour on that layer covers the new via). Each via and stub " +
      "keeps net-class clearance to other-net copper on every layer and to other power nets' " +
      "pours, hole-to-hole spacing, board edge and via keepouts, and never lands in an SMD pad. " +
      "Takes the same path parameters as check_current. Returns {counts: {pathsChecked, " +
      "viaFlagged, layerChangesShort, viasNeeded, viasPlaced}, plan: [{net, at, layers, have, " +
      "needed, placed, via: {size, drill, netClass}, new: [{x, y, from, stubs}], rejected?}], " +
      "hints?, written}. Refill zones and run DRC afterwards (power_finish does both).",
    {
      ...pathParams,
      refill: z
        .boolean()
        .optional()
        .describe("Refill the checked nets' zones in memory for the check (default true)"),
      searchMm: z
        .number()
        .positive()
        .max(5)
        .optional()
        .describe("Search radius around the via group (default 1.6)"),
      dryRun: z.boolean().optional().describe("Plan only; write nothing"),
      ...listing,
    },
    async (args: any) => formatKicadResult(await callKicadScript("add_parallel_vias", args)),
  );

  server.tool(
    "power_corridors",
    "Corridor pours for high-current nets: one zone per net and outer layer, the net's routed " +
      "centrelines (and vias) buffered to the IPC-2221 width for the net's largest path current " +
      "(or `widths`). The fill widens the copper wherever clearance allows; the track stays the " +
      "backbone. Zones are named PWR_<net>_<layer>_<i>, priority above every other zone on the " +
      "layer (distinct per net, higher current wins), minWidth 0.2, solid pad connection. " +
      "Rebuilding replaces the net's existing corridors on that layer. Only the from->to path " +
      "segments are buffered (pathsOnly; offPath lists what was left out per net). remove:true " +
      "deletes the corridors (of `nets`, touching `region`) instead: every rip-and-reroute in a window must " +
      "remove them first (stale corridors block routers), then rebuild with region. Zones are " +
      "refilled unless refill:false. Path parameters as check_current (amps per net). Returns " +
      "{zones, pairs, replaced, byNet: {net: {width, zones}}, skipped} or {removed, zones}.",
    {
      ...pathParams,
      widths: z
        .union([z.number().positive(), z.record(z.string(), z.number().positive())])
        .optional()
        .describe("Corridor width in mm: one value or {net: mm} (default: IPC width for amps)"),
      layers: z
        .array(z.string())
        .optional()
        .describe("Copper layers (default the outer layers F.Cu, B.Cu)"),
      region: rectBox
        .optional()
        .describe(
          "Only corridors touching this box: rebuild the net/layer pairs routed through it, or " +
            "with remove, delete the corridors touching it",
        ),
      pathsOnly: z
        .boolean()
        .optional()
        .describe(
          "Buffer only the track segments on a from->to path of the net's current paths " +
            "(default true): sense/feedback branches are left out and reported in offPath",
        ),
      escapeReachMm: z
        .number()
        .min(0)
        .max(10)
        .optional()
        .describe(
          "Cut a hole for other nets' bare-pin escape corridors reaching this far past a fine " +
            "pad (default 1.0 mm; 0 = no cut)",
        ),
      remove: z.boolean().optional().describe("Delete corridor zones instead of building them"),
      refill: z.boolean().optional().describe("Refill all zones afterwards (default true)"),
      dryRun: z.boolean().optional().describe("Report what would be built/removed"),
      ...listing,
    },
    async (args: any) => formatKicadResult(await callKicadScript("power_corridors", args)),
  );

  server.tool(
    "power_finish",
    "Power finishing as one keep-if-not-worse step: check_current, add_parallel_vias, " +
      "power_corridors (replacing old corridors), refill every zone, then DRC on a staged copy " +
      "of the board (kicad-cli, zones refilled) before and after. Kept only if the unconnected " +
      "items and the DRC errors did not rise; otherwise everything is reverted. Then " +
      "check_current again. A flag that remains is a placement problem; each flag's hint says " +
      "so ('path needs N vias, there is room for M; consider re-placing'). dryRun plans only " +
      "(no DRC). Long-running. Path parameters as check_current. Returns {kept, keepRule, " +
      "measure: {before, after}: {opens, drcErrors}, steps: {parallelVias, corridors, " +
      "refilled}, current: {before, after}: {paths, flagged, byFlag}, flags: [... hint]}.",
    {
      ...pathParams,
      widths: z
        .union([z.number().positive(), z.record(z.string(), z.number().positive())])
        .optional()
        .describe("Corridor widths in mm: one value or {net: mm} (default: IPC width)"),
      layers: z.array(z.string()).optional().describe("Corridor layers (default F.Cu, B.Cu)"),
      pathsOnly: z
        .boolean()
        .optional()
        .describe(
          "Buffer only the track segments on a from->to path of the net's current paths " +
            "(default true): sense/feedback branches are left out and reported in offPath",
        ),
      escapeReachMm: z
        .number()
        .min(0)
        .max(10)
        .optional()
        .describe(
          "Cut a hole for other nets' bare-pin escape corridors reaching this far past a fine " +
            "pad (default 1.0 mm; 0 = no cut)",
        ),
      searchMm: z
        .number()
        .positive()
        .max(5)
        .optional()
        .describe("Parallel-via search radius (default 1.6)"),
      refill: z
        .boolean()
        .optional()
        .describe("Refill the checked nets' zones for the first check (default true)"),
      dryRun: z.boolean().optional().describe("Plan only; write nothing, no DRC"),
      ...listing,
    },
    async (args: any) => formatKicadResult(await callKicadScript("power_finish", args)),
  );
}
