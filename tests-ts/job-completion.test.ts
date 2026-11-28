/**
 * Learning that a job finished without polling (background-calls.ts, tools/jobs.ts):
 * notifyFile completion files, job_status waits up to 600 s (capped at the deferral
 * threshold over HTTP), and MCP progress notifications. Also the stale-board options
 * (allowStale / saveFirst) that reach the worker through call-context.ts.
 */
import { existsSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { Client } from "@modelcontextprotocol/sdk/client/index.js";
import { StreamableHTTPClientTransport } from "@modelcontextprotocol/sdk/client/streamableHttp.js";
import { afterEach, describe, expect, it } from "vitest";
import {
  BackgroundCalls,
  MAX_STATUS_WAIT_SECONDS,
  statusWaitLimitSeconds,
} from "../src/background-calls.js";
import { mergeCallOptions, runWithCallOptions } from "../src/call-context.js";
import { notifyFileProblem, resultFileFor } from "../src/notify-file.js";
import { ProgressReporter } from "../src/progress.js";
import { KiCADMcpServer, serverInstructions } from "../src/server.js";
import { isStaleGuardedCommand, takesStaleOptions } from "../src/stale-board.js";

// A stand-in for the Python worker. Echoes each command and its params.
// FAKE_SLOW="cmd:ms,..." delays a command; FAKE_FAIL="cmd,..." answers success:false;
// FAKE_BIG="cmd,..." answers with a large payload. autoroute with async:true answers like
// the real worker's job start; job_status walks a Python job through 0.25, 0.5, done.
const FAKE_WORKER = `
const slow = Object.fromEntries((process.env.FAKE_SLOW || "").split(",").filter(Boolean).map((e) => {
  const [c, ms] = e.split(":"); return [c, Number(ms)];
}));
const fail = new Set((process.env.FAKE_FAIL || "").split(",").filter(Boolean));
const big = new Set((process.env.FAKE_BIG || "").split(",").filter(Boolean));
const polls = {};
process.stdout.write(JSON.stringify({ type: "ready" }) + "\\n");
let buffer = "";
const queue = [];
let busy = false;
function answer(request) {
  const p = request.params || {};
  if (fail.has(request.command)) return { success: false, message: request.command + " failed on purpose" };
  if (request.command === "autoroute" && p.async) {
    return { success: true, async: true, jobId: "autoroute-0123456789", state: "running",
      ...(p.notifyFile ? { notifyFile: p.notifyFile } : {}), params: p };
  }
  if (request.command === "job_status") {
    const n = (polls[p.jobId] = (polls[p.jobId] || 0) + 1);
    if (n >= 3) return { success: true, jobId: p.jobId, kind: "autoroute", state: "succeeded", progress: 1, message: "done", result: { routed: 3 } };
    return { success: true, jobId: p.jobId, kind: "autoroute", state: "running", progress: n * 0.25, message: "pass " + n };
  }
  const reply = { success: true, command: request.command, params: p };
  if (big.has(request.command)) reply.rows = Array.from({ length: 300 }, (_, i) => "row " + i + " ".repeat(20));
  return reply;
}
function next() {
  if (busy || queue.length === 0) return;
  busy = true;
  const request = queue.shift();
  setTimeout(() => {
    const reply = answer(request);
    reply._requestId = request.requestId;
    process.stdout.write(JSON.stringify(reply) + "\\n");
    busy = false;
    next();
  }, slow[request.command] || 0);
}
process.stdin.setEncoding("utf8");
process.stdin.on("data", (chunk) => {
  buffer += chunk;
  while (buffer.includes("\\n")) {
    const index = buffer.indexOf("\\n");
    const line = buffer.slice(0, index);
    buffer = buffer.slice(index + 1);
    if (line.trim()) queue.push(JSON.parse(line));
  }
  next();
});
`;

const servers: KiCADMcpServer[] = [];
const clients: Client[] = [];
const directories: string[] = [];
const savedEnv = { ...process.env };

afterEach(async () => {
  for (const client of clients.splice(0)) await client.close().catch(() => undefined);
  for (const server of servers.splice(0)) await server.stop();
  for (const dir of directories.splice(0)) rmSync(dir, { recursive: true, force: true });
  for (const key of ["KICAD_PYTHON", "FAKE_SLOW", "FAKE_FAIL", "FAKE_BIG"]) {
    if (savedEnv[key] === undefined) delete process.env[key];
    else process.env[key] = savedEnv[key];
  }
});

function tempDir(): string {
  const directory = mkdtempSync(join(tmpdir(), "kicad-mcp-jobs-"));
  directories.push(directory);
  return directory;
}

async function startServer(
  options: {
    deferAfterMs?: number;
    slow?: string;
    fail?: string;
    big?: string;
    progressIntervalMs?: number;
    jobPollMs?: number;
  } = {},
) {
  const directory = tempDir();
  const scriptPath = join(directory, "worker.cjs");
  writeFileSync(scriptPath, FAKE_WORKER);
  process.env.KICAD_PYTHON = process.execPath;
  if (options.slow) process.env.FAKE_SLOW = options.slow;
  if (options.fail) process.env.FAKE_FAIL = options.fail;
  if (options.big) process.env.FAKE_BIG = options.big;
  const server = new KiCADMcpServer(scriptPath, "error", {
    transport: "http",
    http: { host: "127.0.0.1", port: 0, maxSessions: 32, sessionIdleMs: 60_000 },
    deferAfterMs: options.deferAfterMs ?? 0,
    progressIntervalMs: options.progressIntervalMs,
    jobPollMs: options.jobPollMs,
  });
  (server as any).validatePrerequisites = async () => true;
  servers.push(server);
  await server.start();
  const client = new Client({ name: "jobs-test", version: "0.0.0" });
  await client.connect(new StreamableHTTPClientTransport(new URL((server as any).httpServer.url)));
  clients.push(client);
  return { server, client };
}

function payload(result: any, index = 0): any {
  return JSON.parse(result.content[index].text);
}

async function waitForFile(path: string, timeoutMs = 5000): Promise<void> {
  const deadline = Date.now() + timeoutMs;
  while (!existsSync(path)) {
    if (Date.now() > deadline) throw new Error(`${path} was not written`);
    await new Promise((resolve) => setTimeout(resolve, 25));
  }
}

function readNotify(path: string): any {
  const raw = readFileSync(path, "utf-8");
  expect(raw.includes("\r\n")).toBe(false); // LF on every OS
  return JSON.parse(raw);
}

describe("notifyFile", () => {
  it("is offered on every tool that can become a job", async () => {
    const { client } = await startServer();
    const { tools } = await client.listTools();
    const byName = new Map(tools.map((t) => [t.name, t]));
    for (const name of ["run_drc", "export_gerbers", "autoroute", "route_nets"]) {
      expect(byName.get(name)?.inputSchema.properties, name).toHaveProperty("notifyFile");
    }
    expect(byName.get("get_board_info")?.inputSchema.properties ?? {}).not.toHaveProperty(
      "notifyFile",
    );
    expect(
      String((byName.get("run_drc")?.inputSchema.properties as any).notifyFile.description),
    ).toMatch(/absolute path/i);
  });

  it("is written atomically when an async call ends; the worker never sees it", async () => {
    const { client } = await startServer({ slow: "run_drc:300" });
    const target = join(tempDir(), "drc.done.json");
    const started = payload(
      await client.callTool({ name: "run_drc", arguments: { async: true, notifyFile: target } }),
    );
    expect(started).toMatchObject({ async: true, notifyFile: target });
    expect(started.message).toContain(target);
    expect(existsSync(target)).toBe(false);
    await waitForFile(target);
    const data = readNotify(target);
    expect(data).toMatchObject({ jobId: started.jobId, tool: "run_drc", state: "succeeded" });
    expect(data.elapsedSeconds).toBeGreaterThanOrEqual(0.2);
    expect(data.finishedAt).toMatch(/^\d{4}-\d\d-\d\dT/);
    expect(data.result).toMatchObject({ command: "run_drc" });
    expect(data.result.params).not.toHaveProperty("notifyFile");
    expect(data.result.params).not.toHaveProperty("async");
    expect(data.next).toMatch(/job_status/);

    const status = payload(
      await client.callTool({ name: "job_status", arguments: { jobId: started.jobId } }),
    );
    expect(status).toMatchObject({ state: "succeeded", notifyFile: target, notified: true });
  });

  it("reports a failed call in the file", async () => {
    const { client } = await startServer({ fail: "refill_zones" });
    const target = join(tempDir(), "fill.json");
    await client.callTool({ name: "refill_zones", arguments: { async: true, notifyFile: target } });
    await waitForFile(target);
    const data = readNotify(target);
    expect(data.state).toBe("failed");
    expect(data.message).toMatch(/failed on purpose/);
  });

  it("is written for a call that finished inline, and for a deferred one", async () => {
    const { client } = await startServer({ deferAfterMs: 150, slow: "export_gerbers:500" });
    const inline = join(tempDir(), "inline.json");
    const quick: any = await client.callTool({
      name: "run_drc",
      arguments: { notifyFile: inline },
    });
    expect(payload(quick).command).toBe("run_drc");
    const data = readNotify(inline); // written before the reply
    expect(data).toMatchObject({ jobId: null, tool: "run_drc", state: "succeeded" });

    const later = join(tempDir(), "deferred.json");
    const deferred = payload(
      await client.callTool({
        name: "export_gerbers",
        arguments: { outputDir: "/tmp/g", notifyFile: later },
      }),
    );
    expect(deferred).toMatchObject({ deferred: true, notifyFile: later });
    await waitForFile(later);
    expect(readNotify(later)).toMatchObject({ jobId: deferred.jobId, state: "succeeded" });
  });

  it("puts a large result in a separate file", async () => {
    const { client, server } = await startServer({ big: "run_drc" });
    const target = join(tempDir(), "big.json");
    const started = payload(
      await client.callTool({ name: "run_drc", arguments: { async: true, notifyFile: target } }),
    );
    await client.callTool({
      name: "job_status",
      arguments: { jobId: started.jobId, waitSeconds: 5 },
    });
    await server.backgroundCalls.notifiesWritten();
    const data = readNotify(target);
    expect(data).not.toHaveProperty("result");
    expect(data.resultFile).toBe(resultFileFor(target));
    expect(readNotify(data.resultFile).rows).toHaveLength(300);
  });

  it("rejects a relative path or a missing folder before running anything", async () => {
    const { client } = await startServer();
    const relative: any = await client.callTool({
      name: "run_drc",
      arguments: { async: true, notifyFile: "done.json" },
    });
    expect(relative.isError).toBe(true);
    expect(payload(relative).errorDetails).toMatch(/absolute/);
    const missing: any = await client.callTool({
      name: "run_drc",
      arguments: { notifyFile: join(tempDir(), "nope", "done.json") },
    });
    expect(missing.isError).toBe(true);
    expect(payload(missing).errorDetails).toMatch(/folder does not exist/);
    const list = payload(await client.callTool({ name: "job_list", arguments: { kind: "call" } }));
    expect(list.count).toBe(0);
  });

  it("goes to the worker for a tool whose own async starts a Python job", async () => {
    const { client } = await startServer();
    const target = join(tempDir(), "route.json");
    const reply = payload(
      await client.callTool({ name: "autoroute", arguments: { async: true, notifyFile: target } }),
    );
    // The worker got the path (it writes the file when its job ends) ...
    expect(reply.params).toMatchObject({ async: true, notifyFile: target });
    expect(reply.jobId).toBe("autoroute-0123456789");
    // ... so the bridge does not write it now.
    await new Promise((resolve) => setTimeout(resolve, 100));
    expect(existsSync(target)).toBe(false);
  });

  it("validates paths", () => {
    expect(notifyFileProblem(join(tmpdir(), "x.json"))).toBeUndefined();
    expect(notifyFileProblem("x.json")).toMatch(/absolute/);
    expect(notifyFileProblem(tmpdir())).toMatch(/folder, not a file/);
    expect(notifyFileProblem("")).toMatch(/non-empty/);
    expect(resultFileFor("/a/b/done.json")).toBe("/a/b/done.result.json");
    expect(resultFileFor("/a/b/done")).toBe("/a/b/done.result.json");
  });
});

describe("job_status waits", () => {
  it("accepts up to 600 s and says so", async () => {
    expect(MAX_STATUS_WAIT_SECONDS).toBe(600);
    expect(statusWaitLimitSeconds(0)).toBe(600);
    expect(statusWaitLimitSeconds(20_000)).toBe(20);
    expect(statusWaitLimitSeconds(500)).toBe(1);
    const { client } = await startServer();
    const { tools } = await client.listTools();
    const status = tools.find((t) => t.name === "job_status");
    expect((status?.inputSchema.properties as any).waitSeconds.maximum).toBe(600);
    expect(status?.description).toMatch(/up to 600/);
  });

  it("waits the full time without a deferral threshold", async () => {
    const { client } = await startServer({ slow: "run_drc:1200" });
    const job = payload(await client.callTool({ name: "run_drc", arguments: { async: true } }));
    const done = payload(
      await client.callTool({
        name: "job_status",
        arguments: { jobId: job.jobId, waitSeconds: 30 },
      }),
    );
    expect(done.state).toBe("succeeded");
    expect(done).not.toHaveProperty("waitCapped");
  });

  it("is capped at the deferral threshold over HTTP, and the reply says so", async () => {
    const { client } = await startServer({ deferAfterMs: 1000, slow: "run_drc:3000" });
    const { tools } = await client.listTools();
    expect(tools.find((t) => t.name === "job_status")?.description).toMatch(/cut to 1 s/);
    const job = payload(await client.callTool({ name: "run_drc", arguments: { async: true } }));
    const t0 = Date.now();
    const status = payload(
      await client.callTool({
        name: "job_status",
        arguments: { jobId: job.jobId, waitSeconds: 300 },
      }),
    );
    expect(Date.now() - t0).toBeLessThan(2500);
    expect(status.state).toBe("running");
    expect(status.waitCapped).toMatchObject({ requestedSeconds: 300, waitedUpToSeconds: 1 });
    expect(status.waitCapped.reason).toMatch(/KICAD_MCP_DEFER_AFTER_MS/);
    expect(status.message).toMatch(/waitSeconds up to 1\)/);
  });

  it("caps a Python job's wait too", async () => {
    const { client } = await startServer({ deferAfterMs: 1000, jobPollMs: 5000 });
    const status: any = await client.callTool({
      name: "job_status",
      arguments: { jobId: "autoroute-0123456789", waitSeconds: 60 },
    });
    expect(payload(status).waitCapped).toMatchObject({ waitedUpToSeconds: 1 });
  });

  it("server instructions describe notifyFile, the wait limit and the stale-board options", () => {
    const stdio = serverInstructions(0);
    expect(stdio).toMatch(/notifyFile/);
    expect(stdio).toMatch(/waitSeconds up to 600/);
    expect(stdio).toMatch(/saveFirst/);
    expect(serverInstructions(20_000)).toMatch(/waitSeconds up to 20: this server answers/);
    expect(serverInstructions(0, "code")).toMatch(/saveFirst=True/);
  });
});

describe("progress notifications", () => {
  it("are sent while job_status waits for a background call", async () => {
    const { client } = await startServer({ slow: "run_drc:700", progressIntervalMs: 100 });
    const job = payload(await client.callTool({ name: "run_drc", arguments: { async: true } }));
    const seen: any[] = [];
    const done: any = await client.callTool(
      { name: "job_status", arguments: { jobId: job.jobId, waitSeconds: 10 } },
      undefined,
      { onprogress: (p) => seen.push(p) },
    );
    expect(payload(done).state).toBe("succeeded");
    expect(seen.length).toBeGreaterThan(0);
    expect(seen[0].message).toMatch(/run_drc running/);
    for (let i = 1; i < seen.length; i += 1) {
      expect(seen[i].progress).toBeGreaterThan(seen[i - 1].progress);
    }
  });

  it("carry a Python job's fraction and message", async () => {
    const { client } = await startServer({ jobPollMs: 50 });
    const seen: any[] = [];
    const done: any = await client.callTool(
      { name: "job_status", arguments: { jobId: "autoroute-0123456789", waitSeconds: 10 } },
      undefined,
      { onprogress: (p) => seen.push(p) },
    );
    expect(payload(done).state).toBe("succeeded");
    expect(seen.map((p) => p.progress)).toEqual([0.25, 0.5]);
    expect(seen[0]).toMatchObject({ total: 1, message: "autoroute: running: pass 1" });
  });

  it("are sent while a long call runs inline", async () => {
    const { client } = await startServer({ slow: "run_drc:600", progressIntervalMs: 100 });
    const seen: any[] = [];
    const result: any = await client.callTool({ name: "run_drc", arguments: {} }, undefined, {
      onprogress: (p) => seen.push(p),
    });
    expect(payload(result).command).toBe("run_drc");
    expect(seen.length).toBeGreaterThan(0);
  });

  it("are not sent without a progressToken, and always increase", async () => {
    expect(ProgressReporter.from({ sendNotification: async () => undefined })).toBeUndefined();
    const sent: any[] = [];
    const reporter = ProgressReporter.from({
      _meta: { progressToken: 7 },
      sendNotification: async (n: any) => {
        sent.push(n.params);
      },
    })!;
    await reporter.fraction(0.5, "a");
    await reporter.fraction(0.5, "a"); // nothing new: skipped
    await reporter.fraction(0.4, "b"); // a new message: progress still increases
    await reporter.elapsed(99, "heartbeat"); // ignored once the job reports a fraction
    expect(sent.map((p) => p.progress)).toEqual([0.5, 0.5001]);
    expect(sent[0]).toMatchObject({ progressToken: 7, total: 1, message: "a" });
    expect(new BackgroundCalls().waitLimitSeconds).toBe(600);
  });
});

describe("stale-board options", () => {
  it("are offered on the tools that read the board file", async () => {
    expect(isStaleGuardedCommand("autoroute")).toBe(true);
    expect(isStaleGuardedCommand("route_nets")).toBe(false);
    expect(takesStaleOptions("export_position_file")).toBe(true);
    const { client } = await startServer();
    const { tools } = await client.listTools();
    const byName = new Map(tools.map((t) => [t.name, t]));
    for (const name of ["run_drc", "autoroute", "export_gerbers", "fab_package"]) {
      const props = byName.get(name)?.inputSchema.properties ?? {};
      expect(props, name).toHaveProperty("allowStale");
      expect(props, name).toHaveProperty("saveFirst");
    }
    expect(byName.get("refill_zones")?.inputSchema.properties ?? {}).not.toHaveProperty(
      "allowStale",
    );
  });

  it("reach the worker even when the handler builds its own parameters", async () => {
    const { client } = await startServer();
    // get_drc_violations sends only {severity}; export_position_file runs export_pos.
    const drc = payload(
      await client.callTool({
        name: "get_drc_violations",
        arguments: { severity: "error", allowStale: true },
      }),
    );
    expect(drc.params).toEqual({ allowStale: true, severity: "error" });
    const pos = payload(
      await client.callTool({
        name: "export_position_file",
        arguments: { outputPath: "/tmp/pos.csv", saveFirst: true },
      }),
    );
    expect(pos.command).toBe("export_pos");
    expect(pos.params).toMatchObject({ saveFirst: true });
    // An async background call passes them on as well.
    const job = payload(
      await client.callTool({ name: "run_drc", arguments: { async: true, saveFirst: true } }),
    );
    const done: any = await client.callTool({
      name: "job_status",
      arguments: { jobId: job.jobId, waitSeconds: 5 },
    });
    expect(payload(done, 1).params).toEqual({ saveFirst: true });
  });

  it("merge only into guarded worker commands", () => {
    const merged = runWithCallOptions(
      { tool: "run_drc", stale: { allowStale: true }, notifyFile: "/x.json" },
      () => [mergeCallOptions("run_drc", { a: 1 }), mergeCallOptions("get_board_info", { a: 1 })],
    );
    expect(merged[0]).toEqual({ allowStale: true, notifyFile: "/x.json", a: 1 });
    expect(merged[1]).toEqual({ a: 1 });
    expect(mergeCallOptions("run_drc", { a: 1 })).toEqual({ a: 1 }); // no context
  });
});
