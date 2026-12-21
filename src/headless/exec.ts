import { spawn, spawnSync } from "node:child_process";
import type { CommandRunner, ShellResult } from "../agent/tools.js";
import { stripAnsi } from "../agent/testParse.js";

const MAX_OUTPUT = 120_000;

/** Where a headless run's commands execute: on this machine in the repo, or inside a running container. */
export type Target = { kind: "local"; root: string } | { kind: "docker"; container: string; workdir: string };

export function parseTarget(spec: string | undefined, root: string, workdir: string): Target {
  if (!spec || spec === "local") return { kind: "local", root };
  const m = spec.match(/^docker:(.+)$/);
  if (!m) throw new Error(`--exec must be "local" or "docker:<container>", not "${spec}"`);
  return { kind: "docker", container: m[1], workdir };
}

/**
 * Runs shell and run_tests commands in a container with bash, under a hard timeout
 * applied inside the container, so a hung test can't outlive the call.
 */
export function dockerRunner(container: string, workdir: string): CommandRunner {
  return (command, timeoutMs, signal) =>
    new Promise<ShellResult>((resolve) => {
      const secs = Math.max(1, Math.ceil(timeoutMs / 1000));
      const child = spawn(
        "docker",
        ["exec", "-w", workdir, container, "timeout", "-s", "KILL", `${secs}s`, "bash", "-lc", command],
        { windowsHide: true },
      );
      let output = "";
      let settled = false;
      const onData = (d: Buffer) => {
        output += d.toString("utf8");
        if (output.length > MAX_OUTPUT) output = output.slice(-MAX_OUTPUT / 2);
      };
      child.stdout.on("data", onData);
      child.stderr.on("data", onData);
      const stop = () => child.kill("SIGKILL");
      signal?.addEventListener("abort", stop, { once: true });
      const finish = (code: number | null, extra = "") => {
        if (settled) return;
        settled = true;
        signal?.removeEventListener("abort", stop);
        // `timeout -s KILL` exits 137 when it had to kill the command.
        const timedOut = code === 137;
        resolve({ output: stripAnsi(output) + extra, exitCode: timedOut || signal?.aborted ? null : code, timedOut });
      };
      child.on("error", (err) => finish(null, `\n${err.message}`));
      child.on("close", (code) => finish(code));
    });
}

/** Run git in the target without a shell, so paths and pathspecs need no quoting. */
export function git(target: Target, args: string[]): { ok: boolean; out: string } {
  const gitArgs = ["-c", "safe.directory=*", "-c", "core.autocrlf=false", ...args];
  const r =
    target.kind === "local"
      ? spawnSync("git", gitArgs, { cwd: target.root, encoding: "utf8", maxBuffer: 256 * 1024 * 1024, windowsHide: true })
      : spawnSync("docker", ["exec", "-w", target.workdir, target.container, "git", ...gitArgs], {
          encoding: "utf8",
          maxBuffer: 256 * 1024 * 1024,
          windowsHide: true,
        });
  return { ok: r.status === 0, out: (r.stdout ?? "") + (r.status === 0 ? "" : (r.stderr ?? "")) };
}

/** Files that never belong in a patch: byte code and caches the agent's test runs leave behind. */
const PATCH_EXCLUDES = [":(exclude,glob)**/__pycache__/**", ":(exclude,glob)**/*.pyc", ":(exclude,glob)**/.pytest_cache/**"];

/** The working tree against the base commit, new files included, as `git diff` text (no binaries). */
export function patchAgainst(target: Target, base: string): string {
  const added = git(target, ["add", "-A"]);
  if (!added.ok) throw new Error(`git add failed: ${added.out.trim()}`);
  // Binary changes (e.g. a rebuilt extension module) can't be applied from a text diff and would
  // make the grader reject the whole patch, so they are left out.
  const numstat = git(target, ["diff", "--cached", "--no-renames", "--numstat", "-z", base, "--", ".", ...PATCH_EXCLUDES]);
  const binary = numstat.out.split("\0").filter((l) => l.startsWith("-\t-\t")).map((l) => `:(exclude,literal)${l.slice(4)}`);
  const diff = git(target, ["diff", "--cached", "--no-renames", "--no-color", "--no-ext-diff", base, "--", ".", ...PATCH_EXCLUDES, ...binary]);
  if (!diff.ok) throw new Error(`git diff failed: ${diff.out.trim()}`);
  return diff.out;
}
