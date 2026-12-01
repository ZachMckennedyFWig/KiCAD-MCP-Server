/**
 * Freerouting autoroute tools for KiCAD MCP server
 *
 * Provides autorouting via Freerouting (Specctra DSN/SES workflow).
 */

import { McpServer } from "@modelcontextprotocol/sdk/server/mcp.js";
import { z } from "zod";
import { rectBox, RECT_SPELLINGS } from "./rect-schema.js";

export function registerFreeroutingTools(server: McpServer, callKicadScript: Function) {
  // Full autoroute: export DSN -> run Freerouting -> import SES
  //
  // Best-of-N support (the `attempts` / `targetNets` / `passSchedule`
  // parameters) is ported from morningfire-pcb-automation:
  //   https://github.com/NiNjA-CodE/morningfire-pcb-automation
  //   (scripts/routing/freeroute_runner.py — `score_ses` + run loop)
  // On dense boards a single attempt regularly leaves 1–7 nets unrouted;
  // cycling through a few `--max-passes` values typically drives the
  // unrouted count to zero.
  server.tool(
    "autoroute",
    "Run Freerouting autorouter on the current PCB. Exports to Specctra DSN, runs Freerouting CLI, and imports the routed SES result. Requires freerouting.jar and the Java version it was built for (21+; Freerouting 2.4.x needs 25), or Docker/Podman (see check_freerouting). Routing-quality defaults (MCP_ISSUES #67/#69/#73/#56/#74, fast build): autorouter.start_necked false, no vias in SMD pads (via_in_pad/via_touching_pad false and (via_at_smd off) in the DSN), each net class necks to its own width (neck_width_by_class, 2.6.1-fast.2+), via padstacks exported large enough to keep min_hole_clearance, custom pads grown 5 um, the set_neck_down .kicad_dru rules kept from Freerouting; routerSettings override them (options.routerDefaults). Inner layers whose pours cover >= 50% of the board are left off by default (layers.leftOff; autoSignalLayers: false keeps them). Nets with pads on two boards of a panel (cable nets) are split into one net per board outline in the DSN and mapped back on import. attempts: N real Freerouting runs side by side, each with cores/N threads (KICAD_MCP_WORKER_THREADS inside a pool job), each graded on its own board copy by real opens (KiCad DRC, cable gaps left out), then DRC errors, then under-width power copper; the best is imported and every attempt's score is in attempts[]. Orchestrated mode (any of async, nets, lockExisting, stripRuleAreas, forbidRegionsForNets, region, passes, stallTimeout, importMode, evaluate, lockRouted, ripUpNets, ripUpRegion, repairDrc, postImport, keepAttemptBoards) defaults attempts to cores/4 (max 4) for a whole board, fewer for a region or net subset: the in-memory board is staged to a temp copy (ripUpNets/ripUpRegion delete that copper there first; plane fan-out and locked copper kept; power corridors suspended and rebuilt), the DSN is exported and rewritten, Freerouting's log is streamed, the SES is imported into copies, zones refilled, KiCad DRC evaluates them; optional postImport ['viaInPadNudge'] and repairDrc run on the best copy, each kept only if better; the board file is replaced only if accepted (importMode keep rule; a region run is refused when opens inside the region rise) and unchanged since the start. Every reply (and job_apply) carries audit:{underWidth, viaInPad, trackPerLayer, realOpens, crossesBoards}. Returns {pipeline:'orchestrated', attempts:[{attempt, realOpens, drcErrors, underWidthMm, viaInPad, best}], audit, layers, region?:{copperBefore, copperAfter, netsWithLessCopper, netsRerouted, opensBefore, opensAfter}, ripUp?, postImport?, kicad:{before, after}, drcDelta, decision:{import, reason}, applied, freerouting:{attempts, violations}} or, with async, {jobId}; job_status reports each attempt's grade as it finishes.",
    {
      boardPath: z.string().optional().describe("Path to .kicad_pcb file (default: current board)"),
      freeroutingJar: z
        .string()
        .optional()
        .describe(
          "Path to freerouting.jar (default: ~/.kicad-mcp/freerouting.jar or FREEROUTING_JAR env)",
        ),
      maxPasses: z
        .number()
        .optional()
        .describe(
          "Maximum routing passes for single-attempt mode (default: 20). Ignored when `attempts` > 1; use `passSchedule` instead.",
        ),
      timeout: z
        .number()
        .optional()
        .describe(
          "Per-attempt timeout in seconds (default: 300). Freerouting is killed when it is reached and nothing it routed is kept, so the router is given a shorter time budget of its own (see jobTimeout).",
        ),
      jobTimeout: z
        .number()
        .min(0)
        .optional()
        .describe(
          "Time in seconds Freerouting may spend routing before it stops by itself and writes what it has routed (--router.job_timeout). Default: `timeout` minus a tenth of it (at least 60 s, at most 120 s); no default budget with a `timeout` under 120 s, where it would cut off runs that finish in time. Needs Freerouting 2.4 or later: older versions stop at the budget but write no session file. The result has time_budget_reached: true when routing stopped this way; the board then holds a partial routing. 0 passes no time budget.",
        ),
      attempts: z
        .number()
        .int()
        .min(1)
        .optional()
        .describe(
          "Number of real Freerouting runs (best-of-N, MCP_ISSUES #71). Default: 1 in the direct mode; in orchestrated mode cores/4 (max 4) for a whole board, cores/6 (max 3) with region or nets. The runs go side by side (parallelAttempts), each with its share of the cores and its own outputs. Multi-threaded Freerouting runs bounded by time differ, so best-of-N picks between real alternatives: without passes/maxPasses the orchestrated attempts are bounded by the time budget. Orchestrated attempts are graded on their own board copy by real opens, DRC errors and under-width mm (attempts[] in the reply); the direct mode ranks by Freerouting's routed nets.",
        ),
      parallelAttempts: z
        .union([z.number().int().min(1), z.literal("auto")])
        .optional()
        .describe(
          "How many best-of-N attempts run at the same time (default 'auto': KICAD_MCP_AUTOROUTE_PARALLEL, else one per physical core). With the fast build each running attempt gets the thread budget (logical cores, or KICAD_MCP_WORKER_THREADS) divided by this number. 1 runs them one after another.",
        ),
      targetNets: z
        .array(z.string())
        .optional()
        .describe(
          "Optional list of critical net names. An attempt that routes all of them earns a 50,000-point scoring bonus, breaking ties in favour of designs that include the must-have nets.",
        ),
      passSchedule: z
        .array(z.number())
        .optional()
        .describe(
          "Per-attempt `--max-passes` values to cycle through (default: [50, 60, 65, 70, 75, 80, 85, 90, 55, 95]). The list wraps if `attempts` exceeds its length.",
        ),
      routerSettings: z
        .record(
          z.string(),
          z.union([
            z.string(),
            z.number(),
            z.boolean(),
            z.array(z.union([z.string(), z.number(), z.boolean()])),
          ]),
        )
        .optional()
        .describe(
          'Freerouting router settings for this run, by the names in Freerouting\'s docs/settings.md under `router`; each is passed as --router.<name>=<value>, a list joined with commas. Examples: {"autorouter.priority_net_classes": ["DIFF", "ANALOG"]} routes those net classes first and keeps other nets from ripping them; {"autorouter.plane_as_priority": true} gives each plane pad a via of its own into its plane (the plane\'s layer must be of type power); {"autorouter.ignore_net_classes": ["HV"]}. Which settings exist depends on the Freerouting version: priority_net_classes and plane_as_priority are on Freerouting master only (merged 2026-11-07), not in a v2 release. Freerouting skips a setting it does not know and keeps routing; the reply lists those in router_settings_rejected. Use maxPasses and jobTimeout for those two. The autoroute defaults (autorouter.start_necked false, autorouter.via_in_pad / via_touching_pad false, neck_width_by_class) give way to any value given here. With a build other than the fast one and attempts above 1 the thread count (max_threads, autorouter.max_threads, optimizer.max_threads) is refused: those builds run best-of-N single-threaded.',
        ),
      routeNets: z
        .array(z.string())
        .optional()
        .describe(
          "Route only these nets (names or globs such as '/HV PWR/*'). Other nets stay on the board as obstacles but are left out of the routing job, so a board can be routed one isolation domain at a time.",
        ),
      excludeNets: z
        .array(z.string())
        .optional()
        .describe(
          "Leave these nets (names or globs) out of the routing job, e.g. high-current nets you will pour by hand.",
        ),
      kicadRules: z
        .boolean()
        .optional()
        .describe(
          "Pass the board's .kicad_dru (custom design rules: isolation, per-area clearances) and .kicad_pro (minimum track width) to Freerouting, which a DSN does not carry (default: true; a board without them is unaffected). Freerouting master after 2.5.0 applies them; 2.2 to 2.5.0 log them as unknown and 2.0/2.1 skip them silently, and both route with net-class clearances only. The reply's kicad_rules says which: applied, ignored (logged as unknown), unconfirmed (not mentioned in the log, so not used), and the rules Freerouting could only approximate (warnings, e.g. creepage applied as its clearance). false leaves them out.",
        ),
      dedupeTracks: z
        .boolean()
        .optional()
        .describe(
          "After the routed result is written, merge duplicate/collinear track fragments (default true; dedupe_tracks)",
        ),
      keepArtifacts: z
        .boolean()
        .optional()
        .describe(
          "Keep the intermediate .dsn/.ses files next to the board after the run (default: false). Artifacts are staged in a temporary directory and removed on every exit — success, failure, or crash — unless this is set.",
        ),
      // Orchestration options (MCP_ISSUES R2). Giving any of these switches to
      // the orchestrated pipeline (python/commands/autoroute_pipeline.py).
      async: z
        .boolean()
        .optional()
        .describe(
          "Run in the background and return {jobId} at once; poll job_status, then call job_apply to write an accepted result. The board is unchanged until job_apply.",
        ),
      nets: z
        .array(z.string())
        .optional()
        .describe(
          "Route only these nets. Other nets keep their pads and copper as fixed obstacles, and only these nets' routing is imported.",
        ),
      lockExisting: z
        .boolean()
        .optional()
        .describe(
          "Export all existing tracks/vias as fixed so Freerouting cannot move or rip them up (default false). Lock flags on the board are restored after import.",
        ),
      stripRuleAreas: z
        .enum(["pour_only", "all", "none"])
        .optional()
        .describe(
          "Remove rule-area keepouts from the DSN (the board keeps them). 'pour_only' (default): rule areas that only forbid pours, which KiCad otherwise exports as hard obstacles; 'all': every rule area; 'none'.",
        ),
      forbidRegionsForNets: z
        .array(
          z.object({
            nets: z.array(z.string()),
            region: z
              .object({
                x0: z.number().optional(),
                y0: z.number().optional(),
                x1: z.number().optional(),
                y1: z.number().optional(),
                x2: z.number().optional(),
                y2: z.number().optional(),
                polygon: z.array(z.object({ x: z.number(), y: z.number() })).optional(),
              })
              .describe("Rectangle {x1,y1,x2,y2} or {x0,y0,x1,y1}, or {polygon}, in mm"),
            layers: z.array(z.string()).optional(),
          }),
        )
        .optional()
        .describe(
          "Keep these nets out of a region. When every routed net is listed the region becomes a hard keepout in the DSN; otherwise a listed net whose new copper enters the region is not imported (reported in forbiddenRegionRejected).",
        ),
      passes: z
        .number()
        .optional()
        .describe(
          "Freerouting max passes (-mp) for the orchestrated run (default maxPasses or 20)",
        ),
      region: z
        .object({
          x0: z.number().optional(),
          y0: z.number().optional(),
          x1: z.number().optional(),
          y1: z.number().optional(),
          x2: z.number().optional(),
          y2: z.number().optional(),
          polygon: z.array(z.object({ x: z.number(), y: z.number() })).optional(),
        })
        .optional()
        .describe(
          "Route only inside this region (rectangle {x1,y1,x2,y2} or {x0,y0,x1,y1}, or {polygon}, mm): only nets whose pads all lie inside are routed (includePartialNets: nets with >= 2 pads inside), the board outside the region's bounding box becomes a keepout, and with lockOutside (default true) existing wiring that leaves the region stays fixed. The result is applied atomically like every orchestrated run.",
        ),
      lockOutside: z
        .boolean()
        .optional()
        .describe("With region: keep existing wiring outside the region fixed (default true)"),
      includePartialNets: z
        .boolean()
        .optional()
        .describe("With region: also route nets that have only some pads inside it"),
      stopWhenUnroutedStallsFor: z
        .number()
        .optional()
        .describe(
          "Stop routing after this many passes without a better result (Freerouting keeps and writes the best board seen). Maps to routerSettings autorouter.stagnation_pass_limit.",
        ),
      stallTimeout: z
        .number()
        .optional()
        .describe(
          "Stop an attempt that makes no progress (no better pass score, no fewer unrouted, no new stage) for this many seconds. Freerouting writes no SES when stopped.",
        ),
      importMode: z
        .enum(["always", "if_better"])
        .optional()
        .describe(
          "'if_better' (default): import only when KiCad's own unconnected count drops without more DRC errors (or errors drop at equal count); 'always': import any result.",
        ),
      evaluate: z
        .boolean()
        .optional()
        .describe(
          "Run kicad-cli DRC (zones refilled) before and after to report KiCad's unconnected count and the DRC delta (default true)",
        ),
      lockRouted: z
        .boolean()
        .optional()
        .describe("Lock the newly routed tracks/vias (default false)"),
      autoSignalLayers: z
        .boolean()
        .optional()
        .describe(
          "Without signalLayers, leave off the inner copper layers whose filled zones cover at least 50% of the board area (planes; MCP_ISSUES #67). Outer layers always stay. The reply says which layers were left off (layers.leftOff) and warns when a plane layer still carries track. Default true; false routes on every layer.",
        ),
      ripUpNets: z
        .array(z.string())
        .optional()
        .describe(
          "Delete these nets' unlocked tracks and vias (names or globs) before routing, so Freerouting re-plans them (it never rips wiring it did not create, MCP_ISSUES #59). Done on the staged copy: the board is unchanged unless the result is accepted. With ripUpRegion only their copper touching the region goes. The plane fan-out of other nets and locked copper are kept; power corridor zones (PWR_*) touching the region are suspended and rebuilt after the import. Ripped nets are added to nets. Reply: ripUp {removed, keptPlaneFanout, corridorsSuspended}.",
        ),
      ripUpRegion: rectBox
        .optional()
        .describe(
          `Delete the unlocked tracks/vias touching this box (${RECT_SPELLINGS}) before routing (see ripUpNets). Plane fan-out (vias and stubs of nets with a zone) is kept.`,
        ),
      keepPlaneFanout: z
        .boolean()
        .optional()
        .describe(
          "With ripUpNets/ripUpRegion: keep the vias and <= 2 mm stubs of plane nets that are not listed in ripUpNets (default true).",
        ),
      repairDrc: z
        .boolean()
        .optional()
        .describe(
          "After the import (orchestrated), rip the copper KiCad DRC flags (repair_slivers first when this build has it, then unroute fromDrc) and re-route those nets with route_nets, on a copy of the routed board; kept only when real opens and DRC errors do not rise and one of them falls (MCP_ISSUES #56). Reply: postImport.repairDrc.",
        ),
      repairSeconds: z
        .number()
        .optional()
        .describe("route_nets time budget of repairDrc, seconds (default 300)"),
      postImport: z
        .array(z.enum(["viaInPadNudge"]))
        .optional()
        .describe(
          "Steps run on a copy of the routed board before the decision, each kept only if real opens and DRC errors do not rise and it helped: 'viaInPadNudge' = fix_via_in_pad {mode: 'nudge'} (skipped with a note when this build's fix_via_in_pad has no nudge mode). Reply: postImport.",
        ),
      keepAttemptBoards: z
        .number()
        .int()
        .min(0)
        .optional()
        .describe(
          "Orchestrated: also return the routed board copies of the N best attempts (attemptBoards: [{attempt, rank, board, grade}], best first) for finishing several global routes (route_board finishTopK). The files stay in the job's stage folder until the job is applied or pruned.",
        ),
      layerTraceCosts: z
        .record(z.string(), z.number())
        .optional()
        .describe(
          "Per-layer trace cost factor, e.g. {\"In1.Cu\": 5}: the layer stays usable but a track there costs more (the factor along its preferred direction, twice that against it; Freerouting's defaults are about 1 and 2), so a plane layer carries only the tracks that fit nowhere else. Keys are canonical (In1.Cu) or the board's own layer names; a name the board lacks is refused. Combines with signalLayers; written to the same Freerouting rules file.",
        ),
      signalLayers: z
        .array(z.string())
        .optional()
        .describe(
          'Copper layers tracks may use, e.g. ["F.Cu", "In2.Cu", "B.Cu"] when In1 is a plane; canonical names or the board\'s own (a renamed F.Cu is found either way), and a name the board lacks is refused. The other copper layers get (active off) in a Freerouting rules file (autoroute_settings layer_rule, passed with -dr): no tracks there, vias still pass through, so a plane is not cut into islands. Nothing else is written to the file, so Freerouting\'s own per-layer defaults stay in force. The reply lists the restricted layers by the board\'s names in tracksKeptOffLayers. Default: every layer except inner layers whose pours cover >= 50% of the board (see autoSignalLayers).',
        ),
    },
    async (args: any) => {
      const result = await callKicadScript("autoroute", args);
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

  // Export DSN only
  server.tool(
    "export_dsn",
    "Export the current PCB to Specctra DSN format. Useful for manual Freerouting workflow or external autorouters.",
    {
      boardPath: z.string().optional().describe("Path to .kicad_pcb file (default: current board)"),
      outputPath: z
        .string()
        .optional()
        .describe("Output DSN file path (default: same dir as board)"),
    },
    async (args: any) => {
      const result = await callKicadScript("export_dsn", args);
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

  // Import SES
  server.tool(
    "import_ses",
    "Import a Specctra SES (session) file into the current PCB. Use after running Freerouting externally. Duplicate and overlapping collinear track fragments the import leaves are merged afterwards (dedupe_tracks; counts in dedupeTracks).",
    {
      sesPath: z.string().describe("Path to the .ses file to import"),
      boardPath: z.string().optional().describe("Path to .kicad_pcb file (default: current board)"),
      dedupeTracks: z
        .boolean()
        .optional()
        .describe("Merge duplicate/collinear fragments after the import (default true)"),
    },
    async (args: any) => {
      const result = await callKicadScript("import_ses", args);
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

  // Check Freerouting dependencies
  server.tool(
    "check_freerouting",
    "Check if Java and Freerouting JAR are available on the system, and which Freerouting build is installed versus recommended (update: true installs it). Run this before autoroute to verify prerequisites.",
    {
      freeroutingJar: z.string().optional().describe("Path to freerouting.jar to check"),
      update: z
        .boolean()
        .optional()
        .describe(
          "Install the recommended Freerouting build now (the fast build of config/freerouting.json). The MCP also updates ~/.kicad-mcp/freerouting.jar by itself at start-up unless KICAD_MCP_FREEROUTING_AUTO_UPDATE=0 or FREEROUTING_JAR is set.",
        ),
    },
    async (args: any) => {
      const result = await callKicadScript("check_freerouting", args);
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
