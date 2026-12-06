/**
 * KiCAD MCP Server implementation
 */

import { McpServer } from "@modelcontextprotocol/sdk/server/mcp.js";
import { StdioServerTransport } from "@modelcontextprotocol/sdk/server/stdio.js";
import { spawn, exec, execSync, ChildProcess } from "child_process";
import { existsSync, readdirSync } from "fs";
import { join, dirname, isAbsolute } from "path";
import { logger } from "./logger.js";
import { computeCommandTimeout, computeTimeoutGrace, defaultTimeout } from "./command-timeout.js";

// Import tool registration functions
import { registerProjectTools } from "./tools/project.js";
import { registerBoardTools } from "./tools/board.js";
import { registerBoardEditTools } from "./tools/board-edit.js";
import { registerComponentTools } from "./tools/component.js";
import { registerRoutingTools } from "./tools/routing.js";
import { registerBoardQueryTools } from "./tools/board-query.js";
import { registerDesignRuleTools } from "./tools/design-rules.js";
import { registerExportTools } from "./tools/export.js";
import { registerSchematicTools } from "./tools/schematic.js";
import { registerLibraryTools } from "./tools/library.js";
import { registerSymbolLibraryTools } from "./tools/library-symbol.js";
import { registerSchematicHierarchyTools } from "./tools/schematic-hierarchy.js";
import { registerSchematicLayoutTools } from "./tools/schematic-layout.js";
import { registerSchematicBatchTools } from "./tools/schematic-batch.js";
import { registerJLCPCBApiTools } from "./tools/jlcpcb-api.js";
import { registerDigiKeyApiTools } from "./tools/digikey-api.js";
import { registerPartsRegistryTools } from "./tools/parts-registry.js";
import { registerDatasheetTools } from "./tools/datasheet.js";
import { registerFootprintTools } from "./tools/footprint.js";
import { registerSymbolCreatorTools } from "./tools/symbol-creator.js";
import { registerUITools } from "./tools/ui.js";
import { registerFreeroutingTools } from "./tools/freerouting.js";
import { registerRoutingWorkflowTools } from "./tools/routing-workflows.js";
import { registerBoardRepairTools } from "./tools/board-repair.js";
import { registerPlacementTools } from "./tools/board-placement.js";
import { registerStagePlacementTools } from "./tools/stage-placement.js";
import { registerPlacementWhatIfTools } from "./tools/placement-whatif.js";
import { registerJobTools } from "./tools/jobs.js";
import { registerParallelTools } from "./tools/parallel.js";
import { registerRouteBoardTools } from "./tools/route-board.js";
import { registerEagleTools } from "./tools/eagle.js";
import { registerPcbImportTools } from "./tools/pcb-import.js";
import { registerFinishingTools } from "./tools/finishing.js";
import { registerPowerFinishingTools } from "./tools/power-finishing.js";
import { registerCompletionTools } from "./tools/completion.js";
import { registerCopperNormalizeTools } from "./tools/copper-normalize.js";
import { registerCopperCheckTools } from "./tools/copper-checks.js";
import { registerPowerTreeTools } from "./tools/power-tree.js";
import { registerVariantTools } from "./tools/variants.js";
import { registerValidationTools } from "./tools/validation.js";
import { registerFabBomTools } from "./tools/fab-bom.js";
import { registerPartsWorkflowTools } from "./tools/parts-workflows.js";
import { registerRouterTools } from "./tools/router.js";
import { registerSchematicDesignFileTools } from "./tools/schematic-design-file.js";
import { registerBoardSetupTools } from "./tools/board-setup.js";
import {
  registerToolboxTools,
  ToolboxManager,
  toolboxSettingForLayout,
  TOOLBOXES_ENV,
} from "./tools/toolboxes.js";
import {
  effectiveLayout,
  LAYOUT_ENV,
  parseLayout,
  registerCodeModeTools,
  type ToolLayout,
} from "./tools/code-mode.js";
import { OPERATING_MODE_ENV, parseOperatingMode } from "./tools/operating-mode.js";
import { registerGuiDriverTools } from "./tools/gui-driver.js";
import { registerWorkerTools } from "./tools/worker.js";
import type { RestartWorkerOptions, WorkerControl } from "./worker-control.js";
import { runBoardViewHelper } from "./board-view-helper.js";

// Import resource registration functions
import { registerProjectResources } from "./resources/project.js";
import { registerBoardResources } from "./resources/board.js";
import { registerComponentResources } from "./resources/component.js";
import { registerLibraryResources } from "./resources/library.js";

// Import prompt registration functions
import { registerComponentPrompts } from "./prompts/component.js";
import { registerRoutingPrompts } from "./prompts/routing.js";
import { registerDesignPrompts } from "./prompts/design.js";
import { registerFootprintPrompts } from "./prompts/footprint.js";
import { flagBackendFailuresAsErrors } from "./tools/failure-as-error.js";
import {
  BackgroundCalls,
  DEFAULT_HTTP_DEFER_AFTER_MS,
  enableBackgroundCalls,
  statusWaitLimitSeconds,
} from "./background-calls.js";
import { mergeCallOptions } from "./call-context.js";
import { McpHttpServer, type HttpOptions } from "./http-transport.js";
import { windowsHideOption } from "./hidden-windows.js";

/** Env var: defer a call still running after this many ms (0 = never). */
export const DEFER_AFTER_ENV = "KICAD_MCP_DEFER_AFTER_MS";

export interface KiCADServerOptions {
  /** "stdio" (default) or "http" (Streamable HTTP, see http-transport.ts). */
  transport?: "stdio" | "http";
  /** Required when transport is "http". */
  http?: HttpOptions;
  /** Override KICAD_MCP_DEFER_AFTER_MS (default: 20 s over HTTP, never over stdio). */
  deferAfterMs?: number;
  /** Progress heartbeat interval for long calls and job_status waits (default 5 s; tests). */
  progressIntervalMs?: number;
  /** How often job_status polls a Python job while waiting (default 2 s; tests). */
  jobPollMs?: number;
}

/** Deferral threshold: the env var, else the transport default. */
export function resolveDeferAfterMs(
  transport: "stdio" | "http",
  env: Record<string, string | undefined> = process.env,
): number {
  const raw = env[DEFER_AFTER_ENV];
  if (raw !== undefined && raw.trim() !== "") {
    const n = Number(raw);
    if (Number.isFinite(n) && n >= 0) return n;
  }
  return transport === "http" ? DEFAULT_HTTP_DEFER_AFTER_MS : 0;
}

/** The tool layout in effect for this process (code-mode.ts). */
export function resolveLayout(env: Record<string, string | undefined> = process.env): ToolLayout {
  return effectiveLayout(
    parseLayout(env[LAYOUT_ENV]).layout,
    parseOperatingMode(env[OPERATING_MODE_ENV]).mode,
  );
}

/** MCP `instructions` for the code layout: search, then run a program. */
const CODE_LAYOUT_INSTRUCTIONS =
  "KiCad PCB and schematic design in Code Mode. kicad_search finds operations (no arguments: " +
  "categories and a guide; query: matching operations as Python signatures). kicad_execute " +
  "runs a short Python program that calls them as kicad.<name>(**params), loops over nets or " +
  "parts, checks results and prints a compact summary: use one program instead of many tool " +
  "calls. Open a design first (kicad.open_project(filename=...)). Coordinates are mm. Board " +
  "changes are saved once per program; with save:false, operations that read the board file " +
  "(run_drc, exports, fab_package, autoroute) refuse unless called with saveFirst=True or " +
  "allowStale=True. get_board_2d_view and get_schematic_view return images; open_toolbox " +
  "exposes a category's tools directly. Delete board items with kicad.remove_items(uuids=...), " +
  "never board.Remove; if the worker is broken or wedged, call restart_worker.";

/** MCP `instructions`: what a client should know before it calls anything. */
export function serverInstructions(deferAfterMs: number, layout: ToolLayout = "classic"): string {
  const waitLimit = statusWaitLimitSeconds(deferAfterMs);
  return [
    layout === "code"
      ? CODE_LAYOUT_INSTRUCTIONS
      : "KiCad PCB and schematic design tools. Open a design first (open_project), then inspect " +
        "(get_project_info, project_status, query_* tools) before editing. Coordinates are mm.",
    "Long-running tools (autoroute, run_drc, run_erc, refill_zones, export_* and fab_package, " +
      "sync_schematic_to_board, the batch_* schematic tools, and others whose description says " +
      "'Long-running') can take minutes. Call them with async:true: the reply is {jobId} at " +
      "once. To learn when it ends without polling, also pass notifyFile (an absolute path; " +
      "a small JSON file {state, jobId, tool, elapsedSeconds, result or resultFile} is written " +
      "there when the job ends) and wait for that file. Otherwise call job_status {jobId, " +
      `waitSeconds} until state is succeeded or failed (waitSeconds up to ${waitLimit}` +
      (deferAfterMs > 0
        ? ": this server answers every call within that"
        : "; use a wait your client lets a call run") +
      "); with a progressToken job_status reports progress while it waits. The finished " +
      "status carries the tool's normal reply. autoroute's async result is written to the " +
      "board with job_apply.",
    deferAfterMs > 0
      ? `Any call still running after ${Math.round(deferAfterMs / 1000)} s is answered with a ` +
        "jobId the same way and keeps running: never repeat such a call, wait for it with " +
        "job_status."
      : "",
    "Tools that read the board file from disk (run_drc, kicad-cli exports, fab_package, " +
      "autoroute) refuse while the loaded board has unsaved edits (e.g. after kicad_execute " +
      "with save:false): pass saveFirst:true to save first, or allowStale:true to use the " +
      "saved file anyway.",
    "The KiCad worker runs one command at a time: while a long job runs, other calls queue " +
      "behind it. A reply with isError means nothing was changed; success:false with applied " +
      "items means a partial success (do not retry the applied part).",
  ]
    .filter(Boolean)
    .join("\n\n");
}

function getWindowsKiCadPythonCandidates(): string[] {
  const roots = [
    process.env.LOCALAPPDATA ? join(process.env.LOCALAPPDATA, "Programs", "KiCad") : undefined,
    "C:\\Program Files\\KiCad",
    "C:\\Program Files (x86)\\KiCad",
  ].filter((root): root is string => Boolean(root));

  const candidates: string[] = [];

  for (const root of roots) {
    if (!existsSync(root)) {
      continue;
    }

    try {
      const versionDirs = readdirSync(root, { withFileTypes: true })
        .filter((entry) => entry.isDirectory())
        .map((entry) => entry.name)
        .sort((a, b) => b.localeCompare(a, undefined, { numeric: true }));

      for (const versionDir of versionDirs) {
        candidates.push(join(root, versionDir, "bin", "python.exe"));
      }
    } catch (error: any) {
      logger.warn(`Failed to inspect KiCAD install directory ${root}: ${error.message}`);
    }
  }

  return [...new Set(candidates)];
}

/**
 * Derive the KiCAD bundled-Python site-packages path for a detected python.exe,
 * so PYTHONPATH follows the *same* install we picked (any version, Program Files
 * or per-user %LOCALAPPDATA%) instead of a hardcoded KiCad 9.0 path.
 *
 * KiCAD on Windows installs python at `<root>/<version>/bin/python.exe`, with
 * pcbnew under `<...>/bin/Lib/site-packages` (older/alt layouts use
 * `<version>/lib/python3/dist-packages`). Returns the first existing candidate,
 * or undefined if pythonExe isn't a KiCAD bundled python.
 */
function deriveKiCadSitePackages(pythonExe: string): string | undefined {
  if (process.platform !== "win32") return undefined;
  const lower = pythonExe.toLowerCase();
  if (!lower.endsWith("python.exe") || !lower.includes("kicad")) return undefined;
  const binDir = dirname(pythonExe); // <root>/<version>/bin
  const versionDir = dirname(binDir); // <root>/<version>
  const candidates = [
    join(binDir, "Lib", "site-packages"),
    join(versionDir, "lib", "python3", "dist-packages"),
  ];
  return candidates.find((p) => existsSync(p));
}

/**
 * True when pythonExe belongs to a virtual environment (venv / uv venv), i.e.
 * `<env>/Scripts/python.exe` or `<env>/bin/python` next to a `pyvenv.cfg`.
 * Such an environment resolves its own packages (and pcbnew, when created from
 * KiCad's Python with --system-site-packages), so no PYTHONPATH is injected.
 */
function isVirtualEnvPython(pythonExe: string): boolean {
  return isAbsolute(pythonExe) && existsSync(join(dirname(dirname(pythonExe)), "pyvenv.cfg"));
}

/**
 * Find the Python executable to use.
 * Prioritizes project venvs, then explicit overrides, then KiCAD-bundled Python
 * before falling back to system Python.
 */
function findPythonExecutable(scriptPath: string): string {
  const isWindows = process.platform === "win32";
  const isMac = process.platform === "darwin";
  const isLinux = !isWindows && !isMac;

  // Get the project root (parent of the python/ directory)
  const projectRoot = dirname(dirname(scriptPath));

  // Check for virtual environment
  const venvPaths = [
    join(projectRoot, "venv", isWindows ? "Scripts" : "bin", isWindows ? "python.exe" : "python"),
    join(projectRoot, ".venv", isWindows ? "Scripts" : "bin", isWindows ? "python.exe" : "python"),
  ];

  for (const venvPath of venvPaths) {
    if (existsSync(venvPath)) {
      logger.info(`Found virtual environment Python at: ${venvPath}`);
      return venvPath;
    }
  }

  // Allow override via KICAD_PYTHON environment variable (any platform)
  if (process.env.KICAD_PYTHON) {
    logger.info(`Using KICAD_PYTHON environment variable: ${process.env.KICAD_PYTHON}`);
    return process.env.KICAD_PYTHON;
  }

  // Platform-specific KiCAD bundled Python detection
  if (isWindows) {
    // Windows: Always prefer KiCAD's bundled Python (pcbnew.pyd is compiled for it).
    for (const kicadPython of getWindowsKiCadPythonCandidates()) {
      if (existsSync(kicadPython)) {
        logger.info(`Found KiCAD bundled Python at: ${kicadPython}`);
        return kicadPython;
      }
    }
  } else if (isMac) {
    // macOS: Try KiCAD's bundled Python (check multiple versions and locations)
    const kicadPythonVersions = ["3.9", "3.10", "3.11", "3.12", "3.13"];

    // Standard KiCAD installation paths
    // Same list, same order as _macos_bundle_candidates() in
    // python/utils/kicad_roots.py, so the interpreter picked here and the
    // libraries/kicad-cli picked there come from the same install.
    const kicadAppPaths = [
      "/Applications/KiCad/KiCad.app",
      "/Applications/KiCad.app", // App dragged straight into /Applications (#543)
      `${process.env.HOME}/Applications/KiCad/KiCad.app`, // User Applications folder
      `${process.env.HOME}/Applications/KiCad.app`,
      "/Applications/KiCAD/KiCad.app", // Alternative capitalization
      `${process.env.HOME}/Applications/KiCad/KiCAD.app`,
    ];

    // Check all KiCAD app locations with all Python versions
    for (const appPath of kicadAppPaths) {
      for (const version of kicadPythonVersions) {
        const kicadPython = `${appPath}/Contents/Frameworks/Python.framework/Versions/${version}/bin/python3`;
        if (existsSync(kicadPython)) {
          logger.info(`Found KiCAD bundled Python at: ${kicadPython}`);
          return kicadPython;
        }
      }
    }

    // Fallback to Homebrew Python (if pcbnew is installed via pip)
    const homebrewPaths = [
      "/opt/homebrew/bin/python3", // Apple Silicon
      "/usr/local/bin/python3", // Intel Mac
      "/opt/homebrew/bin/python3.12",
      "/opt/homebrew/bin/python3.11",
    ];

    for (const path of homebrewPaths) {
      if (existsSync(path)) {
        logger.info(`Found Homebrew Python at: ${path} (ensure pcbnew is importable)`);
        return path;
      }
    }
  } else if (isLinux) {
    // Linux: Try KiCAD bundled Python locations first
    const linuxKicadPaths = [
      "/usr/lib/kicad/bin/python3",
      "/usr/local/lib/kicad/bin/python3",
      "/opt/kicad/bin/python3",
    ];

    for (const path of linuxKicadPaths) {
      if (existsSync(path)) {
        logger.info(`Found KiCAD bundled Python at: ${path}`);
        return path;
      }
    }

    // Resolve system python3 to full path using 'which'
    try {
      const result = execSync("which python3", {
        encoding: "utf-8",
        ...windowsHideOption(),
      }).trim();
      if (result && existsSync(result)) {
        logger.info(`Resolved system Python via which: ${result}`);
        return result;
      }
    } catch (e) {
      logger.warn("Failed to resolve python3 via which command");
    }

    // Fallback to common system paths
    const systemPaths = ["/usr/bin/python3", "/bin/python3"];
    for (const path of systemPaths) {
      if (existsSync(path)) {
        logger.info(`Found system Python at: ${path}`);
        return path;
      }
    }
  }

  // Default to system Python (last resort)
  logger.info("Using system Python (no venv found)");
  return isWindows ? "python.exe" : "python3";
}

/**
 * KiCAD MCP Server class
 */
/**
 * Crash-loop budget for automatic Python worker restarts: after this many
 * restarts inside the window the worker stays down until restart_worker (or a
 * restart of the MCP server) brings it back (see restartPythonProcess).
 */
const MAX_RESTARTS_PER_WINDOW = 3;
const RESTART_WINDOW_MS = 5 * 60_000;
/** How long the re-open of the board after a restart may take. */
const REOPEN_TIMEOUT_MS = 120_000;
/** How long after a refused restart_worker the next reply still repeats the refusal. */
const RESTART_REFUSAL_NOTE_MS = 30 * 60 * 1000;

/** How long restart_worker waits for a responsive worker to describe its state. */
const SESSION_STATE_TIMEOUT_MS = 5_000;
/** Background calls that do not hold the worker (a restart does not lose them). */
const WORKER_FREE_TOOLS = new Set(["restart_worker"]);

/** What a worker restart did (restartPythonProcess). */
export interface RestartOutcome {
  pid?: number;
  /** The board re-opened after the restart, when one was asked for. */
  reopen?: { boardPath: string; success: boolean; message?: string; brokenAgain?: unknown };
}

export class KiCADMcpServer implements WorkerControl {
  private server: McpServer;
  private pythonProcess: ChildProcess | null = null;
  private pythonExecutable: string | null = null;
  private pythonEnv: NodeJS.ProcessEnv | null = null;
  private restartPromise: Promise<RestartOutcome> | null = null;
  /**
   * The board file the worker last reported holding (its replies carry
   * `_workerBoard` whenever that changes: open_project, open_board, a boardPath
   * switch, close_project, a program's kicad.open_project). A restart re-opens it.
   */
  private lastBoard: string | null = null;
  /** The last refused restart_worker, repeated in the next reply (MCP_ISSUES #122). */
  private restartRefusal?: { at: number; message: string };
  /** restart_worker holds the queue while it asks the worker about its state. */
  private holdQueue = false;
  /** The command the worker is executing for a caller (for restart_worker's report). */
  private currentCommand: string | null = null;
  /** The request id of a sendInternal command in flight (its reply never triggers recovery). */
  private internalRequestId: number | null = null;
  private stopping = false;
  /**
   * True from start() until the first worker is spawned. start() connects the
   * transport, then runs a pcbnew import check before spawning; a tool call in
   * that window has no worker and no restart to wait for, so it is queued
   * rather than rejected (#453).
   */
  private starting = false;
  /** Start times of recent automatic worker restarts (crash-loop budget). */
  private restartTimes: number[] = [];
  private kicadScriptPath: string;
  /** Which registered tools a client sees; set up in registerAll(). */
  private toolboxes!: ToolboxManager;
  private stdioTransport?: StdioServerTransport;
  private readonly transportKind: "stdio" | "http";
  private readonly httpOptions?: HttpOptions;
  private httpServer?: McpHttpServer;
  /** Background calls (async:true / deferred), shared by every MCP session. */
  readonly backgroundCalls = new BackgroundCalls();
  private readonly deferAfterMs: number;
  private readonly progressIntervalMs?: number;
  private readonly jobPollMs?: number;
  private requestQueue: Array<{
    request: {
      command: string;
      params: any;
      timeout: number;
      requestId: number;
    };
    resolve: Function;
    reject: Function;
  }> = [];
  private processingRequest = false;
  private responseBuffer: string = "";
  /** Monotonic bridge-local ID; Python echoes it back as `_requestId` (#373). */
  private nextInternalRequestId = 1;
  private currentRequestHandler: {
    requestId: number;
    resolve: Function;
    reject: Function;
    timeoutHandle: NodeJS.Timeout;
  } | null = null;
  /**
   * A command whose caller already got a timeout error but which the worker is
   * still executing (MCP_ISSUES #4). The worker is deliberately not killed so it
   * cannot be interrupted mid-write; new calls fail fast until it finishes.
   */
  private orphanedRequest: { requestId: number; command: string; timedOutAt: number } | null = null;
  /** How long an orphaned command may run before the worker is deemed wedged. */
  private timeoutGraceMs = computeTimeoutGrace();

  /** Resolved when Python prints {"type":"ready"} — stdin loop is live. */
  private readyPromise!: Promise<void>;
  private resolveReady!: () => void;
  private rejectReady!: (err: Error) => void;
  /** Accumulates stdout until the READY marker is seen. */
  private startupBuffer: string = "";
  /** True after READY marker detected; persistent handler takes over. */
  private readyDetected: boolean = false;

  private resetReadyState(): void {
    this.startupBuffer = "";
    this.responseBuffer = "";
    this.readyDetected = false;
    this.readyPromise = new Promise((resolve, reject) => {
      this.resolveReady = resolve;
      this.rejectReady = reject;
    });
  }

  /**
   * Constructor for the KiCAD MCP Server
   * @param kicadScriptPath Path to the Python KiCAD interface script
   * @param logLevel Log level for the server
   */
  constructor(
    kicadScriptPath: string,
    logLevel: "error" | "warn" | "info" | "debug" = "info",
    options: KiCADServerOptions = {},
  ) {
    // Set up the logger
    logger.setLogLevel(logLevel);

    // Check if KiCAD script exists
    this.kicadScriptPath = kicadScriptPath;
    if (!existsSync(this.kicadScriptPath)) {
      throw new Error(`KiCAD interface script not found: ${this.kicadScriptPath}`);
    }

    this.transportKind = options.transport ?? "stdio";
    if (this.transportKind === "http" && !options.http) {
      throw new Error("HTTP transport needs its options (see resolveHttpOptions)");
    }
    this.httpOptions = options.http;
    this.deferAfterMs = options.deferAfterMs ?? resolveDeferAfterMs(this.transportKind);
    this.progressIntervalMs = options.progressIntervalMs;
    this.jobPollMs = options.jobPollMs;

    // Create the ready promise (resolved when Python sends {"type":"ready"})
    this.resetReadyState();

    if (this.transportKind === "stdio") {
      this.stdioTransport = new StdioServerTransport();
      logger.info("Using STDIO transport for local communication");
    } else {
      logger.info("Using Streamable HTTP transport");
    }

    // The primary MCP server: the one stdio connects to. Over HTTP every
    // session builds its own with createMcpServer().
    const primary = this.createMcpServer();
    this.server = primary.server;
    this.toolboxes = primary.toolboxes;
    logger.info("All KiCAD tools, resources, and prompts registered");
    logger.info(this.toolboxes.describe());
  }

  /**
   * Build an McpServer with every tool, resource and prompt registered. All of
   * them drive this bridge's single Python worker, so every server built here
   * sees the same open project; tool visibility (toolboxes) is per server.
   */
  createMcpServer(): { server: McpServer; toolboxes: ToolboxManager } {
    const server = new McpServer(
      {
        name: "kicad-mcp-server",
        version: "2.10.0",
        description: "MCP server for KiCAD PCB design operations",
      },
      { instructions: serverInstructions(this.deferAfterMs, resolveLayout()) },
    );
    const toolboxes = this.registerAll(server);
    return { server, toolboxes };
  }

  /**
   * Register all tools, resources, and prompts on `server`
   */
  private registerAll(server: McpServer): ToolboxManager {
    logger.debug("Registering KiCAD tools, resources, and prompts...");

    // Toolboxes decide which registered tools a client sees (toolboxes.ts). The
    // manager has to see every registration, so it wraps the server first.
    const operatingMode = parseOperatingMode(process.env[OPERATING_MODE_ENV]);
    if (operatingMode.unrecognised !== undefined) {
      logger.error(
        `${OPERATING_MODE_ENV}=${operatingMode.unrecognised} is not a mode ` +
          `(write, readonly, manufacturing); using readonly`,
      );
    }
    // A backend reply of {success: false} is an MCP error (failure-as-error.ts).
    flagBackendFailuresAsErrors(server);
    // Long tools take async:true; over HTTP slow calls are answered with a jobId.
    enableBackgroundCalls(server, this.backgroundCalls, {
      deferAfterMs: this.deferAfterMs,
      progressIntervalMs: this.progressIntervalMs,
    });
    const layout = resolveLayout();
    const toolboxes = new ToolboxManager(
      server,
      toolboxSettingForLayout(layout, process.env[TOOLBOXES_ENV]),
      operatingMode.mode,
      layout,
    );
    toolboxes.captureRegistrations();
    const rawLayout = parseLayout(process.env[LAYOUT_ENV]).unrecognised;
    if (rawLayout !== undefined) {
      logger.warn(`${LAYOUT_ENV}=${rawLayout} is not a layout (code, classic); using code`);
    }
    if (toolboxes.setting.mode === "toolboxes" && toolboxes.setting.unknown.length > 0) {
      logger.warn(
        `${TOOLBOXES_ENV}: ignoring unknown toolbox name(s): ${toolboxes.setting.unknown.join(", ")}`,
      );
    }

    // Register the discovery tools first
    registerRouterTools(server, this.callKicadScript.bind(this), toolboxes);
    registerToolboxTools(server, toolboxes);

    // Register all tools
    registerProjectTools(server, this.callKicadScript.bind(this));
    registerBoardTools(server, this.callKicadScript.bind(this), this);
    registerBoardEditTools(server, this.callKicadScript.bind(this));
    registerComponentTools(server, this.callKicadScript.bind(this));
    registerRoutingTools(server, this.callKicadScript.bind(this));
    registerBoardQueryTools(server, this.callKicadScript.bind(this));
    registerDesignRuleTools(server, this.callKicadScript.bind(this));
    registerExportTools(server, this.callKicadScript.bind(this));
    registerSchematicTools(server, this.callKicadScript.bind(this));
    registerLibraryTools(server, this.callKicadScript.bind(this));
    registerSymbolLibraryTools(server, this.callKicadScript.bind(this));
    registerSchematicHierarchyTools(server, this.callKicadScript.bind(this));
    registerSchematicLayoutTools(server, this.callKicadScript.bind(this));
    registerSchematicBatchTools(server, this.callKicadScript.bind(this));
    registerJLCPCBApiTools(server, this.callKicadScript.bind(this));
    registerDigiKeyApiTools(server, this.callKicadScript.bind(this));
    registerPartsRegistryTools(server);
    registerDatasheetTools(server, this.callKicadScript.bind(this));
    registerFootprintTools(server, this.callKicadScript.bind(this));
    registerSymbolCreatorTools(server, this.callKicadScript.bind(this));
    registerUITools(server, this.callKicadScript.bind(this));
    registerGuiDriverTools(server, this.callKicadScript.bind(this));
    registerFreeroutingTools(server, this.callKicadScript.bind(this));
    registerRoutingWorkflowTools(server, this.callKicadScript.bind(this));
    registerBoardRepairTools(server, this.callKicadScript.bind(this));
    registerPlacementTools(server, this.callKicadScript.bind(this));
    registerStagePlacementTools(server, this.callKicadScript.bind(this));
    registerPlacementWhatIfTools(server, this.callKicadScript.bind(this));
    registerJobTools(server, this.callKicadScript.bind(this), this.backgroundCalls, {
      deferAfterMs: this.deferAfterMs,
      progressIntervalMs: this.progressIntervalMs,
      pythonPollMs: this.jobPollMs,
    });
    registerParallelTools(server, this.callKicadScript.bind(this));
    registerRouteBoardTools(server, this.callKicadScript.bind(this));
    registerEagleTools(server, this.callKicadScript.bind(this));
    registerPcbImportTools(server, this.callKicadScript.bind(this));
    registerFinishingTools(server, this.callKicadScript.bind(this));
    registerPowerFinishingTools(server, this.callKicadScript.bind(this));
    registerCompletionTools(server, this.callKicadScript.bind(this));
    registerCopperNormalizeTools(server, this.callKicadScript.bind(this));
    registerCopperCheckTools(server, this.callKicadScript.bind(this));
    registerPowerTreeTools(server, this.callKicadScript.bind(this));
    registerVariantTools(server, this.callKicadScript.bind(this));
    registerValidationTools(server, this.callKicadScript.bind(this));
    registerFabBomTools(server, this.callKicadScript.bind(this));
    registerCodeModeTools(server, this.callKicadScript.bind(this));
    registerPartsWorkflowTools(server, this.callKicadScript.bind(this));
    registerSchematicDesignFileTools(server, this.callKicadScript.bind(this));
    registerBoardSetupTools(server, this.callKicadScript.bind(this));
    registerWorkerTools(server, this);
    // Register all resources
    registerProjectResources(server, this.callKicadScript.bind(this));
    registerBoardResources(server, this.callKicadScript.bind(this));
    registerComponentResources(server, this.callKicadScript.bind(this));
    registerLibraryResources(server, this.callKicadScript.bind(this));

    // Register all prompts
    registerComponentPrompts(server);
    registerRoutingPrompts(server);
    registerDesignPrompts(server);
    registerFootprintPrompts(server);

    toolboxes.annotateReadOnly();
    toolboxes.applyVisibility();
    return toolboxes;
  }

  /**
   * Validate prerequisites before starting the server
   */
  private async validatePrerequisites(pythonExe: string): Promise<boolean> {
    const isWindows = process.platform === "win32";
    const isLinux = process.platform !== "win32" && process.platform !== "darwin";
    const errors: string[] = [];

    // Check if Python executable exists (for absolute paths) or is executable (for commands)
    const isAbsolutePath =
      pythonExe.startsWith("/") || pythonExe.startsWith("C:") || pythonExe.startsWith("\\");
    let pythonExecutableAvailable = true;

    if (isAbsolutePath) {
      // Absolute path: use existsSync
      if (!existsSync(pythonExe)) {
        pythonExecutableAvailable = false;
        errors.push(`Python executable not found: ${pythonExe}`);

        if (isWindows) {
          errors.push("Windows: Install KiCAD 9.0+ from https://www.kicad.org/download/windows/");
          errors.push("Or run: .\\setup-windows.ps1 for automatic configuration");
        } else if (isLinux) {
          errors.push("Linux: Install KiCAD 9.0+ or set KICAD_PYTHON environment variable");
          errors.push("Set KICAD_PYTHON to specify a custom Python path");
        }
      }
    } else {
      // Command name: verify it's executable via --version test
      logger.info(`Validating command-based Python executable: ${pythonExe}`);
      try {
        const { stdout } = await new Promise<{
          stdout: string;
          stderr: string;
        }>((resolve, reject) => {
          exec(
            `"${pythonExe}" --version`,
            {
              timeout: 3000,
              env: { ...process.env },
              ...windowsHideOption(),
            },
            (error: any, stdout: string, stderr: string) => {
              if (error) {
                reject(error);
              } else {
                resolve({ stdout, stderr });
              }
            },
          );
        });

        logger.info(`Python version check passed: ${stdout.trim()}`);
      } catch (error: any) {
        pythonExecutableAvailable = false;
        errors.push(`Python executable not found in PATH: ${pythonExe}`);
        errors.push(`Error: ${error.message}`);
        errors.push("Set KICAD_PYTHON environment variable to specify full path");

        if (isLinux) {
          errors.push("");
          errors.push("Linux troubleshooting:");
          errors.push("1. Check if python3 is installed: which python3");
          errors.push("2. Install KiCAD: sudo apt install kicad (Ubuntu/Debian)");
          errors.push("3. Set KICAD_PYTHON=/usr/bin/python3 in your MCP config");
        }
      }
    }

    // Check if kicad_interface.py exists
    if (!existsSync(this.kicadScriptPath)) {
      errors.push(`KiCAD interface script not found: ${this.kicadScriptPath}`);
    }

    // Check if dist/index.js exists (if running from compiled code)
    const distPath = join(dirname(dirname(this.kicadScriptPath)), "dist", "index.js");
    if (!existsSync(distPath)) {
      errors.push("Project not built. Run: npm run build");
    }

    // Try to test pcbnew import (quick validation)
    if (pythonExecutableAvailable && existsSync(this.kicadScriptPath)) {
      logger.info("Validating pcbnew module access...");

      const testCommand = `"${pythonExe}" -c "import pcbnew; print('OK')"`;

      try {
        const { stdout, stderr } = await new Promise<{
          stdout: string;
          stderr: string;
        }>((resolve, reject) => {
          exec(
            testCommand,
            {
              timeout: 5000,
              env: { ...process.env },
              ...windowsHideOption(),
            },
            (error: any, stdout: string, stderr: string) => {
              if (error) {
                reject(error);
              } else {
                resolve({ stdout, stderr });
              }
            },
          );
        });

        if (!stdout.includes("OK")) {
          errors.push("pcbnew module import test failed");
          errors.push(`Output: ${stdout}`);
          errors.push(`Errors: ${stderr}`);

          if (isWindows) {
            errors.push("");
            errors.push("Windows troubleshooting:");
            errors.push(
              "1. Set PYTHONPATH=C:\\Program Files\\KiCad\\9.0\\lib\\python3\\dist-packages",
            );
            errors.push(
              '2. Test: "C:\\Program Files\\KiCad\\9.0\\bin\\python.exe" -c "import pcbnew"',
            );
            errors.push("3. Run: .\\setup-windows.ps1 for automatic fix");
            errors.push("4. See: docs/WINDOWS_TROUBLESHOOTING.md");
          }
        } else {
          logger.info("✓ pcbnew module validated successfully");
        }
      } catch (error: any) {
        errors.push(`pcbnew validation failed: ${error.message}`);

        if (isWindows) {
          errors.push("");
          errors.push("This usually means:");
          errors.push("- KiCAD is not installed");
          errors.push("- PYTHONPATH is incorrect");
          errors.push("- Python cannot find pcbnew module");
          errors.push("");
          errors.push("Quick fix: Run .\\setup-windows.ps1");
        }
      }
    }

    // Log all errors
    if (errors.length > 0) {
      logger.error("=".repeat(70));
      logger.error("STARTUP VALIDATION FAILED");
      logger.error("=".repeat(70));
      errors.forEach((err) => logger.error(err));
      logger.error("=".repeat(70));

      // Also write to stderr for Claude Desktop to capture
      process.stderr.write("\n" + "=".repeat(70) + "\n");
      process.stderr.write("KiCAD MCP Server - Startup Validation Failed\n");
      process.stderr.write("=".repeat(70) + "\n");
      errors.forEach((err) => process.stderr.write(err + "\n"));
      process.stderr.write("=".repeat(70) + "\n\n");

      return false;
    }

    return true;
  }

  /**
   * Start the MCP server and the Python KiCAD interface
   */
  async start(): Promise<void> {
    try {
      logger.info("Starting KiCAD MCP server...");
      this.stopping = false;
      this.starting = true;
      this.restartTimes = [];

      // ——— Phase 0: connect MCP transport BEFORE anything else ———
      // Python + pcbnew/wxApp initialisation can take 55-125 s. If the
      // transport only connects afterwards, every request the client sends
      // in that window sits unread on our stdin -- clients stack a drain
      // listener per unresolved send, tripping MaxListenersExceededWarning
      // (#377) and connect timeouts. Tools, resources and prompts are all
      // registered in the constructor, so initialize/tools/list/prompts/get
      // need no Python; tool CALLS queue until the backend is ready (see
      // processNextRequest's ready gate).
      if (this.transportKind === "http") {
        // Over HTTP each session connects its own server (http-transport.ts).
        this.httpServer = new McpHttpServer(
          this.httpOptions!,
          () => this.createMcpServer().server,
          { ready: () => this.readyDetected },
        );
        await this.httpServer.listen();
        process.stderr.write(`KiCAD MCP HTTP endpoint: ${this.httpServer.url}\n`);
      } else {
        logger.info("Connecting MCP server to STDIO transport...");
        try {
          await this.server.connect(this.stdioTransport!);
          logger.info("Successfully connected to STDIO transport");
        } catch (error) {
          logger.error(`Failed to connect to STDIO transport: ${error}`);
          throw error;
        }
      }

      // Start the Python process for KiCAD scripting
      logger.info(`Starting Python process with script: ${this.kicadScriptPath}`);
      const pythonExe = findPythonExecutable(this.kicadScriptPath);

      logger.info(`Using Python executable: ${pythonExe}`);

      // Validate prerequisites
      const isValid = await this.validatePrerequisites(pythonExe);
      if (!isValid) {
        throw new Error("Prerequisites validation failed. See logs above for details.");
      }
      // PYTHONPATH precedence: explicit env override → site-packages derived
      // from the detected KiCAD python (any version / install location) →
      // legacy 9.0 fallback as a last resort. A virtual environment gets no
      // injected PYTHONPATH: it would precede the venv's site-packages and
      // shadow its pinned packages with KiCad's bundled copies.
      const usingVenv = isVirtualEnvPython(pythonExe);
      const derivedSitePackages = usingVenv ? undefined : deriveKiCadSitePackages(pythonExe);
      if (usingVenv && !process.env.PYTHONPATH) {
        logger.info("Using virtual environment packages (no PYTHONPATH injected)");
      } else if (derivedSitePackages && !process.env.PYTHONPATH) {
        logger.info(`Using KiCAD site-packages: ${derivedSitePackages}`);
      }
      const pythonPath =
        process.env.PYTHONPATH ||
        (usingVenv
          ? undefined
          : derivedSitePackages || "C:/Program Files/KiCad/9.0/lib/python3/dist-packages");
      this.pythonExecutable = pythonExe;
      this.pythonEnv = {
        ...process.env,
        ...(pythonPath ? { PYTHONPATH: pythonPath } : {}),
      };

      this.spawnPythonProcess();
      // A worker exists now; queued calls run once it reports READY.
      this.starting = false;

      // ——— Phase 2: wait for Python READY ———
      logger.info("Waiting for Python process to be ready...");
      await this.waitForReady(120_000);
      logger.info("Python process is ready.");
      // ——— Phase 3: background warm-up (transport already live) ———
      // Warm-up can take 55-125 s (wxApp + symbol library parse), but
      // the MCP transport is already live so the client timeout does not
      // apply.  Tools invoked during warm-up will work; the first
      // search_symbols may be slower if warm-up hasn't completed yet.
      logger.info("Sending warm-up command (background)...");
      await this.runWarmup(120_000);
      logger.info("Warm-up complete — pcbnew/wxApp initialised");

      // Write a ready message to stderr (for debugging)
      process.stderr.write("KiCAD MCP SERVER READY\n");

      logger.info("KiCAD MCP server started and ready");
    } catch (error) {
      this.starting = false;
      logger.error(`Failed to start KiCAD MCP server: ${error}`);
      // Calls queued during start-up would otherwise wait forever.
      this.rejectQueuedRequests(error instanceof Error ? error : new Error(String(error)));
      throw error;
    }
  }

  /**
   * Stop the MCP server and clean up resources
   */
  async stop(): Promise<void> {
    logger.info("Stopping KiCAD MCP server...");
    this.stopping = true;
    if (this.httpServer) {
      await this.httpServer.close();
      this.httpServer = undefined;
    }

    // Stop the Python process if it's running. If it is in the middle of a
    // command, close its stdin first so it can finish (the stdin loop exits on
    // EOF after the current command) instead of being killed mid-write; force
    // it only if it does not exit promptly.
    const worker = this.pythonProcess;
    this.pythonProcess = null;
    if (worker) {
      if (this.processingRequest && worker.exitCode === null) {
        const exited = new Promise<void>((resolve) => worker.once("exit", () => resolve()));
        worker.stdin?.end();
        await Promise.race([exited, new Promise((resolve) => setTimeout(resolve, 5_000))]);
      }
      if (worker.exitCode === null) worker.kill();
    }

    logger.info("KiCAD MCP server stopped");
  }

  private spawnPythonProcess(): void {
    if (!this.pythonExecutable || !this.pythonEnv) {
      throw new Error("Python worker configuration is not initialized");
    }

    this.resetReadyState();
    const worker = spawn(this.pythonExecutable, [this.kicadScriptPath], {
      stdio: ["pipe", "pipe", "pipe"],
      env: this.pythonEnv,
      ...windowsHideOption(),
    });
    this.pythonProcess = worker;

    worker.on("exit", (code, signal) => {
      if (this.pythonProcess !== worker) return;

      const error = new Error(`Python process exited with code ${code} and signal ${signal}`);
      logger.warn(error.message);
      this.pythonProcess = null;

      if (!this.readyDetected) {
        // Died before its READY handshake. On the initial start() this
        // rejects waitForReady so start() fails and the caller decides;
        // during a restart it fails that restart, which drains the queue.
        // Spawning a replacement from here as well would leave a second
        // worker running after the caller has given up.
        this.rejectReady(error);
        return;
      }

      if (this.currentRequestHandler) {
        clearTimeout(this.currentRequestHandler.timeoutHandle);
        const handler = this.currentRequestHandler;
        this.currentRequestHandler = null;
        this.processingRequest = false;
        this.responseBuffer = "";
        handler.reject(error);
      }

      if (!this.stopping && !this.restartPromise) {
        void this.restartPythonProcess(error.message);
      }
    });

    worker.on("error", (err) => {
      logger.error(`Python process error: ${err.message}`);
    });

    worker.stderr?.on("data", (data: Buffer) => {
      logger.error(`Python stderr: ${data.toString()}`);
    });

    worker.stdout?.on("data", (data: Buffer) => {
      // A worker that was replaced (restart) may still flush output: not ours to parse.
      if (this.pythonProcess !== worker) return;
      if (this.readyDetected) {
        this.handlePythonResponse(data);
        return;
      }

      this.startupBuffer += data.toString();
      const lines = this.startupBuffer.split("\n");
      for (let i = 0; i < lines.length; i++) {
        const line = lines[i].trim();
        if (!line) continue;
        try {
          const obj = JSON.parse(line);
          if (obj.type !== "ready") continue;

          logger.info("Python process READY — stdin loop is live");
          this.readyDetected = true;
          const remaining = lines.slice(i + 1).join("\n");
          if (remaining.trim()) this.handlePythonResponse(Buffer.from(remaining));
          this.resolveReady();
          setTimeout(() => this.processNextRequest(), 0);
          return;
        } catch {
          // The READY line may be split across stdout chunks.
        }
      }
    });
  }

  /**
   * Replace the worker. Automatic restarts (a crash, a wedged command, a worker
   * that reports its SWIG state corrupted) count against the crash-loop budget;
   * a manual one (restart_worker) does not, and clears it: like restarting the
   * MCP server, it is a deliberate decision, and it must work after the budget
   * ran out. With `reopenBoard` the new worker opens that board before any
   * queued call runs.
   */
  private restartPythonProcess(
    reason: string,
    options: { manual?: boolean; reopenBoard?: string | null } = {},
  ): Promise<RestartOutcome> {
    if (this.restartPromise) return this.restartPromise;

    const oldWorker = this.pythonProcess;
    this.pythonProcess = null;
    oldWorker?.kill();
    // Callers settle the in-flight request first; never leave one hanging.
    this.abandonCurrentRequest(new Error(`The KiCad worker was restarted (${reason})`));

    // Crash-loop budget. A worker that keeps dying (a broken KiCad install,
    // a board that crashes pcbnew on load) would otherwise be respawned
    // forever, each attempt costing a full pcbnew start-up. Past the budget
    // the worker stays down and every call fails fast with "Python process
    // for KiCAD scripting is not running" until restart_worker is called.
    const now = Date.now();
    if (options.manual) {
      this.restartTimes = [];
    } else {
      this.restartTimes = this.restartTimes.filter((t) => now - t < RESTART_WINDOW_MS);
      if (this.restartTimes.length >= MAX_RESTARTS_PER_WINDOW) {
        const error = new Error(
          `Python process restarted ${MAX_RESTARTS_PER_WINDOW} times in the last ` +
            `${RESTART_WINDOW_MS / 60_000} minutes (latest reason: ${reason}); not restarting ` +
            "again automatically. Call restart_worker (or restart the MCP server) to recover.",
        );
        logger.error(error.message);
        this.rejectQueuedRequests(error);
        return Promise.resolve({});
      }
      this.restartTimes.push(now);
    }

    logger.warn(`Restarting Python process after ${reason}`);
    this.restartPromise = (async (): Promise<RestartOutcome> => {
      this.spawnPythonProcess();
      await this.waitForReady(120_000);
      logger.info("Python process restarted successfully");
      const outcome: RestartOutcome = { pid: this.pythonProcess?.pid };
      const board = options.reopenBoard;
      if (board) {
        try {
          const result = await this.sendInternal(
            "open_project",
            { filename: board },
            REOPEN_TIMEOUT_MS,
          );
          outcome.reopen = {
            boardPath: board,
            success: result?.success !== false && !result?.workerRestartRequired,
            ...(result?.message ? { message: String(result.message) } : {}),
            ...(result?.workerRestartRequired ? { brokenAgain: result.workerRestartRequired } : {}),
          };
        } catch (error: any) {
          outcome.reopen = { boardPath: board, success: false, message: error.message };
        }
        logger.info(
          `Re-opened ${board} after the restart: ${outcome.reopen.success ? "ok" : "failed"}`,
        );
      }
      return outcome;
    })()
      .catch((error) => {
        // Single-shot: a replacement that never reports READY is not retried.
        logger.error(`Failed to restart Python process: ${error}`);
        this.rejectQueuedRequests(error);
        throw error;
      })
      .finally(() => {
        this.restartPromise = null;
        this.processNextRequest();
      });

    // Callers that only need recovery should not create unhandled rejections.
    void this.restartPromise.catch(() => undefined);
    return this.restartPromise;
  }

  /** Settle the request the worker was executing (it will not answer any more). */
  private abandonCurrentRequest(error: Error): void {
    const handler = this.currentRequestHandler;
    this.currentRequestHandler = null;
    this.currentCommand = null;
    this.processingRequest = false;
    this.orphanedRequest = null;
    this.responseBuffer = "";
    if (handler) {
      clearTimeout(handler.timeoutHandle);
      handler.reject(error);
    }
  }

  /**
   * Send one command to the worker outside the queue (re-open after a restart,
   * restart_worker's state query). Only while nothing else is in flight.
   */
  private sendInternal(command: string, params: any, timeoutMs: number): Promise<any> {
    return new Promise((resolve, reject) => {
      const worker = this.pythonProcess;
      if (!worker?.stdin || !this.readyDetected || this.processingRequest) {
        reject(new Error("the worker is not running or is busy"));
        return;
      }
      const requestId = this.allocateInternalRequestId();
      const timeoutHandle = setTimeout(() => {
        if (this.currentRequestHandler?.requestId !== requestId) return;
        // Its late answer is discarded by id.
        this.currentRequestHandler = null;
        this.processingRequest = false;
        reject(new Error(`${command} did not answer within ${timeoutMs / 1000} s`));
        setTimeout(() => this.processNextRequest(), 0);
      }, timeoutMs);
      this.processingRequest = true;
      this.internalRequestId = requestId;
      this.currentRequestHandler = { requestId, resolve, reject, timeoutHandle };
      worker.stdin.write(JSON.stringify({ command, params, requestId }) + "\n");
    });
  }

  /**
   * A reply flagged `workerRestartRequired`: the worker found its SWIG state
   * corrupted and cannot repair it in-process (python/utils/worker_health.py).
   * Restart it and re-open the board from disk before the next queued call. The
   * call that got the flag is not repeated; its reply says what happened.
   */
  private recoverBrokenWorker(info: any): Record<string, unknown> {
    const board = (info && typeof info.boardPath === "string" && info.boardPath) || this.lastBoard;
    if (this.stopping) return { restarting: false, reason: "the MCP server is stopping" };
    if (this.restartPromise) return { restarting: true, reopen: board ?? null };
    const now = Date.now();
    const recent = this.restartTimes.filter((t) => now - t < RESTART_WINDOW_MS).length;
    if (recent >= MAX_RESTARTS_PER_WINDOW) {
      void this.restartPythonProcess(`worker reported corrupted SWIG state: ${info?.reason}`);
      return {
        restarting: false,
        reason:
          `the worker was already restarted ${recent} times in the last ` +
          `${RESTART_WINDOW_MS / 60_000} minutes, so it was stopped instead; call ` +
          "restart_worker to start it again",
      };
    }
    void this.restartPythonProcess(`worker reported corrupted SWIG state: ${info?.reason}`, {
      reopenBoard: board,
    });
    return {
      restarting: true,
      reopen: board ?? null,
      message:
        "The MCP server is restarting the KiCad worker" +
        (board ? ` and re-opening ${board} from disk` : "") +
        "; the next call waits for it. This call is not repeated automatically.",
    };
  }

  // ---------------------------------------------------------------- WorkerControl

  lastBoardPath(): string | undefined {
    return this.lastBoard ?? undefined;
  }

  unavailableReason(): string | undefined {
    if (this.stopping) return "the MCP server is stopping";
    if (this.starting || (this.pythonProcess && !this.readyDetected && !this.restartPromise)) {
      return "the KiCad worker is still starting";
    }
    if (this.restartPromise) return "the KiCad worker is restarting";
    if (!this.pythonProcess) return "the KiCad worker is not running";
    if (this.orphanedRequest) {
      const seconds = Math.round((Date.now() - this.orphanedRequest.timedOutAt) / 1000);
      return (
        `the KiCad worker is wedged: it is still finishing '${this.orphanedRequest.command}', ` +
        `which timed out ${seconds} s ago`
      );
    }
    return undefined;
  }

  renderBoardFile(params: Record<string, unknown>): Promise<any> {
    const python = this.pythonExecutable ?? findPythonExecutable(this.kicadScriptPath);
    return runBoardViewHelper({
      python,
      helperScript: join(dirname(this.kicadScriptPath), "board_view_helper.py"),
      env: this.pythonEnv ?? { ...process.env },
      params,
    });
  }

  /** restart_worker: see tools/worker.ts. */
  async restartWorker(options: RestartWorkerOptions = {}): Promise<Record<string, unknown>> {
    const reopen = options.reopen !== false;
    const force = options.force === true;
    if (!this.pythonExecutable || !this.pythonEnv) {
      return {
        success: false,
        message:
          "The KiCad worker was never started (the MCP server's start-up failed); restart " +
          "the MCP server.",
      };
    }
    if (this.stopping) return { success: false, message: "The MCP server is stopping" };
    if (this.restartPromise) {
      try {
        const outcome = await this.restartPromise;
        return {
          success: true,
          message: "A restart of the KiCad worker was already under way; it has finished.",
          worker: { pid: outcome.pid ?? this.pythonProcess?.pid },
          ...(outcome.reopen ? { reopened: outcome.reopen } : {}),
        };
      } catch (error: any) {
        return { success: false, message: `The restart under way failed: ${error.message}` };
      }
    }

    const warnings: string[] = [];
    const previous: Record<string, unknown> = { pid: this.pythonProcess?.pid ?? null };
    let state: any;
    const orphan = this.orphanedRequest;
    if (!this.pythonProcess) {
      previous.state = "down";
    } else if (!this.readyDetected) {
      previous.state = "starting";
    } else if (orphan) {
      previous.state = "wedged";
      previous.command = orphan.command;
      previous.timedOutSecondsAgo = Math.round((Date.now() - orphan.timedOutAt) / 1000);
    } else if (this.processingRequest) {
      previous.state = "busy";
      previous.command = this.currentCommand;
    } else {
      previous.state = "idle";
      this.holdQueue = true;
      try {
        state = await this.sendInternal("_session_state", {}, SESSION_STATE_TIMEOUT_MS);
        if (state?.healthy === false) {
          previous.state = "broken";
          previous.reason = state.restartReason;
        }
      } catch (error: any) {
        previous.state = "unresponsive";
        warnings.push(`The worker did not describe its state (${error.message}).`);
      }
    }

    const lost: Array<Record<string, unknown>> = [];
    for (const job of this.backgroundCalls.list()) {
      if (job.state === "running" && !WORKER_FREE_TOOLS.has(job.tool)) {
        lost.push({
          jobId: job.jobId,
          kind: "call",
          tool: job.tool,
          elapsedSeconds: Math.round((Date.now() - job.startedAt) / 1000),
        });
      }
    }
    if (Array.isArray(state?.jobs)) lost.push(...state.jobs);
    if (previous.state === "busy" && !lost.some((j) => j.kind === "call")) {
      lost.push({ kind: "running call", tool: previous.command ?? "unknown" });
    }
    if (lost.length > 0 && !force) {
      this.holdQueue = false;
      setTimeout(() => this.processNextRequest(), 0);
      // MCP_ISSUES #122: a refusal must not go unnoticed in a multi-call flow. It names the
      // finished-but-unapplied jobs job_discard can drop, says whether the worker still holds
      // unsaved in-memory edits (the next call runs on them), and the next reply repeats it.
      const unapplied = lost.filter((j) => j.notApplied).map((j) => String(j.jobId));
      const stillUnsaved = state?.unsavedChanges === true;
      const message =
        `NOT RESTARTED: ${lost.length} job(s) or call(s) in the KiCad worker would be lost ` +
        "(listed in jobs). The worker keeps running " +
        (stillUnsaved
          ? "WITH ITS UNSAVED IN-MEMORY EDITS: the next call works on them, not on the file. "
          : "unchanged. ") +
        (unapplied.length
          ? `Drop unwanted finished results with job_discard (${unapplied.join(", ")}), `
          : "") +
        "wait for running jobs (job_status) or apply them (job_apply), or pass force: true " +
        "to restart anyway.";
      this.restartRefusal = { at: Date.now(), message };
      return {
        success: false,
        notRestarted: true,
        message,
        jobs: lost,
        ...(state && "unsavedChanges" in state ? { unsavedChanges: state.unsavedChanges } : {}),
        previousWorker: previous,
      };
    }
    this.restartRefusal = undefined;

    const boardPath = reopen
      ? (typeof state?.boardPath === "string" && state.boardPath) || this.lastBoard
      : null;
    const unsaved =
      state && "unsavedChanges" in state
        ? state.unsavedChanges
        : this.pythonProcess
          ? "unknown"
          : false;
    if (previous.state === "wedged" || previous.state === "busy") {
      warnings.push(
        `'${String(previous.command)}' was interrupted mid-command; check what it changed ` +
          "before repeating it.",
      );
    }
    this.abandonCurrentRequest(
      new Error(
        "The KiCad worker was restarted by restart_worker while this call ran; it was " +
          "interrupted. Check the board before repeating it.",
      ),
    );
    this.holdQueue = false;
    let outcome: RestartOutcome;
    try {
      outcome = await this.restartPythonProcess("restart_worker", {
        manual: true,
        reopenBoard: boardPath,
      });
    } catch (error: any) {
      return {
        success: false,
        message: `The KiCad worker did not come back: ${error.message}`,
        previousWorker: previous,
      };
    }

    const reopened = outcome.reopen;
    const unsavedText =
      previous.state === "down"
        ? "The worker was not running, so this restart lost nothing."
        : unsaved === true
          ? "The board had edits in memory that were not saved; they are lost."
          : unsaved === false
            ? "No unsaved in-memory edits were lost (every edit had been saved)."
            : "Whether the board had unsaved in-memory edits is unknown (the worker could not " +
              "say); any it had are lost.";
    let message = `Restarted the KiCad worker (pid ${String(previous.pid)} -> ${String(outcome.pid)}).`;
    if (reopened) {
      message += reopened.success
        ? ` Re-opened ${reopened.boardPath} from disk.`
        : ` Re-opening ${reopened.boardPath} failed: ${reopened.message ?? "unknown error"}.`;
    } else if (reopen) {
      message += " No board was open, so none was re-opened.";
    }
    message += ` ${unsavedText}`;
    if (reopened && !reopened.success) {
      warnings.push("Open the board yourself (open_project) before further board calls.");
    }
    return {
      success: true,
      message,
      previousWorker: previous,
      worker: { pid: outcome.pid ?? null },
      ...(reopened ? { reopened } : {}),
      unsavedChanges: unsaved,
      ...(force && lost.length ? { jobsLost: lost } : {}),
      ...(warnings.length ? { warnings } : {}),
    };
  }

  private rejectQueuedRequests(error: Error): void {
    while (this.requestQueue.length > 0) {
      this.requestQueue.shift()!.reject(error);
    }
  }

  /**
   * Wait for the Python process to print {"type":"ready"} on stdout,
   * signalling that the stdin loop is live and the process can accept
   * commands.
   */
  private async waitForReady(timeoutMs: number): Promise<void> {
    return new Promise((_resolve, reject) => {
      const timeout = setTimeout(() => {
        reject(new Error(`Python process did not send READY within ${timeoutMs / 1000} s`));
      }, timeoutMs);
      this.readyPromise
        .then(() => {
          clearTimeout(timeout);
          _resolve();
        })
        .catch(reject);
    });
  }

  /**
   * Send a _warmup command to the Python process to force full
   * pcbnew/wxApp initialisation.  On macOS this can take 55-65 s;
   * we use a generous timeout so the cost is paid during startup
   * rather than on the first user tool call.
   *
   * Wires into the existing request infrastructure so the persistent
   * stdout handler (already active post-READY) processes the response.
   */
  private async runWarmup(timeoutMs: number): Promise<void> {
    return new Promise<void>((resolve) => {
      if (!this.pythonProcess || !this.pythonProcess.stdin) {
        logger.warn("Python process not running — skipping warm-up");
        resolve();
        return;
      }

      // With the transport connected before Python is up (#377), a tool call
      // may already have queued and dispatched the moment READY fired. A real
      // command exercises pcbnew exactly like _warmup would -- and writing
      // into its handler slot would corrupt the in-flight request.
      if (this.processingRequest || this.currentRequestHandler) {
        logger.info("Skipping explicit warm-up — a queued command is already warming the backend");
        resolve();
        return;
      }

      const requestId = this.allocateInternalRequestId();
      const requestStr = JSON.stringify({ command: "_warmup", params: {}, requestId });

      const timeoutHandle = setTimeout(() => {
        // Only abandon our own slot: if the warm-up response already arrived,
        // the handler belongs to a later request (#373).
        if (this.currentRequestHandler?.requestId !== requestId) return;
        logger.warn(
          `Warm-up timed out after ${timeoutMs / 1000} s — ` +
            "continuing without full initialisation",
        );
        this.processingRequest = false;
        this.currentRequestHandler = null;
        resolve();
        setTimeout(() => this.processNextRequest(), 0);
      }, timeoutMs);

      // Use the existing request infrastructure to avoid race conditions
      // with the persistent stdout handler.
      this.processingRequest = true;
      this.currentRequestHandler = {
        requestId,
        resolve: (result: any) => {
          clearTimeout(timeoutHandle);
          if (result?.success) {
            logger.info(`Warm-up succeeded: pcbnew ${result.version} (${result.elapsed_s}s)`);
          } else {
            logger.warn(`Warm-up returned failure: ${result?.message || "unknown"} — continuing`);
          }
          resolve();
        },
        reject: (err: Error) => {
          clearTimeout(timeoutHandle);
          logger.warn(`Warm-up failed: ${err.message} — continuing`);
          resolve(); // don't fail the whole server
        },
        timeoutHandle,
      };

      this.pythonProcess.stdin.write(requestStr + "\n");
    });
  }

  /**
   * Call the KiCAD scripting interface to execute commands
   *
   * @param command The command to execute
   * @param params The parameters for the command
   * @returns The result of the command execution
   */
  private async callKicadScript(command: string, params: any): Promise<any> {
    const result = await this.callKicadScriptQueued(command, params);
    return this.withRestartRefusalNote(result);
  }

  /**
   * The reply of the first worker call after a refused restart_worker repeats the refusal
   * (MCP_ISSUES #122): a client that sent restart_worker next to other calls learns that the
   * worker was not restarted and may still hold unsaved edits.
   */
  private withRestartRefusalNote(result: any): any {
    const refusal = this.restartRefusal;
    if (!refusal || !result || typeof result !== "object" || Array.isArray(result)) return result;
    this.restartRefusal = undefined;
    if (Date.now() - refusal.at > RESTART_REFUSAL_NOTE_MS) return result;
    const ago = Math.round((Date.now() - refusal.at) / 1000);
    const note = `restart_worker was refused ${ago}s ago: ${refusal.message}`;
    const warnings = Array.isArray(result.warnings) ? [...result.warnings, note] : [note];
    return { ...result, warnings };
  }

  private async callKicadScriptQueued(command: string, params: any): Promise<any> {
    // Options the tool wrapper keeps for the worker (allowStale, saveFirst, notifyFile):
    // see call-context.ts.
    params = mergeCallOptions(command, params);
    return new Promise((resolve, reject) => {
      // Check if Python process is running
      if (!this.pythonProcess && !this.restartPromise && !this.starting) {
        logger.error("Python process is not running");
        reject(new Error("Python process for KiCAD scripting is not running"));
        return;
      }

      // A previous command timed out but is still running in the worker. Fail
      // fast rather than queue: the caller is most likely retrying it, and a
      // queued retry would run again once the original finishes (duplicates).
      if (this.orphanedRequest) {
        const busyFor = Math.round((Date.now() - this.orphanedRequest.timedOutAt) / 1000);
        reject(
          new Error(
            `KiCAD worker is still finishing '${this.orphanedRequest.command}', which timed ` +
              `out ${busyFor}s ago and was not interrupted (to avoid truncating files). ` +
              "Wait and retry; check the result (e.g. project_status) before repeating that command.",
          ),
        );
        return;
      }

      // Determine timeout based on command type (see src/command-timeout.ts).
      const commandTimeout = computeCommandTimeout(command, params);
      if (commandTimeout !== defaultTimeout()) {
        logger.info(`Using extended timeout (${commandTimeout / 1000}s) for command: ${command}`);
      }

      // Add request to queue with timeout info
      this.requestQueue.push({
        request: {
          command,
          params,
          timeout: commandTimeout,
          requestId: this.allocateInternalRequestId(),
        },
        resolve,
        reject,
      });

      // Process the queue if not already processing
      if (!this.processingRequest) {
        this.processNextRequest();
      }
    });
  }

  /**
   * Handle incoming data from Python process stdout
   * This is a persistent handler that processes all responses
   */
  private handlePythonResponse(data: Buffer): void {
    const chunk = data.toString();
    logger.debug(`Received data chunk: ${chunk.length} bytes`);
    this.responseBuffer += chunk;

    // Try to parse complete JSON responses (may have multiple or partial)
    this.tryParseResponse();
  }

  /**
   * Try to parse complete JSON response frames from the buffer.
   *
   * Responses from the Python side are single-line JSON terminated by '\n'
   * (written via _write_response). The buffer may also contain non-JSON
   * preamble lines (e.g. C-level warnings from pcbnew that leaked to the
   * response fd before the redirect took effect).
   *
   * Consume only newline-delimited frames. Each bridge request carries a
   * process-local request ID which Python echoes back as `_requestId`; a
   * response whose ID does not match the pending request is discarded
   * instead of being delivered to whichever request happens to be pending
   * (#373). Without this, one timeout desynced the pipeline permanently:
   * request A times out, request B dispatches, A's late response resolves
   * B's handler, and every response after that is off by one.
   */
  private tryParseResponse(): void {
    while (true) {
      const newlineIndex = this.responseBuffer.indexOf("\n");
      if (newlineIndex < 0) return; // frame still arriving — keep collecting

      const line = this.responseBuffer.slice(0, newlineIndex).trim();
      this.responseBuffer = this.responseBuffer.slice(newlineIndex + 1);
      if (!line) continue;

      let result: any;
      try {
        result = JSON.parse(line);
      } catch {
        logger.warn(`Stripped non-JSON preamble from Python response: ${line.substring(0, 200)}`);
        continue;
      }

      // The worker reports the board it holds whenever that changes (#45): kept even
      // from a late response, which is still this worker's state.
      if (result && typeof result === "object" && "_workerBoard" in result) {
        const reported = result._workerBoard?.boardPath;
        this.lastBoard = typeof reported === "string" && reported ? reported : null;
        delete result._workerBoard;
      }

      const responseRequestId =
        result && typeof result === "object" ? result._requestId : undefined;
      const handler = this.currentRequestHandler;
      if (!handler) {
        logger.warn(
          `Discarding Python response ${String(responseRequestId)} with no pending request`,
        );
        continue;
      }

      if (responseRequestId !== handler.requestId) {
        // A late response from a request that already timed out. Discarding
        // it (rather than resolving the current handler with it) is the fix:
        // the pending request's own response is still on its way.
        logger.warn(
          `Discarding stale Python response ${String(responseRequestId)}; ` +
            `waiting for ${handler.requestId}`,
        );
        continue;
      }

      delete result._requestId;
      logger.debug(
        `Completed KiCAD command ${handler.requestId} with result: ` +
          `${result.success ? "success" : "failure"}`,
      );

      clearTimeout(handler.timeoutHandle);
      this.currentRequestHandler = null;
      this.currentCommand = null;
      this.processingRequest = false;
      // A worker that reports its SWIG state corrupted is replaced before the next
      // call. Not for an internal command: restart_worker's state query and the
      // re-open after a restart report it to the restart that sent them.
      const internal = handler.requestId === this.internalRequestId;
      if (internal) this.internalRequestId = null;
      if (!internal && result && typeof result === "object" && result.workerRestartRequired) {
        result.workerRestart = this.recoverBrokenWorker(result.workerRestartRequired);
      }
      handler.resolve(result);
      setTimeout(() => this.processNextRequest(), 0);
      return;
    }
  }

  /**
   * Abandon the caller of a timed-out command without killing the worker.
   *
   * Before MCP_ISSUES #4 a timeout restarted (killed) the worker at once. On
   * Windows that is TerminateProcess: a command that was writing a schematic
   * was cut off mid-write and left the file at 0 bytes. Python executes
   * commands serially, so instead the request stays "current" with no-op
   * callbacks: its late response is matched by id and dropped, then the queue
   * resumes. Only if it is still running `timeoutGraceMs` later is the worker
   * treated as wedged in native code and restarted.
   */
  private orphanRequest(command: string, requestId: number): void {
    this.orphanedRequest = { requestId, command, timedOutAt: Date.now() };
    const clear = () => {
      if (this.orphanedRequest?.requestId === requestId) this.orphanedRequest = null;
    };
    const wedgeHandle = setTimeout(() => {
      if (this.currentRequestHandler?.requestId !== requestId) return;
      logger.error(
        `Timed-out command ${command} still running after a further ` +
          `${this.timeoutGraceMs / 1000}s; restarting the worker`,
      );
      this.currentRequestHandler = null;
      this.processingRequest = false;
      clear();
      // The buffer is left alone: a partial frame from the wedged command
      // completes on the next data chunk and is discarded by ID.
      void this.restartPythonProcess(`command wedged: ${command}`);
    }, this.timeoutGraceMs);
    this.currentRequestHandler = {
      requestId,
      resolve: (result: any) => {
        clear();
        logger.warn(
          `Timed-out command ${command} finished late ` +
            `(${result?.success ? "success" : "failure"}); result discarded`,
        );
      },
      reject: () => clear(),
      timeoutHandle: wedgeHandle,
    };
    // processingRequest stays true: nothing else is sent until it finishes.
  }

  private allocateInternalRequestId(): number {
    return this.nextInternalRequestId++;
  }

  /**
   * Process the next request in the queue
   */
  private processNextRequest(): void {
    // Do not feed a replacement worker until it has completed its READY
    // handshake; queued calls resume from restartPythonProcess().
    if (
      this.requestQueue.length === 0 ||
      this.processingRequest ||
      this.restartPromise ||
      this.holdQueue ||
      !this.pythonProcess ||
      !this.readyDetected
    ) {
      return;
    }

    // Set processing flag
    this.processingRequest = true;

    // Get the next request
    const { request, resolve, reject } = this.requestQueue.shift()!;

    try {
      logger.debug(`Processing KiCAD command: ${request.command}`);

      // Format the command and parameters as JSON
      const requestStr = JSON.stringify(request);

      // Set a timeout (use command-specific timeout or default)
      const timeoutDuration = request.timeout || defaultTimeout();
      const timeoutHandle = setTimeout(() => {
        // The response may have arrived between the timer firing and this
        // callback running; only abandon our own request (#373).
        if (this.currentRequestHandler?.requestId !== request.requestId) return;
        logger.error(`Command timeout after ${timeoutDuration / 1000}s: ${request.command}`);
        logger.error(`Buffer contents: ${this.responseBuffer.substring(0, 200)}...`);
        this.orphanRequest(request.command, request.requestId);

        reject(
          new Error(
            `Command timeout after ${timeoutDuration / 1000}s: ${request.command}. ` +
              "The command was not interrupted and is still running in the KiCAD worker " +
              "(killing it could leave a half-written file); its result will be discarded. " +
              "Check the outcome before retrying. Raise the limit with " +
              "KICAD_MCP_TOOL_TIMEOUTS or KICAD_MCP_COMMAND_TIMEOUT_MS if this is expected.",
          ),
        );
      }, timeoutDuration);

      // Store the current request handler
      this.currentRequestHandler = { requestId: request.requestId, resolve, reject, timeoutHandle };
      this.currentCommand = request.command;

      // Write the request to the Python process
      logger.debug(`Sending request: ${requestStr}`);
      this.pythonProcess?.stdin?.write(requestStr + "\n");
    } catch (error) {
      logger.error(`Error processing request: ${error}`);

      // Reset processing flag
      this.processingRequest = false;
      this.currentRequestHandler = null;

      // Process next request
      setTimeout(() => this.processNextRequest(), 0);

      // Reject the promise
      reject(error);
    }
  }
}
