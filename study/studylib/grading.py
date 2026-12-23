"""Predictions files and grading through the official SWE-bench harness only.

The harness keys predictions by instance_id, so one predictions file (and one harness
run) holds one model x persona x run index. Its summary report decides `resolved`.
"""

from __future__ import annotations

import json
import re
import subprocess
import sys
from pathlib import Path


def model_name(model: str, persona: str, run_index: int) -> str:
    """`model_name_or_path` for the harness: model__persona__run<k>."""
    return f"{model}__{persona}__run{run_index}"


def safe(s: str) -> str:
    return re.sub(r"[^a-zA-Z0-9_.-]+", "-", s)


def write_predictions(path: Path, name: str, patches: dict[str, str]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="\n") as f:
        for iid, patch in sorted(patches.items()):
            f.write(json.dumps({"instance_id": iid, "model_name_or_path": name, "model_patch": patch}) + "\n")


def run_harness(predictions: Path | str, run_id: str, dataset: str, cwd: Path, max_workers: int, timeout: int,
                instance_ids: list[str], modal: bool = False) -> subprocess.CompletedProcess:
    """The official harness, as the handoff specifies it. Logs go to <cwd>/logs/run_evaluation/<run_id>/."""
    cmd = [sys.executable, "-m", "swebench.harness.run_evaluation",
           "--dataset_name", dataset,
           "--predictions_path", predictions if predictions == "gold" else str(Path(predictions).resolve()),
           "--max_workers", str(max_workers), "--run_id", run_id, "--timeout", str(timeout),
           "--report_dir", str(cwd.resolve()), "--instance_ids", *instance_ids]
    if modal:
        cmd += ["--modal", "true"]
    cwd.mkdir(parents=True, exist_ok=True)
    return subprocess.run(cmd, cwd=cwd, capture_output=True, text=True)


def report_path(cwd: Path, name: str, run_id: str) -> Path:
    return cwd / f"{name.replace('/', '__')}.{run_id}.json"


def parse_report(path: Path) -> dict[str, dict]:
    """instance_id -> {resolved, status}, from the harness's summary report."""
    rep = json.loads(path.read_text(encoding="utf-8"))
    out: dict[str, dict] = {}
    for status, key in [("resolved", "resolved_ids"), ("unresolved", "unresolved_ids"),
                        ("empty_patch", "empty_patch_ids"), ("error", "error_ids"), ("incomplete", "incomplete_ids")]:
        for iid in rep.get(key, []):
            out.setdefault(iid, {"resolved": status == "resolved", "status": status})
    # The harness's own infrastructure-failure flag: these are not the agent's fault.
    for iid in rep.get("infra_failure_ids", []):
        if iid in out:
            out[iid]["infra_failure"] = True
    return out


def instance_tests(cwd: Path, run_id: str, name: str, iid: str) -> dict:
    """Per-test outcome for one instance, from the harness's instance log: the failing tests by group."""
    path = cwd / "logs" / "run_evaluation" / run_id / name.replace("/", "__") / iid / "report.json"
    if not path.exists():
        return {}
    rep = json.loads(path.read_text(encoding="utf-8")).get(iid, {})
    tests = rep.get("tests_status", {})
    return {"patch_applied": rep.get("patch_successfully_applied"),
            "failing": {k: v.get("failure", []) for k, v in tests.items() if v.get("failure")}}


GRADERS = {"swebench"}


def check_grader(grader: str) -> None:
    if grader == "swebench_pro":
        raise NotImplementedError(
            "SWE-Bench Pro is graded by Scale's own harness (github.com/scaleapi/SWE-bench_Pro-os), "
            "not swebench.harness. Add a grader here before switching the config to swebench_pro.")
    if grader not in GRADERS:
        raise ValueError(f"unknown grader {grader!r}")
