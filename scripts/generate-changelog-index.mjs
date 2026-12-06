#!/usr/bin/env node
/**
 * generate-changelog-index.mjs — write python/schemas/changelog_index.json.
 *
 * kicad_search {since: "<version|date>"} (python/commands/code_mode.py) lists what changed
 * since a release or a date, one line per entry, instead of a session reading the ~2,000-line
 * [Unreleased] section of CHANGELOG.md (TOKEN_AUDIT start-up row). Python does not parse the
 * changelog at runtime: `npm run build` runs this script and stores, per version (release date,
 * or null for [Unreleased] and the pending changelog.d fragments), each bullet's section, its
 * first sentence and the tool names it mentions.
 *
 * Usage
 * -----
 *   npm run build                                      # tsc, categories, then this script
 *   node scripts/generate-changelog-index.mjs --check  # exit 1 if out of date
 */

import { existsSync, readFileSync, readdirSync, writeFileSync } from "fs";
import { dirname, join } from "path";
import { fileURLToPath } from "url";

const ROOT = join(dirname(fileURLToPath(import.meta.url)), "..");
const OUT = join(ROOT, "python", "schemas", "changelog_index.json");
const check = process.argv.includes("--check");

const MAX_TEXT = 220;

/** Markdown to plain text: no emphasis, code ticks or links. */
function plain(text) {
  return text
    .replace(/\[([^\]]+)\]\([^)]*\)/g, "$1")
    .replace(/\*\*|__/g, "")
    .replace(/`/g, "")
    .replace(/\s+/g, " ")
    .trim();
}

/** The first sentence (abbreviations kept), cut to MAX_TEXT characters. */
function firstSentence(text) {
  const masked = text.replace(/\b(e\.g|i\.e|etc|vs|approx|incl)\./gi, (m) =>
    m.replace(/\./g, "\0"),
  );
  const m = masked.match(/^(.+?[.!?])(\s|$)/);
  let out = (m ? m[1] : masked).replace(/\0/g, ".");
  if (out.length > MAX_TEXT) out = out.slice(0, MAX_TEXT - 3).trimEnd() + "...";
  return out;
}

/** Tool-like names in backticks: snake_case identifiers. */
function toolsIn(raw) {
  const found = new Set();
  for (const m of raw.matchAll(/`([a-z][a-z0-9]*(?:_[a-z0-9]+)+)(?=[`\s({])/g)) found.add(m[1]);
  return [...found].slice(0, 8);
}

/** Bullets of a markdown body, grouped by ### section. */
function parseBody(lines, version, date, into) {
  let section = "";
  let current = null;
  const flush = () => {
    if (!current) return;
    const raw = current.join(" ");
    const text = firstSentence(plain(raw.replace(/^-\s+/, "")));
    if (text) into.push({ version, date, section, text, tools: toolsIn(raw) });
    current = null;
  };
  for (const line of lines) {
    const head = line.match(/^###\s+(.+?)\s*$/);
    if (head) {
      flush();
      section = head[1];
      continue;
    }
    if (/^- /.test(line)) {
      flush();
      current = [line];
    } else if (current && /^\s+\S/.test(line)) {
      current.push(line.trim());
    } else if (current && line.trim() === "") {
      // a blank line inside a bullet's sub-list keeps the bullet open
    } else if (/^#/.test(line)) {
      flush();
    }
  }
  flush();
}

const changelog = readFileSync(join(ROOT, "CHANGELOG.md"), "utf8")
  .replace(/\r\n/g, "\n")
  .split("\n");
const entries = [];
const versions = [];
let version = null;
let date = null;
let body = [];
const closeVersion = () => {
  if (version !== null) {
    parseBody(body, version, date, entries);
    versions.push({ version, date });
  }
};
for (const line of changelog) {
  const m = line.match(/^##\s+\[([^\]]+)\](?:\s*-\s*(\d{4}-\d{2}-\d{2}))?/);
  if (m) {
    closeVersion();
    version = m[1];
    date = m[2] ?? null;
    body = [];
  } else if (version !== null) {
    body.push(line);
  }
}
closeVersion();

// Pending fragments of parallel branches belong to [Unreleased] until they are merged.
const fragments = join(ROOT, "changelog.d");
if (existsSync(fragments)) {
  for (const name of readdirSync(fragments).sort()) {
    if (!name.endsWith(".md") || name.toLowerCase() === "readme.md") continue;
    const lines = readFileSync(join(fragments, name), "utf8").replace(/\r\n/g, "\n").split("\n");
    parseBody(lines, "Unreleased", null, entries);
  }
}

const data = {
  note: "Generated from CHANGELOG.md and changelog.d/ by scripts/generate-changelog-index.mjs (npm run build).",
  versions,
  entries,
};
const text = JSON.stringify(data, null, 1) + "\n";

if (check) {
  const current = existsSync(OUT) ? readFileSync(OUT, "utf8").replace(/\r\n/g, "\n") : "";
  if (current !== text) {
    console.error(`${OUT} is out of date; run npm run build`);
    process.exit(1);
  }
  console.log(`changelog index up to date (${entries.length} entries)`);
} else {
  writeFileSync(OUT, text);
  console.log(`Wrote ${entries.length} changelog entries to ${OUT}`);
}
