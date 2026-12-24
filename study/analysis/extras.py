"""Equivalence tests for resolution, and persona leakage into the agent's output.

Imported by analyze.py. Both work on data the runs already record: no extra API calls.

Equivalence (TOST): for each persona, the per-task difference in resolve rate against C0
(the mean over runs, so values lie in [-1, 1]). The persona counts as equivalent to C0 within
+-margin when the 90% CI of the mean difference lies inside +-margin (two one-sided t-tests at
alpha = 0.05). Holm correction is applied across personas.

Leakage: hits of each persona's vocabulary (config/persona_lexicon.json) in text the agent
produced, by source:
  patch    added lines of patch.diff (what the grader sees)
  edits    text written by edit_file / write_file calls, including scratch files and edits
           later undone
  replies  the agent's visible reply text, when the trace records it (model_call "text")
C0 runs give the base rate for each vocabulary, since some words occur in ordinary code.
"""

from __future__ import annotations

import json
import re
from math import sqrt
from pathlib import Path

import numpy as np
import pandas as pd
from scipy import stats
from statsmodels.stats.multitest import multipletests

BASE = "C0"
SOURCES = ["patch", "edits", "replies"]


# ---------------------------------------------------------------- equivalence

def per_task_diffs(graded: pd.DataFrame, persona: str) -> pd.Series:
    pt = graded.assign(resolved=graded["resolved"].astype(float)).groupby(["task_id", "persona"])["resolved"].mean().unstack()
    if BASE not in pt or persona not in pt:
        return pd.Series(dtype=float)
    pair = pt[[BASE, persona]].dropna()
    return pair[persona] - pair[BASE]


def tost(d: np.ndarray, margin: float) -> dict:
    """Paired TOST on per-task differences. Returns the mean, its 90% CI, both one-sided p-values and the
    smallest symmetric margin the data would support (the larger end of the 90% CI)."""
    d = np.asarray(d, dtype=float)
    n = len(d)
    mean = float(d.mean()) if n else np.nan
    if n < 2:
        return {"tasks": n, "mean_diff": mean, "ci90_low": np.nan, "ci90_high": np.nan, "p_lower": np.nan,
                "p_upper": np.nan, "p_tost": np.nan, "smallest_margin": np.nan}
    se = float(d.std(ddof=1)) / sqrt(n)
    if se == 0:  # every task agrees: the difference is exactly `mean`
        inside = abs(mean) < margin
        return {"tasks": n, "mean_diff": mean, "ci90_low": mean, "ci90_high": mean, "p_lower": 0.0 if inside else 1.0,
                "p_upper": 0.0 if inside else 1.0, "p_tost": 0.0 if inside else 1.0, "smallest_margin": abs(mean)}
    t95 = stats.t.ppf(0.95, n - 1)
    lo, hi = mean - t95 * se, mean + t95 * se
    p_lower = float(stats.t.sf((mean + margin) / se, n - 1))   # H0: diff <= -margin
    p_upper = float(stats.t.cdf((mean - margin) / se, n - 1))  # H0: diff >= +margin
    return {"tasks": n, "mean_diff": mean, "ci90_low": lo, "ci90_high": hi, "p_lower": p_lower, "p_upper": p_upper,
            "p_tost": max(p_lower, p_upper), "smallest_margin": max(abs(lo), abs(hi))}


def equivalence_tests(graded: pd.DataFrame, personas: list[str], margin: float) -> pd.DataFrame:
    rows = []
    for p in personas:
        d = per_task_diffs(graded, p)
        rows.append({"persona": p, "margin": margin, **tost(d.to_numpy(), margin)})
    out = pd.DataFrame(rows)
    if len(out) and out["p_tost"].notna().any():
        ok = out["p_tost"].notna()
        out.loc[ok, "p_tost_holm"] = multipletests(out.loc[ok, "p_tost"], method="holm")[1]
        out["equivalent"] = out["p_tost_holm"] < 0.05
    return out


def equivalence_power(graded: pd.DataFrame, personas: list[str], margins: list[float], task_counts: list[int],
                      n_comparisons: int = 4, reps: int = 4000, seed: int = 0) -> pd.DataFrame:
    """Simulated chance of showing equivalence when the true difference is zero, for a future study with
    `n_tasks` tasks. Per-task differences are resampled from the observed ones (all personas pooled, centred
    on zero). With one run per task in the source data this is conservative for a two-run study, where
    averaging two runs shrinks each task's difference."""
    pooled = np.concatenate([per_task_diffs(graded, p).to_numpy() for p in personas]) if personas else np.array([])
    if len(pooled) < 2:
        return pd.DataFrame()
    pooled = pooled - pooled.mean()
    rng = np.random.default_rng(seed)
    rows = []
    for n in task_counts:
        sims = rng.choice(pooled, size=(reps, n), replace=True)
        mean = sims.mean(axis=1)
        se = sims.std(axis=1, ddof=1) / sqrt(n)
        for alpha, label in [(0.05, "per comparison"), (0.05 / n_comparisons, f"Bonferroni x{n_comparisons}")]:
            tcrit = stats.t.ppf(1 - alpha, n - 1)
            for m in margins:
                ok = (mean - tcrit * se > -m) & (mean + tcrit * se < m)
                rows.append({"tasks": n, "margin": m, "alpha": label, "power": float(ok.mean())})
    return pd.DataFrame(rows)


# ---------------------------------------------------------------- leakage

def load_lexicon(path: Path) -> dict[str, list[re.Pattern]]:
    raw = json.loads(path.read_text(encoding="utf-8"))
    return {p: [re.compile(rf"(?<![\w-])(?:{t})(?![\w-])", re.IGNORECASE) for t in terms]
            for p, terms in raw.items() if not p.startswith("_")}


def added_patch_text(patch: Path) -> str:
    if not patch.exists():
        return ""
    lines = patch.read_text(encoding="utf-8", errors="replace").splitlines()
    return "\n".join(l[1:] for l in lines if l.startswith("+") and not l.startswith("+++"))


def trace_texts(trace: Path) -> tuple[str, str | None]:
    """(text written by edit/write tools, reply text or None if the trace doesn't record replies)."""
    edits, replies, has_replies = [], [], False
    if trace.exists():
        for line in trace.read_text(encoding="utf-8").splitlines():
            rec = json.loads(line)
            if rec.get("type") == "tool_call":
                a = rec.get("args") or {}
                if rec.get("tool") == "write_file":
                    edits.append(str(a.get("content", "")))
                elif rec.get("tool") == "edit_file":
                    old = set(str(a.get("old_string", "")).splitlines())
                    edits.extend(l for l in str(a.get("new_string", "")).splitlines() if l not in old)
            elif rec.get("type") == "model_call" and "text" in rec:
                has_replies = True
                replies.append(str(rec.get("text") or ""))
    return "\n".join(edits), ("\n".join(replies) if has_replies else None)


def hits(text: str, patterns: list[re.Pattern]) -> list[str]:
    return [m.group(0) for p in patterns for m in p.finditer(text)]


def leakage(d: pd.DataFrame, runs_dir: Path, lexicon: dict[str, list[re.Pattern]]) -> tuple[pd.DataFrame, pd.DataFrame]:
    """Per run and source: hit counts for every vocabulary. Returns (per-run rows, matched snippets)."""
    rows, snippets = [], []
    for _, r in d.iterrows():
        run = runs_dir / r["run_dir"]
        edits, replies = trace_texts(run / "trace.jsonl")
        texts = {"patch": added_patch_text(run / "patch.diff"), "edits": edits, "replies": replies}
        for source, text in texts.items():
            if text is None:
                continue
            row = {"persona": r["persona"], "task_id": r["task_id"], "run_index": r["run_index"], "source": source,
                   "chars": len(text)}
            for vocab, pats in lexicon.items():
                found = hits(text, pats)
                row[f"hits_{vocab}"] = len(found)
                for f in found:
                    snippets.append({"persona": r["persona"], "task_id": r["task_id"], "run_index": r["run_index"],
                                     "source": source, "vocab": vocab, "match": f})
            rows.append(row)
    return pd.DataFrame(rows), pd.DataFrame(snippets)


def leakage_summary(per_run: pd.DataFrame, personas: list[str]) -> pd.DataFrame:
    """For each source and vocabulary: share of runs with any hit, per persona, and a Fisher exact test of the
    vocabulary's own persona against C0."""
    if per_run.empty:
        return pd.DataFrame()
    vocabs = [c[len("hits_"):] for c in per_run.columns if c.startswith("hits_")]
    rows = []
    for source in [s for s in SOURCES if s in set(per_run["source"])]:
        ps = per_run[per_run["source"] == source]
        for v in vocabs:
            row = {"source": source, "vocab": v}
            for p in personas:
                g = ps[ps["persona"] == p]
                row[f"{p}_runs_hit"] = int((g[f"hits_{v}"] > 0).sum())
                row[f"{p}_runs"] = len(g)
                row[f"{p}_hits"] = int(g[f"hits_{v}"].sum())
            if v in personas and v != BASE:
                a, n1 = row[f"{v}_runs_hit"], row[f"{v}_runs"]
                b, n0 = row[f"{BASE}_runs_hit"], row[f"{BASE}_runs"]
                row["p_vs_c0"] = stats.fisher_exact([[a, n1 - a], [b, n0 - b]], alternative="greater")[1] if n1 and n0 else np.nan
            rows.append(row)
    return pd.DataFrame(rows)
