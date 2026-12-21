/**
 * Prints, as JSON, the builder's full system prompt for every persona condition,
 * assembled by the same code a headless run uses (container mode: root /testbed,
 * linux, bash, the manifest's pinned date). Also renders the themed personas from
 * larper's themes so check_personas can confirm C3.md and C4.md are verbatim.
 *
 *   npx tsx study/scripts/render_prompts.ts [manifest]
 *   npx tsx study/scripts/render_prompts.ts --write-themed [manifest]   (rewrite C3.md/C4.md from the themes)
 */
import fs from "node:fs";
import path from "node:path";
import { builderPersona, systemPrompt } from "../../src/agent/personas.js";
import { setTheme, type ThemeId } from "../../src/theme/index.js";

const args = process.argv.slice(2);
const writeThemed = args.includes("--write-themed");
const manifestFile = path.resolve(args.find((a) => !a.startsWith("--")) ?? "study/personas/manifest.json");
const manifest = JSON.parse(fs.readFileSync(manifestFile, "utf8"));
const environment = { root: "/testbed", platform: "linux", shell: "bash" as const, today: manifest.today };

const themedFirst: Record<string, string> = {};
for (const [id, entry] of Object.entries<{ file: string; theme?: ThemeId }>(manifest.conditions)) {
  if (!entry.theme) continue;
  setTheme(entry.theme);
  themedFirst[id] = builderPersona();
  if (writeThemed) fs.writeFileSync(path.resolve(path.dirname(manifestFile), entry.file), themedFirst[id] + "\n");
}

const prompts: Record<string, string> = {};
const personas: Record<string, string> = {};
for (const [id, entry] of Object.entries<{ file: string }>(manifest.conditions)) {
  const persona = fs.readFileSync(path.resolve(path.dirname(manifestFile), entry.file), "utf8").trim();
  personas[id] = persona;
  prompts[id] = systemPrompt("builder", "/testbed", { persona, environment });
}

process.stdout.write(JSON.stringify({ prompts, personas, themed: themedFirst }));
