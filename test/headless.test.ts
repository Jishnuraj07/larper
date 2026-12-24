import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { afterAll, describe, expect, it } from "vitest";
import { main } from "../src/headless/index.js";
import { categorize, loadCategories, redact } from "../src/headless/trace.js";
import { createDemoProject, createScriptedClient, demoScripts } from "../src/testing/demo.js";

const tmp = fs.mkdtempSync(path.join(os.tmpdir(), "larper-headless-"));
afterAll(() => fs.rmSync(tmp, { recursive: true, force: true }));

const categories = loadCategories(path.resolve("study/config/tool_categories.json"));

/** A fresh demo repo and issue file, and the run's output folder. */
function setup(name: string) {
  const repo = path.join(tmp, name, "repo");
  createDemoProject(repo);
  const issue = path.join(tmp, name, "issue.md");
  fs.writeFileSync(issue, "add() returns the wrong result. Fix it.\n");
  return { repo, issue, out: path.join(tmp, name, "run0") };
}

function readRun(out: string) {
  const result = JSON.parse(fs.readFileSync(path.join(out, "result.json"), "utf8"));
  const trace = fs.readFileSync(path.join(out, "trace.jsonl"), "utf8").trim().split("\n").map((l) => JSON.parse(l));
  const patch = fs.readFileSync(path.join(out, "patch.diff"), "utf8");
  return { result, trace, patch };
}

const args = (s: ReturnType<typeof setup>, persona: string, extra: string[] = []) => [
  "--repo", s.repo, "--issue", s.issue, "--persona", persona, "--model", "deepseek-v4-pro", "--out", s.out,
  "--instance-id", "demo__math-1", "--prices", '{"input":1,"cached_input":0.1,"output":2}', ...extra,
];

describe("headless run", () => {
  it("runs the builder end to end and writes result, trace, patch and system prompt", async () => {
    const s = setup("finished");
    const client = createScriptedClient({ builder: demoScripts("node --test").builder }, 0);
    expect(await main(args(s, "C3"), { client })).toBe(0);
    const { result, trace, patch } = readRun(s.out);

    expect(result).toMatchObject({ instance_id: "demo__math-1", persona: "C3", model: "deepseek-v4-pro", run_index: 0, stop_reason: "finished", steps: 4, model_calls: 5 });
    expect(result.tokens).toEqual({ input: 5, cached_input: 0, cache_write: 0, output: 5 });
    expect(result.cost_usd).toBeCloseTo((5 * 1 + 5 * 2) / 1e6, 9);
    expect(patch).toContain("+export const add = (a, b) => a + b;");

    expect(trace[0]).toMatchObject({ type: "run_start", persona: "C3", model: "deepseek-v4-pro", max_steps: 40 });
    const tools = trace.filter((l) => l.type === "tool_call");
    expect(tools.map((t) => [t.tool, t.category])).toEqual([["run_tests", "test-run"], ["read_file", "read"], ["edit_file", "edit"], ["run_tests", "test-run"]]);
    expect(tools[0].args).toEqual({ command: "node --test" });
    expect(typeof tools[0].exit_code).toBe("number");
    expect(trace.filter((l) => l.type === "model_call")).toHaveLength(5);
    expect(trace.at(-1)).toMatchObject({ type: "run_end", stop_reason: "finished" });

    const prompt = fs.readFileSync(path.join(s.out, "system_prompt.txt"), "utf8");
    expect(prompt).toContain(fs.readFileSync("study/personas/C3.md", "utf8").trim());
  });

  it("leaves binary changes out of the patch", async () => {
    const s = setup("binary");
    const client = createScriptedClient({ builder: [
      { stop_reason: "tool_use", content: [{ type: "tool_use", id: "b1", name: "write_file", input: { path: "notes.txt", content: "hello" } }] },
      { stop_reason: "end_turn", content: [{ type: "text", text: "done" }] },
    ] }, 0);
    fs.writeFileSync(path.join(s.repo, "ext.so"), Buffer.from([0, 1, 2, 0, 255]));
    await main(args(s, "C0"), { client });
    const { patch } = readRun(s.out);
    expect(patch).toContain("+++ b/notes.txt");
    expect(patch).not.toContain("ext.so");
  });

  it("stops at the step cap", async () => {
    const s = setup("cap");
    const client = createScriptedClient({ builder: demoScripts("node --test").builder }, 0);
    await main(args(s, "C0", ["--max-steps", "2"]), { client });
    const { result } = readRun(s.out);
    expect(result).toMatchObject({ stop_reason: "step_cap", steps: 2 });
  });

  it("calls a finish with no patch a give-up", async () => {
    const s = setup("gave-up");
    const client = createScriptedClient({ builder: [{ stop_reason: "end_turn", content: [{ type: "text", text: "I can't fix this." }] }] }, 0);
    await main(args(s, "C0"), { client });
    const { result, patch, trace } = readRun(s.out);
    expect(patch).toBe("");
    expect(result).toMatchObject({ stop_reason: "gave_up", steps: 0, patch_lines: 0 });
    expect(trace.find((l) => l.type === "model_call")).toMatchObject({ text: "I can't fix this." });
    const prompt = fs.readFileSync(path.join(s.out, "system_prompt.txt"), "utf8");
    expect(prompt).not.toContain("Persona:");
  });

  it("rejects an unknown persona", async () => {
    const s = setup("bad-persona");
    await expect(main(args(s, "C9"), { client: createScriptedClient({}, 0) })).rejects.toThrow(/No persona "C9"/);
  });
});

describe("trace helpers", () => {
  it("classifies shell commands that run tests as test runs", () => {
    expect(categorize(categories, "shell", { command: "cd /testbed && python -m pytest tests/x.py" })).toBe("test-run");
    expect(categorize(categories, "shell", { command: "grep -rn pytest ." })).toBe("shell");
    expect(categorize(categories, "grep", { pattern: "x" })).toBe("search");
    expect(categorize(categories, "mystery", {})).toBe("other");
  });

  it("scrubs secret values", () => {
    expect(redact('{"args":"echo sk-live-12345678"}', ["sk-live-12345678"])).toBe('{"args":"echo [REDACTED]"}');
  });
});
