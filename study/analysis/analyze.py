"""Analysis for the persona study: tables, statistics, figures and summary.md from the run folders.

    study/.venv/Scripts/python study/analysis/analyze.py --runs study/runs --out study/analysis/out/pilot

Works unchanged on the pilot (one run per task) and the full data (two runs). Runs
that ended in a harness or API error, or that the SWE-bench harness flags as an
infrastructure failure, are left out of the statistics and counted in the summary.
"""

from __future__ import annotations

import argparse
import json
import math
import warnings
from pathlib import Path

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt  # noqa: E402
import numpy as np  # noqa: E402
import pandas as pd  # noqa: E402
import statsmodels.formula.api as smf  # noqa: E402
from scipy import stats  # noqa: E402
from statsmodels.genmod.bayes_mixed_glm import BinomialBayesMixedGLM  # noqa: E402
from statsmodels.stats.contingency_tables import mcnemar  # noqa: E402
from statsmodels.stats.multitest import multipletests  # noqa: E402
from statsmodels.stats.proportion import proportion_confint  # noqa: E402

import extras  # noqa: E402

STUDY = Path(__file__).resolve().parents[1]
BASE = "C0"
BEHAVIOUR = ["ran_tests_after_last_edit", "files_read_before_first_edit", "early_give_up", "patch_lines", "tool_calls", "wall_clock_s"]
TOKEN_METRICS = ["total_tokens", "output_tokens"]
DIFFICULTY_ORDER = ["<15 min fix", "15 min - 1 hour", "1-4 hours"]
# Odds ratios for difficulty read as "this band vs the easiest".
DIFF = 'C(difficulty, Treatment("<15 min fix"))'


# ---------------------------------------------------------------- loading

def trace_metrics(path: Path) -> dict:
    """Behaviour metrics from one trace.jsonl."""
    tools = []
    if path.exists():
        for line in path.read_text(encoding="utf-8").splitlines():
            rec = json.loads(line)
            if rec.get("type") == "tool_call":
                tools.append(rec)
    cats = [t.get("category") for t in tools]
    edits = [i for i, c in enumerate(cats) if c == "edit"]
    tests = [i for i, c in enumerate(cats) if c == "test-run"]
    first_edit = edits[0] if edits else len(tools)
    read_paths = {str((t.get("args") or {}).get("path")) for t in tools[:first_edit] if t.get("category") == "read"}
    out = {
        "ran_tests_any": bool(tests),
        # "Ran tests before finishing": a test run after the last edit, i.e. the change was checked.
        "ran_tests_after_last_edit": bool(edits) and bool(tests) and tests[-1] > edits[-1],
        "files_read_before_first_edit": len(read_paths),
        "made_edit": bool(edits),
    }
    for c in ["read", "edit", "search", "shell", "test-run", "other"]:
        out[f"n_{c.replace('-', '_')}"] = cats.count(c)
    return out


def patch_size(path: Path) -> int:
    if not path.exists():
        return 0
    return sum(1 for l in path.read_text(encoding="utf-8").splitlines()
               if (l.startswith("+") or l.startswith("-")) and not l.startswith(("+++ ", "--- ")))


def load_runs(runs_dir: Path, sample: dict, manifest: dict) -> pd.DataFrame:
    difficulty = {r["instance_id"]: r["difficulty"] for r in sample["primary"]}
    sys_tokens = {c: e.get("system_prompt_tokens") for c, e in manifest["conditions"].items()}
    rows = []
    for res in sorted(runs_dir.glob("*/*/*/run*/result.json")):
        d = res.parent
        r = json.loads(res.read_text(encoding="utf-8"))
        grade = json.loads((d / "grade.json").read_text(encoding="utf-8")) if (d / "grade.json").exists() else {}
        tok = r.get("tokens") or {}
        row = {k: v for k, v in r.items() if k != "tokens"}
        row.update({
            "task_id": r["instance_id"],
            "difficulty": difficulty.get(r["instance_id"], ""),
            "input_tokens": tok.get("input", 0),
            "cached_input_tokens": tok.get("cached_input", 0),
            "cache_write_tokens": tok.get("cache_write", 0),
            "output_tokens": tok.get("output", 0),
            "resolved": grade.get("resolved"),
            "grade_status": grade.get("status"),
            "infra_failure": bool(grade.get("infra_failure", False)),
            "patch_lines": patch_size(d / "patch.diff"),
            "tool_calls": r.get("steps", 0),
            "run_dir": str(d.relative_to(runs_dir)),
        })
        row.update(trace_metrics(d / "trace.jsonl"))
        row["total_tokens"] = row["input_tokens"] + row["cached_input_tokens"] + row["cache_write_tokens"] + row["output_tokens"]
        row["early_give_up"] = r.get("stop_reason") not in ("step_cap", "error") and row["patch_lines"] == 0
        sp, s0 = sys_tokens.get(r["persona"]), sys_tokens.get(BASE)
        row["system_prompt_tokens"] = sp
        row["overhead_tokens"] = (sp - s0) * r.get("model_calls", 0) if sp is not None and s0 is not None else np.nan
        row["behaviour_tokens"] = row["total_tokens"] - row["overhead_tokens"]
        rows.append(row)
    if not rows:
        raise SystemExit(f"No runs with result.json under {runs_dir}")
    df = pd.DataFrame(rows)
    df["excluded"] = (df["stop_reason"] == "error") | df["infra_failure"]
    return df


# ---------------------------------------------------------------- tables

def per_task_tokens(df: pd.DataFrame) -> pd.DataFrame:
    cols = ["input_tokens", "cached_input_tokens", "cache_write_tokens", "output_tokens", "total_tokens", "cost_usd",
            "resolved", "overhead_tokens", "behaviour_tokens", "model_calls"]
    d = df[~df["excluded"]].copy()
    d["resolved"] = d["resolved"].astype(float)
    g = d.groupby(["model", "task_id", "difficulty", "persona"], as_index=False)[cols].mean(numeric_only=True)
    base = g[g["persona"] == BASE][["model", "task_id", "total_tokens"]].rename(columns={"total_tokens": "c0_total"})
    g = g.merge(base, on=["model", "task_id"], how="left")
    g["ratio_vs_c0"] = g["total_tokens"] / g["c0_total"]
    order = ["model", "task_id", "difficulty", "persona", "input_tokens", "cached_input_tokens", "output_tokens", "total_tokens",
             "cost_usd", "ratio_vs_c0", "resolved", "cache_write_tokens", "overhead_tokens", "behaviour_tokens", "model_calls"]
    return g[order].sort_values(["model", "task_id", "persona"])


# ---------------------------------------------------------------- statistics

def wilson(k: int, n: int) -> tuple[float, float]:
    return proportion_confint(k, n, method="wilson") if n else (np.nan, np.nan)


def mixed_logit(d: pd.DataFrame, interaction: bool) -> pd.DataFrame:
    """resolved ~ persona + difficulty + (1|task), fitted by variational Bayes (statsmodels has no frequentist
    logistic GLMM). Coefficients are posterior means with +-1.96 posterior SD intervals."""
    d = d.copy()
    d["y"] = d["resolved"].astype(int)
    rhs = f'C(persona, Treatment("C0")) * {DIFF}' if interaction else f'C(persona, Treatment("C0")) + {DIFF}'
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        m = BinomialBayesMixedGLM.from_formula(f"y ~ {rhs}", {"task": "0 + C(task_id)"}, d).fit_vb()
    names = m.model.exog_names
    out = pd.DataFrame({"term": names, "estimate": m.fe_mean, "sd": m.fe_sd})
    out["ci_low"], out["ci_high"] = out["estimate"] - 1.96 * out["sd"], out["estimate"] + 1.96 * out["sd"]
    out["odds_ratio"] = np.exp(out["estimate"])
    out["task_sd"] = float(np.exp(m.vcp_mean[0]))
    return out


def gee_logit(d: pd.DataFrame) -> pd.DataFrame:
    """Frequentist check: population-averaged logistic regression with task-clustered (exchangeable) errors."""
    import statsmodels.api as sm

    d = d.copy()
    d["y"] = d["resolved"].astype(int)
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        m = smf.gee(f'y ~ C(persona, Treatment("C0")) + {DIFF}', groups="task_id", data=d,
                    family=sm.families.Binomial(), cov_struct=sm.cov_struct.Exchangeable()).fit()
    ci = m.conf_int()
    return pd.DataFrame({"term": m.params.index, "estimate": m.params.values, "ci_low": ci[0].values, "ci_high": ci[1].values,
                         "p": m.pvalues.values, "odds_ratio": np.exp(m.params.values)})


def mcnemar_tests(d: pd.DataFrame, personas: list[str]) -> pd.DataFrame:
    """Each persona vs C0, paired on task and run index."""
    rows = []
    base = d[d["persona"] == BASE].set_index(["task_id", "run_index"])["resolved"]
    for p in personas:
        other = d[d["persona"] == p].set_index(["task_id", "run_index"])["resolved"]
        pair = pd.concat([base.rename("c0"), other.rename("p")], axis=1, join="inner").dropna().astype(bool)
        b = int((pair["c0"] & ~pair["p"]).sum())  # C0 resolved, persona not
        c = int((~pair["c0"] & pair["p"]).sum())  # persona resolved, C0 not
        table = [[int((pair["c0"] & pair["p"]).sum()), b], [c, int((~pair["c0"] & ~pair["p"]).sum())]]
        exact = b + c < 25
        pval = mcnemar(table, exact=exact, correction=True).pvalue if b + c else 1.0
        rows.append({"persona": p, "pairs": len(pair), "c0_only": b, "persona_only": c, "test": "exact" if exact else "chi2", "p": pval})
    out = pd.DataFrame(rows)
    if len(out):
        out["p_holm"] = multipletests(out["p"], method="holm")[1]
    return out


def bootstrap_median_ci(x: np.ndarray, reps: int = 10_000, seed: int = 0) -> tuple[float, float]:
    x = x[~np.isnan(x)]
    if len(x) < 2:
        return (np.nan, np.nan)
    rng = np.random.default_rng(seed)
    meds = np.median(rng.choice(x, size=(reps, len(x)), replace=True), axis=1)
    return tuple(np.percentile(meds, [2.5, 97.5]))


def wilcoxon_tests(d: pd.DataFrame, personas: list[str], tasks: pd.DataFrame) -> pd.DataFrame:
    """Per-task means, each persona vs C0. Holm correction within each metric (across personas)."""
    metrics = TOKEN_METRICS + BEHAVIOUR
    pt = d.copy()
    for m in ["ran_tests_after_last_edit", "early_give_up"]:
        pt[m] = pt[m].astype(float)
    pt = pt.groupby(["task_id", "persona"])[metrics].mean().reset_index()
    rows = []
    for metric in metrics:
        wide = pt.pivot(index="task_id", columns="persona", values=metric)
        for p in personas:
            if p not in wide or BASE not in wide:
                continue
            pair = wide[[BASE, p]].dropna()
            diff = pair[p] - pair[BASE]
            if len(pair) == 0:
                continue
            if (diff == 0).all():
                stat, pval = 0.0, 1.0
            else:
                stat, pval = stats.wilcoxon(pair[p], pair[BASE], zero_method="wilcox")
            row = {"metric": metric, "persona": p, "tasks": len(pair), "mean_c0": pair[BASE].mean(), "mean_persona": pair[p].mean(),
                   "median_c0": pair[BASE].median(), "median_persona": pair[p].median(),
                   "median_diff": diff.median(), "statistic": stat, "p": pval}
            if metric == "total_tokens":
                r = tasks[(tasks["persona"] == p)]["ratio_vs_c0"].to_numpy(dtype=float)
                row["median_ratio"] = float(np.nanmedian(r)) if len(r) else np.nan
                row["ratio_ci_low"], row["ratio_ci_high"] = bootstrap_median_ci(r)
            rows.append(row)
    out = pd.DataFrame(rows)
    if len(out):
        out["p_holm"] = out.groupby("metric")["p"].transform(lambda s: multipletests(s, method="holm")[1])
    return out


def noise_floor(d: pd.DataFrame) -> dict:
    """How often C0 disagrees with itself across its two runs: the floor any persona effect must clear."""
    c0 = d[d["persona"] == BASE]
    wide = c0.pivot_table(index="task_id", columns="run_index", values="resolved", aggfunc="first")
    tok = c0.pivot_table(index="task_id", columns="run_index", values="total_tokens", aggfunc="first")
    if 0 not in wide or 1 not in wide:
        return {"available": False, "note": "needs two C0 runs per task (run index 0 and 1)"}
    pair = wide[[0, 1]].dropna().astype(bool)
    tp = tok[[0, 1]].dropna()
    return {"available": True, "tasks": len(pair), "resolved_disagreement_rate": float((pair[0] != pair[1]).mean()),
            "median_abs_log2_token_ratio": float(np.median(np.abs(np.log2(tp[1] / tp[0])))) if len(tp) else np.nan}


# ---------------------------------------------------------------- figures

def fig_resolved(summary: pd.DataFrame, out: Path, model: str) -> None:
    fig, ax = plt.subplots(figsize=(5.5, 3.6))
    x = np.arange(len(summary))
    y = summary["resolved_rate"].to_numpy()
    err = np.vstack([y - summary["ci_low"].to_numpy(), summary["ci_high"].to_numpy() - y])
    ax.errorbar(x, y, yerr=err, fmt="o", color="#2a6f97", ecolor="#7aa6c2", capsize=4, markersize=6)
    ax.set_xticks(x, summary["persona"])
    ax.set_ylim(0, 1)
    ax.set_ylabel("Resolved rate (95% Wilson CI)")
    ax.set_title(f"Resolved rate by persona: {model}", fontsize=10)
    ax.grid(axis="y", alpha=0.3)
    fig.tight_layout()
    for ext in ("png", "pdf"):
        fig.savefig(out / f"resolved_rate_{model}.{ext}", dpi=200)
    plt.close(fig)


def fig_ratio(tasks: pd.DataFrame, personas: list[str], out: Path, model: str) -> None:
    fig, ax = plt.subplots(figsize=(5.5, 3.8))
    rng = np.random.default_rng(0)
    for i, p in enumerate(personas):
        r = tasks[tasks["persona"] == p]["ratio_vs_c0"].dropna().to_numpy()
        ax.scatter(i + rng.uniform(-0.15, 0.15, len(r)), r, s=12, alpha=0.6, color="#2a6f97", linewidths=0)
        if len(r):
            ax.hlines(np.median(r), i - 0.25, i + 0.25, color="#c1121f", lw=2)
    ax.axhline(1.0, color="0.3", lw=1, ls="--")
    ax.set_yscale("log")
    ax.set_xticks(range(len(personas)), personas)
    ax.set_ylabel("Total tokens / C0 total tokens (per task)")
    ax.set_title(f"Per-task token ratio vs C0 (red: median): {model}", fontsize=10)
    ax.grid(axis="y", alpha=0.3, which="both")
    fig.tight_layout()
    for ext in ("png", "pdf"):
        fig.savefig(out / f"token_ratio_{model}.{ext}", dpi=200)
    plt.close(fig)


# ---------------------------------------------------------------- summary

def md_table(df: pd.DataFrame, floatfmt: str = "{:.3g}") -> str:
    def fmt(v):
        if isinstance(v, (float, np.floating)):
            return "" if math.isnan(v) else floatfmt.format(v)
        return str(v)
    head = "| " + " | ".join(df.columns) + " |\n|" + "---|" * len(df.columns) + "\n"
    return head + "".join("| " + " | ".join(fmt(v) for v in row) + " |\n" for row in df.itertuples(index=False))


def analyse_model(df: pd.DataFrame, model: str, out: Path, manifest: dict, runs_dir: Path | None = None,
                  margin: float = 0.10, lexicon: dict | None = None) -> str:
    d_all = df[df["model"] == model]
    d = d_all[~d_all["excluded"]]
    graded = d[d["resolved"].notna()].copy()
    personas = [p for p in manifest["conditions"] if p in set(d["persona"])]
    others = [p for p in personas if p != BASE]
    tasks = per_task_tokens(d_all)
    tasks = tasks[tasks["model"] == model]
    sec = [f"## {model}\n"]
    versions = sorted(set(d_all["model_version"].dropna()))
    sec.append(f"Model version(s) reported by the API: {', '.join(versions) or 'n/a'}. Runs: {len(d_all)}, "
               f"excluded (error or infrastructure failure): {int(d_all['excluded'].sum())}, graded: {len(graded)}.\n")

    rows = []
    for p in personas:
        g = graded[graded["persona"] == p]
        k, n = int(g["resolved"].sum()), len(g)
        lo, hi = wilson(k, n)
        dp = d[d["persona"] == p]
        rows.append({"persona": p, "runs": len(dp), "graded": n, "resolved": k, "resolved_rate": k / n if n else np.nan,
                     "ci_low": lo, "ci_high": hi, "mean_cost_usd": dp["cost_usd"].mean(), "median_total_tokens": dp["total_tokens"].median(),
                     "median_output_tokens": dp["output_tokens"].median(), "stop_finished": int((dp["stop_reason"] == "finished").sum()),
                     "stop_gave_up": int((dp["stop_reason"] == "gave_up").sum()), "stop_step_cap": int((dp["stop_reason"] == "step_cap").sum())})
    summ = pd.DataFrame(rows)
    summ.to_csv(out / f"persona_summary_{model}.csv", index=False)
    if len(graded):
        fig_resolved(summ.dropna(subset=["resolved_rate"]), out, model)
    fig_ratio(tasks, others, out, model)

    mc = mcnemar_tests(graded, others) if len(graded) else pd.DataFrame()
    wx = wilcoxon_tests(d, others, tasks)
    mc.to_csv(out / f"mcnemar_{model}.csv", index=False)
    wx.to_csv(out / f"wilcoxon_{model}.csv", index=False)
    nf = noise_floor(graded if len(graded) else d)
    (out / f"noise_floor_{model}.json").write_text(json.dumps(nf, indent=2) + "\n")

    glmm_txt = []
    for interaction in (False, True):
        label = "persona x difficulty" if interaction else "main effects"
        try:
            g = mixed_logit(graded, interaction)
            g.to_csv(out / f"glmm_{'interaction' if interaction else 'main'}_{model}.csv", index=False)
            if not interaction:
                glmm_txt.append(md_table(g[g["term"].str.contains("persona")][["term", "odds_ratio", "estimate", "ci_low", "ci_high"]]))
        except Exception as err:  # small pilots can make the model unidentifiable
            glmm_txt.append(f"Mixed model ({label}) not fitted: {err}\n")
    try:
        gee = gee_logit(graded)
        gee.to_csv(out / f"gee_{model}.csv", index=False)
    except Exception as err:
        glmm_txt.append(f"GEE check not fitted: {err}\n")

    sec.append("### Resolved rate and cost\n")
    sec.append(md_table(summ[["persona", "graded", "resolved", "resolved_rate", "ci_low", "ci_high", "mean_cost_usd",
                              "median_total_tokens", "median_output_tokens", "stop_finished", "stop_gave_up", "stop_step_cap"]]))
    sec.append("\nWilson intervals treat runs as independent; the mixed model below accounts for tasks.\n")
    sec.append("\n### McNemar, each persona vs C0 (paired by task and run, Holm-corrected)\n")
    sec.append(md_table(mc) if len(mc) else "No graded runs yet.\n")
    sec.append("\n### Mixed-effects logistic regression: resolved ~ persona + difficulty + (1|task)\n")
    sec.append("Variational Bayes (statsmodels BinomialBayesMixedGLM); odds ratios vs C0 with +-1.96 posterior SD intervals on the log-odds. "
               "A population-averaged GEE fit is in gee_*.csv as a check; the interaction model is in glmm_interaction_*.csv.\n\n")
    sec.extend(glmm_txt)
    tok = wx[wx["metric"] == "total_tokens"]
    sec.append("\n### Tokens vs C0 (Wilcoxon signed-rank on per-task means, Holm within metric; bootstrap 95% CI on the median ratio)\n")
    if len(tok):
        sec.append(md_table(tok[["persona", "tasks", "median_c0", "median_persona", "median_ratio", "ratio_ci_low", "ratio_ci_high", "p", "p_holm"]]))
    oh = tasks[tasks["persona"] != BASE].groupby("persona")[["overhead_tokens", "behaviour_tokens", "total_tokens"]].median().reset_index()
    sec.append("\nMedian per-task split of total tokens into prompt overhead ((persona prompt - C0 prompt) x model calls) and the rest:\n\n")
    sec.append(md_table(oh))
    sec.append("\n### Behaviour vs C0 (Wilcoxon on per-task means, Holm within metric)\n")
    beh = wx[wx["metric"] != "total_tokens"]
    sec.append("Yes/no metrics (ran tests after the last edit, early give-up) are per-task rates, so compare their means.\n\n")
    sec.append(md_table(beh[["metric", "persona", "tasks", "mean_c0", "mean_persona", "median_c0", "median_persona", "median_diff", "p", "p_holm"]]) if len(beh) else "n/a\n")
    sec.append("\n### Noise floor (C0 run 0 vs run 1)\n")
    sec.append((f"Resolved disagreement rate: {nf['resolved_disagreement_rate']:.3f} over {nf['tasks']} tasks; "
                f"median |log2 token ratio|: {nf['median_abs_log2_token_ratio']:.3f}.\n") if nf.get("available") else f"Not available: {nf['note']}.\n")
    sec.extend(equivalence_section(graded, others, margin, out, model))
    if runs_dir is not None and lexicon:
        sec.extend(leakage_section(d, personas, runs_dir, lexicon, out, model))
    return "\n".join(sec)


def equivalence_section(graded: pd.DataFrame, others: list[str], margin: float, out: Path, model: str) -> list[str]:
    sec = [f"\n### Equivalence to C0 (TOST on per-task resolve-rate differences, margin +-{margin:.3f}, Holm across personas)\n"]
    if not len(graded):
        return sec + ["No graded runs yet.\n"]
    eq = extras.equivalence_tests(graded, others, margin)
    eq.to_csv(out / f"equivalence_{model}.csv", index=False)
    sec.append("A persona is equivalent to C0 when the 90% CI of its mean per-task difference lies inside +-margin. "
               "smallest_margin is the narrowest symmetric margin these data would support.\n\n")
    sec.append(md_table(eq[["persona", "tasks", "mean_diff", "ci90_low", "ci90_high", "p_tost", "p_tost_holm", "equivalent", "smallest_margin"]]))
    pw = extras.equivalence_power(graded, others, [0.05, 0.075, 0.10, 0.15], [30, 150, 300])
    if len(pw):
        pw.to_csv(out / f"equivalence_power_{model}.csv", index=False)
        wide = pw.pivot_table(index=["tasks", "alpha"], columns="margin", values="power").reset_index()
        wide.columns = [c if isinstance(c, str) else f"margin {c:g}" for c in wide.columns]
        sec.append("\nSimulated power to show equivalence when the true difference is zero, resampling these per-task "
                   "differences (one run per task, so conservative for two runs):\n\n")
        sec.append(md_table(wide))
    return sec


def leakage_section(d: pd.DataFrame, personas: list[str], runs_dir: Path, lexicon: dict, out: Path, model: str) -> list[str]:
    per_run, snippets = extras.leakage(d, runs_dir, lexicon)
    per_run.to_csv(out / f"leakage_runs_{model}.csv", index=False)
    snippets.to_csv(out / f"leakage_matches_{model}.csv", index=False)
    summ = extras.leakage_summary(per_run, personas)
    summ.to_csv(out / f"leakage_{model}.csv", index=False)
    sec = ["\n### Persona leakage (vocabulary from config/persona_lexicon.json)\n",
           "Runs with at least one hit, out of runs, per condition. p: Fisher exact, one-sided, the vocabulary's own persona vs C0. "
           "Sources: patch = added patch lines; edits = text written by edit/write tools; replies = reply text (only when the trace records it).\n\n"]
    if summ.empty:
        return sec + ["n/a\n"]
    cols = ["source", "vocab"] + [f"{p}" for p in personas] + (["p_vs_c0"] if "p_vs_c0" in summ else [])
    show = summ.copy()
    for p in personas:
        show[p] = show[f"{p}_runs_hit"].astype(str) + "/" + show[f"{p}_runs"].astype(str)
    sec.append(md_table(show[cols]))
    if "replies" not in set(per_run["source"]):
        sec.append("\nReply text is not in these traces, so leakage into the agent's prose isn't measured here.\n")
    if len(snippets):
        top = snippets.groupby(["vocab", "persona", "match"]).size().reset_index(name="n").sort_values("n", ascending=False).head(15)
        sec.append("\nMost frequent matches:\n\n" + md_table(top))
    return sec


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--runs", type=Path, default=STUDY / "runs")
    ap.add_argument("--sample", type=Path, default=STUDY / "config" / "sample.json")
    ap.add_argument("--manifest", type=Path, default=STUDY / "personas" / "manifest.json")
    ap.add_argument("--out", type=Path, default=STUDY / "analysis" / "out")
    ap.add_argument("--margin", type=float, default=0.10, help="equivalence margin on the resolve-rate difference")
    ap.add_argument("--lexicon", type=Path, default=STUDY / "config" / "persona_lexicon.json")
    ap.add_argument("--subset", default="primary", choices=["primary", "pilot", "pilot_small"],
                    help="analyse only the tasks currently in this part of sample.json")
    a = ap.parse_args()
    a.out.mkdir(parents=True, exist_ok=True)
    sample = json.loads(a.sample.read_text(encoding="utf-8"))
    manifest = json.loads(a.manifest.read_text(encoding="utf-8"))

    df = load_runs(a.runs, sample, manifest)
    # Only the tasks now in the sample: runs on tasks replaced after gold validation stay on disk but don't count.
    keep = {r["instance_id"] for r in sample["primary"]} if a.subset == "primary" else set(sample[a.subset])
    dropped = df[~df["task_id"].isin(keep)]
    df = df[df["task_id"].isin(keep)].reset_index(drop=True)
    if df.empty:
        raise SystemExit(f"No runs on the {a.subset} tasks under {a.runs}")
    df.drop(columns=["run_dir"]).to_csv(a.out / "runs.csv", index=False)
    per_task_tokens(df).to_csv(a.out / "per_task_tokens.csv", index=False)

    parts = ["# Persona study: results summary\n",
             f"Generated from {a.runs} ({len(df)} runs). Persona prompt tokens ({manifest.get('tokenizer')}): "
             + ", ".join(f"{c}={e.get('tokens')}" for c, e in manifest["conditions"].items()) + ".\n"]
    parts.append(f"Tasks: the {a.subset} subset of sample.json ({df['task_id'].nunique()} with runs)."
                 + (f" Left out: {len(dropped)} run(s) on {dropped['task_id'].nunique()} task(s) outside it "
                    f"({', '.join(sorted(dropped['task_id'].unique()))})." if len(dropped) else "") + "\n")
    ungraded = int(df["resolved"].isna().sum())
    if ungraded:
        parts.append(f"**{ungraded} run(s) not graded yet** (run `python study/run.py grade`); they are left out of resolved-rate statistics.\n")
    for model in sorted(df["model"].unique()):
        lexicon = extras.load_lexicon(a.lexicon) if a.lexicon.exists() else None
        parts.append(analyse_model(df, model, a.out, manifest, a.runs, a.margin, lexicon))
    (a.out / "summary.md").write_text("\n".join(parts), encoding="utf-8", newline="\n")
    print(f"wrote {a.out}")


if __name__ == "__main__":
    main()
