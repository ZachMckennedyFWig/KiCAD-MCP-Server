/**
 * Board setup tools (MCP wishlist "Board setup and sync", #6): board constraints, stackup copy,
 * net-class neck-down and the .kicad_pro snapshot history.
 * Python side: python/commands/board_rules.py, python/commands/neck_down.py and
 * python/utils/project_file_guard.py.
 */

import { McpServer } from "@modelcontextprotocol/sdk/server/mcp.js";
import { z } from "zod";
import { formatKicadResult } from "./tool-response.js";

const mm = (what: string) => z.number().optional().describe(`${what} (mm)`);

export function registerBoardSetupTools(
  server: McpServer,
  callKicadScript: (command: string, params: any) => Promise<any>,
) {
  server.tool(
    "set_board_rules",
    "Set the project's board constraints (Board Setup > Design Rules > Constraints, stored in " +
      ".kicad_pro board.design_settings.rules): min hole, min via, annular ring, clearances, " +
      "copper-to-edge, silk and text minimums. set_design_rules does not cover min hole/via. " +
      "Values are mm; only the given ones change. Also applied to the loaded board so the next " +
      "save keeps them. Returns {changed: {rule: [old, new]}, projectFile, warnings?}.",
    {
      projectPath: z
        .string()
        .optional()
        .describe("The .kicad_pro or project directory (default: the loaded board's project)"),
      boardPath: z.string().optional().describe("A .kicad_pcb of the project (alternative)"),
      minClearance: mm("Minimum copper clearance"),
      minTrackWidth: mm("Minimum track width"),
      minConnection: mm("Minimum connection width"),
      minVia: mm("Minimum via diameter"),
      minViaAnnulus: mm("Minimum via annular ring"),
      minHole: mm("Minimum through-hole (drill) diameter"),
      minHoleClearance: mm("Minimum hole-to-copper clearance"),
      minHoleToHole: mm("Minimum hole-to-hole distance"),
      copperToEdge: mm("Minimum copper-to-board-edge clearance"),
      minMicroVia: mm("Minimum micro-via diameter"),
      minMicroViaDrill: mm("Minimum micro-via drill"),
      minSilkClearance: mm("Minimum silkscreen clearance"),
      minTextHeight: mm("Minimum text height"),
      minTextThickness: mm("Minimum text thickness"),
      solderMaskToCopper: mm("Solder mask to copper clearance"),
      minGrooveWidth: mm("Minimum groove width"),
      minResolvedSpokes: z.number().int().optional().describe("Minimum thermal spokes"),
      dryRun: z.boolean().optional().describe("Report the changes without writing"),
      detail: z
        .enum(["summary", "full"])
        .optional()
        .describe("'full' also returns every rule of the project"),
    },
    async (args: any) => formatKicadResult(await callKicadScript("set_board_rules", args)),
  );

  server.tool(
    "copy_stackup_from",
    "Copy a proven layer stackup (the (stackup ...) section: copper/dielectric thicknesses, " +
      "materials, epsilon_r, loss tangent, finish) and the board thickness from another " +
      ".kicad_pcb to the loaded board (or targetBoardPath). The copper layer count and names " +
      "must match. The target file is backed up to .mcp-backups/ and the loaded board reloaded.",
    {
      board: z.string().describe("Source .kicad_pcb with the stackup to copy"),
      targetBoardPath: z
        .string()
        .optional()
        .describe("Board to change (default: the loaded board)"),
      includeThickness: z
        .boolean()
        .optional()
        .describe("Also copy the board thickness from (general) (default true)"),
      dryRun: z.boolean().optional().describe("Check and report without writing"),
    },
    async (args: any) => formatKicadResult(await callKicadScript("copy_stackup_from", args)),
  );

  server.tool(
    "set_neck_down",
    "Let a net class neck down near pads: a narrower width (and clearance) within withinMm of a " +
      "pad, for classes too wide to land on fine-pitch pins (a 0.4 mm PWR class on 0.5 mm-pitch " +
      "QFN pins). Stored in <project>.kicad_mcp.json (neckDown, read by the routers) and written " +
      "as a .kicad_dru rule 'mcp_neckdown_<class>' so KiCad's DRC accepts the necked tracks: " +
      "(condition \"A.hasNetclass('<class>') && (A.Type == 'Track' || A.Type == 'Arc') && " +
      "A.intersectsCourtyard('*')\") (constraint track_width (min W)) (constraint clearance " +
      "(min C)). KiCad's rule language has no distance-to-pad test, so the DRC rule covers the " +
      "class's tracks inside footprint courtyards (footprints narrows it to given references). " +
      "Board minimums (set_board_rules) still apply. remove:true deletes both.",
    {
      netClass: z.string().describe("Net class name, e.g. PWR"),
      width: z.number().optional().describe("Neck track width in mm (required unless remove)"),
      clearance: z
        .number()
        .optional()
        .describe("Neck clearance in mm (omit to keep the class clearance)"),
      withinMm: z
        .number()
        .optional()
        .describe("How far from a pad the router may use the neck width (default 1.0 mm)"),
      footprints: z
        .array(z.string())
        .optional()
        .describe("Limit the DRC rule to these footprint references (wildcards ok), e.g. ['U101']"),
      verifyRule: z
        .boolean()
        .optional()
        .describe("Run kicad-cli DRC before/after to confirm KiCad accepts the rule (slow)"),
      remove: z.boolean().optional().describe("Remove the class's neck-down and its rule"),
      dryRun: z.boolean().optional().describe("Validate without writing"),
      boardPath: z.string().optional().describe("Board of the project (default: the loaded one)"),
    },
    async (args: any) => formatKicadResult(await callKicadScript("set_neck_down", args)),
  );

  server.tool(
    "project_file_history",
    "List, diff or restore the .kicad_pro snapshots in <project>/.mcp-backups/. Every tool call " +
      "that changes the project file stores the previous version there (rotating, 30 kept), and " +
      "a call that lost net classes, net-class assignments or board rules gets them restored " +
      "automatically (reported as projectFileGuard in its reply). action='list' (default): " +
      "newest first, with time, command and net-class count; 'diff': what differs between a " +
      "snapshot and the current file; 'restore': put a snapshot back (the current file is " +
      "snapshotted first) and re-apply its rules and net classes to the loaded board.",
    {
      projectPath: z
        .string()
        .optional()
        .describe("The .kicad_pro or project directory (default: the loaded board's project)"),
      action: z.enum(["list", "diff", "restore"]).optional().describe("Default list"),
      snapshot: z
        .union([z.string(), z.number()])
        .optional()
        .describe("Snapshot id from the list (0 = newest) or file name (default: newest)"),
      limit: z.number().optional().describe("Snapshots listed (default 10)"),
      dryRun: z.boolean().optional().describe("For restore: show the differences only"),
    },
    async (args: any) => formatKicadResult(await callKicadScript("project_file_history", args)),
  );
}
