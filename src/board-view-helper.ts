/**
 * get_board_2d_view without the KiCad worker (MCP_ISSUES #45, BC_Player wishlist).
 *
 * When the worker is down, starting, restarting, wedged on a timed-out command or
 * broken (corrupted SWIG state), get_board_2d_view used to fail with it. This runs
 * python/board_view_helper.py instead: a short-lived, hidden Python process that
 * renders the board FILE with the worker's own renderer (kicad-cli for whole-board
 * views, a fresh pcbnew for region/highlight renders) and exits. It reads the tool's
 * parameters as JSON on stdin and answers one JSON line on stdout, the same shape the
 * worker returns, so the tool formats either reply the same way.
 */

import { spawn } from "child_process";
import { windowsHideOption } from "./hidden-windows.js";

/** Whole-board kicad-cli renders take seconds; a region render also loads pcbnew. */
export const BOARD_VIEW_HELPER_TIMEOUT_MS = 120_000;

export interface BoardViewHelperOptions {
  python: string;
  helperScript: string;
  env: NodeJS.ProcessEnv;
  params: Record<string, unknown>;
  timeoutMs?: number;
}

/** Run the helper once; resolves with its JSON reply (or a failure reply), never rejects. */
export function runBoardViewHelper(options: BoardViewHelperOptions): Promise<any> {
  const timeoutMs = options.timeoutMs ?? BOARD_VIEW_HELPER_TIMEOUT_MS;
  return new Promise((resolve) => {
    let settled = false;
    const finish = (value: any) => {
      if (settled) return;
      settled = true;
      clearTimeout(timer);
      resolve(value);
    };
    let child: ReturnType<typeof spawn>;
    try {
      child = spawn(options.python, [options.helperScript], {
        stdio: ["pipe", "pipe", "pipe"],
        env: options.env,
        ...windowsHideOption(options.env),
      });
    } catch (error: any) {
      resolve({
        success: false,
        message: `Could not start the board view helper: ${error.message}`,
      });
      return;
    }
    let stdout = "";
    let stderr = "";
    const timer = setTimeout(() => {
      child.kill();
      finish({
        success: false,
        message: `The board view helper did not finish within ${timeoutMs / 1000} s`,
      });
    }, timeoutMs);
    child.stdout?.on("data", (chunk: Buffer) => (stdout += chunk.toString()));
    child.stderr?.on("data", (chunk: Buffer) => {
      // Keep only the tail: pcbnew can be chatty.
      stderr = (stderr + chunk.toString()).slice(-4000);
    });
    child.on("error", (error) =>
      finish({ success: false, message: `The board view helper failed to run: ${error.message}` }),
    );
    child.on("close", (code) => {
      const lines = stdout.split("\n").filter((line) => line.trim());
      for (let i = lines.length - 1; i >= 0; i--) {
        try {
          const parsed = JSON.parse(lines[i]);
          if (parsed && typeof parsed === "object") return finish(parsed);
        } catch {
          // not the reply line
        }
      }
      finish({
        success: false,
        message: `The board view helper exited (code ${code}) without a reply`,
        errorDetails: stderr.trim().split("\n").slice(-8).join("\n"),
      });
    });
    child.stdin?.on("error", () => undefined); // a helper that dies early closes its stdin
    child.stdin?.end(JSON.stringify(options.params));
  });
}
