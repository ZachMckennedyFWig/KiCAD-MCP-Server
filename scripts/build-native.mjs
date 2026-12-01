#!/usr/bin/env node
/**
 * Build the optional compiled A* (native/kicad_astar, Rust + PyO3) and install it into the
 * server's Python.
 *
 *   npm run build:native               build a release wheel and pip-install it
 *   npm run build:native -- --check    only report whether a current build is installed
 *   npm run build:native -- --python <path/to/python>
 *
 * Optional: without it the A* tools use the pure-Python search (identical results, slower).
 * Rebuild after pulling a change to native/ (a stale build is ignored, not used). Needs
 * Rust's cargo (https://rustup.rs); maturin is pip-installed into the venv when missing.
 * The wheel is abi3 (CPython >= 3.11), so one build serves the venv and KiCad's Python 3.11.
 *
 * Python: --python, else the project venv (.venv / venv, like the server), else KICAD_PYTHON.
 * Every child process runs with a hidden window and stdin ignored.
 */
import { spawnSync } from "node:child_process";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { fileURLToPath } from "node:url";

const here = path.dirname(fileURLToPath(import.meta.url));
const root = path.resolve(here, "..");
const crate = path.join(root, "native", "kicad_astar");
const wheelDir = path.join(crate, "target", "wheels");
const isWin = process.platform === "win32";
const argv = process.argv.slice(2);
const checkOnly = argv.includes("--check");
// must match API_VERSION in python/utils/native_astar.py and native/kicad_astar/src/lib.rs
const API_VERSION = 1;

function fail(msg) {
  console.error(`[ERROR] ${msg}`);
  process.exit(1);
}

function run(cmd, args, opts = {}) {
  return spawnSync(cmd, args, {
    encoding: "utf8",
    windowsHide: true,
    stdio: opts.capture ? ["ignore", "pipe", "pipe"] : ["ignore", "inherit", "inherit"],
    env: opts.env || process.env,
    cwd: opts.cwd || root,
  });
}

/**
 * Run a Python command with its output through pipes, and print it here.
 *
 * Never let Python inherit the terminal: a venv made from KiCad's Python can have a python.exe
 * that starts pythonw.exe, which has no console. It then does its work, cannot flush stdout at
 * exit and returns 120, so a successful pip install looked like a failure with no output.
 */
function runPython(python, args, opts = {}) {
  const r = run(python, args, { ...opts, capture: true });
  if (r.stdout) process.stdout.write(r.stdout);
  if (r.stderr) process.stderr.write(r.stderr);
  return r;
}

function exitText(r) {
  return r.error ? String(r.error.message) : r.signal ? `signal ${r.signal}` : `exit ${r.status}`;
}

function findPython() {
  const i = argv.indexOf("--python");
  if (i >= 0 && argv[i + 1]) return argv[i + 1];
  for (const dir of ["venv", ".venv"]) {
    const p = path.join(root, dir, isWin ? "Scripts" : "bin", isWin ? "python.exe" : "python");
    if (fs.existsSync(p)) return p;
  }
  if (process.env.KICAD_PYTHON) return process.env.KICAD_PYTHON;
  fail(
    "No project venv (.venv / venv) and KICAD_PYTHON is not set: create the venv first " +
      "(see README) or pass --python <path>.",
  );
}

function installedApi(python) {
  // run outside the repo so native/kicad_astar (the crate folder) is never what is imported
  const r = run(python, ["-c", "import kicad_astar as k; print(k.API_VERSION, k.__version__)"], {
    capture: true,
    cwd: os.tmpdir(),
  });
  if (r.status !== 0) return null;
  const [api, version] = r.stdout.trim().split(/\s+/);
  return { api: Number(api), version };
}

function cargoEnv() {
  // a fresh rustup install is on PATH only in new shells: also look in ~/.cargo/bin
  const env = { ...process.env, PYO3_NO_PYTHON: "1" };
  const exe = isWin ? "cargo.exe" : "cargo";
  if (run(exe, ["--version"], { capture: true, env }).status === 0) return env;
  let home = "";
  try {
    home = os.homedir();
  } catch {
    home = "";
  }
  const bin = home && path.join(home, ".cargo", "bin");
  if (bin && fs.existsSync(path.join(bin, exe))) {
    const key = Object.keys(env).find((k) => k.toUpperCase() === "PATH") || "PATH";
    env[key] = `${bin}${path.delimiter}${env[key] || ""}`;
    if (run(exe, ["--version"], { capture: true, env }).status === 0) return env;
  }
  return null;
}

function maturinExe(python, env) {
  const scripts = run(python, ["-c", "import sysconfig; print(sysconfig.get_path('scripts'))"], {
    capture: true,
  }).stdout.trim();
  const exe = path.join(scripts, isWin ? "maturin.exe" : "maturin");
  if (fs.existsSync(exe)) return exe;
  console.log("[INFO] Installing maturin into the venv (build tool only)...");
  const r = runPython(python, ["-m", "pip", "install", "maturin>=1.5,<2.0"], { env });
  if (r.status !== 0 || !fs.existsSync(exe)) fail(`pip could not install maturin (${exitText(r)})`);
  return exe;
}

function main() {
  const python = findPython();
  const have = installedApi(python);
  if (checkOnly) {
    if (have && have.api === API_VERSION) {
      console.log(`[OK] kicad_astar ${have.version} (API ${have.api}) is installed for ${python}`);
      return 0;
    }
    console.log(
      have
        ? `[WARN] kicad_astar API ${have.api} is stale (need ${API_VERSION}): run npm run build:native`
        : `[INFO] kicad_astar is not installed for ${python} (optional; npm run build:native)`,
    );
    return 1;
  }
  const env = cargoEnv();
  if (!env) {
    fail(
      "Rust's cargo was not found. The compiled A* is optional (the server uses the " +
        "pure-Python search without it). To build it, install Rust from https://rustup.rs " +
        '(Windows: "winget install Rustlang.Rustup"; it also needs the MSVC build tools), open ' +
        "a new terminal and run npm run build:native again.",
    );
  }
  const maturin = maturinExe(python, env);
  fs.rmSync(wheelDir, { recursive: true, force: true });
  console.log(`[INFO] Building native/kicad_astar (release) for ${python} ...`);
  const b = run(
    maturin,
    ["build", "--release", "-i", python, "-m", path.join(crate, "Cargo.toml"), "-o", wheelDir],
    { env },
  );
  if (b.status !== 0) fail(`maturin build failed (${exitText(b)})`);
  const wheels = fs.readdirSync(wheelDir).filter((f) => f.endsWith(".whl"));
  if (wheels.length !== 1) fail(`expected one wheel in ${wheelDir}, found ${wheels.length}`);
  const wheel = path.join(wheelDir, wheels[0]);
  const p = runPython(python, ["-m", "pip", "install", "--force-reinstall", "--no-deps", wheel]);
  if (p.status !== 0) fail(`pip install ${wheel} failed (${exitText(p)})`);
  const now = installedApi(python);
  if (!now || now.api !== API_VERSION) fail("the installed kicad_astar does not import");
  console.log(
    `[OK] kicad_astar ${now.version} installed for ${python}; route_connection / route_nets ` +
      'replies now report engine: "native" (KICAD_MCP_NATIVE_ASTAR=0 turns it off). ' +
      "Restart the MCP server (or restart_worker) to load it.",
  );
  return 0;
}

process.exit(main());
