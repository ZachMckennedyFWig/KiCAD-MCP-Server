/**
 * Same-net copper debris that DRC never reports (MCP_ISSUES #131): audit_copper_geometry
 * (read-only) and normalize_copper (repair). Python side: python/commands/copper_normalize.py.
 * Units are mm. Replies are summary-first.
 */

import { McpServer } from "@modelcontextprotocol/sdk/server/mcp.js";
import { z } from "zod";
import { rectBox } from "./rect-schema.js";
import { formatKicadResult } from "./tool-response.js";

type CommandFunction = (command: string, params: Record<string, unknown>) => Promise<any>;

const scope = {
  nets: z.array(z.string()).optional().describe("Only these nets (default: every net)"),
  region: rectBox.optional().describe("Only copper touching this rectangle {x1,y1,x2,y2} (mm)"),
  detail: z
    .enum(["summary", "items", "full"])
    .optional()
    .describe("'summary' (default): counts + the first `limit` rows; 'full': every row"),
  limit: z.number().int().min(0).optional().describe("Max rows listed per category (default 10)"),
};

export function registerCopperNormalizeTools(server: McpServer, callKicadScript: CommandFunction) {
  server.tool(
    "audit_copper_geometry",
    "Read-only scan for same-net copper debris that DRC and cleanup_dangling do not see (same-net overlap is legal): freeEnds (a track end touching nothing at its exact point), overshoots (a free end whose track runs past a junction, e.g. 0.05-2 mm past a via or pad centre), offCentreVia (a track end inside a via more than 0.03 mm from its centre: the via moved, the end stayed), duplicates (a segment lying on another same-net segment of the same layer and at least its width: doubled routes), nearZero (segments under 0.01 mm), acuteCorners (two ends meeting at under 89 degrees away from pads and vias: V spikes) and islands (same-net copper connected to no pad; plane nets left out). Exact pad shapes, zone fills and KiCad's connectivity rules (track ends by anchor-in-shape, pads/vias by copper overlap). Returns {counts, total, items:{category:[{net, layer, uuid, at, ...}]}, topNets, seconds}.",
    { ...scope },
    async (args: any) => formatKicadResult(await callKicadScript("audit_copper_geometry", args)),
  );

  server.tool(
    "normalize_copper",
    "Repair same-net copper debris (MCP_ISSUES #131): ends off-centre in a via moved to its centre (a track wholly inside the via is deleted), near-miss ends snapped onto the other track's end (the model is updated as it goes, so two ends never swap and still miss), near-zero segments and covered duplicates deleted (only while the net's pad groups stay the same on strict topology: a route of sub-width router segments is not hollowed out), overshoots trimmed back to the junction, dead islands (no pad, signal nets) removed whole; 'redundant' (opt-in) also prunes parallel duplicate routes and stray vias. Every moved end is clearance-checked against other-net copper (net classes and .kicad_dru rules: never closer than the rule or than before). Each touched net is verified on the anchor and the overlap connectivity models and then by KiCad's own connectivity; a net that would split is left exactly as it was (netsRolledBack). Locked copper is untouched unless includeLocked. dryRun returns the plan and changes nothing. Returns {changed:{deleted, trimmed, snapped, recentred, islands, duplicates, nearZero, redundant}, netsTouched, netsRolledBack:{net: reason}, skipped, unconnected:{before, after}, items, seconds}.",
    {
      ...scope,
      categories: z
        .array(
          z.enum([
            "recentre",
            "snap",
            "nearZero",
            "duplicates",
            "redundant",
            "overshoots",
            "islands",
          ]),
        )
        .optional()
        .describe(
          "Repairs to run (default: recentre, snap, nearZero, duplicates, overshoots, islands; 'redundant' is opt-in)",
        ),
      includeLocked: z
        .boolean()
        .optional()
        .describe("Also edit locked tracks and vias (default false)"),
      dryRun: z.boolean().optional().describe("Plan only; change nothing"),
    },
    async (args: any) => formatKicadResult(await callKicadScript("normalize_copper", args)),
  );
}
