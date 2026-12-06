/**
 * Copper repair after routing (MCP_WISHLIST): plane vias for leftover plane-net gaps,
 * close same-net via pairs, merging routed board copies back with their UUIDs, merging
 * duplicate / collinear track fragments, widening tracks where clearance allows, fresh
 * UUIDs for items that share one, and read-only audits (escape audit, decoupling-cap
 * orientation, routed length vs pad MST), and vias in SMD pads (via_in_pad audit,
 * fix_via_in_pad).
 * Python side: python/commands/board_repair.py, merge_routes.py, pin_audit.py,
 * track_cleanup.py, copper_reports.py, via_in_pad.py, python/utils/uuid_audit.py,
 * via_in_pad.py.
 *
 * Units are mm, board coordinates. Mutating tools validate first, accept dryRun, and
 * leave the board unchanged on failure; replies are summary-first (counts plus the first
 * `limit` items, default 10; detail: "full" lists everything).
 */

import { McpServer } from "@modelcontextprotocol/sdk/server/mcp.js";
import { z } from "zod";
import { rectBox, RECT_SPELLINGS } from "./rect-schema.js";
import { formatKicadResult } from "./tool-response.js";

type CommandFunction = (command: string, params: Record<string, unknown>) => Promise<any>;

const point = z.array(z.number()).length(2).describe("[x, y] in mm");
const region = z
  .union([z.array(point).min(3), rectBox])
  .describe(`Box ${RECT_SPELLINGS} or polygon [[x, y], ...] (mm)`);

const listing = {
  limit: z.number().int().min(0).optional().describe("Max items per list (default 10)"),
  detail: z.enum(["summary", "full"]).optional().describe("full: list every item"),
};

// dedupe_tracks / widen_tracks: thermal-spoke guards (MCP_ISSUES #44)
const cleanupGuards = {
  skipNearFinePitchMm: z
    .number()
    .min(0)
    .optional()
    .describe(
      "No widening within this distance of a fine-pitch pad (default: the project's neck-down " +
        "withinMm for the net class, else 1.2 mm; 0 = off)",
    ),
  finePitchMm: z
    .number()
    .min(0)
    .optional()
    .describe("A footprint is fine-pitch below this pad pitch (default 0.8 mm)"),
  keepIf: z
    .enum(["noNewUnconnected", "none"])
    .optional()
    .describe(
      "noNewUnconnected (default unless dryRun): refill nearby zones, revert changes that " +
        "disconnect a pad; none: skip the check",
    ),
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

  const viaInPadFilters = {
    refs: z
      .array(z.string())
      .optional()
      .describe("Only pads of these footprints (references or globs, e.g. ['U*', 'C12'])"),
    nets: z.array(z.string()).optional().describe("Only vias of these nets (names/globs)"),
    region: rectBox.optional().describe(`Only vias inside this box ${RECT_SPELLINGS}`),
    includeExposedPads: z
      .boolean()
      .optional()
      .describe(
        "Also exposed/thermal pads (default false: a heatsink-property pad, one named EP/PAD/TAB..., " +
          "or a footprint's pad >= 4x its median pad area, where thermal vias are intended)",
      ),
  };

  server.tool(
    "via_in_pad",
    "Read-only audit of vias inside SMD pads (MCP_ISSUES #48), which DRC passes silently when " +
      "the via is on the pad's net: unfilled, they wick solder away from the joint at reflow, " +
      "and fabs charge for via-in-pad filling. Each via is classified against the SMD pads on " +
      "its layers: drillInside (the whole drill inside the pad copper) or touching (the via's " +
      "copper overlaps the pad); sameNet vs otherNet (an other-net via in a pad is a short DRC " +
      "already reports). Exposed/thermal pads are skipped unless includeExposedPads. Same-net " +
      "leftovers get a fab-option note (fabOption: JLC POFV, epoxy filled & capped, with its " +
      "cost impact for the board's layer count, and the first leftovers). Returns " +
      "{counts: {viasScanned, flagged, drillInside, touching, sameNet, otherNet, exposedSkipped}, " +
      "byFootprint, byNet, items[]: {via (uuid prefix), pad 'REF.PAD', net, class, at, drill, " +
      "footprint, padNet? (other net), alsoOverlaps?}}. run_drc's summary carries the same " +
      "counts (summary.viaInPad); fix_via_in_pad moves them.",
    {
      ...viaInPadFilters,
      ...listing,
    },
    async (args) => formatKicadResult(await callKicadScript("via_in_pad", args)),
  );

  server.tool(
    "fix_via_in_pad",
    "Move same-net vias out of SMD pads (MCP_ISSUES #48), one via at a time, each as a " +
      "transaction: the via is taken off the board; if the pad stays connected it stays removed " +
      "(redundant); otherwise the pad is reconnected: plane nets (a zone of the net on another " +
      "copper layer) get a stub + via beside the pad (drop_plane_vias), else, or when no spot " +
      "is found, route_connection {from: pad, keepIf: 'fewerUnconnected'} (A* router; no via " +
      "lands in an SMD pad) within maxRouteMm / maxRouteVias. When neither reconnects the pad, " +
      "or the net ends up with more unconnected connections, everything written is deleted and " +
      "the via restored with its UUID. A via joining several islands is restored untouched. " +
      "After a fix, stubs of the net left dangling within 5 mm of the old via are trimmed " +
      "(cleanup_dangling, connectivity-checked; trimStubs: false keeps them). drillInside vias " +
      "by default (includeTouching for the rest); other-net vias (shorts), exposed pads, " +
      "keepLocked and skipNets are skipped with a reason. Zones are not refilled: run " +
      "refill_zones and run_drc afterwards. Returns {counts: {flagged, fixed, restored, skipped, " +
      "planned?}, fixedBy (removed/planeVia/route), skippedBy, fixed[], restored[] (with " +
      "reasons), skipped[], planned[] (dryRun), unconnected {before, after}, stubsTrimmed}. " +
      "mode 'nudge' (MCP_ISSUES #66/#73) instead moves each via just out of its pad (shortest " +
      "legal spot: clearance on every layer, hole-to-hole, off every SMD pad) with a stub on the " +
      "pad layer and stubs back to the old spot on layers where tracks ended there (pads on " +
      "either side); one DRC then puts back any move a new error names or within 1.5 mm of a " +
      "new open, and a verify DRC keeps the rest only if opens/DRC did not rise. 'auto' = " +
      "nudge, then reroute the rest. Nudge/auto skip high-speed nets (skipNetsRegex, " +
      "skipClasses), pads over largePadMm and locked vias, and reply {counts: {nudged, " +
      "reverted, noSpot, skipped, rerouted?}, viaInPad {before, after}, drc, keepRule, " +
      "nudged[], reverted[], needsPofv {count, items, fabNote}}.",
    {
      ...viaInPadFilters,
      mode: z
        .enum(["reroute", "nudge", "auto"])
        .optional()
        .describe("reroute (default): remove + reconnect; nudge: move out with stubs; auto: both"),
      skipNetsRegex: z
        .string()
        .optional()
        .describe(
          "nudge/auto: leave vias of nets matching this regex (default " +
            "'^(SATA_|HSE_|TUSB_X|TUSB_D[PM]|USB_|MAIN_D[PM])'; '' = none)",
        ),
      skipClasses: z
        .array(z.string())
        .optional()
        .describe(
          "nudge/auto: net classes treated as high-speed (default: impedance-named, e.g. USB90)",
        ),
      largePadMm: z
        .number()
        .min(0)
        .optional()
        .describe("nudge/auto: skip pads larger than this on both sides (default 1.6; 0 = off)"),
      reachMm: z
        .number()
        .optional()
        .describe("nudge/auto: search this far beyond the pad for a via spot (default 1.2)"),
      verify: z
        .boolean()
        .optional()
        .describe("nudge/auto: re-run DRC after put-backs, keep rule on it (default true)"),
      includeTouching: z
        .boolean()
        .optional()
        .describe("Also vias whose copper only touches a pad (default false: drill inside only)"),
      keepLocked: z
        .boolean()
        .optional()
        .describe("Skip locked vias (default: false for reroute, true for nudge/auto)"),
      skipNets: z
        .array(z.string())
        .optional()
        .describe("Never touch vias of these nets (names/globs), e.g. high-speed pairs"),
      maxRouteMm: z
        .number()
        .optional()
        .describe("Longest acceptable reconnection route in mm (default 3)"),
      maxRouteVias: z
        .number()
        .int()
        .min(0)
        .optional()
        .describe("Most vias a reconnection route may use (default 1)"),
      maxSeconds: z
        .number()
        .optional()
        .describe("Route search time limit per via in seconds (default 15)"),
      maxTotalSeconds: z
        .number()
        .optional()
        .describe(
          "Stop starting new vias after this many seconds (default 540); re-run for the rest",
        ),
      maxDistanceMm: z
        .number()
        .optional()
        .describe("Plane nets: search radius for the new via from the pad centre (default 1.5)"),
      layersAllowed: z
        .array(z.string())
        .optional()
        .describe("Layers the reconnection route may use (default: the outer layers)"),
      trimStubs: z
        .boolean()
        .optional()
        .describe("Trim the net's stubs left dangling near a removed via (default true)"),
      dryRun: z.boolean().optional().describe("Report the plan per via; change nothing"),
      ...listing,
    },
    async (args) => formatKicadResult(await callKicadScript("fix_via_in_pad", args)),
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
      "added: {count, byKind, byNet, uuidsKept}, skipped, uuidConflicts}. Clash check " +
      "(MCP_ISSUES #88): the copied copper is checked against the copper the board holds now " +
      "(pads with their own clearances, tracks/vias that stay, NPTH holes; net-class and " +
      ".kicad_dru clearances; zone fills are not checked, a refill clears them) and reported in " +
      "clashes: {count, shorts, items: [{uuid, net, kind, layer, with, at, gapMm, requiredMm, " +
      "short}], onClash, skippedNets?}; onClash decides what happens (default skip).",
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
      onClash: z
        .enum(["skip", "refuse", "report"])
        .optional()
        .describe(
          "Copied items that clash with the board's current copper: skip (default) leaves every " +
            "net with a clash as it is here (its region copper stays, its fromBoard copper is " +
            "not copied); refuse changes nothing and fails; report merges anyway and lists them",
        ),
      ...listing,
      ...mutation,
    },
    async (args) => formatKicadResult(await callKicadScript("merge_routes", args)),
  );

  server.tool(
    "dedupe_tracks",
    "Merge the debris a Freerouting import leaves: exact duplicate and overlapping collinear " +
      "track fragments of one net on one layer (e.g. three identical 0.075 mm pieces with " +
      "widths 0.1874/0.125/0.15 plus a chain of 0.03-0.1 mm pieces) become the fewest " +
      "segments covering the same path, and duplicate vias (same net, position and layers) " +
      "are dropped. A merged chain keeps a segment end wherever another track end or a via " +
      "joins it; arcs are not changed. Width rule (width): 'widest' (default) = the widest of " +
      "the replaced fragments' widths and the net-class width (each at least the board minimum " +
      "track width) that keeps clearance to other-net copper (per-pair clearance incl. " +
      ".kicad_dru rules), else the narrowest (listed as clearanceLimited); 'narrowest'; " +
      "'netclass'; or a width in mm. Within skipNearFinePitchMm of a fine-pitch pad no merged " +
      "segment is wider than the narrowest fragment it covers (keptNarrow). A merged segment is " +
      "locked if any fragment was. keepIf 'noNewUnconnected' (default unless dryRun) refills " +
      "the zones next to width changes in memory and reverts the groups that cut a pad off. " +
      "Runs automatically (without keepIf) after import_ses / autoroute / an autoroute " +
      "job_apply (dedupeTracks: false there skips it). Returns {counts: {groups, " +
      "segmentsRemoved, groupsResized, duplicateVias, clearanceLimited, keptNarrow}, byNet, " +
      "merged[]: {net, layer, fragments, segments, widthsBefore, widthsAfter, from, to}, " +
      "nearFinePitch?, keepIf?: {checked, before, after, kept, reverted, newlyUnconnected?}, " +
      "reverted[]?}.",
    {
      nets: z.array(z.string()).optional().describe("Only these nets (names/globs)"),
      region: region.optional().describe("Only fragment groups with an end inside this window"),
      width: z
        .union([z.enum(["widest", "narrowest", "netclass"]), z.number().positive()])
        .optional()
        .describe("Width of merged segments: 'widest' (default), 'narrowest', 'netclass' or mm"),
      vias: z.boolean().optional().describe("Also drop duplicate vias (default true)"),
      toleranceMm: z
        .number()
        .optional()
        .describe("Collinearity / overlap tolerance (default 0.001 mm)"),
      ...cleanupGuards,
      ...listing,
      ...mutation,
    },
    async (args) => formatKicadResult(await callKicadScript("dedupe_tracks", args)),
  );

  server.tool(
    "widen_tracks",
    "Widen the straight track segments of some nets toward targetWidth wherever clearance " +
      "allows. For every other-net pad, track and via near a segment the clearance required for " +
      "that pair is used (net classes from the .kicad_pro, .kicad_dru clearance rules whose " +
      "condition matches the pair, KiCad's own per-item clearance), plus hole and board-edge " +
      "clearance and track keepouts; zones are not obstacles (refill afterwards). Widths are " +
      "rounded down to stepMm. Each segment ends widened (target reached), limited (wider, but " +
      "short of the target; limitedBy names the nearest obstacle) or skipped (alreadyWide, " +
      "blocked, belowMinWidth, locked, arc, nearFinePitch: within skipNearFinePitchMm of a " +
      "fine-pitch pad, costsConnection: reverted by keepIf). keepIf 'noNewUnconnected' " +
      "(default unless dryRun) refills the zones next to the widened segments in memory and " +
      "reverts those that cut a pad off from its pour (e.g. a starved thermal spoke). Returns " +
      "{counts: {widened, limited, skipped}, skippedByReason, byNet, limited[], widened[], " +
      "skipped[], nearFinePitch?, keepIf?: {checked, before, after, kept, reverted, " +
      "newlyUnconnected?}}. toClassWidth (spec 3.1): power-class segments longer than minLen " +
      "go to their net-class width (clearance model, fine-pitch guard, keepIf as above); a " +
      "KiCad DRC then reverts each segment named in a new clearance/short/crossing/edge/hole/" +
      "dangling error or within 1.5 mm of a new open, the reverted ones retry at the next " +
      "retryFactors entry (old + f x (class - old)), and the step is kept only if opens and " +
      "DRC errors did not rise. Replies {underWidth {before, after}, widenedByFactor, " +
      "reverted[] (reasons), drc {before, after, runs}, keepRule}.",
    {
      nets: z
        .array(z.string())
        .optional()
        .describe("Nets to widen (names/globs); required unless toClassWidth"),
      targetWidth: z
        .number()
        .positive()
        .optional()
        .describe("Wanted width in mm; required unless toClassWidth"),
      toClassWidth: z
        .boolean()
        .optional()
        .describe("Widen power-class copper to its net-class width, DRC-checked (spec 3.1)"),
      classes: z
        .array(z.string())
        .optional()
        .describe("toClassWidth: these net classes (default: classes wider than Default)"),
      revertOnDrc: z
        .boolean()
        .optional()
        .describe("toClassWidth: DRC-driven revert and keep rule (default true)"),
      retryFactors: z
        .array(z.number())
        .optional()
        .describe("toClassWidth: fractions of the gap to class width, tried in turn ([1.0, 0.75])"),
      minLen: z
        .number()
        .min(0)
        .optional()
        .describe("toClassWidth: shorter segments are pad neck-downs and stay (default 0.6 mm)"),
      drcRounds: z
        .number()
        .int()
        .min(1)
        .max(6)
        .optional()
        .describe("toClassWidth: DRC runs per factor until nothing is reverted (default 2)"),
      minWidth: z
        .number()
        .positive()
        .optional()
        .describe("Leave a segment unchanged when it cannot reach at least this width (mm)"),
      layers: z.array(z.string()).optional().describe("Only these copper layers"),
      region: region.optional().describe("Only segments with an end inside this window"),
      includeLocked: z.boolean().optional().describe("Also widen locked segments (default false)"),
      stepMm: z.number().positive().optional().describe("Width rounding step (default 0.005)"),
      pathsOnly: z
        .boolean()
        .optional()
        .describe(
          "Widen only segments on a from->to current path (paths / pathsFile / power_paths " +
            "file / inferred, as check_current); others skip as offPath (default false)",
        ),
      paths: z
        .array(
          z.object({
            net: z.string().optional(),
            from: z.union([z.string(), z.array(z.string())]),
            to: z.union([z.string(), z.array(z.string())]),
            amps: z.number().positive().optional(),
          }),
        )
        .optional()
        .describe("pathsOnly: current paths [{net, from, to, amps}] ('REF.PAD' or 'REF')"),
      pathsFile: z.string().optional().describe("pathsOnly: path file to read instead"),
      escapeReachMm: z
        .number()
        .min(0)
        .max(10)
        .optional()
        .describe(
          "Never widen into another net's bare-pin escape corridor reaching this far past a " +
            "fine pad (default 1.0 mm; 0 = off); limitedBy 'escape REF.PAD', escapeLimited",
        ),
      ...cleanupGuards,
      ...listing,
      ...mutation,
    },
    async (args) => formatKicadResult(await callKicadScript("widen_tracks", args)),
  );

  server.tool(
    "repair_slivers",
    "Fix hairline clearance errors a router leaves (MCP_ISSUES #74: e.g. 0.1481 of 0.15 mm " +
      "against a solder-jumper pad). Runs KiCad DRC; for each clearance error with a shortfall " +
      "under maxShortfall naming an unlocked straight track, moves the segment away along the " +
      "separating normal by shortfall + margin (dragging the segments joined to its ends), " +
      "else only its nearer endpoint, else the other, each checked against KiCad's real pad " +
      "polygons and per-pair clearances; else (reroute) rips it and re-routes that connection " +
      "with A*. A second DRC puts back fixes whose sliver remains or that a new error names; " +
      "kept only if DRC errors dropped and real opens did not rise. Returns {counts: {slivers, " +
      "fixed, failed, unfixable}, fixedBy, fixed[], failed[] (reasons), drc {before, after}, " +
      "keepRule}.",
    {
      maxShortfall: z
        .number()
        .positive()
        .optional()
        .describe("Only clearance errors short by less than this (default 0.01 mm)"),
      margin: z
        .number()
        .min(0)
        .optional()
        .describe("Extra distance beyond the shortfall (default 0.005 mm)"),
      reroute: z
        .boolean()
        .optional()
        .describe("Rip and A*-route the segment when no move fits (default true)"),
      maxSeconds: z.number().optional().describe("A* time limit per sliver (default 20 s)"),
      verify: z
        .boolean()
        .optional()
        .describe("Re-run DRC after put-backs before the keep rule (default true)"),
      dryRun: z
        .boolean()
        .optional()
        .describe("Find the slivers and plan the moves (no A*, no second DRC); change nothing"),
      ...listing,
    },
    async (args) => formatKicadResult(await callKicadScript("repair_slivers", args)),
  );

  server.tool(
    "detour_report",
    "Read-only: per net, routed copper length (tracks and arcs on every layer) against the " +
      "minimum spanning tree of its pad centres, worst ratio first, e.g. BT_RTS 72 mm routed " +
      "for 10 mm of pad distance = ratio 7.2. Nets with a copper zone (planes) are skipped " +
      "unless includeZoneNets; nets with no copper are counted as unrouted. Summary-first: " +
      "counts, a ratio histogram and the first limit nets (default 20). Returns {counts: " +
      "{nets, overThreshold, unroutedNets, zoneNetsSkipped}, histogram, nets[]: {net, lengthMm, " +
      "mstMm, ratio, extraMm, pads, vias, unroutedConnections?}}.",
    {
      nets: z.array(z.string()).optional().describe("Only these nets (names/globs)"),
      ratioThreshold: z
        .number()
        .min(1)
        .optional()
        .describe("Ratio counted as a detour in the summary (default 2)"),
      minMstMm: z
        .number()
        .optional()
        .describe("Skip nets whose pads lie closer together than this (default 1 mm)"),
      includeZoneNets: z.boolean().optional().describe("Also nets that own a copper zone"),
      limit: z.number().int().min(0).optional().describe("Nets listed (default 20)"),
      detail: z.enum(["summary", "full"]).optional().describe("full: list every net"),
    },
    async (args) => formatKicadResult(await callKicadScript("detour_report", args)),
  );

  server.tool(
    "fix_duplicate_uuids",
    "Give a fresh UUID to every item that shares its UUID with another (a footprint cloned " +
      "with pcbnew FOOTPRINT(src) keeps the source's UUIDs for itself and all its pads and " +
      "graphics, so DRC messages and uuid lookups name the wrong copy). The first holder " +
      "keeps the UUID. run_drc and project_status warn when a board has shared UUIDs. Returns " +
      "{sharedUuids, reassigned, byKind, items[]: {kind, item, oldUuid, newUuid, keptBy}}.",
    {
      limit: z.number().int().min(0).optional().describe("Items listed (default 10)"),
      dryRun: z.boolean().optional().describe("Report what would change; write nothing"),
    },
    async (args) => formatKicadResult(await callKicadScript("fix_duplicate_uuids", args)),
  );

  server.tool(
    "escape_audit",
    "Read-only, run before (and between) routing passes: for each power/GND pin of a fine-pitch " +
      "part, is there still a way out? Escapes: already connected (a track/via touches it, or " +
      "the pad touches a filled same-net pour on its own layer, thermal spokes included), a straight " +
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
