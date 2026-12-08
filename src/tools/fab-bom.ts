/**
 * BOM / sourcing, fabrication package, snapshots / undo and the pcbnew script
 * escape hatch (MCP_ISSUES S4, S5, F3, I1, I3).
 *
 * Python side: python/commands/{bom_tools,jlc_sourcing,fab_package,snapshots,
 * script_runner}.py.
 */

import { McpServer } from "@modelcontextprotocol/sdk/server/mcp.js";
import { z } from "zod";
import { formatKicadResult } from "./tool-response.js";

const matchSchema = z
  .object({
    value: z
      .union([z.string(), z.array(z.string())])
      .optional()
      .describe("Exact Value field (or any of a list)"),
    valueRegex: z.string().optional().describe("Regex that must match the whole Value"),
    footprint_contains: z
      .string()
      .optional()
      .describe("Case-insensitive substring of the Footprint field, e.g. 'R_0603'"),
    ref_regex: z
      .string()
      .optional()
      .describe("Regex that must match a whole reference, e.g. 'J(1|2|7)'"),
    lib_id: z.string().optional().describe("Exact symbol lib id, e.g. 'Device:R'"),
  })
  .describe("All given conditions must hold (AND). At least one is required.");

const setSchema = z
  .record(z.string(), z.union([z.string(), z.boolean(), z.number()]))
  .describe(
    "Fields to set: any field name -> string (e.g. LCSC, MPN, Value, Footprint; 'LCSC' updates an " +
      "existing 'LCSC Part #'-style field in place), plus the flags dnp, in_bom, on_board, " +
      "exclude_from_sim, in_pos_files -> true/false.",
  );

const constraintsSchema = z
  .object({
    value: z
      .string()
      .optional()
      .describe("Part value in any notation: '10k', '4k7', '100nF', '4.7uH', '12MHz'"),
    tolerance: z.string().optional().describe("Maximum tolerance, e.g. '1%'"),
    voltage: z.string().optional().describe("Minimum voltage rating, e.g. '25V'"),
    package: z
      .string()
      .optional()
      .describe("JLC package name, exact ('0603', 'SOT-23-5') or a glob ('SOT-23*')"),
    subcategory: z
      .string()
      .optional()
      .describe("JLC subcategory, e.g. 'Chip Resistor - Surface Mount' (default: the lcsc part's)"),
    basicOnly: z.boolean().optional().describe("Only Basic parts"),
    noFeeOnly: z.boolean().optional().describe("Only Basic or Preferred parts (no loading fee)"),
    minStock: z.number().int().optional().describe("Minimum stock"),
    attributes: z
      .record(z.string(), z.string())
      .optional()
      .describe("Extra catalog attributes that must match, e.g. {'Temperature Coefficient':'X7R'}"),
  })
  .describe("Parametric filters; any given value/tolerance/voltage replaces the reference's");

export function registerFabBomTools(server: McpServer, callKicadScript: Function) {
  server.tool(
    "apply_property_map",
    `Bulk-set symbol fields and flags across the WHOLE schematic hierarchy from a list of rules (MCP_ISSUES S4; replaces lcsc_map-style scripts).
Each rule is {match: {value?, valueRegex?, footprint_contains?, ref_regex?, lib_id?}, set: {LCSC?: "C25804", <field>: "text", dnp?: bool, in_bom?: bool, on_board?: bool, exclude_from_sim?: bool}}.
Rules apply in order to every non-power symbol; all matching rules apply (later ones win) unless firstMatchOnly. Idempotent: values already set are not rewritten, so a second run changes nothing. All sheets are written atomically (all or none).
Returns {changedParts, changed:[{refs, sheet, changes:{field:[old,new]}}], rules:[{index, matched, refs, warning?}], unmatched:[{ref,value,footprint}] (no rule matched), missingLcsc:[...] (BOM parts, not DNP, still without an LCSC number), sheetsChanged}.`,
    {
      schematicPath: z
        .string()
        .describe(
          "Root .kicad_sch (any sheet of the project, a .kicad_pro or project dir also works)",
        ),
      rules: z
        .array(z.object({ match: matchSchema, set: setSchema, name: z.string().optional() }))
        .describe("Rules applied in order"),
      dryRun: z
        .boolean()
        .optional()
        .describe("Report what would change without writing (default false)"),
      firstMatchOnly: z
        .boolean()
        .optional()
        .describe(
          "Apply only the first matching rule per part, like a lookup table (default false)",
        ),
    },
    async (args: Record<string, unknown>) => {
      const result = await callKicadScript("apply_property_map", args);
      return formatKicadResult(result);
    },
  );

  server.tool(
    "jlc_bom_report",
    `JLCPCB assembly cost/stock review of a BOM (MCP_ISSUES S5). Groups parts by LCSC number and, per line, reports basic / preferred / extended, stock vs qtyPerBoard x boards, unit price at that quantity, the extended-part loading fee, and fee-free (basic/preferred) alternatives in the same package whose parameters are compatible (value equal; tolerance, voltage, power, current, dielectric equal or better). ICs and other parts without a parametric class get no automatic suggestion; every extended line gets a priced swap (deltaUnit, deltaTotal, netSaving incl. the fee) or a noSwapReason. Reads the local JLC catalog read-only (run download_jlcpcb_database first). Every stock verdict carries its data date (stock{source, catalogDate, catalogAgeDays, liveCheckedAt?, verdict, stale}); a catalog older than 3 days is never reported as a plain '0 short'. liveStock:true checks stock, library type and price of every line (and of the swap candidates) against JLC's live parts search (one polite request per part, cached 1 h; offline falls back to the catalog and says so). Extended parts used 1-4 times per board are listed in handSolderCandidates (the fee vs. hand-soldering).
Also warns when one LCSC number appears under different values/footprints (JLC matches BOM rows by LCSC number; split rows show Qty 0 and are not placed), and flags parts JLC Economic PCBA refuses (status 'standard_only': SMD aluminium electrolytic caps, through-hole parts) with the suggestion to hand-solder them or order Standard PCBA.
Source: schematicPath (DNP / not-in-BOM parts skipped, 'exclude' refs left out as hand-soldered) or bom rows [{lcsc, refs?, qty?, value?, footprint?}].
Returns {totals:{lines, parts, boards, basicLines, preferredLines, extendedLines, loadingFee ($), partsCost ($), stockShort, notFound, potentialFeeSaving, standardOnlyLines, lcscConflicts}, lines:[{lcsc, refs, qtyTotal, libraryType, fee, stock, stockOk, unitPrice, status, assemblyClass?, alternatives:[{lcsc, libraryType, mfr, stock, unitPrice, attributes}]}], lcscConflicts:[{lcsc, values, footprints, refs}], warnings?, missingLcsc}. detail=summary (default) lists only lines needing attention.`,
    {
      schematicPath: z.string().optional().describe("Root .kicad_sch of the design"),
      bom: z
        .array(
          z.object({
            lcsc: z.string().optional(),
            refs: z.union([z.string(), z.array(z.string())]).optional(),
            qty: z.number().int().optional(),
            value: z.string().optional(),
            footprint: z.string().optional(),
          }),
        )
        .optional()
        .describe("BOM rows instead of a schematic"),
      boards: z.number().int().optional().describe("Number of boards assembled (default 1)"),
      extendedFee: z
        .number()
        .optional()
        .describe("Loading fee per unique extended part in USD (default 3)"),
      alternatives: z
        .number()
        .int()
        .optional()
        .describe("Max suggested alternatives per line, 0 to skip (default 3)"),
      exclude: z.array(z.string()).optional().describe("Refs left out of assembly (hand-soldered)"),
      detail: z
        .enum(["summary", "full"])
        .optional()
        .describe(
          "summary (default): byStatus counts and the first `limit` lines needing attention, worst first (refs capped, alternatives without attributes); full: every line (saved to a file when over ~20 KB)",
        ),
      limit: z
        .number()
        .int()
        .min(0)
        .optional()
        .describe("Lines (and missing-LCSC parts) listed in the summary view (default 10)"),
      dbPath: z.string().optional().describe("Catalog file to use instead of the default"),
      liveStock: z
        .boolean()
        .optional()
        .describe(
          "Check stock/price/library type live at JLC (default false: the local catalog, with its date)",
        ),
    },
    async (args: Record<string, unknown>) => {
      const result = await callKicadScript("jlc_bom_report", args);
      return formatKicadResult(result);
    },
  );

  server.tool(
    "jlc_find_alternative",
    `Parametric JLCPCB part search (MCP_ISSUES S5). With lcsc: finds drop-in replacements for that part (same subcategory and package, compatible parameters). With constraints only: searches a subcategory/package by value, tolerance, voltage, stock and library type. Fee-free parts rank first, then stock, then price. Read-only.
Returns {reference?, filters:{subcategory, package, library, parametricClass}, count, alternatives:[{lcsc, libraryType, mfr, package, stock, unitPrice, attributes, notes?}]}. notes say when no parametric class exists (check the datasheet).`,
    {
      lcsc: z.string().optional().describe("Reference part, e.g. 'C25804'"),
      constraints: constraintsSchema.optional(),
      limit: z.number().int().optional().describe("Max results (default 10, max 100)"),
      quantity: z
        .number()
        .int()
        .optional()
        .describe("Quantity for price break and stock (default 1)"),
      dbPath: z.string().optional().describe("Catalog file to use instead of the default"),
    },
    async (args: Record<string, unknown>) => {
      const result = await callKicadScript("jlc_find_alternative", args);
      return formatKicadResult(result);
    },
  );

  server.tool(
    "fab_package",
    `One-call JLCPCB fabrication package (MCP_ISSUES F3). Writes into outputDir: gerbers/ (all copper, mask, paste, silk, Edge.Cuts, job file, Excellon PTH/NPTH + Gerber X2 drill maps) and <board>_gerbers_JLCPCB.zip (only this run's plot files: files earlier runs wrote into gerbers/ are replaced, any other file there is named in a warning and never zipped or counted); <board>_BOM_JLCPCB.csv (Comment, Designator, Footprint, LCSC Part #; one row per LCSC number, with a warning when one number appears under several values/footprints); <board>_CPL_JLCPCB.csv (Designator, Mid X, Mid Y, Layer, Rotation, from kicad-cli pos, mm) with the JLC rotation-correction table applied (SOT-23 +180, QFN/SOIC/TSSOP +270, ...; configurable, every correction is listed; footprints imported from EasyEDA/LCSC are already in JLC orientation and get no table correction); <board>_HAND_SOLDER_parts.csv (every handSolder ref: not assembled, still listed with LCSC; DNP ones marked DNP; unknown refs warned about); <board>-pos.csv; <board>_fab_report.json.
Warnings list every QFN/DFN/BGA/QFP/LGA and polarised 2-pin part (diodes, LEDs, polarised caps, marked inductors) to verify in JLC's placement preview (rotationVerify), and parts Economic PCBA refuses (SMD aluminium electrolytics, THT; parts on both sides). Parts the footprint-name table turned are listed there too (the right correction depends on the LCSC part, MCP_ISSUES #9), each with applied{degrees, rule}. Rotation per part, first that applies: rotationOverrides {ref}, lcscRotationOverrides {LCSC} (the project's table), EasyEDA footprints (none), a small built-in table of parts checked in JLC's preview (rule 'known C...'), easyedaPolarity:'apply' (a diode/polarised cap whose cached EasyEDA symbol numbers the cathode/+ pin 2: +180; by default only suggested in rotationVerify[].suggest), the footprint-name table. rotationOverrides, lcscRotationOverrides, expectedUnconnected, crossBoardNets, parityIgnorePrefixes, handSolder, excludeFromAssembly, boards and offBoardItems are saved in <project>.kicad_mcp.json and reused on later runs; a warning names every saved option reused (persist:false to not save). Blocks when Edge.Cuts holds two or more closed outlines that nothing joins (panelize first; allowSeparateOutlines downgrades it to a warning), and when the board is a panel whose recorded sources changed since panelize (checks.panel with a field/copper diff; rebuild_panel). The stock verdict names its source and date (liveStock:true checks JLC live). Each run is recorded under jlcLastPackage for order_check. Vias left in SMD pads get a fab-option note (checks.viaInPad.fabOption: JLC POFV, filled & capped, with its cost impact for the layer count).
Also runs the fee/stock report (jlc_bom_report), DRC (project rules, schematic parity, saved zone fills) and ERC, re-checks stored assert_connectivity sets and schematic/board parity. Unconnected items on cross-board nets and parity findings on mechanical footprints (exclude_from_bom + exclude_from_pos_files, or parityIgnorePrefixes) are reported as accepted, not blockers. Counts vias inside SMD pads (counts.viaInPad, checks.viaInPad; a warning, not a blocker; exposed/thermal pads exempt). An explicit boardPath is always the board packaged (e.g. a panel), even with projectPath; the message names it. Reads the SAVED board and schematic; never modifies the design. Takes up to a few minutes on large boards.
Returns {readyToOrder, blockers[], warnings[], files{gerberZip, gerberDir, gerberFiles, bom, cpl, handSolder, pos, report}, counts{bomLines, assembledParts, cplRows, handSolderLines, gerberFiles, drillFiles, viaInPad, missingLcsc, lcscConflicts, standardOnlyLines, rotationVerify, easyedaFootprints}, rotationCorrections[{ref, package, kicad, jlc, rule}] (first limit), rotationVerify[{ref, package, reason}], rotationOverrides, settings, fees{totals, byStatus, lines}, checks{drc{..., accepted, crossBoardNets}, erc, connectivity, parity{..., ignoredMechanical}, viaInPad{flagged, drillInside, touching, sameNet, otherNet}}, assembly (counts)}; detail:'full' for the whole report.`,
    {
      fab: z.enum(["jlcpcb"]).optional().describe("Fabricator (only jlcpcb)"),
      boardPath: z
        .string()
        .optional()
        .describe(
          ".kicad_pcb to package (default: from projectPath); wins over projectPath's board",
        ),
      projectPath: z.string().optional().describe(".kicad_pro or project directory"),
      schematicPath: z.string().optional().describe("Root .kicad_sch (default: the project's)"),
      outputDir: z.string().describe("Output directory (created if missing)"),
      options: z
        .object({
          handSolder: z
            .array(z.string())
            .optional()
            .describe("Refs to keep out of assembly but list in the hand-solder parts file"),
          excludeFromAssembly: z
            .array(z.string())
            .optional()
            .describe("Refs to leave out of BOM/CPL entirely"),
          rotationOverrides: z
            .record(z.string(), z.number().nullable())
            .optional()
            .describe(
              "Per-ref rotation correction in degrees, e.g. {U7: 0, D3: 180} (replaces the table for that ref). Merged into the overrides saved in <project>.kicad_mcp.json and reused on later runs; null removes a saved one",
            ),
          lcscRotationOverrides: z
            .record(z.string(), z.number().nullable())
            .optional()
            .describe(
              "Per-LCSC-part rotation correction in degrees, e.g. {C7420330: 180}, for every ref with that LCSC number (a ref override wins). The project's own table: saved in <project>.kicad_mcp.json; null removes an entry",
            ),
          easyedaPolarity: z
            .enum(["suggest", "apply", "off"])
            .optional()
            .describe(
              "Diodes/LEDs/polarised caps whose cached EasyEDA symbol numbers the cathode/+ pin 2 (JLC's model likely turned 180): suggest (default, rotationVerify[].suggest), apply (+180 in the CPL) or off",
            ),
          expectedUnconnected: z
            .array(z.union([z.string(), z.array(z.string())]))
            .optional()
            .describe(
              "Nets (names or globs like '/RIBBON_*') whose DRC unconnected items are expected, e.g. nets joined only by a cable. Accepted and reported, not blockers. Saved for later runs",
            ),
          crossBoardNets: z
            .array(z.union([z.string(), z.array(z.string())]))
            .optional()
            .describe(
              "Cross-board links of a panel: net names/globs, or connector ref groups such as ['J701','J801'] (every net reaching pads of two of them is taken). Their unconnected items are accepted. Saved for later runs",
            ),
          parityIgnorePrefixes: z
            .array(z.string())
            .optional()
            .describe(
              "Board-only ref prefixes the schematic parity check ignores, e.g. ['H','MB','FID'] (footprints with exclude_from_bom + exclude_from_pos_files are always ignored). Saved for later runs",
            ),
          persist: z
            .boolean()
            .optional()
            .describe(
              "Save rotationOverrides / lcscRotationOverrides / expectedUnconnected / crossBoardNets / parityIgnorePrefixes / handSolder / excludeFromAssembly / boards / offBoardItems into <project>.kicad_mcp.json, and record the run for order_check (default true)",
            ),
          rotationTable: z
            .union([
              z.enum(["default", "none"]),
              z.array(z.object({ pattern: z.string(), degrees: z.number() })),
            ])
            .optional()
            .describe(
              "Footprint-name regex -> degrees; 'default' (built-in table) or 'none' (also turns off the built-in per-LCSC table)",
            ),
          zip: z.boolean().optional().describe("Zip the Gerber/drill files (default true)"),
          runChecks: z
            .boolean()
            .optional()
            .describe("Run DRC/ERC/parity/connectivity (default true)"),
          boards: z
            .number()
            .int()
            .optional()
            .describe("Board quantity for the stock/fee report (default 5)"),
          extendedFee: z.number().optional().describe("USD per unique extended part (default 3)"),
          alternatives: z
            .number()
            .int()
            .optional()
            .describe("Alternatives per fee line (default 2)"),
          dbPath: z.string().optional().describe("JLC catalog file to use"),
          liveStock: z
            .boolean()
            .optional()
            .describe(
              "Check stock/price live at JLC for every BOM line (default false: the catalog, with its date; order_check wants a live check)",
            ),
          allowSeparateOutlines: z
            .boolean()
            .optional()
            .describe(
              "Several unjoined board outlines are a warning, not a blocker (e.g. ordered as separate designs)",
            ),
          offBoardItems: z
            .array(
              z.object({
                item: z.string(),
                lcsc: z.string().optional(),
                qtyPerSet: z.number().int().optional(),
                where: z.string().optional(),
                note: z.string().optional(),
              }),
            )
            .optional()
            .describe(
              "Parts bought with the order but not on the board (cables, knobs, battery holders) for buy_list. Saved for later runs",
            ),
          useBoardPlotParams: z
            .boolean()
            .optional()
            .describe("Use the board's own Gerber plot settings instead of the JLC layer set"),
        })
        .optional(),
      timeout: z.number().optional().describe("Per kicad-cli step, seconds (default 600)"),
      detail: z
        .enum(["summary", "full"])
        .optional()
        .describe(
          "summary (default): verdict, files, counts and the first `limit` items of each list (the full report is files.report); full: the whole report inline (as a file path when over ~20 KB)",
        ),
      limit: z
        .number()
        .int()
        .min(0)
        .optional()
        .describe("Items per list in the summary view (default 10)"),
    },
    async (args: Record<string, unknown>) => {
      const result = await callKicadScript("fab_package", args);
      return formatKicadResult(result);
    },
  );

  server.tool(
    "audit_jlc_preview",
    `Check JLC's placement-preview screenshots for rotation and polarity errors (MCP_ISSUES #137, wishlist #23). Each image is mapped to board mm (by the board outline found in the image, or two calibration points); the pin-1 dots (default: magenta/pink, dotColor) of JLC's part models are matched to the parts on the board, and each dot's angle about the part centre is compared with the board's pin 1. Polarity marks (markColor) are checked on diodes (cathode = pad 2? -> + mark) and polarised caps. Parts off by more than toleranceDeg get a suggested correction, merged with the CPL's (cplPath) or the rotation rules' current one: suggestedLcscRotationOverrides {LCSC: deg} for fab_package options.lcscRotationOverrides, and per ref. Records the result under jlcPreviewAudit in <board>.kicad_mcp.json (record:false to skip) for order_check. Needs Pillow and numpy. Read-only.
Returns {counts{parts, matched, ok, off, polarityWrong, noDot}, images[], suggestedLcscRotationOverrides, suggestedRotationOverrides, parts[] (first limit), polarity[]}.`,
    {
      images: z
        .union([
          z.string(),
          z.array(
            z.union([
              z.string(),
              z.object({
                path: z.string(),
                side: z.enum(["top", "bottom"]).optional(),
                calibration: z
                  .object({
                    points: z
                      .array(z.object({ px: z.array(z.number()), mm: z.array(z.number()) }))
                      .describe("Two points: image pixel [x,y] and board mm [x,y]"),
                  })
                  .optional(),
              }),
            ]),
          ),
        ])
        .describe("Screenshot path(s) of JLC's placement preview (PNG/JPG)"),
      boardPath: z.string().describe("The ordered .kicad_pcb"),
      cplPath: z
        .string()
        .optional()
        .describe("The uploaded CPL (default: rotations from fab_package's rules and settings)"),
      side: z.enum(["top", "bottom"]).optional().describe("Side shown (default top)"),
      toleranceDeg: z.number().optional().describe("Angle error still ok (default 20)"),
      refs: z.array(z.string()).optional().describe("Only these refs"),
      dotColor: z
        .object({ rMin: z.number(), bMin: z.number(), gMax: z.number() })
        .partial()
        .optional()
        .describe("RGB thresholds of the pin-1 dot (default r>=190, b>=190, g<=110)"),
      markColor: z
        .object({ rMin: z.number(), bMin: z.number(), gMax: z.number() })
        .partial()
        .optional()
        .describe("RGB thresholds of polarity marks (default: as dotColor)"),
      boardBBoxMm: z
        .array(z.number())
        .optional()
        .describe("[x0, y0, x1, y1] of the board area shown (default: Edge.Cuts bbox)"),
      record: z.boolean().optional().describe("Save the result for order_check (default true)"),
      detail: z.enum(["summary", "full"]).optional(),
      limit: z.number().int().min(0).optional().describe("Parts listed (default 10)"),
    },
    async (args: Record<string, unknown>) =>
      formatKicadResult(await callKicadScript("audit_jlc_preview", args)),
  );

  server.tool(
    "buy_list",
    `Shopping list of what JLC does not fit (wishlist #26): the hand-solder CSV of the last fab_package run plus the project's offBoardItems (cables, knobs, battery holders: saved under fabPackage in <board>.kicad_mcp.json), with quantity = per board x boards + spares, live JLC/LCSC stock and price (catalog fallback, dated), and a verdict per line (ok / SHORT: buy elsewhere / UNSOURCED / buy at <where>). Writes <board>_BUY_LIST.csv and <board>_LCSC_cart.csv (LCSC cart upload: LCSC Part Number, Quantity, Customer Remarks) into the package folder, and records jlcBuyList for order_check.
Returns {counts{lines, lcscCart, unsourced, cartCost}, stock{source, checkedAt}, files{buyList, lcscCart}, lines[] (unsourced first, first limit)}.`,
    {
      boardPath: z.string().describe("The packaged .kicad_pcb"),
      handSolderCsv: z
        .string()
        .optional()
        .describe("Hand-solder CSV (default: the last fab_package run's)"),
      offBoardItems: z
        .array(
          z.object({
            item: z.string(),
            lcsc: z.string().optional(),
            qtyPerSet: z.number().int().optional(),
            where: z.string().optional().describe("Shop when not LCSC, e.g. 'Digikey'"),
            note: z.string().optional(),
          }),
        )
        .optional()
        .describe("Replaces the saved list (saved unless persist:false)"),
      boards: z
        .number()
        .int()
        .optional()
        .describe("Sets ordered (default: fabPackage.boards or 5)"),
      sparesPercent: z.number().optional().describe("Extra per line in % (default 10)"),
      minSpares: z.number().int().optional().describe("At least this many extra (default 1)"),
      liveStock: z.boolean().optional().describe("Live JLC stock/price (default true)"),
      outputDir: z.string().optional().describe("Default: the last package's folder"),
      dbPath: z.string().optional().describe("JLC catalog for the fallback"),
      persist: z.boolean().optional().describe("Save offBoardItems (default true)"),
      record: z.boolean().optional().describe("Record jlcBuyList (default true)"),
      detail: z.enum(["summary", "full"]).optional(),
      limit: z.number().int().min(0).optional().describe("Lines listed (default 15)"),
    },
    async (args: Record<string, unknown>) =>
      formatKicadResult(await callKicadScript("buy_list", args)),
  );

  server.tool(
    "order_check",
    `Order-readiness gate (wishlist #28): READY TO ORDER only when every condition passes, one PASS/FAIL line each: outline (one joined Edge.Cuts outline, or a panel not older than its sources), package (the last fab_package run is newer than the board and found no blocker), stock (that run checked stock live within maxStockAgeHours with nothing short), rotations (an audit_jlc_preview after the package with nothing off and no wrong polarity mark, or rotationsReviewed:true after checking JLC's preview by hand), fees (every extended line has a priced fee-free swap or a reason), hand-solder (a buy_list after the package with every line sourced, or nothing to buy). Reads <board>.kicad_mcp.json; changes nothing except recording rotationsReviewed.
Returns {ready, message (the lines), conditions[{name, ok, line}]}.`,
    {
      boardPath: z.string().describe("The .kicad_pcb to order (the panel, if any)"),
      maxStockAgeHours: z
        .number()
        .optional()
        .describe("Oldest live stock check accepted (default 48)"),
      rotationsReviewed: z
        .boolean()
        .optional()
        .describe("Record that JLC's preview was checked by hand (instead of audit_jlc_preview)"),
      reviewNote: z.string().optional().describe("Note saved with rotationsReviewed"),
    },
    async (args: Record<string, unknown>) =>
      formatKicadResult(await callKicadScript("order_check", args)),
  );

  server.tool(
    "audit_imported_footprints",
    `Pin-map review of every footprint that is not from KiCad's libraries (EasyEDA imports, project-library footprints; MCP_ISSUES #140, wishlist #29). DRC, parity and JLC's placement preview all use the same footprint, so a pad-numbering error (v3: an RGB LED with pads 3/4 swapped) passes every other check; only the maker's top-view drawing shows it. Groups the board's imported footprints by footprint + LCSC, records each review with a hash of the pad geometry (a footprint changed after its review counts as unreviewed again), and with datasheets:true renders, per open part, the datasheet pages most likely to hold the outline/pin drawing (JLC's own PDF copy, then the catalog link) beside a drawing of our pads with their numbers and nets (top view) in outputDir. Record verdicts with reviews:[{ref|footprint|key, verdict: ok|issue|bringup, note}] (issue and bringup need a note). design_audit fails from the preorder stage while any part is unreviewed or changed.
Returns {ok (nothing unreviewed or changed), message, counts {unreviewed, changed, ok, issue, bringup}, parts[{key, footprint, lcsc, refs, status, origin, padCount, sharedNumbers?, note?, files? {footprint, datasheet, pages[], datasheetError?}}], howToReview, outputDir?, recorded?, errors?}.`,
    {
      boardPath: z
        .string()
        .optional()
        .describe("The .kicad_pcb (default: the loaded board, as saved)"),
      refs: z.array(z.string()).optional().describe("Only footprints with these references"),
      reviews: z
        .array(
          z.object({
            ref: z.string().optional().describe("A reference of the footprint group"),
            footprint: z.string().optional().describe("Footprint lib id or name (all its groups)"),
            key: z.string().optional().describe("Group key from parts[].key"),
            verdict: z.enum(["ok", "issue", "bringup"]),
            note: z
              .string()
              .optional()
              .describe("What is wrong / what to check (required for issue, bringup)"),
          }),
        )
        .optional()
        .describe("Record review verdicts in <board>.kicad_mcp.json (pinmapReview)"),
      datasheets: z
        .boolean()
        .optional()
        .describe(
          "Render datasheet drawing pages and our pad drawing for each part (default false)",
        ),
      outputDir: z
        .string()
        .optional()
        .describe("Where the images go (default <board dir>/build/pinmap_review)"),
      onlyOpen: z
        .boolean()
        .optional()
        .describe("Render only unreviewed/changed parts (default true)"),
      refresh: z
        .boolean()
        .optional()
        .describe("Download datasheets again instead of using the cache"),
      pages: z
        .number()
        .int()
        .min(1)
        .max(8)
        .optional()
        .describe("Datasheet pages rendered per part, best-scoring first (default 3)"),
      dpi: z.number().int().min(60).max(300).optional().describe("Render resolution (default 130)"),
      detail: z
        .enum(["summary", "full"])
        .optional()
        .describe("full adds pads and the geometry hash"),
      limit: z.number().int().min(1).optional().describe("Parts listed (default 40)"),
    },
    async (args: Record<string, unknown>) =>
      formatKicadResult(await callKicadScript("audit_imported_footprints", args)),
  );

  server.tool(
    "design_audit",
    `One audit that runs every lesson-learned check at the right stage (wishlist #30): placement (session state, rules files beside the board, ERC, parity, exact body/pad/keep-out conflicts without silk-text noise, courtyards, mechanical rules, fine-pitch escapes, crystal links, decap orientation/distance, imported-footprint pin-map reviews), routing (+ DRC with schematic parity, real opens excluding cross-board cable nets, same-net copper debris, current capacity of power_paths.json, under-width/via-in-pad, standards profile), preorder (+ 3D models, one orderable outline, panel freshness, bring-up list, git) and order (+ order_check on the panel or board). Each check is PASS/WARN/FAIL/INFO/SKIP/ERROR with a one-line result, a fix, and why it exists (which board taught it). A finding FAILs from the check's failsFrom stage and WARNs before it. Counts that may be legitimately non-zero (copper debris, ERC/DRC warnings, current necks, decap distances) compare with the project's baseline: setBaseline:true records the current counts after review, and only a rise fails. Settings in <project>.kicad_mcp.json designAudit {params {checkId: tool params}, baseline, panelPath, skip, last}. Read-only for the design (DRC runs on a copy); takes about 2 minutes on a 400-part board (quick:true skips DRC and route_audit).
Returns {verdict PASS|WARN|FAIL|INCOMPLETE, stage, message (one line per check, worst first), checks[{id, title, status, line, counts?, top?, fix?, why?}], seconds, baselineRecorded?, reportPath?}.`,
    {
      stage: z
        .enum(["placement", "routing", "preorder", "order", "all"])
        .optional()
        .describe("How far the design is (default preorder; all = order)"),
      boardPath: z
        .string()
        .optional()
        .describe("The design .kicad_pcb (default: the loaded board)"),
      schematicPath: z.string().optional().describe("Root schematic (default: beside the board)"),
      panelPath: z
        .string()
        .optional()
        .describe(
          "The panel that will be ordered (saved as designAudit.panelPath; relative to the project)",
        ),
      checks: z.array(z.string()).optional().describe("Run only these check ids (any stage)"),
      skip: z.array(z.string()).optional().describe("Check ids to skip this run"),
      params: z
        .record(z.string(), z.record(z.string(), z.any()))
        .optional()
        .describe("Per-check tool params, e.g. {current: {deltaT: 20}}"),
      persistParams: z.boolean().optional().describe("Save params in designAudit.params"),
      setBaseline: z
        .boolean()
        .optional()
        .describe("Record this run's counts as the accepted baseline (after reviewing them)"),
      quick: z.boolean().optional().describe("Skip the slow checks (DRC, opens, route_audit)"),
      maxSeconds: z
        .number()
        .optional()
        .describe("Skip the remaining checks after this many seconds"),
      reportPath: z
        .string()
        .optional()
        .describe("Also write a markdown report here (relative to the project)"),
      list: z
        .boolean()
        .optional()
        .describe("List the checks with their stages and lessons; run nothing"),
      detail: z
        .enum(["summary", "full"])
        .optional()
        .describe("full adds every check's lesson and timings"),
      top: z.number().int().min(0).optional().describe("Items listed per check (default 5)"),
    },
    async (args: Record<string, unknown>) =>
      formatKicadResult(await callKicadScript("design_audit", args)),
  );

  server.tool(
    "list_snapshots",
    `List project snapshots in <project>/snapshots, newest first (MCP_ISSUES I1): manual ones from snapshot_project (kind 'legacy'), automatic ones taken before mutating tools when KICAD_MCP_AUTO_SNAPSHOT=1 (kind 'auto'; last KICAD_MCP_AUTO_SNAPSHOT_KEEP kept, default 20) and 'safety' ones taken by restore_snapshot. Read-only.
Returns {count, snapshots:[{id, label, kind, tool, created, files}], autoSnapshot:{enabled, keep}}.`,
    {
      projectPath: z
        .string()
        .optional()
        .describe("Project directory or any project file (default: the loaded board's)"),
      kind: z.enum(["auto", "safety", "legacy", "manual"]).optional().describe("Only this kind"),
      limit: z.number().int().optional().describe("Max entries (default 20)"),
    },
    async (args: Record<string, unknown>) => {
      const result = await callKicadScript("list_snapshots", args);
      return formatKicadResult(result);
    },
  );

  server.tool(
    "restore_snapshot",
    `Restore the design files (.kicad_pcb/.kicad_sch/.kicad_pro/...) held by a snapshot (MCP_ISSUES I1). Takes a 'safety' snapshot of the files it will overwrite first (restore that to undo), writes each file atomically, and reloads the in-memory board when the loaded board is restored. Files not in the snapshot are kept. Refuses when the loaded board has unsaved changes unless force=true.
Returns {files:[{path, action: overwrite|create|unchanged}], changedFiles, safetySnapshot, keptFilesNotInSnapshot, boardReloaded?}.`,
    {
      snapshot: z.string().describe("Snapshot id, label, unique id fragment, or 'latest'"),
      projectPath: z
        .string()
        .optional()
        .describe("Project directory or any project file (default: the loaded board's)"),
      dryRun: z.boolean().optional().describe("Only report what would be restored"),
      files: z
        .array(z.string())
        .optional()
        .describe("Restore only these files (paths relative to the project, or file names)"),
      force: z.boolean().optional().describe("Discard unsaved in-memory board changes"),
    },
    async (args: Record<string, unknown>) => {
      const result = await callKicadScript("restore_snapshot", args);
      return formatKicadResult(result);
    },
  );

  server.tool(
    "diff_snapshots",
    `Compare two snapshots, or a snapshot with the current files (MCP_ISSUES I1). Read-only.
Board: footprints added/removed/moved (dx, dy in mm, drot in degrees, layer) and value/footprint changes, track and via count deltas per net (with track length delta in mm), zones and rule areas added/removed/reshaped. Schematic: symbols added/removed and changed fields/flags by reference, label/wire/junction count deltas per sheet. Also lists files added/removed/modified.
Returns {a, b, files[], board:{footprints, tracks, vias, zones}, schematic:{symbols, sheets}}.`,
    {
      a: z.string().describe("Older snapshot (id, label or 'latest')"),
      b: z
        .string()
        .optional()
        .describe("Newer snapshot, or 'current' for the files on disk (default)"),
      projectPath: z
        .string()
        .optional()
        .describe("Project directory or any project file (default: the loaded board's)"),
      limit: z.number().int().optional().describe("Max items per list (default 50)"),
    },
    async (args: Record<string, unknown>) => {
      const result = await callKicadScript("diff_snapshots", args);
      return formatKicadResult(result);
    },
  );

  server.tool(
    "run_pcbnew_script",
    `EXECUTES ARBITRARY PYTHON CODE with the server's permissions (MCP_ISSUES I3 escape hatch). The code runs in a separate KiCad-Python subprocess against a fresh load of the board from disk (not the server's in-memory board), with a hard timeout.
Predefined: board (pcbnew.BOARD), pcbnew, args (your 'args' object), mm(v)/to_mm(v) unit helpers, footprint(ref), fpid_of(fp) ('Lib:Name', safe when GetFPID is broken), load_footprint('Lib:Name') / place_footprint(spec, ref, x_mm, y_mm, rot, layer) (list specs in preloadFootprints so they load before the board: KiCad 10 SWIG trap), zone_layers(zone), add_zone(net, layer, [[x,y],...] mm, priority, clearance, min_width, name), refill(), check(obj, cls). Set 'result = ...' or 'return ...' at top level to return JSON.
board.Remove(item) on any container (board, footprint, group) detaches the item but leaves it owned by KiCad while the script runs (KiCad's own Remove breaks later SWIG calls in the script, MCP_ISSUES #31; reply.removeRedirected counts them); board.Delete(item) deletes for good.
save=true saves the board atomically only if the file did not change meanwhile, then the server reloads its in-memory board from it (refused while the loaded board has unsaved changes unless discardUnsaved=true). Not available in readonly/manufacturing modes.
Returns {success, returnValue, stdout, stderr, error?, traceback?, saved, durationSec}.`,
    {
      code: z.string().describe("Python source to run"),
      boardPath: z.string().optional().describe(".kicad_pcb to load (default: the loaded board)"),
      save: z
        .boolean()
        .optional()
        .describe("Save the board after the script succeeds (default false)"),
      timeout: z
        .number()
        .optional()
        .describe("Seconds before the script is killed (default 60, max 1800)"),
      args: z
        .record(z.string(), z.any())
        .optional()
        .describe("JSON object exposed to the script as 'args'"),
      preloadFootprints: z
        .array(z.string())
        .optional()
        .describe("'Lib:Name' footprints to load before the board (for load_footprint)"),
      discardUnsaved: z
        .boolean()
        .optional()
        .describe("Allow save even though the loaded board has unsaved in-memory changes"),
    },
    async (args: Record<string, unknown>) => {
      const result = await callKicadScript("run_pcbnew_script", args);
      return formatKicadResult(result);
    },
  );
}
