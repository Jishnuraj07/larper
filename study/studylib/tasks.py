"""Task loaders and the stratified sample.

A loader turns a benchmark into a list of Task records. The runner, the workspace
and the analysis only see Task, so switching benchmarks is a config change
(`tasks.loader`). Grading is benchmark-specific and lives in grading.py.
"""

from __future__ import annotations

import json
import random
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Callable

# Difficulty bands of SWE-bench Verified, easiest first. ">4 hours" has only 3 tasks and is left out.
VERIFIED_BANDS = ["<15 min fix", "15 min - 1 hour", "1-4 hours"]


@dataclass
class Task:
    instance_id: str
    repo: str
    base_commit: str
    problem_statement: str
    difficulty: str
    #: Docker image with the repo and its environment installed.
    image: str
    #: Where the repo lives inside the image.
    workdir: str
    #: Which grader in grading.py scores this task.
    grader: str
    #: The dataset name the grader is pointed at.
    dataset: str


def load_swebench_verified(dataset: str = "SWE-bench/SWE-bench_Verified", split: str = "test") -> list[Task]:
    # SWE-bench/SWE-bench_Verified holds the same 500 tasks as princeton-nlp/SWE-bench_Verified
    # (same ids, base commits, issues and difficulty) plus the `image` column that harness 5.x needs.
    from datasets import load_dataset

    out = []
    for d in load_dataset(dataset, split=split):
        out.append(Task(
            instance_id=d["instance_id"], repo=d["repo"], base_commit=d["base_commit"],
            problem_statement=d["problem_statement"], difficulty=d["difficulty"] or "",
            image=d["image"], workdir="/testbed", grader="swebench", dataset=dataset,
        ))
    return out


def load_swebench_pro(dataset: str = "ScaleAI/SWE-bench_Pro", split: str = "test") -> list[Task]:
    # Fallback benchmark. Pro has no time-based difficulty, only a `hard` flag, so the
    # strata become "hard" / "standard". Its images keep the repo in /app, and it is
    # graded by Scale's own harness, not swebench.harness (see grading.py).
    from datasets import load_dataset

    out = []
    for d in load_dataset(dataset, split=split):
        out.append(Task(
            instance_id=d["instance_id"], repo=d["repo"], base_commit=d["base_commit"],
            problem_statement=d["problem_statement"], difficulty="hard" if d.get("hard") else "standard",
            image=d["docker_image"], workdir="/app", grader="swebench_pro", dataset=dataset,
        ))
    return out


LOADERS: dict[str, Callable[..., list[Task]]] = {
    "swebench_verified": load_swebench_verified,
    "swebench_pro": load_swebench_pro,
}


def allocate(counts: dict[str, int], n: int) -> dict[str, int]:
    """Proportional allocation with largest remainders, so the parts add up to n exactly."""
    total = sum(counts.values())
    exact = {k: n * c / total for k, c in counts.items()}
    alloc = {k: int(v) for k, v in exact.items()}
    for k in sorted(exact, key=lambda k: exact[k] - alloc[k], reverse=True)[: n - sum(alloc.values())]:
        alloc[k] += 1
    return alloc


def stratified_sample(tasks: list[Task], n: int, bands: list[str], seed: int) -> list[Task]:
    """n tasks, split across bands in proportion to their size, drawn at random within each band."""
    rng = random.Random(seed)
    by_band = {b: sorted((t for t in tasks if t.difficulty == b), key=lambda t: t.instance_id) for b in bands}
    alloc = allocate({b: len(v) for b, v in by_band.items()}, n)
    picked = []
    for b in bands:
        picked += rng.sample(by_band[b], alloc[b])
    return picked


def write_sample(path: Path, primary: list[Task], pilot: list[Task], pilot_small: list[Task], meta: dict) -> None:
    doc = {
        **meta,
        "counts": {
            "primary": {b: sum(t.difficulty == b for t in primary) for b in meta["bands"]},
            "pilot": {b: sum(t.difficulty == b for t in pilot) for b in meta["bands"]},
            "pilot_small": {b: sum(t.difficulty == b for t in pilot_small) for b in meta["bands"]},
        },
        "primary": [{"instance_id": t.instance_id, "difficulty": t.difficulty} for t in primary],
        "pilot": [t.instance_id for t in pilot],
        "pilot_small": [t.instance_id for t in pilot_small],
    }
    path.write_text(json.dumps(doc, indent=2) + "\n", encoding="utf-8", newline="\n")


def load_sample(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def tasks_by_id(loader: str, **kwargs) -> dict[str, Task]:
    return {t.instance_id: t for t in LOADERS[loader](**kwargs)}


def task_to_dict(t: Task) -> dict:
    return asdict(t)
