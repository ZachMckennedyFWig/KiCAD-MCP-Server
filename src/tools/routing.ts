/**
 * Routing tools for KiCAD MCP server
 */

import { McpServer } from "@modelcontextprotocol/sdk/server/mcp.js";
import { z } from "zod";

export function registerRoutingTools(server: McpServer, callKicadScript: Function) {
  // Add net tool
  server.tool(
    "add_net",
    "Create a new net on the PCB",
    {
      name: z.string().describe("Net name"),
      netClass: z.string().optional().describe("Net class name"),
    },
    async (args: { name: string; netClass?: string }) => {
      const result = await callKicadScript("add_net", args);
      return {
        content: [
          {
            type: "text",
            text: JSON.stringify(result, null, 2),
          },
        ],
      };
    },
  );

  // Route trace tool
  server.tool(
    "route_trace",
    "Route a trace segment between two XY points on a fixed layer. WARNING: Does NOT handle layer changes — if start and end are on different copper layers, use route_pad_to_pad instead, which automatically inserts a via.",
    {
      start: z
        .object({
          x: z.number(),
          y: z.number(),
          unit: z.string().optional(),
        })
        .describe("Start position"),
      end: z
        .object({
          x: z.number(),
          y: z.number(),
          unit: z.string().optional(),
        })
        .describe("End position"),
      layer: z.string().describe("PCB layer"),
      width: z.number().describe("Trace width in mm"),
      net: z.string().describe("Net name"),
    },
    async (args: any) => {
      const result = await callKicadScript("route_trace", args);
      return {
        content: [
          {
            type: "text",
            text: JSON.stringify(result, null, 2),
          },
        ],
      };
    },
  );

  // Route arc trace tool
  server.tool(
    "route_arc_trace",
    "Route a copper arc trace defined by start/mid/end points. Uses true PCB arc primitives when available.",
    {
      start: z
        .object({
          x: z.number(),
          y: z.number(),
          unit: z.string().optional(),
        })
        .describe("Arc start position"),
      mid: z
        .object({
          x: z.number(),
          y: z.number(),
          unit: z.string().optional(),
        })
        .describe("A point on arc midpoint"),
      end: z
        .object({
          x: z.number(),
          y: z.number(),
          unit: z.string().optional(),
        })
        .describe("Arc end position"),
      layer: z.string().describe("PCB layer"),
      width: z.number().describe("Trace width in mm"),
      net: z.string().optional().describe("Net name"),
    },
    async (args: any) => {
      const result = await callKicadScript("route_arc_trace", args);
      return {
        content: [
          {
            type: "text",
            text: JSON.stringify(result, null, 2),
          },
        ],
      };
    },
  );

  // Add via tool
  server.tool(
    "add_via",
    "Add a through via to the PCB. Its size and drill default to the via of the net's net class " +
      "(from the project's net classes and patterns), else the board's current via size. " +
      "Returns {via: {position, size, drill, net, sizedBy}}.",
    {
      position: z
        .object({
          x: z.number(),
          y: z.number(),
          unit: z.string().optional().describe("mm (default), mil or inch"),
        })
        .describe("Via position"),
      net: z.string().describe("Net name"),
      size: z
        .number()
        .positive()
        .optional()
        .describe("Via (pad) diameter in mm (default: the net class via diameter)"),
      drill: z
        .number()
        .positive()
        .optional()
        .describe("Drill diameter in mm (default: the net class via drill)"),
      viaType: z
        .string()
        .optional()
        .describe('Via type. Only "through" (the default) is supported; other types are refused'),
    },
    async (args: any) => {
      const result = await callKicadScript("add_via", args);
      return {
        content: [
          {
            type: "text",
            text: JSON.stringify(result, null, 2),
          },
        ],
      };
    },
  );

  // Add copper pour tool
  server.tool(
    "add_copper_pour",
    "Add a copper pour (ground/power plane) to the PCB. Coordinates and sizes are mm. " +
      "For several layers or a named zone use add_zone. Returns {success, message, pour: " +
      "{layer, net, clearance, minWidth, priority, fillType, pointCount, padConnection?, ...}}.",
    {
      layer: z.string().describe("PCB layer"),
      net: z.string().describe("Net name"),
      clearance: z.number().optional().describe("Clearance in mm"),
      outline: z
        .array(z.object({ x: z.number(), y: z.number() }))
        .optional()
        .describe(
          "Array of {x, y} points in mm defining the pour boundary. If omitted, the board outline is used.",
        ),
      priority: z
        .number()
        .int()
        .min(0)
        .optional()
        .describe(
          "Zone priority (default 0). Overlapping zones on one layer need distinct priorities; " +
            "the higher one fills first.",
        ),
      minWidth: z.number().optional().describe("Minimum copper width in mm (default 0.2)"),
      fillType: z.enum(["solid", "hatched"]).optional().describe("Fill style (default solid)"),
      padConnection: z
        .enum(["thermal", "solid", "none", "thermal_tht"])
        .optional()
        .describe(
          "How pads of the zone's net connect: thermal reliefs (default), solid copper " +
            "(for high-current pads), not at all, or thermal reliefs on through-hole pads only",
        ),
      thermalGap: z.number().optional().describe("Thermal relief gap in mm"),
      thermalSpokeWidth: z.number().optional().describe("Thermal relief spoke width in mm"),
      islandRemoval: z.enum(["always", "never", "area"]).optional().describe("Island removal mode"),
    },
    async (args: any) => {
      const result = await callKicadScript("add_copper_pour", args);
      return {
        content: [
          {
            type: "text",
            text: JSON.stringify(result, null, 2),
          },
        ],
      };
    },
  );

  // Delete trace tool
  server.tool(
    "delete_trace",
    "Delete traces from the PCB. Can delete by UUID, position, or bulk-delete all traces on a net. By position it deletes the one track/arc/via whose copper edge is nearest, within tolerance (default 0.5 mm), and names it (deleted: {uuid, kind, net, layer, start, end}); it refuses when nothing is that close (nearest says what is) or when several items are equally near (candidates; pick one by traceUuid).",
    {
      traceUuid: z
        .string()
        .optional()
        .describe(
          "UUID of a specific track/via, or a unique prefix of it (e.g. the 8-character ids query_region returns); an ambiguous prefix is refused",
        ),
      position: z
        .object({
          x: z.number(),
          y: z.number(),
          unit: z.enum(["mm", "inch", "mil"]).optional(),
        })
        .optional()
        .describe("Delete the track/via whose copper is nearest to this point (unit default mm)"),
      tolerance: z
        .number()
        .min(0)
        .optional()
        .describe("Position delete: farthest copper edge distance in mm (default 0.5)"),
      net: z.string().optional().describe("Delete all traces on this net (bulk delete)"),
      layer: z.string().optional().describe("Filter by layer for net-based and position deletion"),
      includeVias: z.boolean().optional().describe("Include vias in net-based deletion"),
    },
    async (args: any) => {
      const result = await callKicadScript("delete_trace", args);
      return {
        content: [
          {
            type: "text",
            text: JSON.stringify(result, null, 2),
          },
        ],
      };
    },
  );

  // Query traces tool
  server.tool(
    "query_traces",
    "Query traces on the board with optional filters by net, layer, or bounding box.",
    {
      net: z.string().optional().describe("Filter by net name"),
      layer: z.string().optional().describe("Filter by layer name"),
      boundingBox: z
        .object({
          x1: z.number(),
          y1: z.number(),
          x2: z.number(),
          y2: z.number(),
          unit: z.enum(["mm", "inch", "mil"]).optional(),
        })
        .optional()
        .describe("Filter by bounding box region"),
      unit: z.enum(["mm", "inch", "mil"]).optional().describe("Unit for coordinates"),
    },
    async (args: any) => {
      const result = await callKicadScript("query_traces", args);
      return {
        content: [
          {
            type: "text",
            text: JSON.stringify(result, null, 2),
          },
        ],
      };
    },
  );

  server.tool(
    "summarize_vias",
    "Count vias on the board without listing them. Returns the via count, how many run from F.Cu to B.Cu, a drill histogram, and the layer spans. Filter by net, rectangle, drill, or layer name. A stitched ground net can hold thousands of vias; this summary is the census a PDN review needs.",
    {
      net: z.string().optional().describe("Only vias on this net, for example GND"),
      boundingBox: z
        .object({
          x1: z.number(),
          y1: z.number(),
          x2: z.number(),
          y2: z.number(),
          unit: z.enum(["mm", "mil", "inch"]).optional(),
        })
        .optional()
        .describe("Rectangle. Only vias whose centre lies inside are counted."),
      drillMin: z.number().optional().describe("Minimum drill diameter in millimetres, inclusive"),
      drillMax: z.number().optional().describe("Maximum drill diameter in millimetres, inclusive"),
      startLayer: z
        .string()
        .optional()
        .describe("Match the via start layer by the board's name or the canonical name"),
      endLayer: z
        .string()
        .optional()
        .describe("Match the via end layer by the board's name or the canonical name"),
    },
    async (args) => {
      const result = await callKicadScript("summarize_vias", args);
      return {
        content: [
          {
            type: "text",
            text: JSON.stringify(result, null, 2),
          },
        ],
      };
    },
  );

  server.tool(
    "calculate_impedance",
    "Estimate controlled impedance on a copper layer from the board stackup, or solve the trace width (or pair gap) for a target. Outer layers are surface microstrip (Hammerstad-Jensen; edge-coupled pairs Kirschning-Jansen), inner layers stripline between the adjacent copper layers (Wheeler; pairs Cohn), offset when the two dielectric heights differ. Returns Z0, or Zdiff/Zodd/Zeven/Zcommon, with the stackup geometry used, the model, and an accuracy note (about +/-5% of a field solver; solder mask, etch and dispersion not modelled). A board without a stackup falls back to a JLC-like 1.6 mm default and says so. Read-only.",
    {
      layer: z.string().describe("Copper layer of the trace, e.g. F.Cu or In2.Cu"),
      mode: z
        .enum(["single", "differential"])
        .optional()
        .describe(
          "single-ended trace or edge-coupled pair. Defaults to differential when gap or targetDiffImpedance is given",
        ),
      width: z
        .number()
        .positive()
        .optional()
        .describe("Trace width in mm. Kept fixed when solving a pair's gap"),
      gap: z
        .number()
        .positive()
        .optional()
        .describe(
          "Edge-to-edge gap of the pair in mm. Kept fixed when solving the width (default 0.2)",
        ),
      targetImpedance: z
        .number()
        .positive()
        .optional()
        .describe("Single-ended Z0 target in ohms (mode single); solves the width"),
      targetDiffImpedance: z
        .number()
        .positive()
        .optional()
        .describe(
          "Differential target in ohms (mode differential), e.g. 90 USB, 100 Ethernet/LVDS. Solves the gap when only width is given, otherwise the width",
        ),
      minWidth: z
        .number()
        .positive()
        .optional()
        .describe(
          "Smallest width the solver may return, mm (default: the board's minimum track width, else 0.05)",
        ),
      maxWidth: z
        .number()
        .positive()
        .optional()
        .describe("Largest width the solver may return, mm (default 5)"),
      minGap: z
        .number()
        .positive()
        .optional()
        .describe(
          "Smallest gap the solver may return, mm (default: the board's minimum clearance, else 0.05)",
        ),
      maxGap: z
        .number()
        .positive()
        .optional()
        .describe("Largest gap the solver may return, mm (default 5)"),
      referenceLayers: z
        .array(z.string())
        .optional()
        .describe(
          "Copper layers that are solid reference planes. Default: the copper layers directly above and below the trace layer",
        ),
    },
    async (args) => {
      const result = await callKicadScript("calculate_impedance", args);
      return {
        content: [
          {
            type: "text",
            text: JSON.stringify(result, null, 2),
          },
        ],
      };
    },
  );

  server.tool(
    "summarize_net_copper",
    "Summarize one net's copper without listing every track, via, and zone. Returns the three counts, the layers involved, the bounding box, and a shape: vias_only, tracks_only, zones_only, empty, or mixed. vias_only means the net has vias and neither tracks nor zones. An unknown net is an error, not an empty shape.",
    {
      net: z.string().describe("Net name, for example GND or NetL2_1"),
    },
    async (args) => {
      const result = await callKicadScript("summarize_net_copper", args);
      return {
        content: [
          {
            type: "text",
            text: JSON.stringify(result, null, 2),
          },
        ],
      };
    },
  );

  // Query zones tool
  server.tool(
    "query_zones",
    "Query copper zones (filled pours) on the board with optional filters by net, layer, or bounding box. Returns zone net, layers, priority, fill state, and bounding box. Useful for auditing power planes and GND pours that query_traces does not include.",
    {
      net: z.string().optional().describe("Filter by net name"),
      layer: z
        .string()
        .optional()
        .describe("Filter by layer name (matches zones that include this layer)"),
      boundingBox: z
        .object({
          x1: z.number(),
          y1: z.number(),
          x2: z.number(),
          y2: z.number(),
          unit: z.enum(["mm", "inch"]).optional(),
        })
        .optional()
        .describe("Filter to zones whose bounding box overlaps this region"),
    },
    async (args: any) => {
      const result = await callKicadScript("query_zones", args);
      return {
        content: [
          {
            type: "text",
            text: JSON.stringify(result, null, 2),
          },
        ],
      };
    },
  );

  // ------------------------------------------------------
  // Add GND Stitching Vias Tool
  //
  // Drops GND stitching vias across the board with full-stackup
  // collision detection: every non-GND segment, via, and pad on every
  // copper layer is checked, because a PTH via penetrates the whole
  // board. Three combinable strategies: regular grid, around named
  // refs (densify under MCUs / regulators / RF parts), and in-zones
  // only (vias land on actual GND copper, not silkscreen). Supports
  // dryRun to preview placements without writing.
  //
  // Approach ported from morningfire-pcb-automation:
  //   https://github.com/NiNjA-CodE/morningfire-pcb-automation
  //   (scripts/ground/add_gnd_vias.py)
  // ------------------------------------------------------
  server.tool(
    "add_gnd_stitching_vias",
    "Drop GND stitching vias across the board with collision checking against every non-GND segment, via, and pad on every copper layer (PTH vias penetrate the full stackup, so missing any one layer is the classic silent-short failure mode). Three combinable strategies: `grid` (regular grid across the interior), `around_refs` (densify around named ICs), and `in_zones` (only place vias inside an actual GND copper zone). Supports `dryRun` to preview placements without writing.",
    {
      gndNet: z
        .string()
        .optional()
        .describe("Name of the ground net (default: auto-detect GND / GROUND / VSS / /GND)."),
      strategies: z
        .array(z.enum(["grid", "around_refs", "in_zones"]))
        .optional()
        .describe(
          "Which placement strategies to combine (default: ['grid']). Pass ['grid', 'around_refs', 'in_zones'] for full coverage.",
        ),
      viaSize: z
        .number()
        .optional()
        .describe(
          "Via pad diameter in mm (default 0.6). Refused below the board's minimum via diameter or annular ring.",
        ),
      viaDrill: z
        .number()
        .optional()
        .describe(
          "Via drill diameter in mm (default 0.3). Must be smaller than viaSize; refused below the board's minimum drill.",
        ),
      clearance: z
        .number()
        .optional()
        .describe(
          "Extra clearance beyond required between each new via and existing copper, in mm (default 0.2).",
        ),
      spacing: z
        .number()
        .optional()
        .describe("Grid spacing in mm for `grid` and `around_refs` strategies (default 5.0)."),
      densifyRefs: z
        .array(z.string())
        .optional()
        .describe(
          "Reference designators to densify ground around (used by `around_refs`). Targets: MCUs, switching regulators, RF parts.",
        ),
      densifyRadius: z
        .number()
        .int()
        .optional()
        .describe(
          "How many grid cells around each ref to try (default 2 = 5x5 candidate field per ref).",
        ),
      edgeMargin: z
        .number()
        .optional()
        .describe("Gap between a via's copper and the board edge in mm (default 0.5)."),
      verifyWithDrc: z
        .boolean()
        .optional()
        .describe(
          "Check the placed vias with kicad-cli DRC (all rules, custom .kicad_dru ones included) and remove the ones it flags, running DRC again while a type is at kicad-cli's 199-per-type report limit. Rules come from the saved .kicad_pro / .kicad_dru: save the project first if they changed in this session (default false).",
        ),
      maxVias: z
        .number()
        .int()
        .optional()
        .describe("Cap on total placements across all strategies (default unlimited)."),
      dryRun: z
        .boolean()
        .optional()
        .describe(
          "If true, return the placements that would be made but don't modify the board (default false).",
        ),
    },
    async (args: any) => {
      const result = await callKicadScript("add_gnd_stitching_vias", args);
      return {
        content: [
          {
            type: "text",
            text: JSON.stringify(result, null, 2),
          },
        ],
      };
    },
  );

  // Get nets list tool
  server.tool(
    "get_nets_list",
    "Get a list of all nets in the PCB with optional statistics.",
    {
      includeStats: z
        .boolean()
        .optional()
        .describe("Add per-net stats: track count, total track length and via count"),
      unit: z
        .enum(["mm", "mil", "inch"])
        .optional()
        .describe("Unit for track lengths (default: mm)"),
    },
    async (args: any) => {
      const result = await callKicadScript("get_nets_list", args);
      return {
        content: [
          {
            type: "text",
            text: JSON.stringify(result, null, 2),
          },
        ],
      };
    },
  );

  // Modify trace tool
  server.tool(
    "modify_trace",
    "Modify an existing trace (change width, layer, or net).",
    {
      traceUuid: z.string().describe("UUID of the trace to modify"),
      width: z.number().optional().describe("New trace width in mm"),
      layer: z.string().optional().describe("New layer name"),
      net: z.string().optional().describe("New net name"),
    },
    async (args: any) => {
      const result = await callKicadScript("modify_trace", args);
      return {
        content: [
          {
            type: "text",
            text: JSON.stringify(result, null, 2),
          },
        ],
      };
    },
  );

  // Create netclass tool
  server.tool(
    "create_netclass",
    "Create or update a net class (sizes in mm) and assign nets to it. name='Default' edits " +
      "KiCad's Default class (its values apply to every unassigned net). Each entry of nets/patterns " +
      "is written to the project's net_settings.netclass_patterns and checked against the board: " +
      "nets on a sub-sheet carry the sheet path (e.g. '/Power/+5V', not '+5V'). neckDown " +
      "{width, clearance, withinMm} lets the class narrow near fine-pitch pads (see set_neck_down: " +
      "stored for the routers and written as a .kicad_dru rule). The reply is counts only: " +
      "{success, message, netClass: {name, trackWidth, clearance, ..., unit: 'mm'}, " +
      "netsAssignedCount, netsAssigned (first `limit`), netsNotAssigned, patternsCount, " +
      "matchedNetCount, assignments (only entries that match no net, with suggestions), " +
      "persisted, appliedInMemory, neckDown?, warnings?}; detail='full' lists every match.",
    {
      name: z.string().describe("Net class name"),
      traceWidth: z.number().optional().describe("Default trace width in mm"),
      clearance: z.number().optional().describe("Clearance in mm"),
      viaDiameter: z.number().optional().describe("Via diameter in mm"),
      viaDrill: z.number().optional().describe("Via drill size in mm"),
      uviaDiameter: z.number().optional().describe("Micro via diameter in mm"),
      uviaDrill: z.number().optional().describe("Micro via drill size in mm"),
      diffPairWidth: z.number().optional().describe("Differential pair trace width in mm"),
      diffPairGap: z.number().optional().describe("Differential pair gap in mm"),
      nets: z
        .array(z.string())
        .optional()
        .describe("Exact board net names to assign to this class, e.g. ['/Power/+5V','GND']"),
      patterns: z
        .array(z.string())
        .optional()
        .describe("KiCad netclass patterns with * and ? wildcards, e.g. ['/Power/*', 'VBUS*']"),
      neckDown: z
        .object({
          width: z.number().describe("Neck track width in mm"),
          clearance: z.number().optional().describe("Neck clearance in mm"),
          withinMm: z.number().optional().describe("Distance from a pad (default 1.0 mm)"),
          footprints: z
            .array(z.string())
            .optional()
            .describe("Limit the DRC rule to these footprint references"),
        })
        .optional()
        .describe("Narrower width/clearance near pads for this class (see set_neck_down)"),
      limit: z.number().optional().describe("Nets listed in the reply (default 10)"),
      detail: z
        .enum(["summary", "full"])
        .optional()
        .describe("'full' lists every assigned net and each pattern's matches"),
    },
    async (args: any) => {
      const result = await callKicadScript("create_netclass", args);
      return {
        content: [
          {
            type: "text",
            text: JSON.stringify(result),
          },
        ],
      };
    },
  );

  // Set net color tool
  server.tool(
    "set_net_color",
    "Set or clear a net's display color override (the PCB editor's 'Net colors' panel). " +
      "Persisted to the project's net_settings.net_colors; does not affect routing or design rules.",
    {
      net: z.string().describe("Name of the net"),
      color: z
        .string()
        .optional()
        .describe("Hex color, e.g. '#FF7D00'. Required unless clear is true."),
      clear: z
        .boolean()
        .optional()
        .describe("If true, remove the color override and revert to the automatic/class color"),
    },
    async (args: any) => {
      const result = await callKicadScript("set_net_color", args);
      return {
        content: [
          {
            type: "text",
            text: JSON.stringify(result, null, 2),
          },
        ],
      };
    },
  );

  // Route differential pair tool
  server.tool(
    "route_differential_pair",
    "Route a differential pair as two parallel straight segments (for a coupled pad-to-pad route around obstacles use route_diff_pair). startPos and endPos are the pair's centreline; looking from start to end on the board (y down), the positive trace runs on the right and the negative on the left, each offset by (gap + width) / 2. Pass targetImpedance (differential ohms) to size width or gap from the layer's stackup. The result always reports impedance: the estimated Zdiff, Zodd and Zeven for the width and gap actually used (closed-form, about +/-5% of a field solver; solder mask not modelled).",
    {
      startPos: z
        .object({
          x: z.number(),
          y: z.number(),
          unit: z.enum(["mm", "mil", "inch"]).optional(),
        })
        .describe("Start of the pair's centreline"),
      endPos: z
        .object({
          x: z.number(),
          y: z.number(),
          unit: z.enum(["mm", "mil", "inch"]).optional(),
        })
        .describe("End of the pair's centreline"),
      layer: z.string().describe("PCB layer"),
      width: z
        .number()
        .optional()
        .describe(
          "Trace width in mm. Optional with targetImpedance (solved from the stackup); otherwise defaults to the board's current track width",
        ),
      gap: z
        .number()
        .optional()
        .describe(
          "Edge-to-edge gap between the two traces in mm. Defaults to the net class diff-pair gap with targetImpedance, else 0.2",
        ),
      targetImpedance: z
        .number()
        .positive()
        .optional()
        .describe(
          "Differential impedance target in ohms, e.g. 90 for USB or 100 for Ethernet/LVDS. When width and gap are not both given, the missing one is solved from the layer's stackup: a given width is kept and the gap solved, otherwise the gap is kept and the width solved",
        ),
      positiveNet: z.string().describe("Positive net name"),
      negativeNet: z.string().describe("Negative net name"),
    },
    async (args: any) => {
      const result = await callKicadScript("route_differential_pair", args);
      return {
        content: [
          {
            type: "text",
            text: JSON.stringify(result, null, 2),
          },
        ],
      };
    },
  );

  // Refill zones tool
  server.tool(
    "refill_zones",
    "Refill all copper zones on the board. WARNING: SWIG path has known segfault risk (see KNOWN_ISSUES.md). Prefer using IPC backend (KiCAD open) or triggering zone fill via KiCAD UI instead.",
    {},
    async (args: any) => {
      const result = await callKicadScript("refill_zones", args);
      return {
        content: [
          {
            type: "text",
            text: JSON.stringify(result, null, 2),
          },
        ],
      };
    },
  );

  // Route pad to pad tool
  server.tool(
    "route_pad_to_pad",
    "PREFERRED tool for pad-to-pad routing. Looks up pad positions automatically, detects the net from the pad, and — critically — if the two pads are on different copper layers (e.g. J1 on F.Cu and J2 on B.Cu) automatically inserts a via at the midpoint so the connection is complete. Always use this instead of route_trace when routing between named component pads.",
    {
      fromRef: z.string().describe("Reference of the source component (e.g. 'U2')"),
      fromPad: z
        .union([z.string(), z.number()])
        .describe("Pad number on the source component (e.g. '6' or 6)"),
      toRef: z.string().describe("Reference of the target component (e.g. 'U1')"),
      toPad: z
        .union([z.string(), z.number()])
        .describe("Pad number on the target component (e.g. '15' or 15)"),
      layer: z.string().optional().describe("PCB layer (default: F.Cu)"),
      width: z
        .number()
        .optional()
        .describe("Trace width in mm (default: board default; 0.25 over IPC)"),
      net: z.string().optional().describe("Net name override (default: auto-detected from pad)"),
    },
    async (args: any) => {
      const result = await callKicadScript("route_pad_to_pad", args);
      return {
        content: [{ type: "text", text: JSON.stringify(result, null, 2) }],
      };
    },
  );

  // Copy routing pattern tool
  server.tool(
    "copy_routing_pattern",
    "Copy routing pattern (traces and vias) from a group of source components to a matching group of target components. The offset is calculated automatically from the position difference between the first source and first target component. Useful for replicating routing between identical circuit blocks.",
    {
      sourceRefs: z
        .array(z.string())
        .describe("References of the source components (e.g. ['U1', 'R1', 'C1'])"),
      targetRefs: z
        .array(z.string())
        .describe(
          "References of the target components in same order as sourceRefs (e.g. ['U2', 'R2', 'C2'])",
        ),
      includeVias: z.boolean().optional().describe("Also copy vias (default: true)"),
      traceWidth: z
        .number()
        .optional()
        .describe("Override trace width in mm (default: keep original width)"),
    },
    async (args: any) => {
      const result = await callKicadScript("copy_routing_pattern", args);
      return {
        content: [
          {
            type: "text",
            text: JSON.stringify(result, null, 2),
          },
        ],
      };
    },
  );
}
