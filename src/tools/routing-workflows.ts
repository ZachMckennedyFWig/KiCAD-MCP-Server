/**
 * Routing workflow tools (MCP_ISSUES R1, R3, R5): plane fan-out, a grid A*
 * single-connection router, bus routing on top of it, a length report and
 * serpentine length tuning. Python side: python/commands/fanout.py,
 * python/commands/astar_router.py and python/commands/length_tuning.py.
 */

import { McpServer } from "@modelcontextprotocol/sdk/server/mcp.js";
import { z } from "zod";
import { rectBox } from "./rect-schema.js";
import { formatKicadResult } from "./tool-response.js";

const endpoint = z
  .object({
    ref: z.string().optional().describe("Footprint reference, e.g. U7"),
    pad: z.string().optional().describe("Pad number/name on that footprint, e.g. 44"),
    x: z.number().optional().describe("X in mm (board coordinates)"),
    y: z.number().optional().describe("Y in mm (board coordinates)"),
    layer: z.string().optional().describe("Copper layer for an {x,y} endpoint, e.g. F.Cu"),
  })
  .describe("Either {ref, pad} or {x, y, layer?} (mm)");

const region = z
  .object({
    // x0/y0 with x1/y1, or x1/y1 with x2/y2: either rectangle spelling (#34)
    x0: z.number().optional(),
    y0: z.number().optional(),
    x1: z.number().optional(),
    y1: z.number().optional(),
    x2: z.number().optional(),
    y2: z.number().optional(),
    polygon: z
      .array(z.object({ x: z.number(), y: z.number() }))
      .optional()
      .describe("Polygon vertices in mm (instead of a rectangle)"),
    layers: z
      .array(z.string())
      .optional()
      .describe("Copper layers the region applies to (default: all)"),
  })
  .describe("Rectangle {x1,y1,x2,y2} or {polygon:[{x,y},...]} in mm");

const viaSpec = z
  .object({
    size: z.number().optional().describe("Via diameter in mm"),
    drill: z.number().optional().describe("Via drill in mm"),
  })
  .optional()
  .describe("Via size/drill in mm (default: the net's net-class via)");

const routeParams = {
  width: z.number().optional().describe("Track width in mm (default: the net class width)"),
  via: viaSpec,
  clearance: z
    .number()
    .optional()
    .describe(
      "Clearance to other-net copper in mm (default: the larger of the two nets' net-class clearances; .kicad_dru custom rules are not applied, run DRC after)",
    ),
  layersAllowed: z
    .array(z.string())
    .optional()
    .describe("Copper layers the route may use (default: the two outer layers)"),
  avoidRegions: z
    .array(region)
    .optional()
    .describe("Regions the route must not enter (tracks and vias)"),
  preferLayer: z.string().optional().describe("Layer to prefer; others cost otherLayerCost x"),
  otherLayerCost: z
    .number()
    .optional()
    .describe("Length multiplier on non-preferred layers (default 1.5)"),
  viaCost: z
    .number()
    .optional()
    .describe("Cost of a via as an equivalent track length in mm (default 2)"),
  gridStep: z
    .number()
    .optional()
    .describe("Routing grid in mm (default 0.1; refined to half automatically if no path)"),
  refine: z
    .boolean()
    .optional()
    .describe("Retry at half the grid step before searching the whole board (default true)"),
  searchMargin: z
    .number()
    .optional()
    .describe("Search window margin around the two ends in mm before the whole board (default 8)"),
  locked: z
    .boolean()
    .optional()
    .describe("Lock the written tracks/vias so autorouters keep them (default false)"),
  dryRun: z.boolean().optional().describe("Plan and check only; write nothing"),
};

const allowViaInPad = z
  .boolean()
  .optional()
  .describe(
    "Allow a via whose annulus overlaps an SMD pad of the net (via-in-pad; default false: a layer change at a pad fans out to just outside the pad first)",
  );

const keepIf = z
  .enum(["fewerUnconnected", "shorter"])
  .optional()
  .describe(
    "Transactional write: measure the affected nets (unconnected connections, total routed track length) before and after, and revert unless better. 'fewerUnconnected': fewer unconnected connections (on a tie, shorter). 'shorter': shorter total length without more unconnected connections (for re-routing existing copper). The reply's keepIf {before, after, kept} says what happened; a revert answers success:false with the board unchanged. With dryRun: keepIf.wouldKeep",
  );

const routeConnectionExtras = {
  maxSeconds: z
    .number()
    .positive()
    .optional()
    .describe(
      "Hard time limit in seconds for the whole call, checked inside the search (default 60, max 1500); on the limit the reply carries diagnostics",
    ),
  boardFallback: z
    .boolean()
    .optional()
    .describe(
      "Search the whole board when the local window has no path (default: true unless searchMargin is given)",
    ),
  prefer: z
    .string()
    .optional()
    .describe(
      "Which missing connection when from/to are omitted: 'easiest' (closest pair, default), 'hardest' (most crowded pad first) or a pad 'REF.PAD'",
    ),
  ripupRadius: z
    .number()
    .optional()
    .describe(
      "If no path is found, rip up unlocked other-net tracks/vias within this many mm of the ends, route, then re-route the ripped nets (reported per net); everything is restored if the route still fails",
    ),
  ripupProtect: z
    .array(z.string())
    .optional()
    .describe("Net name prefixes never ripped up (e.g. ['SATA_', 'USB_'])"),
  rerouteWith: z
    .enum(["astar", "freerouting"])
    .optional()
    .describe(
      "With ripupRadius: who re-routes the ripped nets. 'astar' (default): this router, one connection at a time. 'freerouting': one transaction judged by the keep rule (KiCad DRC, real opens): checkpoint, rip (power corridors in the window suspended), route the stuck net with A*, re-drop the ripped plane nets' fan-out vias (fanout_to_planes), autoroute the other ripped nets, rebuild corridors, measure, keep only if real opens dropped without new DRC errors, else revert to the checkpoint. Reply keep:{kept|wouldKeep, before, after, reason}. Long: allow rerouteSeconds plus two DRC runs",
    ),
  rerouteSeconds: z
    .number()
    .positive()
    .optional()
    .describe("rerouteWith 'freerouting': Freerouting time budget in seconds (default 300)"),
  multiRes: z
    .union([z.boolean(), z.literal("auto")])
    .optional()
    .describe(
      "Multi-resolution search: fine patches (gridStep) around the ends joined by a coarse grid, so a fine gridStep over a long span or the whole board stays bounded. 'auto' (default): when the single fine grid would exceed 4M cells; true: always; false: never",
    ),
  channelEscapes: z
    .boolean()
    .optional()
    .describe(
      "When the grid finds no exit from an end pad, try off-grid escape stubs snapped to the exact centreline of a DRC-legal channel narrower than the grid (default true)",
    ),
  neckDown: z
    .union([
      z.object({
        width: z.number().describe("Narrow track width in mm near the end pads"),
        withinMm: z
          .number()
          .optional()
          .describe("Distance from the end pads where the narrow width applies (default 1)"),
        clearance: z.number().optional().describe("Clearance in mm inside the neck-down zone"),
        mode: z
          .enum(["auto", "always"])
          .optional()
          .describe("'auto' (default): only when the full width finds no path; 'always'"),
      }),
      z.literal(false),
    ])
    .optional()
    .describe(
      "Neck down near the end pads (fine-pitch pins). Default: the project's neckDown setting for the net class (<project>.kicad_mcp.json); false disables",
    ),
  maxLengthFactor: z
    .number()
    .positive()
    .optional()
    .describe(
      "Refuse a route longer than this x the straight-line distance (default: none; net tags keepShort = 2, switching = 1.5; without a limit absurd detours only produce a warning)",
    ),
  avoidPinEscapes: z
    .boolean()
    .optional()
    .describe(
      "Make the escape corridor in front of every unrouted pad of multi-pin footprints expensive, so routes do not wall in neighbouring pins (default true)",
    ),
  islandCheck: z
    .boolean()
    .optional()
    .describe("Warn when the route cuts another net's filled pour into islands (default true)"),
  allowViaInPad,
  keepIf,
  relaxed: z
    .boolean()
    .optional()
    .describe(
      "Relaxed path (never written): other nets' unlocked tracks/vias are a high cost instead of an obstacle (pads, locked copper, holes, keepouts and the edge stay hard). The reply adds path and relaxed:{crossedNets:{net:[uuid]}, crossedItems}: the copper to rip for a corridor window",
    ),
  otherNetCost: z
    .number()
    .positive()
    .optional()
    .describe(
      "relaxed: extra cost per grid step inside another net's clearance zone, x the step (default 20)",
    ),
  detail: z
    .enum(["summary", "full"])
    .optional()
    .describe("'full' adds path, per-attempt stats and options to the reply"),
};

export function registerRoutingWorkflowTools(server: McpServer, callKicadScript: Function) {
  server.tool(
    "fanout_to_planes",
    "Plane fan-out (R1): for every SMD pad on the given plane nets (e.g. GND, +3V3) that has no same-net via within servedRadius, place a short stub on the pad's own layer (F.Cu or B.Cu) and a via toward free space, so autorouters and zone fills connect it to the inner plane. Exposed (centre) pads get a via grid instead; fine-pitch pins are skipped. Every site is checked against all other-net copper (with the project's net-class clearances), same-net drills, the board edge, rule areas that forbid vias/tracks, optional courtyards, and the vias placed earlier in the run. regionPolicy 'zone' (default) only places a via where it lands in a same-net zone on another layer. All units mm. Returns {placed:{vias,stubs,pads}, skipped:{alreadyServed,finePitch,notInPlaneRegion,noRoom,notSmd,excluded}, noRoom:[\"REF.PAD (NET)\"], items:[{pad,net,kind:'stub'|'exposedPadGrid',via:{x,y},stub?:{from,to,width,layer}}]}. Nothing is written with dryRun; the board is unchanged on failure.",
    {
      nets: z.array(z.string()).describe('Plane nets to fan out, e.g. ["GND", "+3V3"]'),
      via: viaSpec,
      maxStub: z
        .number()
        .optional()
        .describe("Largest gap from the pad edge to the via centre in mm (default 1.6)"),
      servedRadius: z
        .number()
        .optional()
        .describe(
          "A same-net via this close to the pad centre (mm) already serves it (default 1.0)",
        ),
      skipFinePitch: z
        .union([z.boolean(), z.number()])
        .optional()
        .describe(
          "Skip pins whose nearest pad on the same footprint is closer than this pitch in mm (true = 0.65, false = never skip; default true)",
        ),
      exposedPadGrid: z
        .union([z.boolean(), z.object({ pitch: z.number().optional() })])
        .optional()
        .describe("Via grid in exposed pads: true (pitch 1.2 mm), {pitch}, or false"),
      regionPolicy: z
        .enum(["zone", "any"])
        .optional()
        .describe(
          "'zone' (default): only where the via lands in a same-net zone on another layer; 'any': anywhere",
        ),
      avoidCourtyards: z
        .union([z.boolean(), z.array(z.string())])
        .optional()
        .describe(
          "Keep vias out of other footprints' courtyards: true (all) or a list of references (default false)",
        ),
      largePadVias: z
        .number()
        .optional()
        .describe("Vias per large pad (area >= 2.5 mm^2, default 2)"),
      stubWidth: z.number().optional().describe("Stub width in mm (default: net class, <= pad)"),
      refs: z.array(z.string()).optional().describe("Only these footprints"),
      exclude: z
        .object({
          refs: z.array(z.string()).optional().describe("Footprints to leave alone"),
          regions: z
            .array(z.union([rectBox, z.array(z.array(z.number()).length(2)).min(3)]))
            .optional()
            .describe(
              "Boxes {x1,y1,x2,y2} or polygons [[x,y],...] (mm): no pad fanned out, no via placed inside",
            ),
        })
        .optional()
        .describe(
          "Exclusions for re-runs, e.g. an antenna area. Rule areas that forbid vias (also those inside footprints) are always avoided",
        ),
      locked: z.boolean().optional().describe("Lock the new stubs/vias (default true)"),
      limit: z.number().optional().describe("Max items listed in the response (default 100)"),
      dryRun: z.boolean().optional().describe("Report what would be placed; write nothing"),
    },
    async (args: any) => formatKicadResult(await callKicadScript("fanout_to_planes", args)),
  );

  server.tool(
    "route_connection",
    "Route one connection of a net with a grid A* router (R3): 45-degree moves on the allowed copper layers, layer changes through vias, obstacles = other-net pads/tracks/vias inflated by clearance + half width, rule areas that forbid tracks/vias, the board edge, and avoidRegions. Same-net copper is free, so the route may start/end anywhere on the copper already connected to each end. Tracks keep the board's min_hole_clearance (.kicad_pro rules, raised by unconditional .kicad_dru hole_clearance rules) from other nets' via and plated-pad drills; new vias keep min_hole_to_hole from every drill, and no via goes into an SMD pad of the net (allowViaInPad). from/to are {ref,pad} or {x,y,layer}; from alone routes to the nearest copper of the net that is not already connected to it (a pad, track, via or filled zone; reply to = what was reached, nearest:true); to:{plane:'In1.Cu'} routes from the pad to the nearest spot where a via lands inside the net's zone on that layer and places the via (alreadyConnected only when KiCad's connectivity on freshly refilled zones of the net joins the pad to that layer's zone copper). Omit from/to to route a missing connection of the net (prefer: 'easiest' = closest pair (default), 'hardest' = the most crowded pad, or 'U7.44'); pairs whose pads lie in different board outlines of a panel (cable nets) are never picked and come back as crossesBoards (open by design). Width, clearance and via size come from the net's class, resolved as KiCad does (regex or wildcard netclass_patterns, e.g. \\+3V3). Layer names may be canonical (In1.Cu) or the board's own (In1.Cu.GND). Hard time limit maxSeconds (default 60); searchMargin is a hard bound when given. Unrouted pads' escape corridors are avoided (avoidPinEscapes). A neck-down width near the pads comes from neckDown or the project's neckDown setting for the net class. The path is re-checked with exact geometry before writing; maxLengthFactor and the net tags keepShort / switching (project netTags) refuse absurd detours. ripupRadius rips up unlocked other-net copper near a boxed-in end, routes, then re-routes the ripped nets. rerouteWith:'freerouting' hands the ripped nets to Freerouting and keeps the result only if the keep rule says better. Copper as written is re-checked with the .kicad_dru clearance rules and reverted if it fails (drcCheck). Off-grid escape channels and a multi-resolution grid (multiRes) handle exits narrower than the grid and fine gridSteps over long spans. relaxed:true returns a path where other-net copper was only a cost, with the nets/items it crosses (for corridor windows; never written). keepIf makes the write transactional (kept only if the affected nets got better). Units mm. Default reply: {success, net, from, to, lengthMm, segments, vias, layersUsed, written, warnings?, neckDown?, planeVia?, ripup?, keepIf?, nearest?, crossesBoards?, audit?} (audit: power copper of the net below class width and vias in pads, when there are any); on failure {errorDetails, diagnostics:{closest, blockers:{byNet, byRef, nearStart, nearGoal}, timedOut?}}; detail:'full' adds path, stats and options. Nothing is written with dryRun; the board is unchanged on failure.",
    {
      net: z.string().describe("Net name"),
      from: endpoint
        .optional()
        .describe(
          "Start {ref, pad} or {x, y, layer?} (mm). Alone (no to): route to the nearest copper of the net not already connected to it",
        ),
      to: endpoint
        .extend({
          plane: z
            .string()
            .optional()
            .describe(
              "Route to the net's plane on this layer instead: the path ends in a via inside the net's zone there",
            ),
        })
        .optional()
        .describe("Either {ref, pad}, {x, y, layer?} (mm) or {plane: layer}"),
      ...routeParams,
      ...routeConnectionExtras,
      audit: z
        .boolean()
        .optional()
        .describe(
          "Always add the post-route audit of the routed nets (underWidth, viaInPad, trackPerLayer); default: only when something is notable",
        ),
    },
    async (args: any) => formatKicadResult(await callKicadScript("route_connection", args)),
  );

  server.tool(
    "route_bus",
    "Route several connections as a bus (e.g. an I2S/MCLK bundle). mode 'parallel' (default) routes a true parallel bundle: one guide corridor wide enough for every member is found with the A* router (on `layer`; layer changes only with allowVias and pitch >= via + clearance), each member's trunk is the guide offset by its lane x pitch with miter joins (octilinear, spacing = pitch measured perpendicular; outer traces are longer on bends), members are ordered across the bundle by their start pads (or `order`), and short A* fan-in/fan-out legs join the pads to the trunk ends. Everything is re-checked with exact clearance before an all-or-nothing write. If no corridor/legs/clearance work it falls back to mode 'sequential' and says why (modeUsed, fallbackReason). mode 'sequential' routes the connections one after another, later ones treating earlier ones as obstacles with mutual clearance pitch - width (no parallel geometry). mode 'corridor' (matrix/display buses): every net gets a lane inside the corridor band, each pin drops onto its lane with a stub on stubLayer (+ a via when the trunk layer differs), and the trunk runs along the lane on layer; checked exactly and written all-or-nothing. Typical time: 1-5 s for 3-4 nets over 40 mm on a dense 4-layer board. Units mm. Returns {modeUsed, fallbackReason?, results:[per member: net, from, to, offsetMm, lengthMm, trunkLengthMm, legLengthsMm, segments, vias], lengths, lengthSpreadMm, segments, vias, order, pitch, layer, guide, parallelism:[{nets, trunkAtPitch, routeAtPitch}], notes, written}.",
    {
      connections: z
        .array(
          z.object({
            net: z.string(),
            from: endpoint.optional(),
            to: endpoint.optional(),
            width: z.number().optional(),
            pins: z
              .array(endpoint)
              .optional()
              .describe(
                "Corridor mode: pins ({ref, pad}) of this net to tie into its lane (default: every pad of the net along the corridor)",
              ),
          }),
        )
        .describe(
          "Bus members (sequential mode: routing order). Omit from/to to route each net's closest missing connection",
        ),
      pitch: z
        .number()
        .optional()
        .describe(
          "Centre-to-centre spacing between bus members in mm (parallel default: width + clearance rounded up to 0.05; raised to that minimum if smaller)",
        ),
      mode: z
        .enum(["parallel", "sequential", "corridor"])
        .optional()
        .describe(
          "'parallel' (default): side-by-side bundle; 'sequential': one after another; 'corridor' (default when corridor is given): lanes inside a corridor band, a stub (+ via) per pin",
        ),
      corridor: region
        .optional()
        .describe(
          "Corridor mode: the band the bus runs in (rectangle or polygon, mm). Lanes run along its long axis, pitch apart, centred",
        ),
      stubLayer: z
        .string()
        .optional()
        .describe(
          "Corridor mode: layer of the pin-to-lane stubs (default: layer); a via joins stub and trunk when it differs",
        ),
      order: z
        .array(z.string())
        .optional()
        .describe(
          "Parallel: nets from left to right looking from the 'from' end along the bundle (default: by start pad position)",
        ),
      layer: z
        .string()
        .optional()
        .describe(
          "Parallel: layer of the bundle trunk (default: preferLayer or the first allowed layer)",
        ),
      allowVias: z
        .boolean()
        .optional()
        .describe(
          "Parallel: let the trunk change layers (needs pitch >= via size + clearance) and the legs use vias (default false)",
        ),
      breakoutRadius: z
        .number()
        .optional()
        .describe(
          "Parallel: fixed distance in mm from each end's pad centroid where the trunk may start/end (default: adaptive)",
        ),
      legRoom: z
        .number()
        .optional()
        .describe(
          "Parallel: extra room in mm kept between the pads and the trunk ends for the fan-in legs (default 0.8, + via size with allowVias)",
        ),
      timeBudget: z
        .number()
        .optional()
        .describe("Parallel: seconds to spend before falling back to sequential (default 60)"),
      ...routeParams,
    },
    async (args: any) => formatKicadResult(await callKicadScript("route_bus", args)),
  );

  server.tool(
    "length_match",
    "Report the routed length of nets and differential pairs against a target (R5). Length = sum of the net's track/arc lengths (vias and pad internals excluded). target defaults to the longest net in the set. Report only (read-only tool): use tune_length to add serpentine meanders. Units mm. Returns {targetMm, toleranceMm, allWithinTolerance, nets:[{net,lengthMm,deltaMm,withinTolerance,addMm,segments,vias,routed}], pairs:[{positive,negative,skewMm,withinTolerance,shorter}]}.",
    {
      nets: z.array(z.string()).optional().describe("Nets to compare"),
      pairs: z
        .array(z.array(z.string()))
        .optional()
        .describe("Differential pairs as [positiveNet, negativeNet]"),
      target: z.number().optional().describe("Target length in mm (default: longest)"),
      tolerance: z.number().optional().describe("Allowed deviation in mm (default 0.5)"),
      pairTolerance: z.number().optional().describe("Allowed pair skew in mm (default: tolerance)"),
    },
    async (args: any) => formatKicadResult(await callKicadScript("length_match", args)),
  );

  server.tool(
    "tune_length",
    "Serpentine (meander) length tuning: replace part of straight track segments of a net with a meander that adds exactly the missing length (KiCad-style 45-degree chamfered corners by default). Target: targetLength (mm), or matchTo (a net, or a list of nets = their longest), or nets:[...] alone (tune all up to the longest). pairs:[[P,N]] tunes each pair's shorter member up to its partner with small, tight bumps. Segments are used longest first (or the given segments uuids / region); the missing length is spread over several segments if one is not enough, and the amplitude shrinks next to obstacles. Every meander is checked against other-net copper, pads, holes, keepouts, the board edge and the net's own copper (project net-class clearances) on both sides and at smaller amplitudes; segments that do not fit are skipped with a reason. Only adds length (a net longer than the target is reported, not shortened). All meanders are written in one transaction or none. Zone fills are not obstacles: refill zones and run DRC after. Units mm. Returns {allWithinTolerance, nets:[{net,targetMm,beforeMm,plannedMm,afterMm?,addedMm,remainingMm,status:'tuned'|'partial'|'notTuned'|'withinTolerance'|'tooLong',meanders,segments:[{uuid,layer,segmentLengthMm,meanders,addedMm,amplitudeMm,side}],skipped:[{uuid,reason}]}], segmentsReplaced, meanders, written}. Nothing is written with dryRun.",
    {
      net: z.string().optional().describe("Net to tune"),
      nets: z
        .array(z.string())
        .optional()
        .describe("Several nets to tune to the same target (default target: the longest of them)"),
      targetLength: z.number().optional().describe("Target routed length in mm"),
      matchTo: z
        .union([z.string(), z.array(z.string())])
        .optional()
        .describe("Match the length of this net, or of the longest of these nets"),
      pairs: z
        .array(z.array(z.string()))
        .optional()
        .describe("Differential pairs [positiveNet, negativeNet]: the shorter member is tuned"),
      tolerance: z
        .number()
        .optional()
        .describe("Nets this close to the target (mm) are left alone (default 0.1)"),
      pairTolerance: z.number().optional().describe("Allowed pair skew in mm (default: tolerance)"),
      amplitude: z
        .number()
        .optional()
        .describe(
          "Largest meander height from the track centre line in mm (default 1.0; pairs max(2 x width, 0.3))",
        ),
      spacing: z
        .number()
        .optional()
        .describe(
          "Meander pitch (centre-to-centre of adjacent legs) in mm (default max(3 x width, width + clearance); pairs max(2 x width, width + clearance))",
        ),
      style: z
        .enum(["trombone", "accordion", "rounded"])
        .optional()
        .describe(
          "trombone: single-sided bumps (default); accordion: alternating sides, more length per mm; rounded: trombone with arc corners",
        ),
      corner: z
        .enum(["chamfer", "round", "square"])
        .optional()
        .describe("Corner shape: 45-degree chamfer (default), tangent arc, or square"),
      segments: z
        .array(z.string())
        .optional()
        .describe("Only these track segments (KiCad UUIDs, e.g. from query_traces), in this order"),
      region: region
        .optional()
        .describe("Only place meanders whose base lies inside this rectangle/polygon (mm)"),
      layers: z.array(z.string()).optional().describe("Only tune segments on these copper layers"),
      clearance: z
        .number()
        .optional()
        .describe(
          "Clearance to other-net copper in mm (default: the net-class clearances; .kicad_dru custom rules are not applied, run DRC after)",
        ),
      allowLocked: z
        .boolean()
        .optional()
        .describe("Also tune locked segments (default false: they are skipped)"),
      locked: z.boolean().optional().describe("Lock the new meander pieces (default false)"),
      dryRun: z.boolean().optional().describe("Plan and check only; write nothing"),
    },
    async (args: any) => formatKicadResult(await callKicadScript("tune_length", args)),
  );

  server.tool(
    "route_nets",
    "Route a set of nets together with negotiated congestion (PathFinder rip-up and reroute on the A* grid of route_connection): every net is routed as a tree over its unconnected copper clusters (one tree per board outline for a cable net of a panel: the gap between boards is reported as crossesBoards, not routed); existing copper is a hard obstacle, the other nets' new routes are soft (a present-congestion cost that grows each iteration plus a history cost on cells that keep colliding), and every iteration reroutes every net so later nets push earlier ones. Stops when no routes collide, after `patience` iterations without improvement, after `iterations`, or at maxSeconds. The best iteration is re-checked with the exact clearance check against the board and written (nets that still collide or fail are reported, not written). Every requested net is reported with a status: routed / partial / rejected / failed (with reason), alreadyConnected, or nothingToRoute (reason: a single pad, no pads, or connected only through locked copper). includeLocked rips the requested nets' locked tracks/vias and re-routes them in the same call (a net that does not end up completely routed gets its old copper back). first routes the listed nets before the rest, with priority. keepIf makes the whole write transactional. async:true runs the search as a Python job (job_status, then job_apply writes the result; includeLocked rips at job_apply). Units mm. Returns {statusCounts:{routed,partial,rejected,failed,alreadyConnected,nothingToRoute}, netsByStatus:{status:[nets]}, bestIteration, stopReason, iterations:[{iteration, cleanNets, connectionsFound, connectionsMissing, collisions, lengthMm}], nets:[{net, status, connections, found, lengthMm, vias, reason?, lockedRestored?}], lockedRipped?, keepIf?, routingOrder?, crossesBoards?, audit:{underWidth, viaInPad, trackPerLayer, realOpens, crossesBoards, byNet}, written}.",
    {
      nets: z.array(z.string()).describe("Nets to route together (their missing connections)"),
      first: z
        .array(z.string())
        .optional()
        .describe(
          "Order hint: these nets (a subset of nets, in this order) are routed before the rest in every iteration; their new routes cost the other nets 4x the congestion, and once one is complete without collisions it is not ripped up again (later nets go around it)",
        ),
      includeLocked: z
        .boolean()
        .optional()
        .describe(
          "Rip the locked tracks/vias of the requested nets and route those nets again in this call (default false: a net connected through locked copper is reported as nothingToRoute). A net that does not end up completely routed gets its locked copper back",
        ),
      ripLocked: z.boolean().optional().describe("Alias of includeLocked"),
      keepIf,
      allowViaInPad,
      iterations: z
        .number()
        .int()
        .optional()
        .describe("Most negotiation iterations (default 8, max 50)"),
      patience: z
        .number()
        .int()
        .optional()
        .describe("Stop after this many iterations without a better result (default 4)"),
      maxSeconds: z
        .number()
        .positive()
        .optional()
        .describe("Hard time limit for the search in seconds (default 120, max 1500)"),
      async: z
        .boolean()
        .optional()
        .describe(
          "Run the search as a background job: the reply is {jobId}; poll job_status, then call job_apply to write the best result",
        ),
      width: routeParams.width,
      via: routeParams.via,
      clearance: routeParams.clearance,
      layersAllowed: routeParams.layersAllowed,
      avoidRegions: routeParams.avoidRegions,
      preferLayer: routeParams.preferLayer,
      otherLayerCost: routeParams.otherLayerCost,
      viaCost: routeParams.viaCost,
      gridStep: routeParams.gridStep,
      searchMargin: z
        .number()
        .optional()
        .describe("Search window margin around each net's copper in mm (default 8)"),
      locked: routeParams.locked,
      dryRun: routeParams.dryRun,
      limit: z.number().optional().describe("Max nets/iterations listed (default 10)"),
      detail: z.enum(["summary", "full"]).optional().describe("'full' lists every net"),
    },
    async (args: any) => formatKicadResult(await callKicadScript("route_nets", args)),
  );

  server.tool(
    "route_audit",
    "Read-only post-route quality audit of the board in memory (unsaved edits included), the numbers a routing step should be judged by besides DRC: underWidth (copper of power net classes, by default every class wider than Default, narrower than its class width; per net mm and segments; segments shorter than minLen count as pad neck-downs), viaInPad (vias inside SMD pads), trackPerLayer / trackMm / vias, and realOpens (KiCad DRC with refilled zones on a saved copy of the board: unconnected items minus those between two board outlines of a panel, crossesBoards) with drcErrors by type. Net classes are resolved as KiCad does (regex or wildcard patterns). drc:false skips kicad-cli. Returns {underWidth:{mm, segments, nets, byNet}, viaInPad:{count, drillInside, first}, trackPerLayer, trackMm, vias, realOpens:{unconnected, crossesBoards, realOpens, byNet}, drcErrors, drcErrorCount, outlines, crossBoardNets?}.",
    {
      nets: z.array(z.string()).optional().describe("Only these nets (default: the whole board)"),
      classes: z
        .array(z.string())
        .optional()
        .describe(
          "Net classes whose copper must be at class width (default: every class wider than Default)",
        ),
      minLen: z
        .number()
        .optional()
        .describe(
          "Narrow segments up to this long (mm) are pad neck-downs, not under-width copper (default 0.6)",
        ),
      drc: z
        .boolean()
        .optional()
        .describe("Run kicad-cli DRC for realOpens / drcErrors (default true)"),
      timeoutSec: z.number().optional().describe("DRC time limit in seconds (default 600)"),
      detail: z
        .enum(["summary", "items", "full"])
        .optional()
        .describe(
          "'summary' (default): the first limit nets/vias; 'items': every net; 'full': per-net rows",
        ),
      limit: z.number().optional().describe("Nets / vias listed in the summary (default 5)"),
    },
    async (args: any) => formatKicadResult(await callKicadScript("route_audit", args)),
  );

  const pairEnd = z
    .object({
      positive: endpoint.describe("Pad of the positive net, {ref, pad}"),
      negative: endpoint.describe("Pad of the negative net, {ref, pad}"),
    })
    .describe("The two pads of the pair at one end");

  server.tool(
    "route_diff_pair",
    "Route a differential pair as one coupled object between pad pairs (A*): one centreline is routed with the obstacle inflation widened to the whole pair, P and N are offset from it at +-(gap + width)/2 with miter joins (fixed edge-to-edge gap), short A* legs join each pad to its trace, and the result is checked exactly (P-to-N clearance = gap) before an all-or-nothing write. If P and N swap sides between the ends the legs must cross: pass allowCrossingVia. Width/gap default to the net class (or are solved for targetImpedance from the stackup). Omit from/to to route each net's missing connection. neckDown lets the fan-in/fan-out legs narrow near the pads for fine-pitch pins (e.g. 0.4 mm pitch), as in route_connection. For two straight parallel segments between given points use route_differential_pair. Units mm. Returns {positive:{net,from,to,lengthMm,vias}, negative:{...}, skewMm, widthMm, gapMm, layer, coupledFraction, impedance?, neckDown?:{width, withinMm, nets}, notes?, written}.",
    {
      positiveNet: z.string().describe("Positive net, e.g. USB_DP"),
      negativeNet: z.string().describe("Negative net, e.g. USB_DN"),
      from: pairEnd.optional(),
      to: pairEnd.optional(),
      layer: z
        .string()
        .optional()
        .describe("Layer of the coupled section (default: first copper layer)"),
      width: z.number().optional().describe("Trace width in mm (default: net class)"),
      gap: z
        .number()
        .optional()
        .describe("Edge-to-edge gap in mm (default: net class diff-pair gap, else 0.2)"),
      targetImpedance: z
        .number()
        .positive()
        .optional()
        .describe("Differential impedance target in ohms; solves the missing width or gap"),
      allowCrossingVia: z
        .boolean()
        .optional()
        .describe("Let the fan-in/out legs use vias, e.g. to swap polarity (default false)"),
      maxSeconds: z.number().positive().optional().describe("Time budget in seconds (default 60)"),
      neckDown: routeConnectionExtras.neckDown.describe(
        "Narrow the fan-in/fan-out legs near their pads (fine-pitch pins): {width, withinMm?, clearance?, mode?} as in route_connection ('auto' = only when the full width finds no leg). Default: the project's neckDown setting for the positive net's class; false disables",
      ),
      allowViaInPad,
      clearance: routeParams.clearance,
      layersAllowed: routeParams.layersAllowed,
      avoidRegions: routeParams.avoidRegions,
      viaCost: routeParams.viaCost,
      gridStep: routeParams.gridStep,
      via: routeParams.via,
      locked: routeParams.locked,
      dryRun: routeParams.dryRun,
      detail: z.enum(["summary", "full"]).optional().describe("'full' adds the paths"),
    },
    async (args: any) => formatKicadResult(await callKicadScript("route_diff_pair", args)),
  );
}
