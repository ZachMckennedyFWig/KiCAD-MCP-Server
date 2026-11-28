/**
 * Bulk schematic authoring from a design file (MCP wishlist #2, MCP_ISSUES Part 4 #3).
 * Python side: python/commands/design_file.py.
 */

import { McpServer } from "@modelcontextprotocol/sdk/server/mcp.js";
import { z } from "zod";
import { formatKicadResult } from "./tool-response.js";

export function registerSchematicDesignFileTools(
  server: McpServer,
  callKicadScript: (command: string, params: any) => Promise<any>,
) {
  server.tool(
    "apply_design_file",
    `Build or extend a whole (hierarchical) schematic from a design file in one call, instead of
sending hundreds of components through batch_add_and_connect (a 367-part, 1420-pin design is
~100 KB of tool-call text; this reads it from disk). Long-running: use async:true on big designs.

The file is JSON, YAML, or a Python file defining DESIGN (same shape) or SHEETS/ORDER/TITLES:
{"sheets": {"power": [<component>, ...], "mcu": {"components": [...], "title": "MCU"}},
 "order": ["power", "mcu"], "components": [...] (parts on the root sheet itself),
 "pwrFlags": true, "labelType": "global"}
<component> = {"reference": "U1", "symbol": "Lib:Name", "value": "...", "footprint": "Lib:Fp"
 (omitted = the symbol's default), "nets": {"1": "+3V3", "PA0": "BTN1", "12": null},
 "nc": ["13"], "dnp": false, "lcsc": "C1234", "fields": {"MPN": "..."}, "position": {"x","y"}?}
(aliases: ref, lib, fp). nets keys are pin numbers or pin names (a name matches every pin with
it); null = no-connect flag. Same structure as batch_add_and_connect, per sheet.

Every sheet other than the root is written to <name>.kicad_sch next to the root schematic (or,
with sheetDir: "sch", to sch/<name>.kicad_sch, referenced from the root as sch/<name>.kicad_sch)
and added to the root as a hierarchical sheet. Parts are shelf-packed (paper size grows as needed),
every assigned pin gets a label exactly on its connection point, explicit NCs a no-connect flag,
and power nets with a power input but no driver a PWR_FLAG. mode='merge' (default) skips parts
whose reference is already on the sheet; mode='replace' regenerates the listed sheets from the
file, keeping symbol UUIDs so board links survive (old files are copied to .mcp-backups/). At the
end assert_connectivity checks every pin against KiCad's netlist. The reply is counts only.`,
    {
      path: z.string().describe("Design file (.json, .yaml/.yml or .py)"),
      schematicPath: z
        .string()
        .optional()
        .describe("Root .kicad_sch of the project (created if missing)"),
      projectPath: z
        .string()
        .optional()
        .describe("Alternative to schematicPath: the .kicad_pro or the project directory"),
      sheetDir: z
        .string()
        .optional()
        .describe(
          "Project-relative folder for the sheet files, e.g. 'sch' (default: next to the root " +
            "schematic). Re-runs update the files there in place; sheets an earlier run wrote " +
            "elsewhere are moved in (same UUIDs, old files backed up). Also a design-file key",
        ),
      sheets: z
        .array(z.string())
        .optional()
        .describe("Apply only these sheets of the design (default: all)"),
      mode: z
        .enum(["merge", "replace"])
        .optional()
        .describe(
          "merge (default): add parts not yet on the sheet; replace: regenerate the sheets from the file",
        ),
      labelType: z
        .enum(["global", "local", "auto"])
        .optional()
        .describe(
          "Label kind on every pin: global (default, net names stay plain), local, or auto (global " +
            "only for nets used on more than one sheet)",
        ),
      pwrFlags: z
        .boolean()
        .optional()
        .describe("Add PWR_FLAGs on undriven power nets (default true)"),
      dryRun: z.boolean().optional().describe("Report the counts without writing anything"),
      strict: z
        .boolean()
        .optional()
        .describe("Refuse to write when any pin key is unknown or a pin is left unassigned"),
      assert: z
        .boolean()
        .optional()
        .describe("Run assert_connectivity on the result (default true)"),
      saveExpectationsAs: z
        .string()
        .optional()
        .describe(
          "Also store the design's pin->net map as an assert_connectivity set with this name " +
            "(re-run later with useStored)",
        ),
      limit: z
        .number()
        .optional()
        .describe("Problems/mismatches listed per kind (default 10; counts are complete)"),
      timeout: z.number().optional().describe("kicad-cli netlist timeout in seconds (default 120)"),
    },
    async (args: any) => formatKicadResult(await callKicadScript("apply_design_file", args)),
  );
}
