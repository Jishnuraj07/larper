import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { afterAll, describe, expect, it } from "vitest";
import type Anthropic from "@anthropic-ai/sdk";
import { Agent } from "../src/agent/loop.js";
import { Bus } from "../src/events.js";
import { DEFAULT_CONFIG } from "../src/config.js";

const root = fs.mkdtempSync(path.join(os.tmpdir(), "larper-loop-"));
afterAll(() => fs.rmSync(root, { recursive: true, force: true }));

type Msg = Omit<Partial<Anthropic.Beta.BetaMessage>, "content"> & { content: unknown[] };

/** A stand-in for the SDK client that replays scripted responses and records each request. */
function fakeClient(script: Msg[]) {
  const requests: any[] = [];
  const client = {
    beta: {
      messages: {
        stream(params: any) {
          requests.push(JSON.parse(JSON.stringify(params)));
          const msg = script.shift()!;
          const handlers: Record<string, (d: string) => void> = {};
          return {
            on(name: string, fn: (d: string) => void) {
              handlers[name] = fn;
              return this;
            },
            async finalMessage() {
              for (const b of msg.content as any[]) if (b.type === "text") handlers.text?.(b.text);
              return { usage: { input_tokens: 10, output_tokens: 5 }, stop_details: null, ...msg };
            },
          };
        },
      },
    },
  };
  return { client: client as unknown as Anthropic, requests };
}

describe("Agent loop", () => {
  it("runs tools through the Operator check, feeds results back, and emits events", async () => {
    const { client, requests } = fakeClient([
      {
        stop_reason: "tool_use",
        content: [
          { type: "text", text: "Powering up the rig." },
          { type: "tool_use", id: "t1", name: "write_file", input: { path: "hello.txt", content: "hi" } },
        ],
      },
      { stop_reason: "end_turn", content: [{ type: "text", text: "Done. Wrote hello.txt." }] },
    ]);
    const bus = new Bus();
    const events: string[] = [];
    for (const n of ["turn_start", "tool_start", "tool_end", "approval", "edit", "turn_end"] as const) {
      bus.on(n, () => events.push(n));
    }
    const asked: string[] = [];
    const agent = new Agent({
      crew: "builder",
      client,
      config: DEFAULT_CONFIG,
      root,
      bus,
      approve: async (req) => {
        asked.push(req.tool);
        return true;
      },
    });

    const result = await agent.run("write hello.txt");

    expect(result).toEqual({ text: "Done. Wrote hello.txt.", stopReason: "end_turn" });
    expect(fs.readFileSync(path.join(root, "hello.txt"), "utf8")).toBe("hi");
    expect(asked).toEqual(["write_file"]);
    expect(events).toEqual(["turn_start", "tool_start", "approval", "edit", "tool_end", "turn_end"]);

    const [first, second] = requests;
    expect(first).toMatchObject({
      model: "claude-opus-5-5",
      thinking: { type: "adaptive", display: "summarized" },
      output_config: { effort: "high" },
      fallbacks: "default",
      betas: ["server-side-fallback-2026-07-01"],
    });
    expect(first.tools.every((t: any) => t.eager_input_streaming)).toBe(true);
    // Append-only history: the second request extends the first.
    expect(second.messages.slice(0, 1)).toEqual(first.messages);
    expect(second.messages[2].content[0]).toMatchObject({ type: "tool_result", tool_use_id: "t1" });
  });

  it("returns invalid tool input as an error result instead of running it", async () => {
    const { client, requests } = fakeClient([
      { stop_reason: "tool_use", content: [{ type: "tool_use", id: "t1", name: "read_file", input: { nope: 1 } }] },
      { stop_reason: "end_turn", content: [{ type: "text", text: "ok" }] },
    ]);
    const agent = new Agent({ crew: "builder", client, config: DEFAULT_CONFIG, root, bus: new Bus(), approve: async () => true });
    await agent.run("read something");
    expect(requests[1].messages[2].content[0]).toMatchObject({ is_error: true });
  });

  it("declined actions are reported back to the model", async () => {
    const { client, requests } = fakeClient([
      { stop_reason: "tool_use", content: [{ type: "tool_use", id: "t1", name: "shell", input: { command: "echo hi" } }] },
      { stop_reason: "end_turn", content: [{ type: "text", text: "understood" }] },
    ]);
    const agent = new Agent({ crew: "builder", client, config: DEFAULT_CONFIG, root, bus: new Bus(), approve: async () => false });
    await agent.run("run something");
    expect(requests[1].messages[2].content[0].content).toMatch(/declined/);
  });

  it("drops refused turns and leaves no dangling tool use", async () => {
    const { client } = fakeClient([{ stop_reason: "refusal", content: [] }]);
    const bus = new Bus();
    const notices: string[] = [];
    bus.on("notice", (n) => notices.push(n.text));
    const agent = new Agent({ crew: "builder", client, config: DEFAULT_CONFIG, root, bus, approve: async () => true });
    const r = await agent.run("something");
    expect(r.stopReason).toBe("refusal");
    expect(notices[0]).toMatch(/declined/);
  });

  it("sends no thinking or fallbacks to Haiku", async () => {
    const { client, requests } = fakeClient([{ stop_reason: "end_turn", content: [{ type: "text", text: "hi" }] }]);
    const config = { ...DEFAULT_CONFIG, models: { ...DEFAULT_CONFIG.models, critic: "claude-haiku-4-5" } };
    const agent = new Agent({ crew: "critic", client, config, root, bus: new Bus(), approve: async () => true, tools: [] });
    await agent.run("roast");
    expect(requests[0].thinking).toBeUndefined();
    expect(requests[0].fallbacks).toBeUndefined();
    expect(requests[0].tools).toBeUndefined();
  });

  it("sends DeepSeek models adaptive thinking and effort, but no Anthropic betas or fallbacks", async () => {
    const { client, requests } = fakeClient([{ stop_reason: "end_turn", content: [{ type: "text", text: "hi" }] }]);
    const config = { ...DEFAULT_CONFIG, models: { ...DEFAULT_CONFIG.models, builder: "deepseek-v4-pro" } };
    const agent = new Agent({ crew: "builder", client, config, root, bus: new Bus(), approve: async () => true });
    await agent.run("build");
    expect(requests[0]).toMatchObject({
      model: "deepseek-v4-pro",
      max_tokens: 64_000,
      thinking: { type: "adaptive" },
      output_config: { effort: "high" },
    });
    expect(requests[0].betas).toBeUndefined();
    expect(requests[0].fallbacks).toBeUndefined();
  });

  it("sends gateway models their bare id, without Anthropic's betas", async () => {
    const { client, requests } = fakeClient([{ stop_reason: "end_turn", content: [{ type: "text", text: "hi" }] }]);
    const config = { ...DEFAULT_CONFIG, models: { ...DEFAULT_CONFIG.models, builder: "opencode/claude-opus-5-5" } };
    const agent = new Agent({ crew: "builder", client, config, root, bus: new Bus(), approve: async () => true });
    await agent.run("build");
    expect(requests[0]).toMatchObject({ model: "claude-opus-5-5", thinking: { type: "adaptive" }, output_config: { effort: "high" } });
    expect(requests[0].betas).toBeUndefined();
    expect(requests[0].fallbacks).toBeUndefined();
  });

  it("stops at the tool-call cap, running only the calls that fit", async () => {
    const read = (id: string) => ({ type: "tool_use", id, name: "glob", input: { pattern: "*.txt" } });
    const { client, requests } = fakeClient([
      { stop_reason: "tool_use", content: [read("a"), read("b")] },
      { stop_reason: "tool_use", content: [read("c"), read("d")] },
      { stop_reason: "end_turn", content: [{ type: "text", text: "never asked for" }] },
    ]);
    const bus = new Bus();
    let ended = 0;
    bus.on("tool_end", () => ended++);
    const agent = new Agent({ crew: "builder", client, config: DEFAULT_CONFIG, root, bus, approve: async () => true, maxToolCalls: 3 });
    const r = await agent.run("look around");
    expect(r.stopReason).toBe("step_cap");
    expect(ended).toBe(3);
    expect(requests).toHaveLength(2);
    // The call past the cap is answered (so history stays valid) but not run.
    const history = (agent as any).messages;
    expect(history.at(-1).content.map((c: any) => c.is_error ?? false)).toEqual([false, true]);
  });

  it("reports each model call's usage and each command's exit code", async () => {
    const { client } = fakeClient([
      { stop_reason: "tool_use", model: "deepseek-v4-pro-1214", usage: { input_tokens: 100, cache_read_input_tokens: 40, cache_creation_input_tokens: 5, output_tokens: 7 } as any, content: [{ type: "tool_use", id: "t1", name: "shell", input: { command: "exit 3" } }] },
      { stop_reason: "end_turn", content: [{ type: "text", text: "done" }] },
    ]);
    const bus = new Bus();
    const calls: any[] = [];
    const ends: any[] = [];
    const starts: any[] = [];
    bus.on("model_call", (m) => calls.push(m));
    bus.on("tool_start", (s) => starts.push(s));
    bus.on("tool_end", (e) => ends.push(e));
    const exec = async (command: string) => ({ output: `ran ${command}`, exitCode: 3, timedOut: false });
    const agent = new Agent({ crew: "builder", client, config: DEFAULT_CONFIG, root, bus, approve: async () => true, exec });
    await agent.run("go");
    expect(calls[0]).toMatchObject({ model: "deepseek-v4-pro-1214", inputTokens: 100, cachedInputTokens: 40, cacheWriteTokens: 5, outputTokens: 7 });
    expect(calls).toHaveLength(2);
    expect(starts[0].input).toEqual({ command: "exit 3" });
    expect(ends[0]).toMatchObject({ name: "shell", exitCode: 3 });
  });

  it("uses a replaced persona block, a pinned environment and the bash shell description", async () => {
    const { client, requests } = fakeClient([{ stop_reason: "end_turn", content: [{ type: "text", text: "hi" }] }]);
    const agent = new Agent({
      crew: "builder", client, config: DEFAULT_CONFIG, root, bus: new Bus(), approve: async () => true,
      prompt: { persona: "", environment: { root: "/testbed", platform: "linux", shell: "bash", today: "2026-12-21" } },
    });
    await agent.run("hi");
    const system: string = requests[0].system;
    expect(system.startsWith("You are a coding agent.")).toBe(true);
    expect(system).not.toContain("Persona:");
    expect(system).toContain("Project root: /testbed\nPlatform: linux\nShell for the shell tool: bash\nToday: 2026-12-21");
    expect(requests[0].tools.find((t: any) => t.name === "shell").description).toMatch(/^Run a bash command/);
  });

  it("maps paths under the display root onto the real root, and still confines them", async () => {
    fs.writeFileSync(path.join(root, "mapped.txt"), "inside");
    const { client, requests } = fakeClient([
      { stop_reason: "tool_use", content: [
        { type: "tool_use", id: "t1", name: "read_file", input: { path: "/testbed/mapped.txt" } },
        { type: "tool_use", id: "t2", name: "read_file", input: { path: "/testbed/../outside.txt" } },
      ] },
      { stop_reason: "end_turn", content: [{ type: "text", text: "ok" }] },
    ]);
    const agent = new Agent({
      crew: "builder", client, config: DEFAULT_CONFIG, root, bus: new Bus(), approve: async () => true,
      prompt: { environment: { root: "/testbed" } },
    });
    await agent.run("read");
    const [inside, outside] = requests[1].messages[2].content;
    expect(inside.content).toContain("inside");
    expect(outside).toMatchObject({ is_error: true });
    expect(outside.content).toMatch(/escapes the project root/);
  });
});
