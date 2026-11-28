import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";
import { Client } from "@modelcontextprotocol/sdk/client/index.js";
import { InMemoryTransport } from "@modelcontextprotocol/sdk/inMemory.js";
import type { McpServer } from "@modelcontextprotocol/sdk/server/mcp.js";
import { afterEach, describe, expect, it, vi } from "vitest";
import { KiCADMcpServer } from "../src/server.js";
import { computeCommandTimeout, MEDIUM_COMMAND_TIMEOUT_MS } from "../src/command-timeout.js";
import { READ_ONLY_TOOLS } from "../src/tools/operating-mode.js";

const SCRIPT = join(dirname(fileURLToPath(import.meta.url)), "..", "python", "kicad_interface.py");
const clients: Client[] = [];

afterEach(async () => {
  vi.restoreAllMocks();
  while (clients.length > 0) await clients.pop()!.close();
});

async function connectWithSpy(reply: unknown) {
  const spy = vi
    .spyOn(
      KiCADMcpServer.prototype as unknown as {
        callKicadScript: (command: string, params: unknown) => Promise<unknown>;
      },
      "callKicadScript",
    )
    .mockResolvedValue(reply);
  const kicad = new KiCADMcpServer(SCRIPT, "error");
  const mcp = (kicad as unknown as { server: McpServer }).server;
  const [clientSide, serverSide] = InMemoryTransport.createLinkedPair();
  await mcp.connect(serverSide);
  const client = new Client({ name: "parts-workflows-test", version: "0.0.0" });
  await client.connect(clientSide);
  clients.push(client);
  return { client, spy };
}

describe("parts workflow tools", () => {
  it("datasheet_page returns the page as an MCP image plus metadata without the base64", async () => {
    const reply = {
      success: true,
      message: "Page 4/65",
      page: 4,
      pageCount: 65,
      width: 10,
      height: 20,
      format: "png",
      imageData: "iVBORw0KGgo=",
    };
    const { client, spy } = await connectWithSpy(reply);
    const result = (await client.callTool({
      name: "datasheet_page",
      arguments: { pdf: "C:/ds/x.pdf", page: 4, crop: { top: 0.5 } },
    })) as { content: Array<Record<string, unknown>>; isError?: boolean };

    const [command, params] = spy.mock.calls[0] as [string, Record<string, unknown>];
    expect(command).toBe("datasheet_page");
    expect(params).toMatchObject({ pdf: "C:/ds/x.pdf", page: 4, crop: { top: 0.5 } });
    expect(result.isError).toBeFalsy();
    expect(result.content[0]).toMatchObject({
      type: "image",
      data: "iVBORw0KGgo=",
      mimeType: "image/png",
    });
    const meta = JSON.parse(String(result.content[1].text));
    expect(meta.page).toBe(4);
    expect(meta.imageData).toBeUndefined();
  });

  it("datasheet_page failures and file-mode replies stay text", async () => {
    const { client } = await connectWithSpy({ success: false, message: "PDF not found: x" });
    const result = (await client.callTool({
      name: "datasheet_page",
      arguments: { pdf: "x.pdf", page: 1 },
    })) as { content: Array<Record<string, unknown>>; isError?: boolean };
    expect(result.isError).toBe(true);
    expect(result.content[0].type).toBe("text");
  });

  it("assign_lcsc forwards its parameters to the Python command", async () => {
    const { client, spy } = await connectWithSpy({ success: true, message: "ok" });
    await client.callTool({
      name: "assign_lcsc",
      arguments: {
        schematicPath: "C:/p/p.kicad_sch",
        strategy: "basic-first",
        audioNets: ["*AUD*"],
        netVoltages: { VBUS: 20 },
        dryRun: true,
      },
    });
    const [command, params] = spy.mock.calls[0] as [string, Record<string, unknown>];
    expect(command).toBe("assign_lcsc");
    expect(params).toMatchObject({ audioNets: ["*AUD*"], netVoltages: { VBUS: 20 } });
  });

  it("read-only and timeout classification", () => {
    for (const tool of ["suggest_divider", "datasheet_find", "datasheet_page"]) {
      expect(READ_ONLY_TOOLS.has(tool)).toBe(true);
    }
    for (const tool of ["assign_lcsc", "import_lcsc_footprint"]) {
      expect(READ_ONLY_TOOLS.has(tool)).toBe(false);
    }
    for (const tool of ["assign_lcsc", "import_lcsc_footprint", "datasheet_find"]) {
      expect(computeCommandTimeout(tool, {}, {})).toBeGreaterThanOrEqual(MEDIUM_COMMAND_TIMEOUT_MS);
    }
    expect(READ_ONLY_TOOLS.has("check_3d_models")).toBe(true);
    expect(READ_ONLY_TOOLS.has("attach_lcsc_models")).toBe(false);
  });

  it("EasyEDA batches get a timeout that covers the rate-limit pacing", () => {
    const one = computeCommandTimeout("import_lcsc_footprint", { lcsc: "C1" }, {});
    const twenty = computeCommandTimeout(
      "import_lcsc_footprint",
      { lcsc: Array.from({ length: 20 }, (_, i) => `C${i + 1}`) },
      {},
    );
    // 20 requests at 6 per minute: at least 3 full windows of waiting.
    expect(twenty).toBeGreaterThan(one);
    expect(twenty).toBeGreaterThanOrEqual(3 * 60_000);
    const withModels = computeCommandTimeout(
      "import_lcsc_footprint",
      { lcsc: Array.from({ length: 20 }, (_, i) => `C${i + 1}`), model3d: true },
      {},
    );
    expect(withModels).toBeGreaterThan(twenty);
    expect(computeCommandTimeout("attach_lcsc_models", { footprintPath: "x.pretty" }, {})).toBe(
      computeCommandTimeout("attach_lcsc_models", { refs: new Array(20).fill("U1") }, {}),
    );
  });

  it("import_lcsc_footprint accepts a list and maxWaitSeconds; new 3D tools forward params", async () => {
    const { client, spy } = await connectWithSpy({ success: true, message: "ok" });
    await client.callTool({
      name: "import_lcsc_footprint",
      arguments: { lcsc: ["C1", "C2"], projectPath: "C:/p", maxWaitSeconds: 30 },
    });
    await client.callTool({
      name: "check_3d_models",
      arguments: { boardPath: "C:/p/p.kicad_pcb", limit: 5 },
    });
    await client.callTool({
      name: "attach_lcsc_models",
      arguments: { footprintPath: "C:/p/LCSC.pretty", lcsc: { Thing: "C2040" }, dryRun: true },
    });
    const calls = spy.mock.calls as Array<[string, Record<string, unknown>]>;
    expect(calls.map((c) => c[0])).toEqual([
      "import_lcsc_footprint",
      "check_3d_models",
      "attach_lcsc_models",
    ]);
    expect(calls[0][1]).toMatchObject({ lcsc: ["C1", "C2"], maxWaitSeconds: 30 });
    expect(calls[2][1]).toMatchObject({ lcsc: { Thing: "C2040" }, dryRun: true });
  });
});
