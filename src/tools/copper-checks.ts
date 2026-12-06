/**
 * Copper checks and reports (MCP_WISHLIST "Workflow speed" #5 and #6, wishlist #19):
 * check_region (fast in-memory region DRC), return_vias (a ground via beside every
 * layer-changing signal via) and net_topology (multi-load trees and a coupling table).
 * Python side: python/commands/region_check.py, return_vias.py, net_topology.py.
 * Units are mm. Replies are summary-first.
 */

import { McpServer } from "@modelcontextprotocol/sdk/server/mcp.js";
import { z } from "zod";
import { rectBox } from "./rect-schema.js";
import { formatKicadResult } from "./tool-response.js";

type CommandFunction = (command: string, params: Record<string, unknown>) => Promise<any>;

const listing = {
  detail: z
    .enum(["summary", "items", "full"])
    .optional()
    .describe("'summary' (default): counts + the first `limit` rows; 'full': every row"),
  limit: z.number().int().min(0).optional().describe("Max rows listed (default 10)"),
};

export function registerCopperCheckTools(server: McpServer, callKicadScript: CommandFunction) {
  server.tool(
    "check_region",
    "Fast in-memory clearance / short check of the copper in a box (a region DRC in well under a second, so a transaction can check itself without a 15-20 s kicad-cli DRC). Subjects: the tracks, arcs and vias touching region (or the listed items, or the copper of nets in the region); each is measured against every copper item around it with exact shapes (rounded-rectangle pads on KiCad's polygon) and the clearance KiCad's DRC requires (net classes, the project's .kicad_dru clearance rules, pads' own clearances, the board minimum). Kinds: short (other-net copper overlaps), clearance, hole (drill to other-net copper), holeToHole, edge (copper to board edge), keepout (track/via in a rule area forbidding it). Not checked: pad-to-pad clearance and zone fills (run_drc). Read-only. Returns {clean, violations, byKind, byNet, checked:{tracks, vias}, items:[{kind, net, other, layer, at, gapMm, requiredMm, item, uuids}], seconds}.",
    {
      region: rectBox.optional().describe("Rectangle {x1,y1,x2,y2} (mm) whose copper is checked"),
      items: z
        .array(z.string())
        .optional()
        .describe("Track/via uuids (or 8+ character prefixes) to check instead of / within region"),
      nets: z.array(z.string()).optional().describe("Only the copper of these nets is checked"),
      layers: z.array(z.string()).optional().describe("Only copper on these layers is checked"),
      margin: z
        .number()
        .min(0)
        .max(20)
        .optional()
        .describe("How far around the box neighbours are collected, mm (default 2)"),
      ...listing,
    },
    async (args: any) => formatKicadResult(await callKicadScript("check_region", args)),
  );

  server.tool(
    "return_vias",
    "Return-current vias (MCP_WISHLIST Workflow speed #5): for every via of the selected signal nets that changes layers (its net has copper on two or more layers at the via: tracks, pads, own zone fill), make sure a ground via (or plated ground pad) lies within maxDistance; where none does, place one at the nearest legal spot on rings around the via (net-class and .kicad_dru clearance, pads' own clearance, hole clearance, hole-to-hole, board edge, via keepouts; never in an SMD pad; only where a ground zone covers the spot, so the via connects). Vias without a legal spot are reported with the reason. Plane nets (with a zone) and the ground net are never selected. The new vias are unlocked; refill the zones afterwards. dryRun returns the plan. Returns {groundNet, layerChanging, alreadyServed, placed, noRoom, placedVias:[{net, at, for, distanceMm, uuid?}], withoutRoom:[{uuid, net, at, layers, reason}]}.",
    {
      nets: z
        .array(z.string())
        .optional()
        .describe(
          "Signal nets (names or globs, e.g. 'I2S_*'); default every non-plane net with vias",
        ),
      classes: z.array(z.string()).optional().describe("Only nets of these net classes"),
      maxDistance: z
        .number()
        .min(0.1)
        .max(10)
        .optional()
        .describe("Largest centre distance signal via -> ground via, mm (default 1.0)"),
      groundNet: z
        .string()
        .optional()
        .describe("Ground net (default: the ground-named net with the largest zone)"),
      viaSize: z
        .number()
        .positive()
        .optional()
        .describe("New via diameter, mm (default: the ground net's class)"),
      viaDrill: z
        .number()
        .positive()
        .optional()
        .describe("New via drill, mm (default: the ground net's class)"),
      dryRun: z.boolean().optional().describe("Plan only; write nothing"),
      ...listing,
    },
    async (args: any) => formatKicadResult(await callKicadScript("return_vias", args)),
  );

  server.tool(
    "net_topology",
    "Read-only topology report (MCP_WISHLIST #19). trees: per net with >= minPads pads (default: signal nets only, no plane/power/ground nets, <= 16 pads; any net when nets/classes are given) the driver (drivers {net: 'U1.5'}, else an output pin type, else a series resistor whose other side meets an output pin or a single source pin, else the pad of the part with most pads), the path length along the copper from the driver to each load pad (tracks, vias, zone fills; T junctions and tracks running through pads included), the branch points, the series termination (resistor, its distance from the driver) and flags: nearEndLoad (an IC load shorter than nearEndFraction of the farthest on a series-terminated line), loadBeforeTermination, terminationFar (> terminationMaxMm), notConnected. coupling: same-layer parallel length within couplingMm (edge to edge, segments within 10 degrees) between nets of different groups (groups {name: [globs]}, else net classes), with the reference plane under each net's coupled copper; victims/aggressors (group names) orient the pairs and drop the rest. Heuristic where pads carry no pin types. Returns {trees:{nets, flagged, items:[{net, driver, driverFrom, loads:{pad: mm}, branchPoints, termination?, flags?}]}, coupling:{pairs, items:[{layer, parallelMm, minGapMm, nets|victim/aggressor, groups, refPlane}]}}.",
    {
      nets: z.array(z.string()).optional().describe("Nets to report (names or globs)"),
      classes: z.array(z.string()).optional().describe("Only nets of these net classes"),
      report: z
        .enum(["both", "trees", "coupling"])
        .optional()
        .describe("Which part to compute (default both)"),
      drivers: z
        .record(z.string(), z.string())
        .optional()
        .describe('Driver pad per net, e.g. {"MCLK": "U201.66"}'),
      minPads: z
        .number()
        .int()
        .min(2)
        .optional()
        .describe("Pads a net needs for a tree (default 3)"),
      nearEndFraction: z
        .number()
        .positive()
        .optional()
        .describe("nearEndLoad: load path below this fraction of the farthest (default 0.5)"),
      terminationMaxMm: z
        .number()
        .positive()
        .optional()
        .describe("terminationFar: series resistor farther than this from the driver (default 5)"),
      groups: z
        .record(z.string(), z.array(z.string()))
        .optional()
        .describe(
          'Coupling groups {name: [net globs]}, e.g. {"analog": ["AUD_*"], "clock": ["*CLK*"]}',
        ),
      victims: z.array(z.string()).optional().describe("Group names counted as victims"),
      aggressors: z.array(z.string()).optional().describe("Group names counted as aggressors"),
      couplingMm: z
        .number()
        .positive()
        .max(10)
        .optional()
        .describe("Largest edge-to-edge gap counted as coupled, mm (default 0.5)"),
      minParallelMm: z
        .number()
        .min(0)
        .optional()
        .describe("Smallest total parallel length reported per pair and layer, mm (default 1)"),
      ...listing,
    },
    async (args: any) => formatKicadResult(await callKicadScript("net_topology", args)),
  );
}
