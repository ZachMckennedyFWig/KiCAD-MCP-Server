#!/usr/bin/env node
/**
 * generate-python-tool-schemas.mjs — refresh python/schemas/generated_tool_schemas.json.
 *
 * The Python backend can also run as an MCP server on its own, and its
 * tools/list comes from python/schemas/tool_schemas.py. That file is written
 * by hand and covers only some of the commands, so every newer tool was
 * advertised there with an empty input schema. The TypeScript server's zod
 * definitions are the schemas MCP clients actually validate against, so this
 * script asks the built server for its tools/list and stores those JSON
 * schemas; tool_schemas.py fills every tool it does not describe itself from
 * the stored file. Tools answered by TypeScript alone (tool discovery, the
 * parts registry) are left out: Python has no command for them.
 *
 * Usage
 * -----
 *   npm run build
 *   npm run schemas:python            # writes the JSON file
 *   npm run schemas:python -- --check # exit 1 if the file is out of date
 */

import { readFileSync, readdirSync, writeFileSync, existsSync } from "fs";
import { dirname, join } from "path";
import { fileURLToPath } from "url";
import { Client } from "@modelcontextprotocol/sdk/client/index.js";
import { InMemoryTransport } from "@modelcontextprotocol/sdk/inMemory.js";

const ROOT = join(dirname(fileURLToPath(import.meta.url)), "..");
const OUT = join(ROOT, "python", "schemas", "generated_tool_schemas.json");
const check = process.argv.includes("--check");

/** Names of tools whose server.tool() handler calls the Python command of the same name. */
function toolsThatCallPython() {
  const names = new Set();
  const dir = join(ROOT, "src", "tools");
  for (const file of readdirSync(dir).filter((f) => f.endsWith(".ts"))) {
    const src = readFileSync(join(dir, file), "utf8");
    const starts = [...src.matchAll(/server\.tool\(\s*"([^"]+)"\s*,/g)];
    starts.forEach((m, i) => {
      const end = i + 1 < starts.length ? starts[i + 1].index : src.length;
      // Only a tool that calls the Python command of its own name; a wrapper such as
      // export_position_file (which runs export_pos) has no Python command to describe.
      const body = src.slice(m.index, end);
      const call = /callKicadScript\(\s*["'`]([A-Za-z0-9_]+)["'`]/g;
      if ([...body.matchAll(call)].some((c) => c[1] === m[1])) names.add(m[1]);
    });
  }
  return names;
}
const pythonTools = toolsThatCallPython();

// Every tool, as a client sees it in the default write mode with all
// toolboxes open (the toolbox controls are TypeScript-only and stay hidden).
delete process.env.KICAD_MCP_OPERATING_MODE;
delete process.env.KICAD_MCP_TOOLBOXES;
// The classic layout lists every tool (the code layout hides most of them).
process.env.KICAD_MCP_LAYOUT = "classic";

// The built server, in this process: tools/list needs no Python worker, and
// starting no child process means no console window flashing up on Windows.
const { KiCADMcpServer } = await import(new URL("../dist/server.js", import.meta.url).href);
const bridge = new KiCADMcpServer(join(ROOT, "python", "kicad_interface.py"), "error");
const { server } = bridge.createMcpServer();
const [clientSide, serverSide] = InMemoryTransport.createLinkedPair();
await server.connect(serverSide);
const client = new Client({ name: "schema-generator", version: "1.0.0" });
await client.connect(clientSide);
let tools;
try {
  ({ tools } = await client.listTools());
} finally {
  await client.close();
}

const schemas = {};
for (const tool of [...tools].sort((a, b) => a.name.localeCompare(b.name))) {
  if (!pythonTools.has(tool.name)) continue;
  const entry = { name: tool.name };
  if (tool.title) entry.title = tool.title;
  entry.description = tool.description ?? "";
  entry.inputSchema = tool.inputSchema;
  // `async` added by src/background-calls.ts is served by the TypeScript bridge;
  // the Python server on its own runs every call in the foreground.
  const asyncProp = entry.inputSchema?.properties?.async;
  if (
    asyncProp &&
    String(asyncProp.description ?? "").includes("job_status returns this tool's reply")
  ) {
    // notifyFile comes with it: such a call only becomes a job in the bridge. (A tool
    // whose own async starts a Python job keeps notifyFile: the worker writes the file.)
    const { async: _bridgeOnly, notifyFile: _bridgeNotify, ...rest } = entry.inputSchema.properties;
    entry.inputSchema = { ...entry.inputSchema, properties: rest };
    entry.description = entry.description.replace(/ Long-running \(can take minutes\):.*$/s, "");
  }
  schemas[tool.name] = entry;
}
const text = JSON.stringify(schemas, null, 2) + "\n";

if (check) {
  const current = existsSync(OUT) ? readFileSync(OUT, "utf8").replace(/\r\n/g, "\n") : "";
  if (current !== text) {
    console.error(`${OUT} is out of date; run npm run build && npm run schemas:python`);
    process.exit(1);
  }
  console.log(`${Object.keys(schemas).length} tool schemas up to date`);
} else {
  writeFileSync(OUT, text);
  console.log(`Wrote ${Object.keys(schemas).length} tool schemas to ${OUT}`);
}
process.exit(0);
