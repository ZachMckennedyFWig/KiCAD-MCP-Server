import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";
import { Client } from "@modelcontextprotocol/sdk/client/index.js";
import { InMemoryTransport } from "@modelcontextprotocol/sdk/inMemory.js";
import { McpServer } from "@modelcontextprotocol/sdk/server/mcp.js";
import { afterEach, describe, expect, it } from "vitest";
import { isLongRunningTool } from "../src/background-calls.js";
import { computeCommandTimeout, LONG_COMMAND_TIMEOUT_MS } from "../src/command-timeout.js";
import { KiCADMcpServer, resolveLayout, serverInstructions } from "../src/server.js";
import {
  CODE_LAYOUT_TOOLS,
  effectiveLayout,
  executeReply,
  LAYOUT_ENV,
  parseLayout,
  registerCodeModeTools,
} from "../src/tools/code-mode.js";
import { flagBackendFailuresAsErrors } from "../src/tools/failure-as-error.js";
import { OPERATING_MODE_ENV } from "../src/tools/operating-mode.js";
import { getDistinctToolNames, toolCategories } from "../src/tools/registry.js";
import { TOOLBOXES_ENV } from "../src/tools/toolboxes.js";

// Code Mode (src/tools/code-mode.ts): the code layout shows a handful of tools,
// the classic layout every tool. vitest.config.ts sets KICAD_MCP_LAYOUT=classic
// for the rest of the suite; these tests set it explicitly and put it back.
const SCRIPT = join(dirname(fileURLToPath(import.meta.url)), "..", "python", "kicad_interface.py");
const CONTROLS = ["list_toolboxes", "open_toolbox", "close_toolbox"];
const ENV_KEYS = [LAYOUT_ENV, TOOLBOXES_ENV, OPERATING_MODE_ENV];
const saved = Object.fromEntries(ENV_KEYS.map((key) => [key, process.env[key]]));
const clients: Client[] = [];

afterEach(async () => {
  for (const key of ENV_KEYS) {
    if (saved[key] === undefined) delete process.env[key];
    else process.env[key] = saved[key];
  }
  while (clients.length > 0) await clients.pop()!.close();
});

function setEnv(values: Record<string, string | undefined>) {
  for (const [key, value] of Object.entries(values)) {
    if (value === undefined) delete process.env[key];
    else process.env[key] = value;
  }
}

async function connectServer(env: Record<string, string | undefined>) {
  setEnv(env);
  const kicad = new KiCADMcpServer(SCRIPT, "error");
  const mcp = (kicad as unknown as { server: McpServer }).server;
  const [clientSide, serverSide] = InMemoryTransport.createLinkedPair();
  await mcp.connect(serverSide);
  const client = new Client({ name: "code-mode-test", version: "0.0.0" });
  await client.connect(clientSide);
  clients.push(client);
  return {
    client,
    names: async () => (await client.listTools()).tools.map((tool) => tool.name).sort(),
  };
}

describe("parseLayout / effectiveLayout", () => {
  it("defaults to code and reads classic", () => {
    expect(parseLayout(undefined)).toEqual({ layout: "code" });
    expect(parseLayout(" Classic ")).toEqual({ layout: "classic" });
    expect(parseLayout("code")).toEqual({ layout: "code" });
    expect(parseLayout("weird")).toEqual({ layout: "code", unrecognised: "weird" });
  });

  it("falls back to classic outside write mode", () => {
    expect(effectiveLayout("code", "write")).toBe("code");
    expect(effectiveLayout("code", "readonly")).toBe("classic");
    expect(effectiveLayout("code", "manufacturing")).toBe("classic");
    expect(resolveLayout({})).toBe("code");
    expect(resolveLayout({ [OPERATING_MODE_ENV]: "readonly" })).toBe("classic");
    expect(resolveLayout({ [LAYOUT_ENV]: "classic" })).toBe("classic");
  });
});

describe("tool layouts over MCP", () => {
  it("code layout shows only the code-mode set and the toolbox controls", async () => {
    const session = await connectServer({
      [LAYOUT_ENV]: "code",
      [TOOLBOXES_ENV]: undefined,
      [OPERATING_MODE_ENV]: undefined,
    });
    const names = await session.names();
    expect(names).toEqual([...CODE_LAYOUT_TOOLS, ...CONTROLS].sort());
    // Every name in the visible set is a real tool.
    for (const tool of CODE_LAYOUT_TOOLS) expect(getDistinctToolNames()).toContain(tool);
  });

  it("code layout keeps the other tools registered but hidden", async () => {
    const session = await connectServer({ [LAYOUT_ENV]: undefined, [TOOLBOXES_ENV]: undefined });
    const reply = await session.client.callTool({ name: "route_trace", arguments: {} });
    expect(reply.isError).toBe(true);
    await session.client.callTool({ name: "open_toolbox", arguments: { toolboxes: ["routing"] } });
    const names = await session.names();
    const routing = toolCategories.find((c) => c.name === "routing")!.tools;
    for (const tool of routing) expect(names).toContain(tool);
    expect(names).toContain("kicad_execute");
  });

  it("code layout preloads toolboxes named in KICAD_MCP_TOOLBOXES", async () => {
    const session = await connectServer({ [LAYOUT_ENV]: "code", [TOOLBOXES_ENV]: "drc" });
    const names = await session.names();
    expect(names).toContain("run_drc");
    expect(names).toContain("kicad_search");
    expect(names).not.toContain("route_trace");
  });

  it("classic layout shows every tool, including the code-mode tools", async () => {
    const session = await connectServer({ [LAYOUT_ENV]: "classic", [TOOLBOXES_ENV]: undefined });
    const names = await session.names();
    expect(names).toHaveLength(getDistinctToolNames().length - CONTROLS.length);
    expect(names).toContain("kicad_execute");
    expect(names).toContain("route_trace");
  });

  it("readonly mode falls back to classic visibility without kicad_execute", async () => {
    const session = await connectServer({
      [LAYOUT_ENV]: "code",
      [TOOLBOXES_ENV]: undefined,
      [OPERATING_MODE_ENV]: "readonly",
    });
    const names = await session.names();
    expect(names).not.toContain("kicad_execute");
    expect(names).not.toContain("kicad_search");
    expect(names).toContain("get_board_info");
  });

  it("serves code-mode instructions in the code layout", async () => {
    const session = await connectServer({ [LAYOUT_ENV]: "code" });
    expect(session.client.getInstructions()).toContain("kicad_execute");
    expect(serverInstructions(0, "classic")).toContain("open_project");
    expect(serverInstructions(0, "code")).toContain("kicad_search");
  });
});

describe("kicad_execute plumbing", () => {
  it("gets the long timeout, scaled by timeoutSec, and the async parameter", () => {
    expect(computeCommandTimeout("kicad_execute", {}, {})).toBeGreaterThanOrEqual(
      LONG_COMMAND_TIMEOUT_MS,
    );
    expect(computeCommandTimeout("kicad_execute", { timeoutSec: 1700 }, {})).toBe(1_760_000);
    expect(computeCommandTimeout("kicad_execute", { timeoutSec: 99999 }, {})).toBe(1_860_000);
    expect(isLongRunningTool("kicad_execute")).toBe(true);
    expect(isLongRunningTool("kicad_search")).toBe(false);
  });

  it("is in the code_mode category", () => {
    const category = toolCategories.find((c) => c.name === "code_mode");
    expect(category?.tools).toEqual(["kicad_search", "kicad_execute"]);
  });
});

describe("executeReply", () => {
  it("returns JSON, stdout, traceback and image blocks", () => {
    const reply = executeReply({
      success: true,
      calls: 2,
      result: { ok: 1 },
      stdout: "hello\n",
      images: [{ data: "QUJD", mimeType: "image/png" }],
      _backend: "swig",
      _realtime: false,
    });
    expect(reply.isError).toBeUndefined();
    expect(reply.content[0]).toEqual({
      type: "text",
      text: JSON.stringify({ success: true, calls: 2, result: { ok: 1 } }),
    });
    expect(reply.content[1]).toEqual({ type: "text", text: "stdout:\nhello\n" });
    expect(reply.content[2]).toEqual({ type: "image", data: "QUJD", mimeType: "image/png" });
  });

  it("flags a failure that changed nothing, not a partial success", () => {
    const failed = executeReply({
      success: false,
      error: { type: "ValueError", message: "x", traceback: "line 1\nValueError: x" },
    });
    expect(failed.isError).toBe(true);
    expect(failed.content[1]).toEqual({ type: "text", text: "traceback:\nline 1\nValueError: x" });
    expect(JSON.parse((failed.content[0] as { text: string }).text).error).toEqual({
      type: "ValueError",
      message: "x",
    });
    expect(executeReply({ success: false, applied_count: 2 }).isError).toBeUndefined();
  });

  it("is what the registered tool returns, images included", async () => {
    const server = new McpServer({ name: "t", version: "0" });
    flagBackendFailuresAsErrors(server);
    const seen: Array<[string, Record<string, unknown>]> = [];
    registerCodeModeTools(server, async (command, params) => {
      seen.push([command, params]);
      if (command === "kicad_search") return { success: true, text: "route_connection(net: str)" };
      return {
        success: true,
        calls: 1,
        images: [{ data: "iVBORw0K", mimeType: "image/png" }],
      };
    });
    const [clientSide, serverSide] = InMemoryTransport.createLinkedPair();
    await server.connect(serverSide);
    const client = new Client({ name: "t", version: "0" });
    await client.connect(clientSide);
    clients.push(client);

    const run = await client.callTool({
      name: "kicad_execute",
      arguments: { code: "kicad.get_board_2d_view()", timeoutSec: 30 },
    });
    const content = run.content as Array<{ type: string; data?: string }>;
    expect(content.map((c) => c.type)).toEqual(["text", "image"]);
    expect(content[1].data).toBe("iVBORw0K");
    expect(seen[0]).toEqual([
      "kicad_execute",
      { code: "kicad.get_board_2d_view()", timeoutSec: 30 },
    ]);

    const search = await client.callTool({ name: "kicad_search", arguments: { query: "route" } });
    expect((search.content as Array<{ text: string }>)[0].text).toBe("route_connection(net: str)");
  });
});
