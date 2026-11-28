/**
 * What tools may ask of the Python worker's lifecycle (implemented by KiCADMcpServer).
 *
 * MCP_ISSUES #45: one board.Remove() in a kicad_execute program left the worker
 * unusable for the rest of the session, and nothing could restart it. restart_worker
 * (tools/worker.ts) restarts it on demand, and get_board_2d_view (tools/board.ts)
 * renders the board file without it while it cannot serve calls.
 */

export interface RestartWorkerOptions {
  /** Re-open the board the worker held (default true). */
  reopen?: boolean;
  /** Restart even though worker jobs or a running call would be lost. */
  force?: boolean;
}

export interface WorkerControl {
  /** Restart the worker by hand; the reply is the tool's JSON payload. */
  restartWorker(options: RestartWorkerOptions): Promise<Record<string, unknown>>;
  /** Why the worker cannot serve a call right now, or undefined when it can. */
  unavailableReason(): string | undefined;
  /** The board file the worker last reported holding (open_project, open_board, ...). */
  lastBoardPath(): string | undefined;
  /** Render a board file with get_board_2d_view's parameters, in a helper process. */
  renderBoardFile(params: Record<string, unknown>): Promise<any>;
}

/** A worker reply showing that its SWIG state is corrupted (the worker is being restarted). */
export function isBrokenWorkerReply(result: any): boolean {
  if (!result || typeof result !== "object") return false;
  if (result.workerRestartRequired) return true;
  if (result.success !== false) return false;
  const text = `${result.message ?? ""}\n${result.errorDetails ?? ""}`;
  return /'SwigPyObject' object|SWIG proxy is dehydrated|dehydrated SWIG proxy/i.test(text);
}
