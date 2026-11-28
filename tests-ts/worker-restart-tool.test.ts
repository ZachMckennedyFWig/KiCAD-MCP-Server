/**
 * MCP_ISSUES #45: restart_worker, automatic recovery of a worker that reports its SWIG state
 * corrupted, last-board tracking, and get_board_2d_view without the worker.
 */
import { mkdtempSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { Client } from "@modelcontextprotocol/sdk/client/index.js";
import { StreamableHTTPClientTransport } from "@modelcontextprotocol/sdk/client/streamableHttp.js";
import { afterEach, describe, expect, it } from "vitest";
import { KiCADMcpServer } from "../src/server.js";
import { CODE_LAYOUT_TOOLS } from "../src/tools/code-mode.js";
import { READ_ONLY_TOOLS } from "../src/tools/operating-mode.js";
import { directToolNames } from "../src/tools/registry.js";
import { isBrokenWorkerReply } from "../src/worker-control.js";

/**
 * A stand-in for python/kicad_interface.py. Every request is appended to FAKE_LOG as
 * {life, command, params}. open_project/close_project report the board the way the real
 * worker does (_workerBoard); _session_state answers from FAKE_JOBS / FAKE_UNSAVED;
 * "break" answers like a worker whose SWIG state is corrupted; "hang" never answers;
 * "die" exits; get_board_2d_view fails with a bare-proxy error when FAKE_VIEW_BROKEN=1.
 */
const FAKE_WORKER = `
const fs = require("node:fs");
const livesFile = process.env.FAKE_WORKER_LIVES;
let life = 1;
try { life = Number(fs.readFileSync(livesFile, "utf8")) + 1; } catch {}
fs.writeFileSync(livesFile, String(life));
let board = null;
process.stdout.write(JSON.stringify({ type: "ready" }) + "\\n");
function answer(request) {
  const p = request.params || {};
  switch (request.command) {
    case "open_project":
      board = p.filename;
      return { success: true, message: "Opened " + board, _workerBoard: { boardPath: board } };
    case "close_project":
      board = null;
      return { success: true, _workerBoard: { boardPath: null } };
    case "_session_state":
      if (process.env.FAKE_BROKEN === "1" && life === 1) {
        return { success: true, boardPath: board, healthy: false, restartReason: "net list bare",
          unsavedChanges: false, jobs: [],
          workerRestartRequired: { reason: "net list bare", boardPath: board, unsavedChanges: false } };
      }
      return { success: true, boardPath: board, healthy: true,
        unsavedChanges: process.env.FAKE_UNSAVED === "1",
        jobs: JSON.parse(process.env.FAKE_JOBS || "[]") };
    case "break":
      return { success: false, message: "Error handling command: break",
        errorDetails: "'SwigPyObject' object has no attribute 'NetsByName'",
        workerRestartRequired: { reason: "net list bare", boardPath: board, unsavedChanges: false } };
    case "get_board_2d_view":
      if (process.env.FAKE_VIEW_BROKEN === "1") {
        return { success: false, message: "Failed to get board 2D view",
          errorDetails: "'SwigPyObject' object has no attribute 'GetFileName'" };
      }
      return { success: true, format: "png", imageData: Buffer.from("worker-png").toString("base64") };
    default:
      return { success: true, command: request.command, pid: process.pid, life };
  }
}
let buffer = "";
process.stdin.setEncoding("utf8");
process.stdin.on("data", (chunk) => {
  buffer += chunk;
  while (buffer.includes("\\n")) {
    const index = buffer.indexOf("\\n");
    const line = buffer.slice(0, index);
    buffer = buffer.slice(index + 1);
    if (!line.trim()) continue;
    const request = JSON.parse(line);
    fs.appendFileSync(process.env.FAKE_LOG, JSON.stringify({ life, command: request.command, params: request.params }) + "\\n");
    if (request.command === "hang") continue;
    if (request.command === "die") process.exit(1);
    const reply = answer(request);
    reply._requestId = request.requestId;
    process.stdout.write(JSON.stringify(reply) + "\\n");
  }
});
`;

/** Stands in for python/board_view_helper.py (run by node here): echoes its params. */
const FAKE_HELPER = `
const fs = require("node:fs");
let input = "";
process.stdin.setEncoding("utf8");
process.stdin.on("data", (c) => (input += c));
process.stdin.on("end", () => {
  const params = JSON.parse(input);
  fs.appendFileSync(process.env.FAKE_HELPER_LOG, JSON.stringify(params) + "\\n");
  process.stdout.write("noise from pcbnew\\n");
  process.stdout.write(JSON.stringify({ success: true, format: "png",
    imageData: Buffer.from("helper-png").toString("base64") }) + "\\n");
});
`;

const sleep = (ms: number) => new Promise((resolve) => setTimeout(resolve, ms));

async function waitUntil(condition: () => boolean, timeoutMs: number): Promise<void> {
  const deadline = Date.now() + timeoutMs;
  while (!condition()) {
    if (Date.now() > deadline) throw new Error("condition not met in time");
    await sleep(20);
  }
}

const directories: string[] = [];
const servers: KiCADMcpServer[] = [];
const clients: Client[] = [];
const savedEnv = { ...process.env };
const ENV_KEYS = [
  "KICAD_PYTHON",
  "FAKE_WORKER_LIVES",
  "FAKE_LOG",
  "FAKE_JOBS",
  "FAKE_UNSAVED",
  "FAKE_VIEW_BROKEN",
  "FAKE_HELPER_LOG",
  "FAKE_BROKEN",
];

afterEach(async () => {
  for (const client of clients.splice(0)) await client.close().catch(() => undefined);
  for (const server of servers.splice(0)) await server.stop();
  for (const dir of directories.splice(0)) rmSync(dir, { recursive: true, force: true });
  for (const key of ENV_KEYS) {
    if (savedEnv[key] === undefined) delete process.env[key];
    else process.env[key] = savedEnv[key];
  }
});

interface Files {
  scriptPath: string;
  fakeEnv: Record<string, string>;
  lives: () => number;
  log: () => Array<{ life: number; command: string; params: any }>;
  helperLog: () => any[];
}

/** A temp folder with the fake worker and helper; FAKE_* set in process.env. */
function prepare(env: Record<string, string> = {}): Files {
  const dir = mkdtempSync(join(tmpdir(), "kicad-mcp-restart-"));
  directories.push(dir);
  const scriptPath = join(dir, "worker.cjs");
  writeFileSync(scriptPath, FAKE_WORKER);
  writeFileSync(join(dir, "board_view_helper.py"), FAKE_HELPER);
  const livesFile = join(dir, "lives");
  const logFile = join(dir, "log.jsonl");
  const helperLogFile = join(dir, "helper.jsonl");
  writeFileSync(logFile, "");
  writeFileSync(helperLogFile, "");
  const fakeEnv = {
    FAKE_WORKER_LIVES: livesFile,
    FAKE_LOG: logFile,
    FAKE_HELPER_LOG: helperLogFile,
    ...env,
  };
  Object.assign(process.env, fakeEnv);
  const lines = (file: string) =>
    readFileSync(file, "utf8")
      .split("\n")
      .filter((l) => l.trim())
      .map((l) => JSON.parse(l));
  return {
    scriptPath,
    fakeEnv,
    lives: () => Number(readFileSync(livesFile, "utf8")),
    log: () => lines(logFile),
    helperLog: () => lines(helperLogFile),
  };
}

interface Fixture extends Files {
  server: KiCADMcpServer;
  bridge: any;
}

/** A bridge driven directly (no MCP transport), its worker the fake. */
function fixture(env: Record<string, string> = {}): Fixture {
  const files = prepare(env);
  const server = new KiCADMcpServer(files.scriptPath, "error");
  servers.push(server);
  const bridge = server as any;
  bridge.pythonExecutable = process.execPath;
  bridge.pythonEnv = { ...process.env, ...files.fakeEnv };
  return { ...files, server, bridge };
}

async function started(env: Record<string, string> = {}): Promise<Fixture> {
  const f = fixture(env);
  f.bridge.spawnPythonProcess();
  await f.bridge.waitForReady(5_000);
  return f;
}

describe("last-board tracking", () => {
  it("follows the _workerBoard reports and strips them from replies", async () => {
    const { server, bridge } = await started();
    expect(server.lastBoardPath()).toBeUndefined();
    const opened = await bridge.callKicadScript("open_project", { filename: "/p/a.kicad_pcb" });
    expect(opened).not.toHaveProperty("_workerBoard");
    expect(server.lastBoardPath()).toBe("/p/a.kicad_pcb");
    await bridge.callKicadScript("get_board_info", {});
    expect(server.lastBoardPath()).toBe("/p/a.kicad_pcb");
    await bridge.callKicadScript("close_project", {});
    expect(server.lastBoardPath()).toBeUndefined();
  });
});

describe("restart_worker", () => {
  it("restarts an idle worker and re-opens its board before queued calls run", async () => {
    const f = await started();
    await f.bridge.callKicadScript("open_project", { filename: "/p/a.kicad_pcb" });
    const before = await f.bridge.callKicadScript("ping", {});
    const report = await f.server.restartWorker({});
    expect(report).toMatchObject({
      success: true,
      previousWorker: { state: "idle" },
      reopened: { boardPath: "/p/a.kicad_pcb", success: true },
      unsavedChanges: false,
    });
    expect(String(report.message)).toMatch(/Re-opened \/p\/a\.kicad_pcb from disk/);
    expect(String(report.message)).toMatch(/No unsaved in-memory edits were lost/);
    const after = await f.bridge.callKicadScript("ping", {});
    expect(after.pid).not.toBe(before.pid);
    expect(f.lives()).toBe(2);
    const second = f.log().filter((e) => e.life === 2);
    expect(second[0]).toMatchObject({
      command: "open_project",
      params: { filename: "/p/a.kicad_pcb" },
    });
    expect(second[1].command).toBe("ping");
  });

  it("says when in-memory edits were lost, and re-opens nothing with reopen:false", async () => {
    const f = await started({ FAKE_UNSAVED: "1" });
    await f.bridge.callKicadScript("open_project", { filename: "/p/a.kicad_pcb" });
    const report = await f.server.restartWorker({ reopen: false });
    expect(report.success).toBe(true);
    expect(report.unsavedChanges).toBe(true);
    expect(report).not.toHaveProperty("reopened");
    expect(String(report.message)).toMatch(/not saved; they are lost/);
    expect(f.log().filter((e) => e.life === 2)).toEqual([]);
  });

  it("refuses while worker jobs would be lost, unless forced", async () => {
    const jobs = [{ jobId: "autoroute-1", kind: "autoroute", state: "running" }];
    const f = await started({ FAKE_JOBS: JSON.stringify(jobs) });
    const refused = await f.server.restartWorker({});
    expect(refused.success).toBe(false);
    expect(refused.jobs).toEqual(jobs);
    expect(String(refused.message)).toMatch(/force: true/);
    expect(f.lives()).toBe(1);
    // The held queue is released: the worker still serves calls.
    expect((await f.bridge.callKicadScript("ping", {})).life).toBe(1);

    const forced = await f.server.restartWorker({ force: true });
    expect(forced.success).toBe(true);
    expect(forced.jobsLost).toEqual(jobs);
    expect(f.lives()).toBe(2);
  });

  it("restarts a broken worker once, as a manual restart", async () => {
    const f = await started({ FAKE_BROKEN: "1" });
    await f.bridge.callKicadScript("open_project", { filename: "/p/a.kicad_pcb" });
    const report = await f.server.restartWorker({});
    expect(report).toMatchObject({
      success: true,
      previousWorker: { state: "broken", reason: "net list bare" },
      reopened: { boardPath: "/p/a.kicad_pcb", success: true },
    });
    // The state query's own workerRestartRequired did not start a second restart.
    await sleep(100);
    expect(f.lives()).toBe(2);
    expect(f.bridge.restartTimes).toEqual([]);
  });

  it("refuses while a background call holds the worker", async () => {
    const f = await started();
    f.server.backgroundCalls.track("run_drc", new Promise(() => undefined), false);
    const refused = await f.server.restartWorker({});
    expect(refused.success).toBe(false);
    expect(refused.jobs).toEqual([expect.objectContaining({ kind: "call", tool: "run_drc" })]);
  });

  it("refuses to cut a running call short unless forced; forcing rejects that call", async () => {
    const f = await started();
    const running = f.bridge.callKicadScript("hang", {});
    const settled = running.catch((e: Error) => e);
    await waitUntil(() => f.bridge.processingRequest, 2_000);
    const refused = await f.server.restartWorker({});
    expect(refused.success).toBe(false);
    expect(refused.jobs).toEqual([{ kind: "running call", tool: "hang" }]);

    const forced = await f.server.restartWorker({ force: true });
    expect(forced.success).toBe(true);
    expect(forced.previousWorker).toMatchObject({ state: "busy", command: "hang" });
    expect(String((await settled).message)).toMatch(/restarted by restart_worker/);
    expect((await f.bridge.callKicadScript("ping", {})).life).toBe(2);
  });

  it("restarts a wedged worker without force", async () => {
    const f = await started();
    f.bridge.timeoutGraceMs = 60_000; // not restarted automatically during the test
    const timedOut = new Promise((resolve, reject) => {
      f.bridge.requestQueue.push({
        request: {
          command: "hang",
          params: {},
          timeout: 25,
          requestId: f.bridge.allocateInternalRequestId(),
        },
        resolve,
        reject,
      });
      f.bridge.processNextRequest();
    });
    await expect(timedOut).rejects.toThrow("Command timeout");
    expect(f.server.unavailableReason()).toMatch(/wedged.*'hang'/);

    const report = await f.server.restartWorker({});
    expect(report.success).toBe(true);
    expect(report.previousWorker).toMatchObject({ state: "wedged", command: "hang" });
    expect((report.warnings as string[]).join(" ")).toMatch(/interrupted mid-command/);
    expect(f.server.unavailableReason()).toBeUndefined();
    expect((await f.bridge.callKicadScript("ping", {})).life).toBe(2);
  });

  it("works after the crash-loop budget ran out, and does not use that budget itself", async () => {
    const f = await started();
    const now = Date.now();
    f.bridge.restartTimes = [now, now, now];
    await expect(f.bridge.callKicadScript("die", {})).rejects.toThrow(/exited/);
    await waitUntil(() => f.bridge.pythonProcess === null && !f.bridge.restartPromise, 5_000);
    expect(f.server.unavailableReason()).toBe("the KiCad worker is not running");
    await expect(f.bridge.callKicadScript("ping", {})).rejects.toThrow(/not running/);

    const report = await f.server.restartWorker({});
    expect(report).toMatchObject({ success: true, previousWorker: { state: "down" } });
    expect(String(report.message)).toMatch(/was not running, so this restart lost nothing/);
    expect(f.bridge.restartTimes).toEqual([]);
    // Automatic restarts work again afterwards.
    await expect(f.bridge.callKicadScript("die", {})).rejects.toThrow(/exited/);
    expect((await f.bridge.callKicadScript("ping", {})).life).toBe(3);
    expect(f.bridge.restartTimes).toHaveLength(1);
  });

  it("is always listed, also in the code layout and in readonly mode", () => {
    expect(CODE_LAYOUT_TOOLS.has("restart_worker")).toBe(true);
    expect(directToolNames).toContain("restart_worker");
    expect(READ_ONLY_TOOLS.has("restart_worker")).toBe(true);
  });
});

describe("automatic recovery of a broken worker", () => {
  it("restarts the worker and re-opens the board before the next call", async () => {
    const f = await started();
    await f.bridge.callKicadScript("open_project", { filename: "/p/a.kicad_pcb" });
    const broken = await f.bridge.callKicadScript("break", {});
    expect(broken.success).toBe(false);
    expect(broken.workerRestartRequired).toMatchObject({ boardPath: "/p/a.kicad_pcb" });
    expect(broken.workerRestart).toMatchObject({ restarting: true, reopen: "/p/a.kicad_pcb" });
    expect(String(broken.workerRestart.message)).toMatch(/not repeated automatically/);

    const after = await f.bridge.callKicadScript("ping", {});
    expect(after.life).toBe(2);
    const second = f.log().filter((e) => e.life === 2);
    expect(second.map((e) => e.command)).toEqual(["open_project", "ping"]);
    // "break" ran once: nothing is re-run for the caller.
    expect(f.log().filter((e) => e.command === "break")).toHaveLength(1);
    expect(f.bridge.restartTimes).toHaveLength(1); // automatic: counts against the budget
  });

  it("stops instead of crash-looping when the budget is spent", async () => {
    const f = await started();
    const now = Date.now();
    f.bridge.restartTimes = [now, now, now];
    const broken = await f.bridge.callKicadScript("break", {});
    expect(broken.workerRestart).toMatchObject({ restarting: false });
    expect(String(broken.workerRestart.reason)).toMatch(/restart_worker/);
    await waitUntil(() => f.bridge.pythonProcess === null, 2_000);
    expect(f.lives()).toBe(1);
  });

  it("recognises broken-worker replies", () => {
    expect(isBrokenWorkerReply({ success: true, workerRestartRequired: { reason: "x" } })).toBe(
      true,
    );
    expect(
      isBrokenWorkerReply({
        success: false,
        errorDetails: "'SwigPyObject' object has no attribute 'GetFileName'",
      }),
    ).toBe(true);
    expect(isBrokenWorkerReply({ success: false, message: "PCB file not found" })).toBe(false);
    expect(isBrokenWorkerReply(undefined)).toBe(false);
  });
});

describe("get_board_2d_view without the worker", () => {
  async function serve(env: Record<string, string> = {}) {
    const f = prepare(env);
    // start() looks up the Python itself; KICAD_PYTHON points it at node.
    process.env.KICAD_PYTHON = process.execPath;
    const server = new KiCADMcpServer(f.scriptPath, "error", {
      transport: "http",
      http: { host: "127.0.0.1", port: 0, maxSessions: 8, sessionIdleMs: 60_000 },
      deferAfterMs: 0,
    });
    servers.push(server);
    (server as any).validatePrerequisites = async () => true;
    await server.start();
    const client = new Client({ name: "restart-test", version: "0.0.0" });
    await client.connect(
      new StreamableHTTPClientTransport(new URL((server as any).httpServer.url)),
    );
    clients.push(client);
    return { ...f, server, bridge: server as any, client };
  }

  const texts = (result: any) =>
    (result.content as any[]).filter((c) => c.type === "text").map((c) => c.text as string);

  it("uses the worker while it is healthy", async () => {
    const { client, helperLog } = await serve();
    const result: any = await client.callTool({ name: "get_board_2d_view", arguments: {} });
    expect(result.content[0]).toMatchObject({
      type: "image",
      data: Buffer.from("worker-png").toString("base64"),
    });
    expect(texts(result).join(" ")).not.toMatch(/board file on disk/);
    expect(helperLog()).toEqual([]);
  });

  it("renders the last board's file when the worker reports itself broken", async () => {
    const { client, helperLog } = await serve({ FAKE_VIEW_BROKEN: "1" });
    await client.callTool({ name: "open_project", arguments: { filename: "/p/a.kicad_pcb" } });
    const result: any = await client.callTool({
      name: "get_board_2d_view",
      arguments: { layers: ["F.Cu"] },
    });
    expect(result.isError).toBeFalsy();
    expect(result.content[0]).toMatchObject({
      type: "image",
      data: Buffer.from("helper-png").toString("base64"),
    });
    expect(texts(result).join(" ")).toMatch(
      /Rendered from the board file on disk \(\/p\/a\.kicad_pcb\) by a helper process, because the KiCad worker reported/,
    );
    expect(helperLog()).toEqual([
      expect.objectContaining({ pcbPath: "/p/a.kicad_pcb", layers: ["F.Cu"] }),
    ]);
  });

  it("renders pcbPath when the worker is down, and says what is missing otherwise", async () => {
    const { client, bridge, helperLog } = await serve();
    const now = Date.now();
    bridge.restartTimes = [now, now, now];
    await bridge.callKicadScript("die", {}).catch(() => undefined);
    await waitUntil(() => bridge.pythonProcess === null && !bridge.restartPromise, 5_000);

    const missing: any = await client.callTool({ name: "get_board_2d_view", arguments: {} });
    expect(missing.isError).toBe(true);
    expect(texts(missing).join(" ")).toMatch(/not running, and no board file is known/);

    const result: any = await client.callTool({
      name: "get_board_2d_view",
      arguments: { pcbPath: "/p/b.kicad_pcb" },
    });
    expect(result.content[0].type).toBe("image");
    expect(texts(result).join(" ")).toMatch(/because the KiCad worker is not running/);
    expect(helperLog()).toEqual([expect.objectContaining({ pcbPath: "/p/b.kicad_pcb" })]);

    // restart_worker is a tool like any other, and brings the worker back.
    const restarted: any = await client.callTool({ name: "restart_worker", arguments: {} });
    expect(JSON.parse(restarted.content[0].text)).toMatchObject({
      success: true,
      previousWorker: { state: "down" },
    });
    expect(bridge.unavailableReason()).toBeUndefined();
  });
});
