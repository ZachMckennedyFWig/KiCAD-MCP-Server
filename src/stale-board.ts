/**
 * Stale-board guard: the parameters of tools that read the board file from disk.
 *
 * The Python worker refuses a command that reads the .kicad_pcb from disk (kicad-cli DRC
 * and exports, the fab package, autoroute) while the loaded board holds edits that are
 * not saved (kicad_execute with save:false, or an auto-save refused because the file
 * changed on disk): it would run on the saved file without them (MCP_ISSUES #36). The
 * caller chooses with `saveFirst` (save, then run) or `allowStale` (run on the saved file
 * anyway). See python/utils/stale_board.py; tests/test_stale_board_guard.py keeps the
 * two lists equal.
 */
import { z } from "zod";

/** Worker commands guarded by python/utils/stale_board.py (same list). */
export const STALE_GUARDED_COMMANDS = [
  "autoroute",
  "run_drc",
  "get_drc_violations",
  "fab_package",
  "export_gerbers",
  "export_gerber_single",
  "export_drill",
  "export_pos",
  "export_3d_cli",
  "export_gencad",
  "export_ipc2581",
  "export_ipcd356",
  "export_odb",
  "export_pcb_dxf",
  "export_pcb_pdf",
  "export_pcb_svg",
] as const;

const GUARDED = new Set<string>(STALE_GUARDED_COMMANDS);

/** Tools whose handler runs a guarded command under another name. */
const WRAPPER_TOOLS = new Set(["export_position_file", "export_vrml"]);

/** Whether the worker command `command` is guarded. */
export function isStaleGuardedCommand(command: string): boolean {
  return GUARDED.has(command);
}

/** Whether the MCP tool `tool` takes allowStale / saveFirst. */
export function takesStaleOptions(tool: string): boolean {
  return GUARDED.has(tool) || WRAPPER_TOOLS.has(tool);
}

export const ALLOW_STALE_DESCRIPTION =
  "Run even though the loaded board has unsaved edits (e.g. after kicad_execute with " +
  "save:false): this tool reads the board file from disk and then works on the saved state " +
  "without them. Without allowStale or saveFirst such a call is refused.";

export const SAVE_FIRST_DESCRIPTION =
  "When the loaded board has unsaved edits, save it first (the guarded auto-save; refused " +
  "if the file changed on disk), then run on the saved file.";

/** The zod fields added to guarded tools. */
export function staleOptionShape(): Record<string, z.ZodTypeAny> {
  return {
    allowStale: z.boolean().optional().describe(ALLOW_STALE_DESCRIPTION),
    saveFirst: z.boolean().optional().describe(SAVE_FIRST_DESCRIPTION),
  };
}
