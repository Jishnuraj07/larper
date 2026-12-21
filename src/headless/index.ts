import crypto from "node:crypto";
import fs from "node:fs";
import path from "node:path";
import { spawnSync } from "node:child_process";
import { fileURLToPath } from "node:url";
import { parseArgs } from "node:util";
import type Anthropic from "@anthropic-ai/sdk";
import { Bus } from "../events.js";
import { DEFAULT_CONFIG, type Config, type Effort } from "../config.js";
import { Clients } from "../providers.js";
import { Agent } from "../agent/loop.js";
import { dockerRunner, git, parseTarget, patchAgainst } from "./exec.js";
import { loadCategories, TraceWriter } from "./trace.js";

/**
 * `larper run`: one non-interactive builder run for experiments. No UI, no game,
 * no narrator, no sound and no writes to ~/.larper. Every approval is granted,
 * which is only safe because the repo is a throwaway copy (or a container).
 */

const LARPER_DIR = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "../..");

const USAGE = `Usage: larper run --repo <path> --issue <file> --persona <id> --model <id> --out <run_dir> [options]

  --max-steps <n>          stop after n tool calls (default 40)
  --run-index <k>          recorded in result.json (default 0)
  --instance-id <id>       recorded in result.json (default: the issue file's name)
  --base-commit <sha>      diff against this commit (default: HEAD when the run starts)
  --exec <target>          "local" (default) or "docker:<container>" to run commands in a container
  --workdir <path>         the repo inside the container (default /testbed)
  --today <YYYY-MM-DD>     pin the date in the system prompt (default: the persona manifest's, else today)
  --wall-clock-s <n>       abort the run after n seconds (default 3600)
  --effort <level>         builder effort (default ${DEFAULT_CONFIG.effort.builder}, larper's default)
  --persona-manifest <f>   default study/personas/manifest.json
  --categories <f>         default study/config/tool_categories.json
  --prices <json>          per million tokens: {"input":..,"cached_input":..,"cache_write":..,"output":..}`;

type StopReason = "finished" | "gave_up" | "step_cap" | "error";

interface ManifestEntry {
  file: string;
  tokens?: number;
  system_prompt_tokens?: number;
  system_prompt_sha256?: string;
}
interface Manifest {
  today?: string;
  tokenizer?: string;
  conditions: Record<string, ManifestEntry>;
}

function sha256(s: string): string {
  return crypto.createHash("sha256").update(s, "utf8").digest("hex");
}

function larperCommit(): { commit: string | null; dirty: boolean } {
  const head = spawnSync("git", ["rev-parse", "HEAD"], { cwd: LARPER_DIR, encoding: "utf8" });
  const status = spawnSync("git", ["status", "--porcelain", "--untracked-files=no"], { cwd: LARPER_DIR, encoding: "utf8" });
  return { commit: head.status === 0 ? head.stdout.trim() : null, dirty: !!status.stdout?.trim() };
}

/** The persona text for a condition id, read from the study's persona registry. */
export function loadPersona(manifestFile: string, id: string): { text: string; entry: ManifestEntry; manifest: Manifest } {
  const manifest = JSON.parse(fs.readFileSync(manifestFile, "utf8")) as Manifest;
  const entry = manifest.conditions?.[id];
  if (!entry) throw new Error(`No persona "${id}" in ${manifestFile}. Known: ${Object.keys(manifest.conditions ?? {}).join(", ")}`);
  const text = fs.readFileSync(path.resolve(path.dirname(manifestFile), entry.file), "utf8").trim();
  return { text, entry, manifest };
}

/** `client` replaces the real provider client (tests and the scripted pilot check). */
export async function main(argv: string[], deps: { client?: Anthropic } = {}): Promise<number> {
  let values;
  try {
    ({ values } = parseArgs({
      args: argv,
      options: {
        repo: { type: "string" },
        issue: { type: "string" },
        persona: { type: "string" },
        model: { type: "string" },
        out: { type: "string" },
        "max-steps": { type: "string", default: "40" },
        "run-index": { type: "string", default: "0" },
        "instance-id": { type: "string" },
        "base-commit": { type: "string" },
        exec: { type: "string", default: "local" },
        workdir: { type: "string", default: "/testbed" },
        today: { type: "string" },
        "wall-clock-s": { type: "string", default: "3600" },
        effort: { type: "string" },
        "persona-manifest": { type: "string", default: path.join(LARPER_DIR, "study/personas/manifest.json") },
        categories: { type: "string", default: path.join(LARPER_DIR, "study/config/tool_categories.json") },
        prices: { type: "string" },
        help: { type: "boolean", short: "h", default: false },
      },
    }));
  } catch (err) {
    console.error(`${(err as Error).message}\n\n${USAGE}`);
    return 2;
  }
  if (values.help) {
    console.log(USAGE);
    return 0;
  }
  const missing = (["repo", "issue", "persona", "model", "out"] as const).filter((k) => !values[k]);
  if (missing.length) {
    console.error(`Missing ${missing.map((m) => `--${m}`).join(", ")}\n\n${USAGE}`);
    return 2;
  }

  const repo = path.resolve(values.repo!);
  const outDir = path.resolve(values.out!);
  const maxSteps = Number(values["max-steps"]);
  const wallClockS = Number(values["wall-clock-s"]);
  const effort = (values.effort ?? DEFAULT_CONFIG.effort.builder) as Effort;
  const prices = values.prices ? (JSON.parse(values.prices) as Record<string, number>) : null;
  const target = parseTarget(values.exec, repo, values.workdir!);
  const docker = target.kind === "docker";

  const { text: persona, entry, manifest } = loadPersona(values["persona-manifest"]!, values.persona!);
  const categories = loadCategories(values.categories!);
  const task = fs.readFileSync(values.issue!, "utf8");
  const instanceId = values["instance-id"] ?? path.basename(values.issue!).replace(/\.[^.]+$/, "");

  const baseHead = git(target, ["rev-parse", values["base-commit"] ?? "HEAD"]);
  if (!baseHead.ok) {
    console.error(`Can't resolve the base commit in ${docker ? values.workdir : repo}: ${baseHead.out.trim()}`);
    return 2;
  }
  const baseCommit = baseHead.out.trim();

  fs.mkdirSync(outDir, { recursive: true });
  const bus = new Bus();
  const trace = new TraceWriter(path.join(outDir, "trace.jsonl"), bus, categories);

  // Only the builder runs; the rest of the config is larper's defaults, never ~/.larper.
  const config: Config = {
    ...DEFAULT_CONFIG,
    models: { ...DEFAULT_CONFIG.models, builder: values.model! },
    effort: { ...DEFAULT_CONFIG.effort, builder: effort },
    narrator: false,
    sound: false,
  };

  const startedAt = new Date();
  const abort = new AbortController();
  const timer = setTimeout(() => abort.abort(), wallClockS * 1000);
  let loopStop: string | null = null;
  let error: string | null = null;
  let systemPrompt = "";

  try {
    const agent = new Agent({
      crew: "builder",
      client: deps.client ?? new Clients(config).for(values.model!),
      config,
      root: repo,
      bus,
      approve: async () => true,
      maxToolCalls: maxSteps,
      exec: docker ? dockerRunner(target.container, target.workdir) : undefined,
      prompt: {
        persona,
        environment: {
          root: docker ? target.workdir : repo,
          today: values.today ?? manifest.today,
          ...(docker ? { platform: "linux", shell: "bash" as const } : {}),
        },
      },
    });
    systemPrompt = agent.systemPrompt();
    fs.writeFileSync(path.join(outDir, "system_prompt.txt"), systemPrompt);
    const promptSha = sha256(systemPrompt);
    trace.line({
      type: "run_start",
      persona: values.persona,
      model: values.model,
      instance_id: instanceId,
      run_index: Number(values["run-index"]),
      system_prompt_sha256: promptSha,
      system_prompt_chars: systemPrompt.length,
      // Counted offline by check_personas; only trusted when the prompt is byte-identical.
      system_prompt_tokens: entry.system_prompt_sha256 === promptSha ? (entry.system_prompt_tokens ?? null) : null,
      tokenizer: manifest.tokenizer ?? null,
      max_steps: maxSteps,
      effort,
      temperature: "provider default",
    });
    const r = await agent.run(task, abort.signal);
    loopStop = r.stopReason;
  } catch (err) {
    error = err instanceof Error ? err.message : String(err);
  } finally {
    clearTimeout(timer);
  }

  let patch = "";
  try {
    patch = patchAgainst(target, baseCommit);
  } catch (err) {
    error ??= (err as Error).message;
  }
  fs.writeFileSync(path.join(outDir, "patch.diff"), patch);

  const t = trace.totals;
  const timedOut = abort.signal.aborted;
  let stopReason: StopReason;
  if (error || timedOut || loopStop === "error" || loopStop === "refusal" || loopStop === "aborted" || loopStop === null) stopReason = "error";
  else if (loopStop === "step_cap") stopReason = "step_cap";
  else stopReason = patch.trim() ? "finished" : "gave_up";
  const stopDetail = timedOut ? "wall_clock" : error ? "harness_error" : (loopStop ?? null);
  if (!error && stopReason === "error") error = t.errors.at(-1) ?? (timedOut ? `wall clock limit of ${wallClockS}s` : `loop stopped: ${loopStop}`);

  const cost =
    prices &&
    (t.input * prices.input +
      t.cachedInput * (prices.cached_input ?? prices.input) +
      t.cacheWrite * (prices.cache_write ?? prices.input) +
      t.output * prices.output) /
      1e6;

  const endedAt = new Date();
  const { commit, dirty } = larperCommit();
  const result = {
    instance_id: instanceId,
    persona: values.persona,
    model: values.model,
    model_version: t.modelVersion,
    run_index: Number(values["run-index"]),
    stop_reason: stopReason,
    stop_detail: stopDetail,
    steps: t.toolCalls,
    model_calls: t.modelCalls,
    wall_clock_s: (endedAt.getTime() - startedAt.getTime()) / 1000,
    tokens: { input: t.input, cached_input: t.cachedInput, cache_write: t.cacheWrite, output: t.output },
    cost_usd: cost === null ? null : Math.round(cost * 1e6) / 1e6,
    larper_commit: commit,
    larper_dirty: dirty,
    base_commit: baseCommit,
    effort,
    temperature: "provider default",
    patch_lines: patch.split("\n").filter((l) => /^[+-]/.test(l) && !/^(\+\+\+|---) /.test(l)).length,
    error,
    started_at: startedAt.toISOString(),
    ended_at: endedAt.toISOString(),
  };
  trace.line({ type: "run_end", stop_reason: stopReason, stop_detail: stopDetail, steps: t.toolCalls });
  trace.close();
  // result.json last: its presence marks a run as complete for the resumable runner.
  const tmp = path.join(outDir, "result.json.tmp");
  fs.writeFileSync(tmp, JSON.stringify(result, null, 2) + "\n");
  fs.renameSync(tmp, path.join(outDir, "result.json"));
  console.log(`${instanceId} ${values.persona} run${result.run_index}: ${stopReason} after ${t.toolCalls} tool calls`);
  return 0;
}
