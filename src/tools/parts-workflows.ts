/**
 * Parts workflows (MCP_WISHLIST #9, #10, Schematic datasheet item):
 * LCSC picking for generic passives, resistor-divider suggestions, EasyEDA
 * footprint import, 3D model audit / EasyEDA model attachment, and datasheet
 * text search / page images.
 *
 * Python side: python/commands/{lcsc_assign,easyeda_import,model3d_tools,datasheet_pdf,
 * parts_routes}.py.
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
Converts rect/oval/round pads, polygon pads (as KiCad custom pads), SMD top/bottom, plated and non-plated holes, slots, pad rotation, silkscreen/fab/document lines, circles, arcs and polygons, and adds a courtyard. EasyEDA's repeated pad numbers ('1' and '1\`') become one KiCad pad number. Optional STEP 3D model. A package whose EasyEDA origin is far from its pads is re-centred on the pad bounding box (pads, graphics and model together; reply.origin says so). Every footprint gets an 'EasyEDA Footprint' property, so fab_package knows it is already in JLC orientation.
Pad numbers KiCad symbols can map (default renamePads:true): combined USB-C pads such as 'A1B12' become stacked pads A1 + B12 (same geometry); mounting/shell pads (EasyEDA symbol pin 'EH', pad 0, pads above the package's pin count) become 'MP' ('SH' on a USB-C receptacle). symbol:'Lib:Name' renumbers the pads to that KiCad symbol's pins: by unique pin name, else by number, else by position against KiCad's stock footprint of the part (stockFootprint, the symbol's Footprint, or a footprint named after the part number); unmappable pads or an ambiguous fit refuse the import with the proposed mapping (padMap fixes any pad). reply.pads: {method, mapping, mountPads, unmappedPads, pinsWithoutPad, stockFootprint}.
Every reply says whether a 3D model was written: model 'written' | 'none' (EasyEDA has no model) | 'failed' (+modelError) | 'notRequested'; a list reply counts them in models{}. A written model is placed like EasyEDA does (its offset applies to the STEP's XY bounding-box centre; model3d.recentred) and seated on the board from the STEP geometry (model3d.seat{z, by: pads|body, pinsBelow}; MCP_ISSUES #53).
API answers are cached (cache/easyeda); requests are rate limited to 6 per minute: further requests WAIT for a free slot (up to maxWaitSeconds each) instead of failing. lcsc may be a list: the parts are imported one after another with that pacing and reported per part ({imported, failed, models, results:[{lcsc, success, footprint, model, message}]}). A 403 pauses requests.
Footprints come from the JLCEDA/EasyEDA official library; the footprint description names that source. Check the result against the datasheet before ordering.`,
    {
      lcsc: z
        .union([z.string(), z.array(z.string()).min(1)])
        .describe(
          "LCSC part number, e.g. 'C165948', or a list of them to import in one paced call",
        ),
      maxWaitSeconds: z
        .number()
        .min(0)
        .optional()
        .describe(
          "Longest wait for a free EasyEDA request slot per request, seconds (default 65: one rate-limit window). 0 fails at once instead of waiting",
        ),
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
      overwrite: z
        .boolean()
        .optional()
        .describe(
          "Replace an existing footprint of the same name. Without it an existing footprint is " +
            "not written over: the reply has written:false and existing{} compares the new import " +
            "with the library copy pad by pad",
        ),
      compareTo: z
        .string()
        .optional()
        .describe(
          "Footprint ('Lib:Name' or .kicad_mod path) to compare the import with pad by pad after " +
            "aligning them (rotation in 90 degree steps and best-fit shift); pads off by more than " +
            "thresholdMm and size/drill/shape differences are flagged (reply.compareTo)",
        ),
      compareStock: z
        .boolean()
        .optional()
        .describe(
          "Without compareTo: compare with an obvious KiCad stock equivalent (package family such as " +
            "R0603/SOT-23/SOIC-8, or a stock footprint named after the part number) with the same " +
            "pad count, as reply.stockComparison (default true)",
        ),
      thresholdMm: z
        .number()
        .optional()
        .describe("Pad offset flagged by the comparisons, mm (default 0.2)"),
      courtyard: z
        .enum(["keep", "body"])
        .optional()
        .describe(
          "'body': a courtyard polygon hugging the body outline, pad rows and tabs (+courtyardMargin) " +
            "instead of one rectangle around everything; 'keep' (default) keeps the rectangle and " +
            "says when the body courtyard would be much smaller (summary.courtyardBody)",
        ),
      refresh: z.boolean().optional().describe("Ignore the cache and fetch again"),
      register: z
        .boolean()
        .optional()
        .describe("Register the library in fp-lib-table (default true when projectPath is given)"),
      scope: z.enum(["project", "global"]).optional().describe("Library table to register in"),
      courtyardMargin: z.number().optional().describe("Courtyard margin in mm (default 0.25)"),
      seat: z
        .boolean()
        .optional()
        .describe(
          "Seat the model on the board by its STEP geometry: terminals on the pads, pins/pegs in holes below the board (default true; false keeps EasyEDA's z offset)",
        ),
      recentre: z
        .boolean()
        .optional()
        .describe(
          "Apply EasyEDA's model offset to the STEP's XY bounding-box centre, as EasyEDA does, not to the STEP origin (default true)",
        ),
      renamePads: z
        .boolean()
        .optional()
        .describe(
          "Split combined pads (A1B12 -> A1 + B12) and name mounting pads MP/SH (default true); false keeps EasyEDA's numbers",
        ),
      mountPadName: z
        .string()
        .optional()
        .describe("Number for mounting/shell pads (default MP; SH on a USB-C receptacle)"),
      symbol: z
        .string()
        .optional()
        .describe(
          "KiCad symbol 'Lib:Name' whose pin numbers the pads get, e.g. 'Connector:USB_C_Receptacle_USB2.0_16P' or 'Switch:SW_Push'",
        ),
      stockFootprint: z
        .string()
        .optional()
        .describe(
          "KiCad footprint 'Lib:Name' (or .kicad_mod path) to match the pads against by position when symbol is given",
        ),
      padMap: z
        .record(z.string(), z.union([z.string(), z.array(z.string())]))
        .optional()
        .describe(
          "Explicit renumbering {EasyEDA pad number: new number or list of stacked numbers}, applied before anything else",
        ),
      matchTolerance: z
        .number()
        .min(0)
        .optional()
        .describe(
          "Largest pad-centre mismatch for the stock-footprint position match, mm (default 0.6)",
        ),
    },
    async (args: Record<string, unknown>) => {
      const result = await callKicadScript("import_lcsc_footprint", args);
      return formatKicadResult(result);
    },
  );

  server.tool(
    "import_lcsc_symbol",
    `Fetch an LCSC part's EasyEDA schematic symbol and write it into a project .kicad_sym (default <project>/LCSC.kicad_sym, nickname LCSC), registering the library in the project's sym-lib-table if needed. Pins keep EasyEDA's numbers, names, electrical types (undefined -> passive) and sides, on a 100 mil grid; the body is EasyEDA's rectangle (or a box around the pins). Properties: Reference (EasyEDA prefix), Value (part number), Footprint (the footprint import_lcsc_footprint wrote for the same LCSC part, if any), Datasheet (LCSC page), Description, LCSC. Multi-unit EasyEDA symbols become one KiCad unit each.
Pin numbers follow import_lcsc_footprint's default pad renaming so symbol and footprint agree: combined 'A1B12' pins become stacked A1/B12 pins, mounting/shell pins one MP (SH on USB-C) pin; renamePins:false keeps EasyEDA's numbers.
Same cache, 6-per-minute pacing and list form as import_lcsc_footprint ({imported, failed, results:[{lcsc, success, symbol, footprint, pins, message}]}).`,
    {
      lcsc: z
        .union([z.string(), z.array(z.string()).min(1)])
        .describe("LCSC part number, e.g. 'C165948', or a list of them"),
      library: z
        .string()
        .optional()
        .describe(
          "Target .kicad_sym (absolute or project-relative path) or a nickname from the project's sym-lib-table (default <project>/LCSC.kicad_sym, nickname LCSC)",
        ),
      projectPath: z
        .string()
        .optional()
        .describe(".kicad_pro or project directory (for the default library and registration)"),
      name: z.string().optional().describe("Symbol name (default: the manufacturer part number)"),
      reference: z
        .string()
        .optional()
        .describe("Reference prefix (default EasyEDA's, e.g. U, J, SW)"),
      footprint: z
        .string()
        .optional()
        .describe(
          "Footprint property 'Lib:Name' (default: the footprint imported for this LCSC part in footprintLibrary)",
        ),
      footprintLibrary: z
        .string()
        .optional()
        .describe(
          "Footprint library searched for the part's imported footprint (default <project>/LCSC.pretty)",
        ),
      renamePins: z
        .boolean()
        .optional()
        .describe(
          "Rename pins like import_lcsc_footprint renames pads (default true); false keeps EasyEDA's numbers",
        ),
      mountPadName: z
        .string()
        .optional()
        .describe("Number for the mounting/shell pin (default MP; SH on a USB-C receptacle)"),
      overwrite: z.boolean().optional().describe("Replace an existing symbol of the same name"),
      refresh: z.boolean().optional().describe("Ignore the cache and fetch again"),
      register: z
        .boolean()
        .optional()
        .describe("Register the library in sym-lib-table (default true when projectPath is given)"),
      scope: z.enum(["project", "global"]).optional().describe("Library table to register in"),
      maxWaitSeconds: z
        .number()
        .min(0)
        .optional()
        .describe("Longest wait for a free EasyEDA request slot, seconds (default 65)"),
    },
    async (args: Record<string, unknown>) => {
      const result = await callKicadScript("import_lcsc_symbol", args);
      return formatKicadResult(result);
    },
  );

  server.tool(
    "check_3d_models",
    `Audit the board's 3D models (read-only; reads the saved board, the loaded one by default). missing[].fix names localize_footprint for a stock footprint whose STEP KiCad does not ship. alignment:true also checks each placed STEP model against the board top and the courtyard (as check_3d_alignment; reply.alignment). Per footprint: no model, a model path that resolves to a file the way KiCad resolves it (KICAD10_3DMODEL_DIR and older KICADn_3DMODEL_DIR/KISYS3DMOD variables -> KiCad's 3dmodels folder, KIPRJMOD, kicad_common.json path variables, environment variables, project-relative paths; a missing .wrl with a .step of the same name counts), or a model file that is missing / uses an undefined variable. Many KiCad 10 stock footprints reference STEP files the stock library does not ship (e.g. Jack_3.5mm_PJ320D_Horizontal, USB_C_Receptacle_HRO_TYPE-C-31-M-12).
Summary first: {counts{footprints, ok, missing, unresolved, none, hidden}, missing:[{footprint, model, expected?, unresolvedVariables?, count, refs}], noModel:[{footprint, count, refs}]} grouped by model/footprint, first limit groups; detail:'full' adds every footprint.`,
    {
      boardPath: z.string().optional().describe(".kicad_pcb (default: the loaded board)"),
      projectPath: z.string().optional().describe(".kicad_pro or project directory"),
      refs: z.array(z.string()).optional().describe("Only these references"),
      includeBoardOnly: z
        .boolean()
        .optional()
        .describe("Include board-only footprints (logos, fiducials; default false)"),
      detail: z.enum(["summary", "full"]).optional().describe("full: list every footprint"),
      limit: z.number().int().min(0).optional().describe("Groups listed per section (default 10)"),
      alignment: z
        .boolean()
        .optional()
        .describe(
          "Also check placed STEP models: seat vs the board top, XY bounds vs the courtyard (default false)",
        ),
      tolerance: z
        .number()
        .min(0)
        .optional()
        .describe("alignment: XY overhang beyond the courtyard flagged, mm (default 0.5)"),
      zTolerance: z
        .number()
        .min(0)
        .optional()
        .describe("alignment: seat above/below the board top flagged, mm (default 0.25)"),
    },
    async (args: Record<string, unknown>) => {
      const result = await callKicadScript("check_3d_models", args);
      return formatKicadResult(result);
    },
  );

  server.tool(
    "attach_lcsc_models",
    `Attach EasyEDA's STEP model to footprints by their LCSC number. The model is placed by matching the EasyEDA land pattern's pads to the KiCad footprint's pads BY NUMBER (rotation in 90 deg steps + offset; numbers break symmetric outlines such as a 2x8 header that matches itself rotated 180 deg); a fit worse than tolerance, too few common pad numbers or an ambiguous fit is reported, not guessed.
The model's XY offset is applied to the STEP's bounding-box centre, as EasyEDA does (recentre; MCP_ISSUES #53: jacks/connectors sat 1.5-5.5 mm off), and its z offset seats it on the board from the STEP geometry: the lowest model point over an SMD pad rests on the board top, pins and pegs in holes go below (seat; EasyEDA's own z left the SATA housing floating 2.9 mm). result.seat{z, by, pinsBelow, zFrom}.
Library mode (footprintPath: a .kicad_mod or a .pretty folder): downloads the STEP into <library>.3dshapes (or modelDir) and writes the model into each footprint file; the LCSC number comes from the footprint's LCSC property, lcsc (one file) or lcsc {footprintName: 'C123'}. Board mode (boardPath + refs): computes offset/rotate for placed footprints and downloads the STEP into <project>/LCSC.3dshapes, without editing the board (apply with add_component_3d_model). onlyMissing (default true) skips footprints whose model already resolves. EasyEDA requests are cached and paced like import_lcsc_footprint. Check the result in the 3D viewer.
A part EasyEDA has no 3D model for is skipped (model:'none', counted in counts.noModel and named in the message), not failed. A footprint import_lcsc_footprint wrote whose pads were renumbered (MP/SH, stacked A1/B12, symbol pins) is matched by position when its numbers do not match (match.method 'position').
Returns {counts{footprints, done, skipped, noModel, failed}, results:[{footprint|ref, lcsc, status, model: written|computed|none|failed, match{matched, theta, residual, method?}, offset, rotate, modelFile, error?}]}.`,
    {
      footprintPath: z
        .string()
        .optional()
        .describe("A .kicad_mod file or a .pretty folder (library mode: writes the files)"),
      boardPath: z
        .string()
        .optional()
        .describe(".kicad_pcb (board mode: computes only, never edits the board)"),
      projectPath: z
        .string()
        .optional()
        .describe("Project directory/.kicad_pro (model paths are written relative to it)"),
      refs: z.array(z.string()).optional().describe("Board mode: only these references"),
      lcsc: z
        .union([z.string(), z.record(z.string(), z.string())])
        .optional()
        .describe(
          "LCSC number for a single footprint file, or {footprint name or ref: LCSC} (default: each footprint's LCSC property)",
        ),
      modelDir: z.string().optional().describe("Folder for the downloaded STEP files"),
      onlyMissing: z
        .boolean()
        .optional()
        .describe("Skip footprints whose 3D model already resolves (default true)"),
      replaceExisting: z
        .boolean()
        .optional()
        .describe("Remove the footprint's other model entries (default false: keep them)"),
      tolerance: z
        .number()
        .optional()
        .describe("Largest pad-centre mismatch accepted, mm (default 0.3)"),
      seat: z
        .boolean()
        .optional()
        .describe(
          "Seat the model on the board by its STEP geometry: terminals on the pads, pins/pegs in holes below the board (default true; false keeps EasyEDA's z offset)",
        ),
      recentre: z
        .boolean()
        .optional()
        .describe(
          "Apply EasyEDA's model offset to the STEP's XY bounding-box centre, as EasyEDA does, not to the STEP origin (default true)",
        ),
      dryRun: z.boolean().optional().describe("Compute the placement only: no download, no write"),
      refresh: z.boolean().optional().describe("Ignore the EasyEDA cache and fetch again"),
      maxWaitSeconds: z
        .number()
        .min(0)
        .optional()
        .describe("Longest wait for a free EasyEDA request slot, seconds (default 65)"),
      limit: z.number().int().min(0).optional().describe("Results listed (default 20)"),
    },
    async (args: Record<string, unknown>) => {
      const result = await callKicadScript("attach_lcsc_models", args);
      return formatKicadResult(result);
    },
  );

  server.tool(
    "check_3d_alignment",
    `Check that placed 3D models sit where the part is (read-only; reads the saved board, the loaded one by default; MCP_ISSUES #53). For each footprint whose model is a STEP file, the model's bounds are computed in KiCad's own model transform (offset, rotation, scale; matches kicad-cli's GLB export) from the STEP's B-rep vertices and arcs, and compared with:
- the board top (z): the seat is the lowest model point over an SMD pad (terminals rest on their pads), else the lowest point that is not a pin or peg standing in a hole. floats / sinks when it is more than zTolerance above / below the board; z.suggestedOffsetZ is the model z offset that seats it;
- the courtyard (XY): outsideCourtyard{x-,x+,y-,y+} (footprint frame, mm beyond the courtyard) when the model's XY bounds leave it by more than tolerance; centreOffset hints at an XY offset error.
VRML-only models, missing files and footprints without a model are listed as unchecked. Summary first: {counts{footprints, ok, misaligned, unchecked, floats, sinks, outsideCourtyard}, misaligned:[{ref, footprint, model, issues, z{seat, by, top, pinsBelow?, bodyBelow?, suggestedOffsetZ?}, outsideCourtyard?, centreOffset?}], unchecked:[{ref, reason}]}; detail:'full' adds every footprint.`,
    {
      boardPath: z.string().optional().describe(".kicad_pcb (default: the loaded board)"),
      projectPath: z.string().optional().describe(".kicad_pro or project directory"),
      refs: z.array(z.string()).optional().describe("Only these references"),
      tolerance: z
        .number()
        .min(0)
        .optional()
        .describe("XY overhang beyond the courtyard flagged, mm (default 0.5)"),
      zTolerance: z
        .number()
        .min(0)
        .optional()
        .describe("Seat above/below the board top flagged, mm (default 0.25)"),
      includeBoardOnly: z
        .boolean()
        .optional()
        .describe("Include board-only footprints (default false)"),
      detail: z.enum(["summary", "full"]).optional().describe("full: every footprint"),
      limit: z.number().int().min(0).optional().describe("Items listed (default 10)"),
    },
    async (args: Record<string, unknown>) => {
      const result = await callKicadScript("check_3d_alignment", args);
      return formatKicadResult(result);
    },
  );

  server.tool(
    "localize_footprint",
    `Copy a stock footprint into a project library and give it the LCSC part's EasyEDA 3D model, then repoint the design to the copy (wishlist; for footprints whose STEP KiCad 10 does not ship, named in check_3d_models missing[].fix). Steps: copy libId's .kicad_mod into toLibrary (a project nickname or .pretty path; registered in the project's fp-lib-table when new), optionally as newName; attach the EasyEDA STEP with attach_lcsc_models (pad-matched, recentred, seated; replaces the stock model reference); set the lib id and 3D model of every board footprint using libId (the board file is edited and the loaded board reloaded from it; refused while the loaded board has unsaved edits); set the Footprint field of every placed schematic symbol naming libId in every sheet. The LCSC number comes from lcsc, else from a board footprint or schematic symbol that uses libId. dryRun reports the plan.
Returns {footprint, path, lcsc, lcscFrom, model{status, offset, rotate, seat, recentred}, board{footprints, refs, updated}, schematic{files, symbols, refs, updated}, registration?, warnings?}.`,
    {
      libId: z
        .string()
        .describe(
          "Stock footprint 'Library:Name', e.g. 'Package_DFN_QFN:QFN-48-1EP_6x6mm_P0.4mm_EP4.6x4.6mm'",
        ),
      toLibrary: z
        .string()
        .describe(
          "Project library nickname (from fp-lib-table, or new: <project>/<name>.pretty) or a .pretty path",
        ),
      lcsc: z
        .string()
        .optional()
        .describe("LCSC part number for the 3D model (default: from the design)"),
      newName: z.string().optional().describe("Name of the copy (default: the stock name)"),
      projectPath: z.string().optional().describe(".kicad_pro or project directory"),
      boardPath: z
        .string()
        .optional()
        .describe(".kicad_pcb to repoint (default: the project's / loaded board)"),
      schematicPath: z
        .string()
        .optional()
        .describe(
          "A sheet of the project (its folder's sheets are repointed; default the project folder)",
        ),
      attachModel: z.boolean().optional().describe("Attach the EasyEDA model (default true)"),
      updateBoard: z.boolean().optional().describe("Repoint the board footprints (default true)"),
      updateSchematic: z
        .boolean()
        .optional()
        .describe("Repoint the schematic symbols (default true)"),
      overwrite: z.boolean().optional().describe("Replace an existing copy of the same name"),
      register: z
        .boolean()
        .optional()
        .describe("Register a new library in the project fp-lib-table (default true)"),
      dryRun: z.boolean().optional().describe("Report the plan only"),
      refresh: z.boolean().optional().describe("Ignore the EasyEDA cache and fetch again"),
      maxWaitSeconds: z
        .number()
        .min(0)
        .optional()
        .describe("Longest wait for a free EasyEDA request slot, seconds (default 65)"),
    },
    async (args: Record<string, unknown>) => {
      const result = await callKicadScript("localize_footprint", args);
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
  // ---- Sync workstream: pin map, footprint comparison, variant check, part swap ----

  server.tool(
    "pin_map",
    "Pad number -> [pin name, pin type, net] of one part, from the schematic (kicad-cli's netlist, " +
      "as KiCad's Update PCB uses it; MCP_ISSUES #126), with the loaded board's pads checked " +
      "beside it: board{pads, padsWithoutPin, pinsWithoutPad, netDiffers, padPinNamesStale}. " +
      "Reply: {reference, value, footprint, pinCount, columns:[name,type,net], pins:{'1':[...]}}.",
    {
      reference: z.string().describe("Reference designator, e.g. 'U901'"),
      schematicPath: z
        .string()
        .optional()
        .describe("Root schematic (default: the loaded board's .kicad_sch)"),
      boardPath: z.string().optional().describe("Board whose project to use (default: loaded)"),
      pads: z.array(z.string()).optional().describe("Only these pad numbers"),
      board: z
        .boolean()
        .optional()
        .describe("Check the loaded board's pads against the pins (default true)"),
    },
    async (args: Record<string, unknown>) => {
      const result = await callKicadScript("pin_map", args);
      return formatKicadResult(result);
    },
  );

  server.tool(
    "compare_footprints",
    "Compare footprint b against a pad by pad (MCP_ISSUES #135, wishlist #21/#27). Each is " +
      "'Lib:Name', a .kicad_mod path, or a board reference ('board:J1' or 'J1', brought back to its " +
      "library frame). b is turned in 90 degree steps and shifted for the best fit (pads matched by " +
      "number when they share numbers, else by position); pads off by more than thresholdMm and " +
      "size/drill/shape/type differences are flagged, graphics (silk/fab/courtyard outline sizes) and " +
      "3D models compared. Reply: {same, message, alignment{rotation, shiftMm, matchedBy}, " +
      "pads{a, b, matched, onlyInA, onlyInB, maxOffsetMm, renumbered?}, flaggedCount, flagged[{pad, " +
      "offset, offsetMm, differences}], layers (changed only), models?}; pairs with detail='full'.",
    {
      a: z.string().describe("Reference footprint: 'Lib:Name', .kicad_mod path or board reference"),
      b: z.string().describe("Footprint to check against a (same forms)"),
      thresholdMm: z.number().optional().describe("Pad offset that is flagged, mm (default 0.2)"),
      align: z
        .boolean()
        .optional()
        .describe("Find the best rotation/shift first (default true); false compares in place"),
      projectPath: z
        .string()
        .optional()
        .describe(".kicad_pro or project directory for the fp-lib-table (default: loaded board's)"),
      limit: z.number().optional().describe("Flagged pads listed (default 10)"),
      detail: z.enum(["summary", "full"]).optional().describe("'full' adds every pad pair"),
    },
    async (args: Record<string, unknown>) => {
      const result = await callKicadScript("compare_footprints", args);
      return formatKicadResult(result);
    },
  );

  server.tool(
    "check_variant",
    "Check a candidate LCSC part before swapping it in for an out-of-stock one (wishlist #24): " +
      "the current symbol's pins against the candidate's EasyEDA symbol pin by pin (pins{same, " +
      "onlyCurrent, onlyCandidate, nameDiffers}); the candidate's EasyEDA footprint, imported into a " +
      "scratch library (renumbered to the current symbol), against the current footprint pad by pad " +
      "(footprint{same, pads, flagged}); stock and unit price (live when the fab tools provide a live " +
      "stock helper, else the local JLC catalogue with its date: stockSource, cacheDate); and the " +
      "catalogue attributes that differ (attributeDifferences, e.g. flash/RAM of an MCU). Writes " +
      "nothing to the project.",
    {
      reference: z.string().describe("Reference of the part to replace, e.g. 'U201'"),
      newLcsc: z.string().describe("Candidate LCSC number, e.g. 'C114410'"),
      currentLcsc: z
        .string()
        .optional()
        .describe("Current LCSC number (default: the symbol's LCSC field)"),
      quantity: z.number().optional().describe("Order quantity for the unit price (default 1)"),
      liveStock: z
        .boolean()
        .optional()
        .describe("Use a live stock helper when available (default true)"),
      refresh: z.boolean().optional().describe("Fetch the candidate from EasyEDA again"),
      schematicPath: z.string().optional().describe("Root schematic (default: the loaded board's)"),
      boardPath: z.string().optional().describe("Board whose project to use (default: loaded)"),
    },
    async (args: Record<string, unknown>) => {
      const result = await callKicadScript("check_variant", args);
      return formatKicadResult(result);
    },
  );

  server.tool(
    "swap_part",
    "Change one part everywhere in one call (wishlist #24, MCP_ISSUES #139): value, LCSC field " +
      "and/or footprint on every unit of the symbol in the schematic sheets, on the design board " +
      "(footprint swapped keeping place, side, rotation, lock, fields and pad nets) and on every " +
      "board derived from it: split copies and panels found through <board>.kicad_mcp.json files " +
      "that name their source boards, plus derivedBoards. Footprints on derived boards are matched by " +
      "symbol path, then reference. Reply: {schematic{files, units, sharedWith?}, boards[{board, " +
      "role, footprints, changed, saved, droppedPadNets?}], needsRebuild (fab_package per changed " +
      "board, copper checks after a footprint swap), warnings}. dryRun previews on copies read from " +
      "disk.",
    {
      reference: z.string().describe("Reference designator, e.g. 'U201'"),
      value: z.string().optional().describe("New value"),
      lcsc: z.string().optional().describe("New LCSC number"),
      footprint: z.string().optional().describe("New footprint 'Lib:Name'"),
      lcscField: z
        .string()
        .optional()
        .describe("Field name for the LCSC number (default: the symbol's existing one, else LCSC)"),
      derivedBoards: z
        .array(z.string())
        .optional()
        .describe("More derived board files to update (absolute paths)"),
      dryRun: z.boolean().optional().describe("Report what would change; write nothing"),
      schematicPath: z.string().optional().describe("Root schematic (default: the loaded board's)"),
      boardPath: z.string().optional().describe("Design board (default: the loaded one)"),
    },
    async (args: Record<string, unknown>) => {
      const result = await callKicadScript("swap_part", args);
      return formatKicadResult(result);
    },
  );
}
