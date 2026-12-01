/**
 * Design rules tools for KiCAD MCP server
 *
 * These tools handle design rule checking and configuration
 */

import { McpServer } from "@modelcontextprotocol/sdk/server/mcp.js";
import { z } from "zod";
import { rectBox } from "./rect-schema.js";
import { logger } from "../logger.js";
import { formatKicadResult } from "./tool-response.js";

// Command function type for KiCAD script calls
type CommandFunction = (command: string, params: Record<string, unknown>) => Promise<any>;

/**
 * Output-shaping parameters shared by run_drc and run_erc (MCP_ISSUES Q5):
 * summaries first, detail on request, filters, and a delta against the
 * previous run.
 */
export const checkOutputParams = {
  detail: z
    .enum(["summary", "items", "full"])
    .optional()
    .describe(
      "summary (default): counts by type/severity + the first `limit` items with coordinates (mm). items: every matching item. full: also the legacy `violations` list with item UUIDs.",
    ),
  limit: z
    .number()
    .int()
    .min(0)
    .optional()
    .describe("Max items listed (default 20 for summary, all for items/full)"),
  ignore: z
    .array(z.string())
    .optional()
    .describe("Violation-type globs to drop, e.g. ['silk_*', 'lib_symbol_mismatch']"),
  nets: z
    .array(z.string())
    .optional()
    .describe("Only violations naming one of these nets ('+5V' also matches '/Power/+5V')"),
  refs: z
    .array(z.string())
    .optional()
    .describe("Only violations naming one of these references, e.g. ['U3', 'C12']"),
  region: rectBox.optional().describe("Only violations with an item inside this box (mm)"),
  timeoutSec: z
    .number()
    .int()
    .optional()
    .describe("kicad-cli timeout in seconds (default 600 for DRC, 300 for ERC; max 1800)"),
};

/** Render a compact check result (counts, top items, delta) as a few text lines. */
export function formatCheckSummary(label: string, result: any): string {
  const counts = result.counts ?? { total: result.summary?.total ?? 0, by_severity: {} };
  const sev = counts.by_severity ?? {};
  const lines: string[] = [];
  let head = `${label}: ${counts.total} violation(s) — ${sev.error ?? 0} error, ${sev.warning ?? 0} warning`;
  if (result.filters && result.unfilteredTotal !== undefined) {
    head += ` (filtered from ${result.unfilteredTotal})`;
  }
  lines.push(head);
  const delta = result.delta;
  if (delta && !delta.firstRun) {
    lines.push(
      `Since last run (${delta.previousRunAt ?? "?"}): +${delta.newCountAll} new, -${delta.resolvedCountAll} resolved`,
    );
  } else if (delta?.firstRun) {
    lines.push("No previous run recorded for this file (delta starts next run).");
  }
  const byType = Object.entries(counts.by_type ?? {}) as Array<[string, number]>;
  if (byType.length > 0) {
    lines.push("By type: " + byType.map(([t, n]) => `${t} ${n}`).join(", "));
  }
  const fmt = (v: any) => {
    const loc =
      v.location && v.location.x !== undefined ? ` @ (${v.location.x}, ${v.location.y})` : "";
    const items = Array.isArray(v.items) && v.items.length ? ` — ${v.items.join("; ")}` : "";
    return `[${v.severity}] ${v.type}: ${v.message}${loc}${items}`;
  };
  const items: any[] = result.items ?? [];
  if (items.length > 0) {
    lines.push("");
    items.forEach((v, i) => lines.push(`${i + 1}. ${fmt(v)}`));
    if (result.itemsTruncated) {
      lines.push(`... ${counts.total - items.length} more (raise limit or use detail='items')`);
    }
  }
  if (delta && !delta.firstRun) {
    for (const [name, list] of [
      ["New", delta.new],
      ["Resolved", delta.resolved],
    ] as Array<[string, any[]]>) {
      if (list?.length) {
        lines.push("", `${name}:`);
        list.forEach((v) => lines.push(`  ${fmt(v)}`));
      }
    }
  }
  if (result.rules?.warning) lines.push("", `Rules: ${result.rules.warning}`);
  else if (result.rules?.note) lines.push("", `Rules: ${result.rules.note}`);
  return lines.join("\n");
}

/**
 * Register design rule tools with the MCP server
 *
 * @param server MCP server instance
 * @param callKicadScript Function to call KiCAD script commands
 */
export function registerDesignRuleTools(server: McpServer, callKicadScript: CommandFunction): void {
  logger.info("Registering design rule tools");

  // ------------------------------------------------------
  // Set Design Rules Tool
  // ------------------------------------------------------
  server.tool(
    "set_design_rules",
    "Configure PCB design rules: clearance, track width, via dimensions and courtyard requirements.",
    {
      clearance: z.number().optional().describe("Minimum clearance between copper items (mm)"),
      trackWidth: z.number().optional().describe("Default track width (mm)"),
      viaDiameter: z.number().optional().describe("Default via diameter (mm)"),
      viaDrill: z.number().optional().describe("Default via drill size (mm)"),
      microViaDiameter: z.number().optional().describe("Default micro via diameter (mm)"),
      microViaDrill: z.number().optional().describe("Default micro via drill size (mm)"),
      minTrackWidth: z.number().optional().describe("Minimum track width (mm)"),
      minViaDiameter: z.number().optional().describe("Minimum via diameter (mm)"),
      minViaDrill: z.number().optional().describe("Minimum via drill size (mm)"),
      minMicroViaDiameter: z.number().optional().describe("Minimum micro via diameter (mm)"),
      minMicroViaDrill: z.number().optional().describe("Minimum micro via drill size (mm)"),
      minHoleDiameter: z.number().optional().describe("Minimum hole diameter (mm)"),
      requireCourtyard: z
        .boolean()
        .optional()
        .describe("Whether to require courtyards for all footprints"),
      courtyardClearance: z
        .number()
        .optional()
        .describe("Minimum clearance between courtyards (mm)"),
    },
    async (params) => {
      logger.debug("Setting design rules");
      const result = await callKicadScript("set_design_rules", params);

      return formatKicadResult(result);
    },
  );

  // ------------------------------------------------------
  // Get Design Rules Tool
  // ------------------------------------------------------
  server.tool(
    "get_design_rules",
    "Return the current PCB design rules (clearance, track width, via sizes, courtyard settings).",
    {},
    async () => {
      logger.debug("Getting design rules");
      const result = await callKicadScript("get_design_rules", {});

      return formatKicadResult(result);
    },
  );

  // ------------------------------------------------------
  // Run DRC Tool
  // ------------------------------------------------------
  server.tool(
    "run_drc",
    "Run the KiCAD Design Rule Check (DRC) on the saved PCB with kicad-cli, against the project's own .kicad_pro/.kicad_dru (`rules` says which were used). Needs no board in memory: boardPath (or projectPath) names the saved file to check. Warns (duplicateUuids) when items share a UUID, since DRC then names the wrong copy (fix_duplicate_uuids). A zone/pad violation such as starved_thermal is placed at the pad. Includes unconnected items and, on request, schematic-parity issues. Compact by default (detail summary): counts by type/severity, byType {type: {count, severity, message, first:[{at, items}]}}, unconnected {total, realOpens, crossesBoards:{count, byNet?}, byNet, real:{count, byNet}, pourDependent:{count, byNet, reasons}, pairs} and a `delta` (new/resolved) against the previous run on this board. crossesBoards = missing connections whose ends lie in two board outlines of a panel (a cable net: open by design), left out of realOpens and of real. Pour-dependent = a fine-pitch pad of a ground/zone net whose outer-layer pour is missing or unfilled (closes when poured), kept apart from real leftovers. Use `ignore`/`nets`/`refs`/`region` to narrow, detail='full' for everything. The full list is also saved to `violationsFile`. Zones are refilled first by default, as in KiCad's DRC dialog.",
    {
      reportPath: z.string().optional().describe("Optional path to save the DRC report"),
      refillZones: z
        .boolean()
        .optional()
        .describe(
          "Refill all zones before checking (default true, like the DRC dialog). Stale fills report clearance errors that a refill would clear.",
        ),
      schematicParity: z
        .boolean()
        .optional()
        .describe("Also check the board against the project's schematic (default false)"),
      projectPath: z
        .string()
        .optional()
        .describe(
          ".kicad_pro (or its directory) whose rules to apply. Default: the board's own project, else the only .kicad_pro next to the board. With no board loaded and no boardPath, its board is checked.",
        ),
      boardPath: z
        .string()
        .optional()
        .describe(
          "Saved .kicad_pcb to check (default: the loaded board's file). No board needs to be loaded.",
        ),
      standards: z
        .boolean()
        .optional()
        .describe(
          "Append the project's standards profile result (standards.yaml/.json, see check_standards) when one exists (default true)",
        ),
      ...checkOutputParams,
      limit: z
        .number()
        .int()
        .min(0)
        .optional()
        .describe(
          "summary: example items over all types in byType (default 8; the delta lists keep 3 each, use detail 'items' for all); items/full: max items listed (default all)",
        ),
      region: z
        .union([rectBox, z.string()])
        .optional()
        .describe(
          "Only violations with an item inside this box (mm), or a half-plane such as 'y<100' or 'x>=50, y<100' (one board of a panel)",
        ),
      groupUnconnectedByNet: z
        .boolean()
        .optional()
        .describe(
          "Add `unconnected`: missing connections by net ({GND: 52, +1V1: 20, ...}), split into real leftovers and pour-dependent gaps (default true for detail summary)",
        ),
      listPairs: z
        .number()
        .int()
        .min(0)
        .optional()
        .describe(
          "List the first N real (not pour-dependent) missing connections as 'NET: item (x, y) -> item (x, y)' lines (default 5 for summary, 0 otherwise)",
        ),
      perType: z
        .number()
        .int()
        .min(0)
        .optional()
        .describe("summary: at most this many example items per violation type"),
      pourNets: z
        .array(z.string())
        .optional()
        .describe(
          "Nets whose gaps a pour will close (default: nets with a copper zone, plus ground-like names such as GND/AGND/VSS)",
        ),
      finePitchMm: z
        .number()
        .min(0)
        .optional()
        .describe(
          "A missing connection is pour-dependent only when one end is a pad whose nearest neighbour pad is at most this far (default 0.65 mm; 0 = any pad)",
        ),
      pourBridgeMm: z
        .number()
        .min(0)
        .optional()
        .describe("...and both ends are at most this far apart (default 5 mm)"),
    },
    async (args) => {
      logger.debug("Running DRC check");
      const result = await callKicadScript("run_drc", args);

      return formatKicadResult(result);
    },
  );

  // ------------------------------------------------------
  // Assign Net to Class Tool
  // ------------------------------------------------------
  server.tool(
    "assign_net_to_class",
    "Assign a net to an existing net class to apply its specific design rules.",
    {
      net: z.string().describe("Name of the net"),
      netClass: z.string().describe("Name of the net class"),
    },
    async ({ net, netClass }) => {
      logger.debug(`Assigning net ${net} to class ${netClass}`);
      const result = await callKicadScript("assign_net_to_class", {
        net,
        netClass,
      });

      return formatKicadResult(result);
    },
  );

  // ------------------------------------------------------
  // Set Layer Constraints Tool
  // ------------------------------------------------------
  server.tool(
    "set_layer_constraints",
    "Set per-layer design rule constraints (minimum track width, clearance and via dimensions).",
    {
      layer: z.string().describe("Layer name (e.g., 'F.Cu')"),
      minTrackWidth: z.number().optional().describe("Minimum track width for this layer (mm)"),
      minClearance: z.number().optional().describe("Minimum clearance for this layer (mm)"),
      minViaDiameter: z.number().optional().describe("Minimum via diameter for this layer (mm)"),
      minViaDrill: z.number().optional().describe("Minimum via drill size for this layer (mm)"),
    },
    async ({ layer, minTrackWidth, minClearance, minViaDiameter, minViaDrill }) => {
      logger.debug(`Setting constraints for layer: ${layer}`);
      const result = await callKicadScript("set_layer_constraints", {
        layer,
        minTrackWidth,
        minClearance,
        minViaDiameter,
        minViaDrill,
      });

      return formatKicadResult(result);
    },
  );

  // ------------------------------------------------------
  // Voltage-graded clearance / creepage rules
  // ------------------------------------------------------
  server.tool(
    "set_voltage_clearance_rules",
    `Write clearance and creepage rules graded by the working voltage between net classes, as a managed block in the board's .kicad_dru.

Give each net class its potential against one shared reference: a single number for a node that stays at one potential, or [min, max] for a node that swings (a half-bridge switch node going 0 to 800 V is [0, 800]). The working voltage between two classes is the largest difference their ranges can show, max(|maxA - minB|, |maxB - minA|), which is |Va - Vb| for two fixed nodes. A swinging node given only its maximum is under-spaced against the bus it swings to (800 vs 800 reads as 0 V), so use the range. Use 'pairs' to set the working voltage of one pair directly, for classes in separate domains, for example across an isolation barrier.

'spacing' maps working voltage to the required clearance and (optionally) creepage. Choose its values from your standard (e.g. IPC-2221 or IEC 60664) and your coating or potting; the tool does not supply them. Under IEC 60664-1 clearance follows from the impulse/peak voltage and creepage from the RMS working voltage, so the voltage you key the table by must suit both columns. Once a row gives a creepage, every higher row must too.

One rule is written per pair of classes, plus one per class against all other nets (at otherNetsVoltage, default 0 V). A re-run replaces the block and leaves other rules alone. The write is refused if the rest of the .kicad_dru does not parse, because KiCad silently ignores every rule in a file it cannot parse. Classes not defined in the project are reported in warnings. Rules apply from the next DRC run. Needs KiCad 9 or newer (creepage constraint, hasNetclass); on KiCad 8 the tool refuses and writes nothing.`,
    {
      classes: z
        .array(
          z.object({
            name: z.string().describe("Net class name (must exist in the project)"),
            voltage: z
              .union([z.number(), z.array(z.number()).length(2)])
              .describe(
                "Potential (V) against the shared reference: a number for a fixed node, [min, max] for one that swings",
              ),
          }),
        )
        .min(1)
        .describe("Net classes and their voltages"),
      spacing: z
        .array(
          z.object({
            upTo: z.number().describe("Working voltage (V) this row covers, up to and including"),
            clearance: z.number().describe("Minimum clearance (mm)"),
            creepage: z.number().optional().describe("Minimum creepage (mm)"),
          }),
        )
        .min(1)
        .describe(
          "Spacing table; spacing must not fall as voltage rises, and a row with creepage must not be followed by one without",
        ),
      pairs: z
        .array(z.object({ a: z.string(), b: z.string(), voltage: z.number() }))
        .optional()
        .describe("Explicit working voltage (V) between two classes, overriding the computed one"),
      otherNetsVoltage: z
        .union([z.number(), z.array(z.number()).length(2)])
        .nullable()
        .optional()
        .describe(
          "Potential of nets in none of the classes, a number or [min, max] (default 0); null skips those rules",
        ),
      excludeUnconnectedNets: z
        .boolean()
        .optional()
        .describe(
          "Leave KiCad's unconnected-(...) nets (unwired pins) out of the 'other nets' rules. Default false: an unwired pin of a low-voltage part sits near that part's potential and needs the full spacing. Turn on only when the unwired pins near the high-voltage copper belong to the high-voltage parts themselves",
        ),
      boardPath: z.string().optional().describe("Board .kicad_pcb (default: the loaded board)"),
      dryRun: z.boolean().optional().describe("Return the planned rules without writing"),
    },
    async (args) => {
      const result = await callKicadScript("set_voltage_clearance_rules", args);
      return formatKicadResult(result);
    },
  );

  // ------------------------------------------------------
  // Check Clearance Tool
  // ------------------------------------------------------
  server.tool(
    "check_clearance",
    "Check the actual clearance between two PCB items (track, via, pad, zone or component) and report whether it meets the design rules.",
    {
      item1: z
        .object({
          type: z
            .enum(["track", "via", "pad", "zone", "component"])
            .describe("Type of the first item"),
          id: z.string().optional().describe("ID of the first item (if applicable)"),
          reference: z.string().optional().describe("Reference designator (for component)"),
          position: z
            .object({
              x: z.number().optional(),
              y: z.number().optional(),
              unit: z.enum(["mm", "mil", "inch"]).optional(),
            })
            .optional()
            .describe("Position to check (if ID not provided)"),
        })
        .describe("First item to check"),
      item2: z
        .object({
          type: z
            .enum(["track", "via", "pad", "zone", "component"])
            .describe("Type of the second item"),
          id: z.string().optional().describe("ID of the second item (if applicable)"),
          reference: z.string().optional().describe("Reference designator (for component)"),
          position: z
            .object({
              x: z.number().optional(),
              y: z.number().optional(),
              unit: z.enum(["mm", "mil", "inch"]).optional(),
            })
            .optional()
            .describe("Position to check (if ID not provided)"),
        })
        .describe("Second item to check"),
    },
    async ({ item1, item2 }) => {
      logger.debug(`Checking clearance between ${item1.type} and ${item2.type}`);
      const result = await callKicadScript("check_clearance", {
        item1,
        item2,
      });

      return formatKicadResult(result);
    },
  );

  // ------------------------------------------------------
  // Audit Via Nets Tool
  // ------------------------------------------------------
  server.tool(
    "audit_via_nets",
    "Compare every via's net in the saved board with a reference board (a .kicad_pcb file or a git revision such as HEAD) and list vias whose net changed, plus vias added, removed or moved. KiCad can silently change a via's net on save (e.g. to a surrounding zone's net, or after an autorouter import), and DRC does not flag it because the board stays self-consistent. Run after saving, autorouting or importing a session.",
    {
      reference: z
        .string()
        .describe(
          "Known-good version of the board: a .kicad_pcb path, or a git revision of the same file (HEAD, HEAD~1, a sha)",
        ),
      boardPath: z
        .string()
        .optional()
        .describe("Board file to audit; defaults to the loaded board's file on disk"),
    },
    async ({ reference, boardPath }) => {
      const result = await callKicadScript("audit_via_nets", { reference, boardPath });
      return formatKicadResult(result);
    },
  );

  // ------------------------------------------------------
  // Get DRC Violations Tool
  // ------------------------------------------------------
  server.tool(
    "get_drc_violations",
    "Return the list of current DRC violations on the PCB, optionally filtered by severity (error, warning). Unconnected items whose ends lie in two board outlines of a panel (cable nets) carry crossesBoards: true; unconnected {total, crossesBoards, realOpens} counts them.",
    {
      severity: z
        .enum(["error", "warning", "all"])
        .optional()
        .describe("Filter violations by severity"),
    },
    async ({ severity }) => {
      logger.debug("Getting DRC violations");
      const result = await callKicadScript("get_drc_violations", { severity });

      return formatKicadResult(result);
    },
  );

  logger.info("Design rule tools registered");
}
