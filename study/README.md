# Persona study harness

Code for *Does the Persona Change the Patch? Measuring Persona Effects in LLM Coding Agents*. It runs larper's builder on SWE-bench Verified tasks under five system-prompt personas, changing nothing but the persona text, and measures success, token cost and behaviour.

| Condition | Persona block (`personas/`) |
|---|---|
| C0 | none |
| C1 | neutral project boilerplate, length-matched to the mean of C3 and C4 (±5%) |
| C2 | "You are a senior software engineer." |
| C3 | larper's **netrunner** builder persona (terse), verbatim |
| C4 | larper's **hustle** builder persona (theatrical), verbatim |

The persona block sits in one place in the builder's system prompt. `scripts/check_personas.py` proves that is the only difference between conditions.

## Layout

| Path | What it is |
|---|---|
| `../src/headless/` | `larper run`: one non-interactive builder run (no UI, game, narrator or sound) |
| `personas/` | persona files, `manifest.json` (token counts, prompt hashes, pinned date), and `prompts/` (each full prompt and its diff against C0) |
| `config/` | `sample.json` (the 150-task sample and 30-task pilot), `pilot.yaml`, `primary.yaml`, `replication.yaml`, `task_template.md`, `tool_categories.json` |
| `studylib/` | task loaders and sampling, the Docker workspace, grading through the SWE-bench harness |
| `run.py` | the experiment runner: `run`, `grade`, `status` |
| `analysis/analyze.py` | tables, statistics, figures and `summary.md` |
| `tests/` | a stand-in for larper, fake configs, and unit tests |

## Setup

Runs need Linux: WSL2 on this Windows machine. A Windows bind mount loses file modes, which would leak into the patches.

1. Install WSL2 and Docker Desktop (WSL backend). Move Docker's disk image to D: (Settings → Resources → Disk image location). SWE-bench wants about 120 GB free, and C: has 22 GB.
2. Inside WSL, clone larper at the study tag and install pinned dependencies:
   ```sh
   git clone https://github.com/Jishnuraj07/larper && cd larper && git checkout study-v1
   npm ci                                   # Node version in study/.node-version
   python3.13 -m venv study/.venv && study/.venv/bin/pip install -r study/requirements.lock
   ```
3. Set API keys in the environment only, never in a file in the repo: `DEEPSEEK_API_KEY` (and `ANTHROPIC_API_KEY` for the replication).

## Workflow

Run everything from the larper root, with the venv's Python (`study/.venv/bin/python`, written `python` below).

**1. Check the personas.** This counts tokens with the DeepSeek tokenizer, checks C1's length, and writes each condition's full prompt and its diff against C0 to `personas/prompts/`. Rerun it after any change to a persona or to larper's prompt code.
```sh
python study/scripts/check_personas.py
```

**2. The sample** is already drawn (`config/sample.json`, seed 20261221): 58 / 79 / 13 tasks across `<15 min fix` / `15 min - 1 hour` / `1-4 hours`, proportional to the dataset, with the 3 tasks over 4 hours left out. The pilot is a stratified 30 (11 / 16 / 3) drawn from it, and the small pilot a stratified 10 (4 / 5 / 1) drawn from the pilot. `scripts/sample_tasks.py` redraws all three.

**2a. Validate the tasks before running any of them.** Some tasks can't be resolved in a given environment, for example when a required test fetches a live HTTPS site. Those would count as failures for every persona. `validate` grades each task's gold patch with the official harness (Docker only, no API calls) and records the result in `config/gold_validation.json`. `replace_tasks.py` then swaps each failed task for the next task of the same difficulty band, in a seeded order (sample seed + 100) of the tasks outside the primary sample. The swap is made in primary, pilot and pilot_small alike, so the subsets stay nested and the band counts don't change. Each swap is logged in `sample.json` under `replacements`. Repeat until `validate` exits 0:
```sh
python study/run.py validate --config study/config/pilot_small.yaml   # exit 2: some gold patches fail
python study/scripts/replace_tasks.py
python study/run.py validate --config study/config/pilot_small.yaml
```
`run` warns about any task that isn't validated, or whose gold patch fails.

**2b. Small pilot first** (`config/pilot_small.yaml`: 10 tasks × 5 personas, $8 cap), to measure the real cost per run before committing the budget to the full pilot. Its runs land in the same folders, so the full pilot skips them afterwards.

**3. Pilot.** In `config/pilot.yaml`, fill in the model id and the four prices (USD per million tokens). The runner refuses to start without them, because the spend cap depends on them. Then:
```sh
python study/run.py run --config study/config/pilot.yaml --dry-run     # the matrix, nothing runs
python study/run.py run --config study/config/pilot.yaml
python study/run.py status --config study/config/pilot.yaml
```
- **Resuming:** Ctrl-C or a crash is safe. Run the same command again: runs with a `result.json` are skipped, and half-finished ones are redone.
- **Spend cap:** the runner stops launching when the next run would cross `spend_cap_usd`, lets runs in flight finish, and exits with code 3. To test the cap: `--spend-cap 0.05`.
- **Outputs:** `runs/<model>/<persona>/<instance_id>/run<k>/` holds `result.json`, `trace.jsonl`, `patch.diff`, `system_prompt.txt`, `issue.md`, `workspace.json` and `larper.log`. The runner's own log is `runs/_logs/<config>.jsonl`.

**4. Grade** with the official harness. This writes one predictions file per model × persona × run, with `model_name_or_path` = `model__persona__run<k>`, plus `grade.json` in each run folder:
```sh
python study/run.py grade --config study/config/pilot.yaml
```

**5. Analyse:**
```sh
python study/analysis/analyze.py --runs study/runs --out study/analysis/out/pilot
```
This writes `runs.csv`, `per_task_tokens.csv`, `summary.md`, and per model: resolved-rate and token-ratio figures (PNG and PDF), McNemar, Wilcoxon, mixed-model and GEE tables, and the noise floor. The same command works on the full data.

It also writes two analyses that need no API calls (`analysis/extras.py`):
- **Equivalence (TOST):** whether each persona's resolve rate is within `--margin` (default ±0.10) of C0's, using per-task differences, with simulated power for 30, 150 and 300 tasks. **Fix the margin before the primary run.**
- **Persona leakage:** hits of each persona's vocabulary (`config/persona_lexicon.json`) in added patch lines, in text written by edit and write tools, and in reply text, with C0 as the base rate. Freeze the vocabulary before the primary run too. Matches are listed in `leakage_matches_*.csv`.

**6. Primary run** (150 tasks × 5 personas × 2 runs): set `spend_cap_usd` and the prices in `config/primary.yaml`, then follow steps 3–5 with that config. **7. Replication:** `config/replication.yaml`, after picking the Claude model and the most effective themed persona.

**Fallback to SWE-Bench Pro:** set `tasks.loader: swebench_pro` and `tasks.dataset: ScaleAI/SWE-bench_Pro`, and draw a new sample. Pro is graded by Scale's own harness, so `studylib/grading.py` needs a Pro grader first. Until then, the runner refuses Pro tasks.

## How a run works

1. The runner copies `/testbed` out of the task's SWE-bench image (the same image the grader uses) and mounts it back into a fresh container with no network.
2. It commits the image's starting tree as a hidden *baseline* commit. HEAD, the index and the agent's view are unchanged.
3. It calls `larper run --exec docker:<container>`. File tools edit the mounted copy, and `shell` and `run_tests` run inside the container.
4. The patch is the diff against the baseline. Build artifacts already in the image, Python caches, and binary files are left out, so the patch applies cleanly in the grader.
5. The run stops when the builder finishes, after `max_steps` tool calls (`step_cap`: 100 for pilot, primary and replication; 40 for `pilot_small` and `e2e`), at the wall-clock limit, or on an error.

`stop_reason` is one of these:
- `finished`: ended with a non-empty patch.
- `gave_up`: ended before the cap with an empty patch.
- `step_cap`: hit the tool-call cap (`max_steps`).
- `error`: an API or harness error, or the wall-clock limit (`stop_detail` says which). These are left out of the statistics.

## Recorded deviations and decisions

- **Testbed:** larper v1.4.0, not ambrosia. `result.json` has `larper_commit` (and `larper_dirty`) in place of `ambrosia_commit`.
- **Dataset name:** loading and grading use `SWE-bench/SWE-bench_Verified`, because SWE-bench harness 5.x needs its `image` column. It has the same 500 tasks, base commits, issues and difficulty labels as `princeton-nlp/SWE-bench_Verified`. Two tasks (`astropy__astropy-7606`, `django__django-10097`) drop a few pass-to-pass tests from grading.
- **Builder prompt:** it opens with "You are a coding agent." and the persona is one block at the end. The themes keep their "at most one short line per reply" limit.
- **Fixed prompt values:** the date (2026-12-21, in the manifest), root (`/testbed`), platform (`linux`) and shell (`bash`) are fixed, so the prompt is byte-identical across tasks. `run_start` logs its hash and offline token count.
- **Gold-patch validation and replacement:** sampled tasks whose gold patch doesn't resolve in this environment are replaced by a seeded rule (step 2a), logged under `replacements` in `sample.json`. So far: `psf__requests-1766` (its `test_mixed_case_scheme_acceptable` fetches a live HTTPS site, and the bundled 2013 CA certificates fail to verify it) was replaced by `sympy__sympy-17655`. Its 5 end-to-end runs (`config/e2e.yaml`) stay on disk but are outside every matrix.
- **SWE-bench image commit:** the images add a commit of their own on top of the task's base commit. The workspace accepts it when the base commit is underneath, and records `image_head` and `image_changed_files` (0 so far) in `workspace.json`.
- **Tool-call cap raised from 40 to 100** (2026-12-23, after `pilot_small`): at 40, 29 of 50 small-pilot runs hit the cap (5–6 per persona). Finished runs resolved 16 of 21, capped runs 6 of 29, and all 13 empty patches came from capped runs. So the cap, not the persona, drove the outcome. The 40-cap runs stay in `runs/` as pilot data only. The 100-cap configs write to `runs_cap100/`, and the runner refuses to reuse a finished run whose `run_start` cap differs from the config. To analyse them, pass `--runs study/runs_cap100`.
- **Equivalence margin fixed at ±0.10** (2026-12-24, before the primary run): a persona counts as equivalent to C0 when the 90% CI of its mean per-task resolve-rate difference lies within ±10 percentage points (TOST, Holm across the four personas). Chosen from the pilot's simulated power (about 0.93 at 150 tasks with one run per task; ±7.5 points gave about 0.66). `--margin` defaults to it. The leakage vocabulary in `config/persona_lexicon.json` was frozen at the same time.
- **Pilot runs reused in the primary run** (decided 2026-12-24): the primary config shares `runs_cap100/` with the pilot, and the two configs match in everything that affects a run (model, prices, effort, the 100-call cap, wall-clock limit, seed, task template). So the pilot's 150 runs serve as run 0 of its 30 tasks, and the primary adds 1,350 runs. Consequences: these runs have no reply text, so prose leakage is measured on the other runs only; and the equivalence margin was chosen from their spread (not their direction). `result.json` records each run's `larper_commit`.
- **Reply text in traces** (added 2026-12-24, after the pilot): each `model_call` line now carries that call's visible reply text (`text`; thinking is not logged), so leakage into the agent's prose can be measured. Pilot traces don't have it.
- **Task text:** the issue goes inside `config/task_template.md` (identical for every condition). Hints are never included.
- **Sampling settings:** temperature is the provider default (thinking is on for DeepSeek, which fixes sampling). Effort is `high`, larper's default.
- **Token counts:** input, cached input, cache writes and output are logged separately, per model call and per run.
- **Statistics:** statsmodels has no frequentist logistic GLMM, so the mixed model is fitted by variational Bayes (`BinomialBayesMixedGLM`). A task-clustered GEE serves as a frequentist check. Wilcoxon p-values are Holm-corrected within each metric, across personas.
