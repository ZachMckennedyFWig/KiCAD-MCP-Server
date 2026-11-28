#!/usr/bin/env node
/**
 * generate-tool-categories.mjs — write python/schemas/tool_categories.json.
 *
 * kicad_search (python/commands/code_mode.py) groups the worker commands by the
 * categories of src/tools/registry.ts. Python cannot read the TypeScript
 * registry, so `npm run build` runs this script after tsc and stores the
 * categories (name, description, tools) as JSON next to the tool schemas.
 *
 * Usage
 * -----
 *   npm run build                                  # tsc, then this script
 *   node scripts/generate-tool-categories.mjs --check  # exit 1 if out of date
 */

import { existsSync, readFileSync, writeFileSync } from "fs";
import { dirname, join } from "path";
import { fileURLToPath } from "url";

const ROOT = join(dirname(fileURLToPath(import.meta.url)), "..");
const OUT = join(ROOT, "python", "schemas", "tool_categories.json");
const check = process.argv.includes("--check");

const { toolCategories, directToolNames } = await import(
  new URL("../dist/tools/registry.js", import.meta.url).href
);

// The core tools that no category lists (project lifecycle, basic edits).
const categorised = new Set(toolCategories.flatMap((category) => category.tools));
const core = directToolNames.filter((tool) => !categorised.has(tool));

const data = {
  note: "Generated from src/tools/registry.ts by scripts/generate-tool-categories.mjs (npm run build).",
  categories: [
    {
      name: "project",
      description:
        "Projects and core edits: open, save, reload, project status, basic placement and outline",
      tools: core,
    },
    ...toolCategories.map((category) => ({
      name: category.name,
      description: category.description,
      tools: [...category.tools],
    })),
  ],
};
const text = JSON.stringify(data, null, 2) + "\n";

if (check) {
  const current = existsSync(OUT) ? readFileSync(OUT, "utf8").replace(/\r\n/g, "\n") : "";
  if (current !== text) {
    console.error(`${OUT} is out of date; run npm run build`);
    process.exit(1);
  }
  console.log(`${data.categories.length} tool categories up to date`);
} else {
  writeFileSync(OUT, text);
  console.log(`Wrote ${data.categories.length} tool categories to ${OUT}`);
}
