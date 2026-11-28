import { mkdtempSync, readFileSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { describe, expect, it } from "vitest";
import { BackgroundCalls } from "../src/background-calls.js";
import { registerRouterTools } from "../src/tools/router.js";
import {
  digestContent,
  digestReply,
  digestValue,
  findProjectDir,
  REPORT_DIRNAME,
} from "../src/utils/reply-digest.js";

// job_status returned a finished sync_schematic_to_board call verbatim: 117 KB, one entry per
// pad-net change. Replies are now summary-first; the full result goes to a file.

function syncResult(n = 1420) {
  return {
    success: true,
    message: `Synced ${n} pad nets`,
    padNetChanges: Array.from({ length: n }, (_, i) => ({
      ref: `U${Math.floor(i / 20)}`,
      pad: String(i % 20),
      to: `NET_${i}`,
    })),
    added: ["R1", "R2"],
    nested: { warnings: Array.from({ length: 25 }, (_, i) => `w${i}`) },
  };
}

function project(): { dir: string; pro: string } {
  const dir = mkdtempSync(join(tmpdir(), "kmcp-digest-"));
  const pro = join(dir, "demo.kicad_pro");
  writeFileSync(pro, "{}");
  return { dir, pro };
}

describe("reply digest", () => {
  it("cuts every long list and records the full lengths by path", () => {
    const { value, truncated } = digestValue(syncResult(), 5);
    const v = value as { padNetChanges: unknown[]; added: string[] };
    expect(v.padNetChanges).toHaveLength(5);
    expect(v.added).toEqual(["R1", "R2"]);
    expect(truncated).toEqual({ padNetChanges: 1420, "nested.warnings": 25 });
  });

  it("writes a large result to the project's .mcp-reports and returns its path", () => {
    const { dir, pro } = project();
    const short = digestReply(syncResult(), {}, "job-sync", [{ projectPath: pro }]);
    expect(short.success).toBe(true);
    expect(short.message).toBe("Synced 1420 pad nets");
    expect((short.truncatedLists as Record<string, number>).padNetChanges).toBe(1420);
    const file = String(short.fullResultFile);
    expect(file.startsWith(join(dir, REPORT_DIRNAME))).toBe(true);
    expect(JSON.parse(readFileSync(file, "utf-8")).padNetChanges).toHaveLength(1420);
    expect(JSON.stringify(short).length).toBeLessThan(3000);
  });

  it("leaves small replies alone and honours detail full / limit", () => {
    const small = { success: true, items: [1, 2, 3] };
    expect(digestReply(small)).toBe(small);
    const medium = { success: true, items: Array.from({ length: 50 }, (_, i) => i) };
    expect(digestReply(medium, { detail: "full" })).toBe(medium);
    const cut = digestReply(medium, { limit: 3 });
    expect(cut.items).toEqual([0, 1, 2]);
    expect(cut.fullResultFile).toBeUndefined();
  });

  it("finds the project folder from KiCad paths first", () => {
    const { dir, pro } = project();
    expect(findProjectDir({ outputDir: "/no/such/dir", boardPath: pro })).toBe(dir);
    expect(findProjectDir({ boardPath: "/no/such/dir/b.kicad_pcb" })).toBeUndefined();
  });

  it("digests JSON text blocks and passes images through", () => {
    const { pro } = project();
    const image = { type: "image", data: "xyz", mimeType: "image/png" };
    const out = digestContent(
      [{ type: "text", text: JSON.stringify(syncResult()) }, image],
      {},
      "job",
      [{ projectPath: pro }],
    );
    expect(out[1]).toBe(image);
    expect(JSON.parse(out[0].text).padNetChanges).toHaveLength(10);
  });
});

describe("job_status of a background call", () => {
  it("returns the tool's reply summary-first", async () => {
    const { pro } = project();
    const calls = new BackgroundCalls();
    const reply = { content: [{ type: "text", text: JSON.stringify(syncResult()) }] };
    const job = calls.track("sync_schematic_to_board", Promise.resolve(reply), false, {
      projectPath: pro,
    });
    await calls.wait(job.jobId, 1000);
    const status = calls.statusReply(calls.get(job.jobId)!);
    const body = JSON.parse(status.content[1].text);
    expect(body.padNetChanges).toHaveLength(10);
    expect(body.truncatedLists.padNetChanges).toBe(1420);
    expect(body.fullResultFile).toContain(REPORT_DIRNAME);
    const two = calls.statusReply(calls.get(job.jobId)!, true, { limit: 2 });
    expect(JSON.parse(two.content[1].text).padNetChanges).toHaveLength(2);
  });
});

type Handler = (args: Record<string, unknown>) => Promise<{ content: { text: string }[] }>;

describe("list_tool_categories", () => {
  it("is compact by default and complete with detail full", async () => {
    const handlers = new Map<string, Handler>();
    registerRouterTools(
      {
        tool: (name: string, _d: string, _s: unknown, h: Handler) => handlers.set(name, h),
      } as never,
      (async () => {
        throw new Error("not used");
      }) as never,
    );
    const compact = (await handlers.get("list_tool_categories")!({})).content[0].text;
    const full = (await handlers.get("list_tool_categories")!({ detail: "full" })).content[0].text;
    expect(compact.length).toBeLessThan(3500);
    expect(compact.length).toBeLessThan(full.length);
    const parsed = JSON.parse(compact);
    expect(parsed.categories.length).toBe(parsed.total_categories);
    expect(parsed.categories[0]).toMatch(/^\S+ \(\d+\): /);
    expect(JSON.parse(full).categories[0]).toHaveProperty("tool_count");
  });
});
