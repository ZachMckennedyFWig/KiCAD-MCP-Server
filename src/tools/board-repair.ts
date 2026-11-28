/**
 * Copper repair after routing (MCP_WISHLIST): plane vias for leftover plane-net gaps,
 * close same-net via pairs, merging routed board copies back with their UUIDs, and two
 * read-only pin audits (escape audit, decoupling-cap orientation).
 * Python side: python/commands/board_repair.py, merge_routes.py, pin_audit.py.
 *
 * Units are mm, board coordinates. Mutating tools validate first, accept dryRun, and
 * leave the board unchanged on failure; replies are summary-first (counts plus the first
 * `limit` items, default 10; detail: "full" lists everything).
 */

import { McpServer } from "@modelcontextprotocol/sdk/server/mcp.js";
import { z } from "zod";
import { formatKicadResult } from "./tool-response.js";

type CommandFunction = (command: string, params: Record<string, unknown>) => Promise<any>;

const point = z.array(z.number()).length(2).describe("[x, y] in mm");
const region = z
  .union([
    z.array(point).min(3),
    z.object({ x1: z.number(), y1: z.number(), x2: z.number(), y2: z.number() }),
  ])
  .describe("Box {x1, y1, x2, y2} or polygon [[x, y], ...] (mm)");

const listing = {
  limit: z.number().int().min(0).optional().describe("Max items per list (default 10)"),
  detail: z.enum(["summary", "full"]).optional().describe("full: list every item"),
};

const mutation = {
  dryRun: z.boolean().optional().describe("Report the would-be change; write nothing"),
  drcDelta: z
    .boolean()
    .optional()
    .describe("Save now and run DRC to report the violations this edit added/resolved"),
  projectPath: z
    .string()
    .optional()
    .describe(".kicad_pro whose rules DRC uses (default: the board's project)"),
};

export function registerBoardRepairTools(server: McpServer, callKicadScript: CommandFunction) {
  server.tool(
    "drop_plane_vias",
    "Connect leftover plane-net gaps to their plane: for each pad or track end, search a spiral " +
      "(up to maxDistanceMm) for a via spot that keeps net-class clearance to other-net copper on " +
      "every layer, hole-to-hole spacing to every drill, no via-in-pad on any SMD pad, stays out " +
      "of via-forbidding rule areas and lies inside a filled zone of the same net on another " +
      "layer; then add the via and a straight stub on the item's own layer. Items: uuids, uuid " +
      "prefixes or 'REF.PAD', and/or fromDrc (the DRC's unconnected items of these nets). Items " +
      "already connected to a zone of their net are skipped. Returns {counts, closed[], " +
      "unclosed[] (with the main rejection reason), closedByNet, unclosedByReason}. Refill zones " +
      "afterwards.",
    {
      nets: z.array(z.string()).min(1).describe('Plane nets (names/globs), e.g. ["GND", "+3V3"]'),
      items: z
        .array(z.string())
        .optional()
        .describe("Pads 'REF.PAD' or track/pad uuids (8-char prefixes accepted)"),
      fromDrc: z
        .boolean()
        .optional()
        .describe("Take the unconnected items of these nets from DRC (saves and runs DRC)"),
      drcReport: z
        .string()
        .optional()
        .describe("Read this kicad-cli DRC JSON instead of running DRC"),
      region: region.optional().describe("Only items inside this window"),
      maxDistanceMm: z
        .number()
        .optional()
        .describe("Search radius for the via from the pad centre / track end (default 2)"),
      viaSize: z.number().optional().describe("Via diameter mm (default: net class)"),
      drill: z.number().optional().describe("Via drill mm (default: net class)"),
      stubWidth: z
        .number()
        .optional()
        .describe("Stub width mm (default: net class width, at most the pad's narrow side)"),
      requirePlaneZone: z
        .boolean()
        .optional()
        .describe("Via must land in a same-net zone fill on another layer (default true)"),
      force: z.boolean().optional().describe("Also items already connected to a zone"),
      locked: z.boolean().optional().describe("Lock the new copper (default false)"),
      ...listing,
      ...mutation,
    },
    async (args) => formatKicadResult(await callKicadScript("drop_plane_vias", args)),
  );

  server.tool(
    "merge_close_vias",
    "Collapse same-net via pairs whose drills are closer than hole-to-hole spacing: keep the " +
      "locked (else better-connected) via, move the other via's track ends onto it, delete it " +
      "and any track that became zero-length. A via is merged at most once per call (re-run " +
      "for chains). Pairs with both vias locked, an arc on the dropped via, or a kept via that " +
      "does not span the moved tracks' layers are skipped. Returns {merged[], skipped[], byNet}.",
    {
      nets: z.array(z.string()).optional().describe("Only these nets (names/globs)"),
      region: region.optional().describe("Only vias inside this window"),
      minGapMm: z
        .number()
        .optional()
        .describe("Hole-to-hole gap below which a pair merges (default: board rule)"),
      ...listing,
      ...mutation,
    },
    async (args) => formatKicadResult(await callKicadScript("merge_close_vias", args)),
  );

  server.tool(
    "merge_routes",
    "Copy the routing of a region from a routed copy of this board (e.g. a split board routed by " +
      "Freerouting) into the current board, replacing what the region holds, keeping every " +
      "item's UUID. Tracks/arcs/vias (and with includeZones, copper zones wholly inside the " +
      "region) are copied and re-netted by name; footprints are not touched. Items identical to " +
      "copper that stays are not duplicated; nets missing here are skipped and listed; a UUID " +
      "already used by remaining copper gets a fresh one (uuidConflicts). Footprints in the " +
      "region placed differently in fromBoard are reported (placementDiffers). Returns {removed, " +
      "added: {count, byKind, byNet, uuidsKept}, skipped, uuidConflicts}.",
    {
      fromBoard: z.string().describe("Path of the routed .kicad_pcb to copy from"),
      region: region,
      regionMode: z
        .enum(["inside", "touch"])
        .optional()
        .describe("inside (default): items wholly inside; touch: any part (both boards)"),
      nets: z.array(z.string()).optional().describe("Only these nets (names/globs)"),
      layers: z.array(z.string()).optional().describe("Only these copper layers"),
      kinds: z
        .array(z.enum(["track", "arc", "via"]))
        .optional()
        .describe("Default: all"),
      includeZones: z
        .boolean()
        .optional()
        .describe("Also replace copper zones wholly inside the region (default false)"),
      keepLocked: z
        .boolean()
        .optional()
        .describe("Keep locked copper here instead of replacing it (default false)"),
      ...listing,
      ...mutation,
    },
    async (args) => formatKicadResult(await callKicadScript("merge_routes", args)),
  );

  server.tool(
    "escape_audit",
    "Read-only, run before (and between) routing passes: for each power/GND pin of a fine-pitch " +
      "part, is there still a way out? Escapes: already connected (track/via/pour), a straight " +
      "corridor outward along the pad axis, a corridor inward under the body to a legal via " +
      "spot, or an adjacent same-net pin with one of these. Pins with none are 'boxed' and " +
      "list the nets/items blocking them (e.g. 'U103.6 boxed by BST_EN, SYS_SW'). Returns " +
      "{counts: {parts, pins, ok, boxed}, boxed[], blockingNets, byEscape}.",
    {
      refs: z
        .array(z.string())
        .optional()
        .describe("Only these parts (audited whatever their pitch)"),
      nets: z
        .array(z.string())
        .optional()
        .describe("Nets to audit (default: ground/supply-named nets and every net with a zone)"),
      pitchMaxMm: z
        .number()
        .optional()
        .describe("A part is fine-pitch when its closest pads are nearer than this (default 0.65)"),
      escapeLengthMm: z
        .number()
        .optional()
        .describe("Corridor length beyond the pad edge (default 1.0)"),
      widthMm: z
        .number()
        .optional()
        .describe("Probe track width (default: net class width, at most the pad's narrow side)"),
      includeOk: z.boolean().optional().describe("Also list the pins that can escape"),
      ...listing,
    },
    async (args) => formatKicadResult(await callKicadScript("escape_audit", args)),
  );

  server.tool(
    "check_decap_orientation",
    "Read-only: for each pair of adjacent IC pins (one on a supply/ground net) that a nearby " +
      "2-pin capacitor connects, flag caps lying along the pin row with their pads swapped " +
      "relative to the pins, so each pin's link must cross the other's exit (the C203 case). " +
      "Fix: rotate the cap 180 degrees. " +
      "Returns {counts: {checked, swapped}, swapped[]: {cap, ic, pins, capPads, straightMm, " +
      "crossedMm, fix}}.",
    {
      refs: z
        .array(z.string())
        .optional()
        .describe("Only these ICs (default: parts with >= minPins pads)"),
      capPrefixes: z
        .array(z.string())
        .optional()
        .describe('Capacitor reference prefixes (default ["C"])'),
      maxDistanceMm: z
        .number()
        .optional()
        .describe("Cap centre to the pin pair's midpoint (default 4)"),
      minPins: z.number().int().optional().describe("Smallest IC pad count checked (default 4)"),
      toleranceMm: z.number().optional().describe("Swap margin in mm (default 0.05)"),
      minAlignment: z
        .number()
        .optional()
        .describe(
          "How anti-parallel the cap's pad axis must be to the pins' axis, 0..1 (default 0.5); caps lying across the pin row are not flagged",
        ),
      allPairs: z
        .boolean()
        .optional()
        .describe("Also pin pairs without a supply/ground net (e.g. op-amp feedback caps)"),
      includeOk: z.boolean().optional().describe("Also list correctly oriented caps"),
      ...listing,
    },
    async (args) => formatKicadResult(await callKicadScript("check_decap_orientation", args)),
  );
}
