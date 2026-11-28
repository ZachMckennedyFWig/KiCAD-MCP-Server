/**
 * Parts workflows (MCP_WISHLIST #9, #10, Schematic datasheet item):
 * LCSC picking for generic passives, resistor-divider suggestions, EasyEDA
 * footprint import, and datasheet text search / page images.
 *
 * Python side: python/commands/{lcsc_assign,easyeda_import,datasheet_pdf,parts_routes}.py.
 */

import { McpServer } from "@modelcontextprotocol/sdk/server/mcp.js";
import { z } from "zod";
import { formatKicadResult } from "./tool-response.js";

const ohms = z.union([z.number(), z.string()]);

export function registerPartsWorkflowTools(server: McpServer, callKicadScript: Function) {
  server.tool(
    "assign_lcsc",
    `Pick JLCPCB/LCSC part numbers for the generic parts of a schematic and (unless dryRun, the default) write them to each symbol's LCSC field across the whole hierarchy.
Generic parts: resistors, MLCCs, chip inductors, ferrite beads, indicator LEDs (colour from the Value), and diodes whose Value is a part number (SS14, 1N4148W) or a zener voltage (5V1). Value from the Value field ('4k7', '100n', '10uF 25V', '600R@100MHz 2A'), package from the footprint name (R_0402_1005Metric -> 0402).
Capacitor voltage rating: the voltage between the nets the part connects (from names like +3V3, +12V, VBUS; netVoltages overrides; unknown signal nets count as defaultNetVoltage) x voltageDerating, at least minCapVoltage; a rating in the Value is a floor. C0G/NP0 is forced for caps <= c0gBelowPf and for caps on audioNets signal nets.
Ranking: strategy basic-first (Basic, then Preferred, then stock), preferred (Basic = Preferred), cheapest (price x quantity + extended loading fee). Parts with the same requirement share one LCSC number. Uses the local JLC catalog (download_jlcpcb_database first).
Reply: counts (assigned / basic / preferred / extended, uniqueParts, estimatedLoadingFee, skipped), byCategory, the first 'limit' assignments, unresolved parts with a reason and the closest catalog part, and extended parts. Parts that already have an LCSC number are skipped unless overwrite.`,
    {
      schematicPath: z
        .string()
        .describe("Root .kicad_sch (any sheet, the .kicad_pro or the project dir also work)"),
      refs: z
        .array(z.string())
        .optional()
        .describe("Only these references (globs allowed, e.g. 'C1*'); default all"),
      strategy: z
        .enum(["basic-first", "cheapest", "preferred"])
        .optional()
        .describe("Ranking (default basic-first)"),
      vMinFromNets: z
        .boolean()
        .optional()
        .describe("Derive capacitor voltage ratings from net voltages (default true)"),
      c0gBelowPf: z
        .number()
        .optional()
        .describe("Force C0G/NP0 at or below this value in pF (default 1000)"),
      audioNets: z
        .array(z.string())
        .optional()
        .describe(
          "Net name globs of audio signals; caps on them must be C0G, e.g. ['*AUDIO*','HP_*']",
        ),
      netVoltages: z
        .record(z.string(), z.number())
        .optional()
        .describe(
          "Net name (or glob) -> volts, overriding name parsing, e.g. {'VBUS': 20, 'CHG_*': 14}",
        ),
      defaultNetVoltage: z
        .number()
        .optional()
        .describe("Volts assumed for nets whose name gives no voltage (default 5)"),
      voltageDerating: z.number().optional().describe("Rating >= net voltage x this (default 1.5)"),
      minCapVoltage: z.number().optional().describe("Minimum capacitor rating in V (default 10)"),
      ferriteMinCurrentA: z
        .number()
        .optional()
        .describe("Ferrite current rating when the Value gives none (default 0.5 A)"),
      minStock: z.number().int().optional().describe("Minimum catalog stock (default 100)"),
      boards: z
        .number()
        .int()
        .optional()
        .describe("Boards assembled, for strategy=cheapest (default 1)"),
      overwrite: z.boolean().optional().describe("Re-pick parts that already have an LCSC number"),
      includeDnp: z
        .boolean()
        .optional()
        .describe("Also pick DNP / not-in-BOM parts (default false)"),
      field: z
        .string()
        .optional()
        .describe("Field to write (default LCSC; updates an 'LCSC Part #' field in place)"),
      dryRun: z.boolean().optional().describe("Report only (default TRUE: pass false to write)"),
      write: z
        .enum(["schematic", "none"])
        .optional()
        .describe("Where picks go when dryRun=false (default schematic)"),
      limit: z.number().int().optional().describe("List length in the reply (default 10)"),
      detail: z.enum(["summary", "full"]).optional().describe("full = every assignment"),
      dbPath: z.string().optional().describe("Catalog file to use instead of the default"),
    },
    async (args: Record<string, unknown>) => {
      const result = await callKicadScript("assign_lcsc", args);
      return formatKicadResult(result);
    },
  );

  server.tool(
    "suggest_divider",
    `Suggest resistor pairs (Rtop over Rbottom) for a divider, ranked by ratio error, from the JLC catalog's Basic resistors in one package (default 0402) or from an E-series.
Target: ratio (= Vout/Vin = Rbottom/(Rtop+Rbottom)), or vout + vref (regulator feedback: Vout = Vref x (1 + Rtop/Rbottom)), or vin + vout (sense divider).
Each suggestion: rTop, rBottom, ratio, errorPct, rTotal, vout and worst-case voutRange for the given resistor tolerance, divider currentUa, and lcscTop/lcscBottom. Read-only.`,
    {
      ratio: z.number().optional().describe("Vout/Vin, 0..1"),
      vout: z
        .number()
        .optional()
        .describe("Output voltage (with vref: feedback divider; with vin: sense divider)"),
      vref: z.number().optional().describe("Regulator feedback reference voltage"),
      vin: z.number().optional().describe("Input voltage of a sense divider"),
      rTotalRange: z
        .array(ohms)
        .length(2)
        .optional()
        .describe("[min, max] of Rtop+Rbottom in ohms, '10k' notation ok (default [1k, 1M])"),
      package: z.string().optional().describe("JLC package (default 0402)"),
      basicOnly: z.boolean().optional().describe("Only Basic parts (default true)"),
      tolerance: z
        .string()
        .optional()
        .describe(
          "Resistor tolerance, e.g. '1%': filters catalog parts and sets the worst-case range",
        ),
      series: z
        .enum(["E6", "E12", "E24", "E96"])
        .optional()
        .describe("Use an E-series instead of the catalog"),
      maxResults: z.number().int().optional().describe("Suggestions to return (default 5)"),
      minStock: z.number().int().optional().describe("Minimum catalog stock (default 100)"),
      dbPath: z.string().optional().describe("Catalog file to use instead of the default"),
    },
    async (args: Record<string, unknown>) => {
      const result = await callKicadScript("suggest_divider", args);
      return formatKicadResult(result);
    },
  );

  server.tool(
    "import_lcsc_footprint",
    `Fetch an LCSC part's EasyEDA footprint (the land pattern JLCPCB places against) and write it as a KiCad .kicad_mod into a footprint library, registering the library in the project's fp-lib-table if needed.
Converts rect/oval/round pads, polygon pads (as KiCad custom pads), SMD top/bottom, plated and non-plated holes, slots, pad rotation, silkscreen/fab/document lines, circles, arcs and polygons, and adds a courtyard. EasyEDA's repeated pad numbers ('1' and '1\`') become one KiCad pad number. Optional STEP 3D model. API answers are cached (cache/easyeda); requests are rate limited (6 per minute) and a 403 pauses them.
Footprints come from the JLCEDA/EasyEDA official library; the footprint description names that source. Check the result against the datasheet before ordering.`,
    {
      lcsc: z.string().describe("LCSC part number, e.g. 'C165948'"),
      name: z.string().optional().describe("Footprint name (default: EasyEDA package name)"),
      library: z
        .string()
        .optional()
        .describe(
          "Target .pretty folder (absolute or project-relative path) or a library nickname from the project's fp-lib-table (default <project>/LCSC.pretty, nickname LCSC)",
        ),
      projectPath: z
        .string()
        .optional()
        .describe(".kicad_pro or project directory (for the default library and registration)"),
      model3d: z
        .boolean()
        .optional()
        .describe("Also download the STEP model into <library>.3dshapes"),
      overwrite: z.boolean().optional().describe("Replace an existing footprint of the same name"),
      refresh: z.boolean().optional().describe("Ignore the cache and fetch again"),
      register: z
        .boolean()
        .optional()
        .describe("Register the library in fp-lib-table (default true when projectPath is given)"),
      scope: z.enum(["project", "global"]).optional().describe("Library table to register in"),
      courtyardMargin: z.number().optional().describe("Courtyard margin in mm (default 0.25)"),
    },
    async (args: Record<string, unknown>) => {
      const result = await callKicadScript("import_lcsc_footprint", args);
      return formatKicadResult(result);
    },
  );

  server.tool(
    "datasheet_find",
    `Find text in a datasheet PDF: page numbers with a snippet per page (case-insensitive; words may span line breaks; regex optional). Use it to locate pin tables, then datasheet_page to look at the page. pdf: a local path, an http(s) URL (downloaded once into cache/datasheets) or an LCSC number. Read-only.`,
    {
      pdf: z.string().describe("PDF path, URL, or LCSC number (e.g. 'C2040')"),
      text: z.string().describe("Text to find, e.g. 'Pin Functions' or 'PA9'"),
      regex: z.boolean().optional().describe("Treat text as a regular expression"),
      maxResults: z.number().int().optional().describe("Pages listed (default 10)"),
      snippetChars: z.number().int().optional().describe("Snippet length (default 160)"),
      refresh: z.boolean().optional().describe("Download a URL again"),
      dbPath: z.string().optional().describe("JLC catalog used to look up an LCSC datasheet URL"),
    },
    async (args: Record<string, unknown>) => {
      const result = await callKicadScript("datasheet_find", args);
      return formatKicadResult(result);
    },
  );

  server.tool(
    "datasheet_page",
    `Render one page of a datasheet PDF as an image (PNG by default) so pin tables and package drawings can be read as laid out; multi-column tables that text extraction mangles stay intact. crop selects part of the page as fractions (e.g. {left:0, top:0.5, right:1, bottom:1} = bottom half) to get more detail at the same size. With outputPath the image is saved there instead of returned. Read-only.`,
    {
      pdf: z.string().describe("PDF path, URL, or LCSC number"),
      page: z.number().int().describe("Page number, 1-based (datasheet_find gives them)"),
      dpi: z.number().optional().describe("Resolution (default 110, max 400; capped at 2600 px)"),
      crop: z
        .object({
          left: z.number().optional(),
          top: z.number().optional(),
          right: z.number().optional(),
          bottom: z.number().optional(),
        })
        .optional()
        .describe("Region as fractions of the page (0..1)"),
      format: z.enum(["png", "jpg"]).optional().describe("Image format (default png)"),
      outputPath: z.string().optional().describe("Save the image here and return the path"),
      refresh: z.boolean().optional().describe("Download a URL again"),
      dbPath: z.string().optional().describe("JLC catalog used to look up an LCSC datasheet URL"),
    },
    async (args: Record<string, unknown>) => {
      const result = await callKicadScript("datasheet_page", args);
      if (!result?.success || !result.imageData) {
        return formatKicadResult(result);
      }
      const { imageData, ...meta } = result;
      return {
        content: [
          {
            type: "image" as const,
            data: imageData,
            mimeType: result.format === "jpg" ? "image/jpeg" : "image/png",
          },
          { type: "text" as const, text: JSON.stringify(meta) },
        ],
      };
    },
  );
}
