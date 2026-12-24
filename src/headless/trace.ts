import fs from "node:fs";
import type { Bus } from "../events.js";

/** The tool-category config: one list, kept in study/config/tool_categories.json. */
export interface Categories {
  /** Tool name → read | edit | search | shell | test-run. */
  tools: Record<string, string>;
  /** Regular expressions: a shell command that matches any of them counts as a test run. */
  test_run_patterns: string[];
}

export function loadCategories(file: string): Categories {
  const c = JSON.parse(fs.readFileSync(file, "utf8")) as Categories;
  if (!c.tools || !Array.isArray(c.test_run_patterns)) throw new Error(`${file} needs "tools" and "test_run_patterns"`);
  return c;
}

export function categorize(c: Categories, tool: string, input: unknown): string {
  const base = c.tools[tool] ?? "other";
  if (base !== "shell") return base;
  const command = typeof input === "object" && input && "command" in input ? String((input as { command: unknown }).command) : "";
  return c.test_run_patterns.some((p) => new RegExp(p).test(command)) ? "test-run" : "shell";
}

/** Values of secret-looking environment variables, so they can be scrubbed from anything written to disk. */
export function secretValues(env: NodeJS.ProcessEnv = process.env): string[] {
  return Object.entries(env)
    .filter(([k, v]) => /(KEY|TOKEN|SECRET|PASSWORD)/i.test(k) && typeof v === "string" && v.length >= 8)
    .map(([, v]) => v as string);
}

export function redact(text: string, secrets: string[]): string {
  let out = text;
  for (const s of secrets) out = out.split(s).join("[REDACTED]");
  return out;
}

export interface Totals {
  modelCalls: number;
  toolCalls: number;
  input: number;
  cachedInput: number;
  cacheWrite: number;
  output: number;
  modelVersion: string | null;
  errors: string[];
}

/**
 * Writes trace.jsonl from the agent's events: one line per model call and per tool call.
 * `step` is the number of model calls so far, so a tool call carries the step of the call that asked for it.
 * Each model_call line carries the reply text of that call, for measuring persona leakage into prose.
 */
export class TraceWriter {
  readonly totals: Totals = { modelCalls: 0, toolCalls: 0, input: 0, cachedInput: 0, cacheWrite: 0, output: 0, modelVersion: null, errors: [] };
  private fd: number;
  private started = new Map<string, { at: number; input: unknown }>();
  private secrets = secretValues();
  /** Visible reply text streamed since the last model call, logged with that call (thinking is not logged). */
  private text = "";

  constructor(file: string, bus: Bus, private categories: Categories) {
    this.fd = fs.openSync(file, "w");
    bus.on("text", (t) => {
      this.text += t.delta;
    });
    bus.on("model_call", (m) => {
      const t = this.totals;
      t.modelCalls++;
      t.input += m.inputTokens;
      t.cachedInput += m.cachedInputTokens;
      t.cacheWrite += m.cacheWriteTokens;
      t.output += m.outputTokens;
      t.modelVersion = m.model;
      this.line({
        type: "model_call",
        model: m.model,
        input_tokens: m.inputTokens,
        cached_input_tokens: m.cachedInputTokens,
        cache_write_tokens: m.cacheWriteTokens,
        output_tokens: m.outputTokens,
        latency_ms: m.latencyMs,
        stop_reason: m.stopReason,
        text: this.text,
      });
      this.text = "";
    });
    bus.on("tool_start", (s) => this.started.set(s.id, { at: Date.now(), input: s.input }));
    bus.on("tool_end", (e) => {
      const s = this.started.get(e.id);
      this.started.delete(e.id);
      this.totals.toolCalls++;
      this.line({
        type: "tool_call",
        tool: e.name,
        category: categorize(this.categories, e.name, s?.input),
        args: s?.input ?? null,
        ok: e.ok,
        exit_code: e.exitCode ?? null,
        duration_ms: s ? Date.now() - s.at : null,
      });
    });
    bus.on("error", (e) => {
      this.totals.errors.push(e.message);
      this.line({ type: "error", message: e.message });
    });
  }

  line(record: Record<string, unknown>): void {
    const full = { t: new Date().toISOString(), step: this.totals.modelCalls, ...record };
    fs.writeSync(this.fd, redact(JSON.stringify(full), this.secrets) + "\n");
  }

  close(): void {
    fs.closeSync(this.fd);
  }
}
