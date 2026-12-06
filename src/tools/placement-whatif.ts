/**
 * What-if placement tools (BC_Player wishlist "Workflow speed" #1-#3, wishlist #17 and
 * the crystal check from "From BC Player v3"): placement_probe, relocate_part, nudge,
 * check_crystal and swap_pins. Python side: python/commands/placement_whatif.py,
 * python/commands/crystal_check.py and python/commands/pin_swap_direct.py. All placement
 * geometry is the one exact model of python/utils/part_geometry.py.
 */

import { McpServer } from "@modelcontextprotocol/sdk/server/mcp.js";
import { z } from "zod";
import { formatKicadResult } from "./tool-response.js";

const summaryParams = {
  limit: z.number().optional().describe("Items per list in the reply (default 10)"),
  detail: z.enum(["summary", "full"]).optional().describe("full: every item of every list"),
};

const side = z.enum(["top", "bottom"]).describe("Flip to this side");

const move = z.object({
  ref: z.string().describe("Reference, e.g. C12"),
  x: z.number().optional().describe("New X in mm (default: current)"),
  y: z.number().optional().describe("New Y in mm (default: current)"),
  dx: z.number().optional().describe("Added to x (or the current X) in mm"),
  dy: z.number().optional().describe("Added to y (or the current Y) in mm"),
  rotation: z.number().optional().describe("Absolute rotation in degrees"),
  dRotation: z.number().optional().describe("Added to the rotation in degrees"),
  side: side.optional(),
  label: z.string().optional().describe("Name of the candidate in the reply"),
});

const rerouteParams = {
  reroute: z
    .enum(["astar", "route_nets"])
    .optional()
    .describe(
      "astar (default): route_connection per missing connection; route_nets: one route_nets call",
    ),
  maxSeconds: z.number().optional().describe("Routing time per connection in s (default 15)"),
  ripRadius: z
    .number()
    .optional()
    .describe(
      "Also rip other nets' unlocked copper within this distance of the pads in mm (default 0.5)",
    ),
  stubMm: z
    .number()
    .optional()
    .describe("Rip the part's own copper up to this distance from each pad in mm (default 3)"),
  ripLocked: z.boolean().optional().describe("Rip locked copper too (default false)"),
  check: z
    .enum(["local", "drc"])
    .optional()
    .describe(
      "local (default): opens from KiCad's connectivity + shorts / clearance / courtyards around the change; drc: full kicad-cli DRC (slow)",
    ),
  copperClearanceMm: z
    .number()
    .optional()
    .describe("Copper clearance in mm (default: the net-class clearance)"),
  margin: z.number().optional().describe("Courtyard gap in mm (default 0)"),
  includeLocked: z.boolean().optional().describe("Allow moving locked parts"),
  dryRun: z.boolean().optional().describe("Try and measure, then restore the board"),
};

export function registerPlacementWhatIfTools(server: McpServer, callKicadScript: Function) {
  server.tool(
    "placement_probe",
    "Read-only what-if for candidate moves, no routing, in seconds (wishlist 'Workflow speed' #1). For each candidate (or all together with combined:true) at its virtual pose: courtyard conflicts (exact polygons, both sides), outside board, keep-outs, copper conflicts of its pads with other-net tracks / vias / pads (the moved part's own stubs are ignored: a move rips them), per-pad escape directions (8 directions free for escapeMm; boxed = none free), local congestion around the part (routing channels demand / capacity) and airwire length before / after. Candidates are ranked (legal first, fewer boxed pads, shorter airwires); best is the index of the winner. Nothing is written.",
    {
      moves: z
        .array(move)
        .min(1)
        .describe("Candidate moves; each is probed alone unless combined:true"),
      combined: z.boolean().optional().describe("Probe all moves together as one candidate"),
      escapeMm: z.number().optional().describe("Escape reach per direction in mm (default 1)"),
      windowMm: z.number().optional().describe("Congestion window around the part (default 2)"),
      margin: z.number().optional().describe("Courtyard gap in mm (default 0)"),
      copperClearanceMm: z
        .number()
        .optional()
        .describe("Copper clearance in mm (default: the net-class clearance)"),
      skipPlaneNets: z
        .boolean()
        .optional()
        .describe("Leave nets that have a zone out of airwires (default true)"),
      ignoreOwnStubs: z
        .boolean()
        .optional()
        .describe("Ignore the moved parts' own stub copper (default true)"),
      stubMm: z.number().optional().describe("Own stub reach from each pad in mm (default 3)"),
      ...summaryParams,
    },
    async (args: any) => formatKicadResult(await callKicadScript("placement_probe", args)),
  );

  server.tool(
    "relocate_part",
    "Move one part to a copper-clear spot where it actually routes (wishlist 'Workflow speed' #2, free_spot.py's free_spots + try_spots). Spots: the part's exact courtyard and pads at each rotation, clear of courtyards, the board edge, keep-outs and other-net copper (net-class clearance), nearest to near first. For the best `top` spots: rip the part's stubs, move it, route its connections through the dispatcher (route_connection, or route_nets), measure opens (KiCad connectivity) and errors (shorts, clearance, courtyards around the change; check:'drc' for a full DRC), undo. A spot whose pads short or crowd other copper is rejected even if it lowers the open count. The best accepted spot is applied only when the board got better (keepIf fewerOpens, default; notWorse); otherwise the board is unchanged. A checkpoint is taken first.",
    {
      ref: z.string().describe("Reference of the part to move"),
      near: z
        .union([z.string(), z.object({ x: z.number(), y: z.number() })])
        .optional()
        .describe("'REF.PAD', a reference or {x,y} to search around (default: the part)"),
      radius: z.number().optional().describe("Search radius in mm (default 3)"),
      step: z.number().optional().describe("Search grid in mm (default 0.1)"),
      rotations: z
        .array(z.number())
        .optional()
        .describe("Rotations to try (default: the four quarter turns)"),
      side: side.optional(),
      top: z.number().optional().describe("Spots to try routing (default 5)"),
      spreadMm: z.number().optional().describe("Minimum distance between tried spots (0.6)"),
      searchSeconds: z.number().optional().describe("Spot search time limit in s (default 20)"),
      routeTrials: z
        .boolean()
        .optional()
        .describe("false with dryRun: only list the copper-clear spots"),
      keepIf: z
        .enum(["fewerOpens", "notWorse"])
        .optional()
        .describe("Keep rule (default fewerOpens); errors may never rise"),
      ...rerouteParams,
      ...summaryParams,
    },
    async (args: any) => formatKicadResult(await callKicadScript("relocate_part", args)),
  );

  server.tool(
    "nudge",
    "Move parts and re-route in one transaction (wishlist 'Workflow speed' #1): move (dx/dy/rotation, or moves), rip the moved parts' stubs and other nets' copper within ripRadius, re-route those nets (route_connection per missing connection, or route_nets), check locally (opens from KiCad's connectivity; shorts, clearance and courtyard errors around the change; check:'drc' for a full DRC) and keep only when opens and errors did not rise (keepIf notWorse, default; fewerOpens; always). Shorts count as errors. Otherwise the board is restored exactly; a checkpoint is taken first. Reply: kept, before / after {opens, shorts, clearance, courtyard, errors}, ripped / added items and the routing log.",
    {
      refs: z.array(z.string()).optional().describe("Parts to move by dx / dy / rotation"),
      ref: z.string().optional().describe("One part (instead of refs)"),
      dx: z.number().optional().describe("Move in X in mm"),
      dy: z.number().optional().describe("Move in Y in mm"),
      rotation: z.number().optional().describe("Absolute rotation in degrees"),
      dRotation: z.number().optional().describe("Turn by this many degrees"),
      side: side.optional(),
      moves: z.array(move).optional().describe("Per-part moves instead of refs + dx / dy"),
      keepIf: z
        .enum(["notWorse", "fewerOpens", "always"])
        .optional()
        .describe("Keep rule (default notWorse)"),
      ...rerouteParams,
    },
    async (args: any) => formatKicadResult(await callKicadScript("nudge", args)),
  );

  server.tool(
    "check_crystal",
    "Read-only crystal placement check (BC_Player v3: the TUSB9261 crystal had XI routed 22 mm with two vias until it was turned 180). Per crystal (Y*/X* parts, Crystal/Resonator/Oscillator footprints, or a frequency value): its IC, per XI/XO net the IC pin and crystal pad, straight and routed length and vias, whether the pin order is the reverse of the pad order (the straight links cross), every quarter turn of the crystal scored (crossed, link length) with suggestedRotation, load caps and their distance to their pad, and the ground pad's distance to the IC ground. problems lists what is over maxLengthMm / maxLoadCapMm, vias on XI/XO and crossed links.",
    {
      refs: z.array(z.string()).optional().describe("Crystals to check (default: all found)"),
      ic: z.string().optional().describe("The IC the crystal serves (default: found)"),
      maxLengthMm: z.number().optional().describe("Routed XI/XO length limit (default 10)"),
      maxLoadCapMm: z.number().optional().describe("Load cap to pad limit in mm (default 3)"),
      ...summaryParams,
    },
    async (args: any) => formatKicadResult(await callKicadScript("check_crystal", args)),
  );

  server.tool(
    "swap_pins",
    "Swap the nets of two pins of one part, checked (wishlist 'Workflow speed' #3; the one-pair form of plan_pin_swaps). The check: each pin's function (need {pin: function}, else the alternate selected on the placed symbol, else an alternate the net is named after) must be offered by the other pin (its name and the symbol pin's alternate entries from lib_symbols, or table {pin: [functions]}); match 'peripheral' (default: TIM2_CH1 ~ TIM2_CH3) or 'exact'. Nothing to check: refused unless force:true. Then the two pads trade nets on the board and (writeBack 'schematic', default) the labels on the two pins trade names in the schematic (as plan_pin_swaps), verified through kicad-cli's netlist (verify, default true). Copper on the pads belongs to the old nets: reported as invalidRoutes, removed with ripStubs:true. Pins are pin numbers or pin names.",
    {
      ref: z.string().describe("Reference of the part, e.g. U201"),
      a: z.string().describe("First pin: number or name"),
      b: z.string().describe("Second pin: number or name"),
      match: z
        .enum(["peripheral", "exact"])
        .optional()
        .describe("How functions match (default peripheral)"),
      need: z
        .record(z.string(), z.string())
        .optional()
        .describe("Function each pin's net needs: {pin or pin name: function}"),
      table: z
        .record(z.string(), z.array(z.string()))
        .optional()
        .describe("Functions each pin offers, overriding the symbol: {pin: [functions]}"),
      force: z.boolean().optional().describe("Swap even when nothing can be checked"),
      writeBack: z
        .enum(["schematic", "none"])
        .optional()
        .describe("schematic (default): also swap the labels in the schematic; none: board only"),
      schematicPath: z
        .string()
        .optional()
        .describe("Root schematic (default: the board's project schematic)"),
      verify: z
        .boolean()
        .optional()
        .describe("Check the schematic result with kicad-cli's netlist (default true)"),
      ripStubs: z
        .boolean()
        .optional()
        .describe("Remove the old nets' copper touching the two pads"),
      dryRun: z.boolean().optional().describe("Check and report only"),
    },
    async (args: any) => formatKicadResult(await callKicadScript("swap_pins", args)),
  );
}
