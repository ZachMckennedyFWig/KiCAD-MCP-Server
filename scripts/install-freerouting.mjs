#!/usr/bin/env node
/**
 * Install (or update) the Freerouting build the KiCad MCP routes with.
 *
 *   node scripts/install-freerouting.mjs [--force] [--check]
 *
 * Reads config/freerouting.json (version, url, sha256, javaRequired), downloads the JAR to
 * ~/.kicad-mcp/freerouting.jar, verifies its SHA-256, keeps the previous JAR as
 * freerouting-previous.jar and checks that a suitable Java runtime is installed.
 * The Python worker does the same at start-up for existing installs
 * (python/utils/freerouting_install.py); this script is what the setup scripts run.
 *
 * FREEROUTING_JAR set: the JAR is managed by the user and is left alone.
 * --check: only report what is installed; exit code 1 if an update is due.
 */
import { createHash } from "node:crypto";
import { spawnSync } from "node:child_process";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { fileURLToPath } from "node:url";

const here = path.dirname(fileURLToPath(import.meta.url));
const manifest = JSON.parse(
  fs.readFileSync(path.join(here, "..", "config", "freerouting.json"), "utf8"),
);
const args = new Set(process.argv.slice(2));
const home = path.join(os.homedir(), ".kicad-mcp");
const jar = path.join(home, "freerouting.jar");

function sha256(file) {
  const h = createHash("sha256");
  h.update(fs.readFileSync(file));
  return h.digest("hex");
}

function javaMajor() {
  for (const exe of [
    process.env.JAVA_HOME && path.join(process.env.JAVA_HOME, "bin", "java"),
    "java",
  ].filter(Boolean)) {
    // java -version writes to stderr
    const r = spawnSync(exe, ["-version"], { encoding: "utf8", windowsHide: true });
    const m = /version "?(\d+)(?:\.(\d+))?/.exec(`${r.stderr || ""}${r.stdout || ""}`);
    if (m) {
      const major = Number(m[1]);
      return major === 1 && m[2] ? Number(m[2]) : major;
    }
  }
  return 0;
}

function checkJava() {
  const need = manifest.javaRequired || 21;
  const have = javaMajor();
  if (have >= need) {
    console.log(`[OK] Java ${have} found (Freerouting ${manifest.version} needs ${need}+)`);
  } else {
    console.log(
      `[WARN] Freerouting ${manifest.version} needs Java ${need}+ (found ${have || "none"}). ` +
        `Install a JDK ${need} (https://adoptium.net, or "winget install EclipseAdoptium.Temurin.${need}.JDK" ` +
        `on Windows, "brew install openjdk" on macOS), or Docker/Podman (the MCP then runs Freerouting in a container).`,
    );
  }
}

async function main() {
  if (process.env.FREEROUTING_JAR) {
    console.log(
      `[INFO] FREEROUTING_JAR is set (${process.env.FREEROUTING_JAR}): that JAR is managed by you; nothing installed.`,
    );
    checkJava();
    return 0;
  }
  const installed = fs.existsSync(jar) ? sha256(jar) : null;
  if (installed === manifest.sha256 && !args.has("--force")) {
    console.log(`[OK] Freerouting ${manifest.version} is installed at ${jar}`);
    checkJava();
    return 0;
  }
  if (args.has("--check")) {
    console.log(
      installed
        ? `[INFO] ${jar} is not Freerouting ${manifest.version}: run npm run freerouting:install`
        : `[INFO] Freerouting is not installed: run npm run freerouting:install`,
    );
    checkJava();
    return 1;
  }
  const url = process.env.KICAD_MCP_FREEROUTING_URL || manifest.url;
  console.log(`[INFO] Downloading Freerouting ${manifest.version} from ${url}`);
  const res = await fetch(url, { headers: { "User-Agent": "kicad-mcp" }, redirect: "follow" });
  if (!res.ok) throw new Error(`download failed: HTTP ${res.status}`);
  const data = Buffer.from(await res.arrayBuffer());
  const got = createHash("sha256").update(data).digest("hex");
  if (!process.env.KICAD_MCP_FREEROUTING_URL && got !== manifest.sha256) {
    throw new Error(`checksum mismatch: expected ${manifest.sha256}, got ${got}`);
  }
  fs.mkdirSync(home, { recursive: true });
  const tmp = `${jar}.download`;
  fs.writeFileSync(tmp, data);
  if (installed) {
    fs.copyFileSync(jar, path.join(home, "freerouting-previous.jar"));
  }
  fs.renameSync(tmp, jar);
  console.log(
    `[OK] Freerouting ${manifest.version} installed at ${jar}` +
      (installed ? " (previous JAR kept as freerouting-previous.jar)" : ""),
  );
  checkJava();
  return 0;
}

main().then(
  (code) => process.exit(code),
  (err) => {
    console.error(`[ERROR] Freerouting install failed: ${err.message}`);
    process.exit(2);
  },
);
