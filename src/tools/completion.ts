/**
 * Completion finishing (MCP_UPGRADE_SPEC 3.4, 3.5, section 6; MCP_ISSUES #59, #61, #76;
 * MCP_WISHLIST plan_escapes / reserve_escapes, resolve_hotspot): plan_escapes,
 * complete_opens, triage_opens, resolve_boxed_pins, apply_escape_template and resolve_hotspot.
 * Python side: python/commands/completion.py (board, windows, keep rule) and
 * python/commands/escape_planner.py (escape geometry, joint planner).
 *
 * Every copper-changing step is keep-if-better: a checkpoint, the step, one kicad-cli DRC
 * (zones refilled), kept only when the real opens fell and the DRC errors did not rise.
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
    .describe("'summary' (default): counts + the first `limit` windows/jobs; 'items'/'full' more"),
  limit: z.number().int().min(0).optional().describe("Max windows/jobs/escapes listed (default 8)"),
};

const windowParams = {
  budget: z
    .number()
    .min(0)
    .optional()
    .describe("Freerouting seconds per window (autoroute timeout; default 900; 0 skips it)"),
  signalLayers: z
    .array(z.string())
    .optional()
    .describe('Layers the window autoroute and A* polish may use (default ["F.Cu", "B.Cu"])'),
  polishSeconds: z
    .number()
    .positive()
    .optional()
    .describe(
      "maxSeconds of each A* polish call (route_connection keepIf fewerUnconnected; default 30)",
    ),
  fanout: z
    .boolean()
    .optional()
    .describe("Plane fan-out (fanout_to_planes, unlocked) inside the window (default true)"),
  routerSettings: z
    .record(z.string(), z.any())
    .optional()
    .describe("Freerouting settings for the window autoroute (autoroute routerSettings)"),
  otherNetCost: z
    .number()
    .positive()
    .optional()
    .describe(
      "Corridor windows: cost per grid cell of the relaxed A* path inside other-net unlocked copper's clearance (default 20)",
    ),
  maxSeconds: z
    .number()
    .positive()
    .optional()
    .describe("Stop starting new windows/jobs after this many seconds (default 14400)"),
  logFile: z
    .string()
    .optional()
    .describe(
      "Append one JSON line per window/job (before/after, kept, seconds) to this file (relative: next to the board)",
    ),
  stallSeconds: z
    .number()
    .min(0)
    .optional()
    .describe(
      "Stop a window's Freerouting attempt after this many seconds without a better pass (autoroute stallTimeout; default 150; 0 = off; MCP_ISSUES #93)",
    ),
  planeNetsInAutoroute: z
    .boolean()
    .optional()
    .describe(
      "Let the window autoroute route the inner-plane nets too (default false: they are left to fan-out; MCP_ISSUES #94)",
    ),
  budgetPerNet: z
    .number()
    .min(0)
    .optional()
    .describe(
      "Freerouting seconds per window net: a window gets budgetPerNet x nets, at least minWindowBudget, at most budget (default 30; 0: always budget; MCP_ISSUES #81)",
    ),
  minWindowBudget: z
    .number()
    .min(0)
    .optional()
    .describe("Smallest Freerouting time of a window in seconds (default 120)"),
  unlockRadius: z
    .number()
    .min(0)
    .optional()
    .describe(
      "route_connection unlockRadius for the A* polish and the boxed-pin fallback (locked other-net copper this close to the endpoints may be ripped; needs a route_connection that offers it, else ignored). Default: none on a window's first attempt, 1 mm per retry after a revert; given: every polish call; 0 = never",
    ),
  normalize: z
    .boolean()
    .optional()
    .describe(
      "normalize_copper on the window's nets before each keep measure (debris, stubs, duplicates; default true; MCP_ISSUES #131)",
    ),
  windowLogDir: z
    .string()
    .optional()
    .describe(
      "Keep each window's Freerouting log as <windowLogDir>/<window>.freerouting.log (MCP_ISSUES #95)",
    ),
  stopFile: z
    .string()
    .optional()
    .describe("Stop at the next window boundary once this file exists (route_board's job_cancel)"),
  async: z
    .boolean()
    .optional()
    .describe(
      "Run in a background job on a copy of the board: the reply is {jobId}; job_status shows the window being worked on; job_apply writes the finished board",
    ),
};

export function registerCompletionTools(server: McpServer, callKicadScript: CommandFunction) {
  server.tool(
    "plan_escapes",
    "Plan (and commit) escapes for fine-pitch ICs (pad pitch <= maxPitch, e.g. QFP/QFN): per used pin a stub out of the pad end, a 45-degree jog, a via, a leg along the package edge to a via (also tucked under the edge), a stub inward under the body to a via, a link to a nearby same-net pad, or onto the IC's own exposed pad. Signal pins and plane-net pins (a zone of the net under the pin on another layer) are planned in the SAME problem: a ring DP picks one exit per pin with no conflicts, then an exact local search (a small CSP over the competing neighbours within jointMm) serves pins that one-at-a-time planning boxes in, e.g. a signal jogging to a via while the plane pin takes a via beside it. Bare stubs keep a lane free to continue. Everything is checked against other-net pads, the copper (fixedAll: every track/via; else locked only), net-class clearance, hole clearance/hole-to-hole, the board edge, and never puts a via in an SMD pad. With onlyBare only pins without copper of their net are planned. commit writes the stubs and vias locked (lock), dryRun/commit:false only reports. Do not reserve escapes for every pin before Freerouting (spec section 7); use it on bare pins after global routing or inside a completion window. Returns {planned, vias, unplanned, byRef:{REF:{planned, vias, unplanned:['pin:net'], joint?}}, commits:[{pin, net, kind, via}], written?}.",
    {
      refs: z.array(z.string()).optional().describe("ICs to plan (default: every fine-pitch IC)"),
      pins: z
        .array(z.string())
        .optional()
        .describe('Only these pins, e.g. ["U401.50", "U401.51"] (a joint problem of a few pins)'),
      region: rectBox
        .optional()
        .describe("Only ICs with a pad inside this rectangle {x1,y1,x2,y2} (mm)"),
      onlyBare: z
        .boolean()
        .optional()
        .describe("Only pins with no copper of their net on them (default true)"),
      fixedAll: z
        .boolean()
        .optional()
        .describe("Plan around every existing track/via (default true; false: locked copper only)"),
      includePlanePins: z
        .boolean()
        .optional()
        .describe("Plan plane-net pins as escape demands too (default true)"),
      commit: z.boolean().optional().describe("Write the planned stubs and vias (default true)"),
      lock: z.boolean().optional().describe("Lock what is written (default true)"),
      maxPitch: z
        .number()
        .positive()
        .optional()
        .describe("Largest pad pitch counted as fine pitch in mm (default 0.66)"),
      jointMm: z
        .number()
        .min(0)
        .optional()
        .describe("Radius of the joint search around a pin left without an escape (default 1.6)"),
      proveLanes: z
        .boolean()
        .optional()
        .describe(
          "Keep an escape only if its end reaches a free lane (a bare stub: 0.8 mm of free track straight on, 45 or 90 degrees off; a signal via: 0.8 mm past its rim on some layer); others count as unplanned with the blocker (byRef.noLane). Default true",
        ),
      dryRun: z.boolean().optional().describe("Plan only; write nothing"),
      ...listing,
    },
    async (args: any) => formatKicadResult(await callKicadScript("plan_escapes", args)),
  );

  server.tool(
    "audit_escapes",
    "Read-only escape audit for fine-pitch ICs (QFP/QFN/TSSOP, pitch <= maxPitch), meant right after placement or after tier 0 (decaps + plane fan-out), before routing time is spent. Per bare pin (no copper of its net yet; plane pins left out): the free centre-line space on the pin's layer inside the IC pad box + radius (other-net pads/tracks/vias inflated by clearance + width/2) is split into pieces; the pin is 'out' if its piece reaches the region edge or a same-net pad of another part, 'via' if its piece holds a legal via site whose piece on the other outer layer reaches the edge, else 'boxed' with the parts/nets walling it in (blockers). Per package side: cut lines at cuts mm beyond the pad tips; capacity = tracks that fit through the free length per outer layer, demand = the side's bare pins whose net has no pad before the cut; 'short' cuts name what eats the length. Fix boxed pins / short sides by moving the named parts before routing. Returns {boxed, shortSides:['U201:W'], refs:{REF:{pins, audited, out, via, boxed, boxedPins:[{pin, net, blockers, pocketMm2, note}], viaOnly, sides:[{side, bare, cuts:[{d, demand, cap:{F,B}, short?, blockers?}]}]}}}; detail 'summary' (default) keeps only short sides, 'sides' all sides, 'full' adds every pin row.",
    {
      refs: z.array(z.string()).optional().describe("ICs to audit (default: every fine-pitch IC)"),
      region: rectBox
        .optional()
        .describe("Only ICs with a pad inside this rectangle {x1,y1,x2,y2} (mm)"),
      radius: z
        .number()
        .positive()
        .optional()
        .describe("How far past the pad box a pin must get to count as out, mm (default 3)"),
      cuts: z
        .array(z.number())
        .optional()
        .describe(
          "Distances beyond the pad tips for the side capacity cuts, mm (default [0.5, 1, 2, 3])",
        ),
      onlyBare: z
        .boolean()
        .optional()
        .describe(
          "Audit only pins without copper of their net (default true; false: every used pin)",
        ),
      maxPitch: z
        .number()
        .positive()
        .optional()
        .describe("Largest pad pitch counted as fine pitch in mm (default 0.66)"),
      smallParts: z
        .boolean()
        .optional()
        .describe(
          "Also audit the pads of parts with <= 3 pads (ESD diodes, decaps, series resistors) inside the audit region: rows marked neighbour, counted in neighbours (default true). Fine-pitch connectors (a USB-C 0.5 mm row) are audited like ICs",
        ),
      detail: z
        .enum(["summary", "sides", "full"])
        .optional()
        .describe("summary: short sides only; sides: every side and cut; full: plus every pin row"),
    },
    async (args: any) => formatKicadResult(await callKicadScript("audit_escapes", args)),
  );

  server.tool(
    "complete_opens",
    "Escape-first completion windows (spec 3.4; Long-running: use async). Measures the real opens (kicad-cli DRC, zones refilled, cable gaps between board outlines left out), clusters their endpoints (single linkage, clusterMm), and per cluster, one window at a time with a checkpoint: rips every unlocked track/via meeting the cluster box + margin (segments that only cross the box too; Freerouting never rips copper it did not create, #59), suspends power corridors in the box, plans escapes for the bare pins of fine-pitch ICs there (plan_escapes onlyBare/fixedAll, locked during the window), plane fan-out in the box, autoroute on the ripped nets + the box's pad nets (F/B, budget seconds), an A* polish (route_connection keepIf fewerUnconnected while the nets have opens), rebuilds the corridors, then keeps the window only if the real opens fell and DRC errors did not rise, else reverts. Long opens (ends more than clusterMm apart, or A* 'No route found' in an endpoint window) get a corridor window (corridor): a relaxed path along the connection, the unlocked copper of the nets it crosses ripped within corridorMm of it, the stuck net + those nets window-routed, A* polish, keep rule. attempts retries a reverted window; parallel runs a round's windows (x attempts) on board copies in the worker pool and merges the kept ones in sequence, each measured again. Windows are never batched. dryRun lists the windows. Returns {before:{realOpens, drcErrorCount}, after, windows, kept, seconds, log:[{window, kind, openNets|net, before, after, kept, reason, seconds}], openNets} or {jobId} with async.",
    {
      rounds: z
        .number()
        .int()
        .min(1)
        .max(10)
        .optional()
        .describe("Rounds over the remaining opens (default 2)"),
      margin: z
        .number()
        .min(0)
        .optional()
        .describe("Margin around each cluster box in mm (default 3)"),
      clusterMm: z
        .number()
        .positive()
        .optional()
        .describe(
          "Single-linkage distance for open endpoints; longer opens get corridors (default 6)",
        ),
      corridor: z.boolean().optional().describe("Corridor windows for long opens (default true)"),
      corridorMm: z
        .number()
        .positive()
        .optional()
        .describe("Rip buffer around a corridor's path in mm (default 1.25)"),
      attempts: z
        .number()
        .int()
        .min(1)
        .max(8)
        .optional()
        .describe("Tries per window (a reverted window is tried again; default 1)"),
      parallel: z
        .boolean()
        .optional()
        .describe(
          "Run each round's windows on board copies in the worker pool; kept results merge in sequence",
        ),
      workers: z
        .number()
        .int()
        .positive()
        .optional()
        .describe("Pool size with parallel (default: cpu/4)"),
      maxWindows: z
        .number()
        .int()
        .positive()
        .optional()
        .describe("Max windows per round (default 20)"),
      escapes: z
        .boolean()
        .optional()
        .describe("Plan escapes for bare fine-pitch pins in each window (default true)"),
      maxPitch: z
        .number()
        .positive()
        .optional()
        .describe("Largest pad pitch counted as fine pitch in mm (default 0.66)"),
      triage: z
        .enum(["skip", "report", "off"])
        .optional()
        .describe(
          "triage_opens before each round: 'skip' (default) sends only far / rip opens to windows and reports the rest with their fix; 'report' only reports; 'off'",
        ),
      triageRadius: z
        .number()
        .positive()
        .optional()
        .describe("Pad exit radius of the triage in mm (default 1.5)"),
      polishScope: z
        .enum(["open", "all"])
        .optional()
        .describe(
          "A* polish only the window's open nets (default 'open') or every net the window ripped ('all')",
        ),
      stateDir: z
        .string()
        .optional()
        .describe(
          "Save the board after every kept window as <stateDir>/<statePrefix>_wNN.kicad_pcb, listed in <stateDir>/windows.jsonl (MCP_ISSUES #95)",
        ),
      statePrefix: z
        .string()
        .optional()
        .describe("File name prefix of the saved states (default 'complete_opens')"),
      skipWindowsFile: z
        .string()
        .optional()
        .describe(
          "Windows every attempt reverted are appended here; windows already listed are skipped (route_board shares one file between its candidates; MCP_ISSUES #93)",
        ),
      dryRun: z
        .boolean()
        .optional()
        .describe("Measure, triage and list the windows; change nothing"),
      ...windowParams,
      ...listing,
    },
    async (args: any) => formatKicadResult(await callKicadScript("complete_opens", args)),
  );

  server.tool(
    "triage_opens",
    "Read-only triage of every open (KiCad connectivity, no DRC; typically under 1 s per open; speed plan #4). Each open is classified: far (a plain route exists: worth autorouter time), rip (a route once the unlocked copper around the pin is ripped), boxedLocked (locked copper of an earlier tier walls the pin: route_connection unlockRadius / ripupLocked or resolve_boxed_pins), boxedCorridor (a power corridor zone covers the pin's way out: rebuild with escapeReachMm), boxedPads (pads wall the pin in: placement or pin swap), walled (no relaxed path between the ends: placement or an unlocked tier), pinOrder (the connection crosses a sibling net between the same two parts: swap pins or the series parts' order). complete_opens runs it before each round and sends only far / rip opens to its windows. Returns {opens, triaged, counts, routable, fixes:{class: fix}, items:[{net, a, b, lengthMm, class, pin?, crossedNets?, why?}], message}.",
    {
      nets: z
        .array(z.string())
        .optional()
        .describe("Only these nets (default: every net with an open)"),
      radius: z
        .number()
        .positive()
        .optional()
        .describe("Pad exit radius tested in mm (default 1.5)"),
      probeSeconds: z
        .number()
        .positive()
        .optional()
        .describe("Time limit of each open's relaxed path probe (default 1.0)"),
      maxOpens: z
        .number()
        .int()
        .positive()
        .optional()
        .describe("Triage at most this many opens, shortest first (default 60)"),
      signalLayers: z
        .array(z.string())
        .optional()
        .describe("Layers of the relaxed path probe (default: the router's layers)"),
      includePlaneNets: z
        .boolean()
        .optional()
        .describe("Also triage the inner-plane nets (default false)"),
      detail: z
        .enum(["summary", "full"])
        .optional()
        .describe("'summary' (default): the first `limit` items; 'full': every item"),
      limit: z.number().int().min(0).optional().describe("Max items listed (default 20)"),
    },
    async (args: any) => formatKicadResult(await callKicadScript("triage_opens", args)),
  );

  server.tool(
    "resolve_boxed_pins",
    "Joint escapes for boxed pins (spec 3.5; Long-running: use async). For each real open whose end is a pad of an IC with >= minPads pads, tests whether the pad is really boxed in: a route out of it fails within radius but succeeds once the other-net copper in that radius is ignored. Only boxed pads become jobs; other opens go to complete_opens' corridor window (unboxed). Job nets = the open net + the nets of that IC's pins within neighbourMm (ground and locked critical nets left out). Per job, with a checkpoint: rips the unlocked copper in the pad box +/-(radius + 0.4); with sourceBoard copies that board's copper of the job nets lying wholly within radius of the pad (widths, layers, via sizes; mapped through the footprint's placement) and locks it, but only after checking that every source item's net matches the target pad it touches (#76, a different pinout skips the job); without sourceBoard the joint planner (plan_escapes on the pin and its neighbours, signal and plane pins together) plans and locks the escapes; then plane fan-out, a window autoroute on all ripped nets, A* per net, and the keep rule. If the joint plan is not kept, the fallback is route_connection {ripupRadius, rerouteWith: 'freerouting'} (#61) under the keep rule. dryRun lists the jobs and the unboxed opens. Returns {before, after, jobs, corridors, kept, seconds, log:[{job, pad, net, mode, before, after, kept, reason}]} or {jobId}.",
    {
      sourceBoard: z
        .string()
        .optional()
        .describe("A proven layout with the same pinout around the pins (template mode)"),
      radius: z
        .number()
        .positive()
        .optional()
        .describe("Escape radius around the pad in mm (default 2.0)"),
      neighbourMm: z
        .number()
        .min(0)
        .optional()
        .describe("IC pins this close to the pad compete for its exit (default 0.85)"),
      minPads: z
        .number()
        .int()
        .positive()
        .optional()
        .describe("Only pads of parts with at least this many pads (default 12)"),
      maxJobs: z.number().int().positive().optional().describe("Max boxed-pin jobs (default 10)"),
      unboxed: z
        .enum(["corridor", "skip"])
        .optional()
        .describe("What to do with opens that are not boxed pins (default 'corridor')"),
      fallback: z
        .boolean()
        .optional()
        .describe(
          "Without sourceBoard: try route_connection ripupRadius + Freerouting when the joint plan is not kept (default true)",
        ),
      corridor: z.boolean().optional().describe("Allow corridor windows (default true)"),
      corridorMm: z
        .number()
        .positive()
        .optional()
        .describe("Rip buffer around a corridor in mm (default 1.25)"),
      maxPitch: z
        .number()
        .positive()
        .optional()
        .describe("Fine-pitch limit for the joint planner (default 0.66)"),
      dryRun: z.boolean().optional().describe("Measure, test and list the jobs; change nothing"),
      ...windowParams,
      ...listing,
    },
    async (args: any) => formatKicadResult(await callKicadScript("resolve_boxed_pins", args)),
  );

  server.tool(
    "apply_escape_template",
    "Copy a proven escape pattern from another layout (spec 3.5, MCP_WISHLIST): for each pin, rips the unlocked copper in the pad box +/-(radius + 0.4) and copies sourceBoard's copper of the job nets (the pin's net + its IC neighbours within neighbourMm, or `nets`) lying wholly within radius of the pad, with its widths, layers and via sizes, mapped through the footprint's placement, locked. Every source item's net must match the target pad it touches (MCP_ISSUES #76): a pin whose pinout differs is skipped and the mismatches are listed. Cheap: the ripped nets are left unrouted for the caller, unless reroute:true runs the full job (plane fan-out, window autoroute, A*, keep rule). Returns {results:[{pad, nets, ripped, rippedNets, segments, vias} | {pad, skipped, mismatches}]}.",
    {
      ref: z.string().describe("IC reference, e.g. U401"),
      pins: z.array(z.string()).optional().describe('Pad numbers, e.g. ["50"]'),
      pad: z.string().optional().describe("One pad number (instead of pins)"),
      sourceBoard: z.string().describe("The .kicad_pcb holding the proven escapes"),
      radius: z
        .number()
        .positive()
        .optional()
        .describe("Copy radius around the pad in mm (default 2.0)"),
      neighbourMm: z
        .number()
        .min(0)
        .optional()
        .describe("Neighbour pins whose nets come along (default 0.85)"),
      nets: z.array(z.string()).optional().describe("Copy exactly these nets instead"),
      lock: z.boolean().optional().describe("Lock the copied copper (default true)"),
      reroute: z
        .boolean()
        .optional()
        .describe("Also fan out, window-route, A* and apply the keep rule (default false)"),
      budget: windowParams.budget,
      signalLayers: windowParams.signalLayers,
      polishSeconds: windowParams.polishSeconds,
      dryRun: z
        .boolean()
        .optional()
        .describe("Check the template (#76) and count it; change nothing"),
    },
    async (args: any) => formatKicadResult(await callKicadScript("apply_escape_template", args)),
  );

  server.tool(
    "resolve_hotspot",
    "Free a boxed pad (MCP_WISHLIST resolve_hotspot): lists the unlocked other-net copper inside the pad's escape cone (120 degrees along its escape direction, radius), takes a checkpoint, rips those nets' copper within radius, routes the stuck net first (A*), then the ripped nets (A*, plus plane fan-out near the pad), in up to `orders` orders; keeps the best order when the real opens fell without more DRC errors, else reverts. dryRun only lists the cone nets. Returns {pad, net, coneNets, kept, before, after, order, tries:[{order, ripped, stuckRouted, after, kept}]}.",
    {
      ref: z.string().describe("Footprint reference"),
      pad: z.string().describe("Pad number"),
      radius: z.number().positive().optional().describe("Cone radius in mm (default 2.0)"),
      maxNets: z
        .number()
        .int()
        .positive()
        .optional()
        .describe("Most nets ripped (nearest first; default 6)"),
      orders: z.number().int().min(1).max(6).optional().describe("Orders tried (default 3)"),
      polishSeconds: windowParams.polishSeconds,
      signalLayers: windowParams.signalLayers,
      fanout: windowParams.fanout,
      dryRun: z.boolean().optional().describe("List the cone's nets; change nothing"),
    },
    async (args: any) => formatKicadResult(await callKicadScript("resolve_hotspot", args)),
  );
}
