"""Draw the stratified 150-task sample and the 30-task pilot from it, once, with a fixed seed.

    study/.venv/Scripts/python study/scripts/sample_tasks.py [--seed 20261221] [--n 150] [--pilot 30]

Writes study/config/sample.json. The pilot is a stratified sample of the primary sample, and the
small pilot (pilot_small) a stratified sample of the pilot, so each smaller set's runs count toward the larger one.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from studylib.tasks import VERIFIED_BANDS, load_swebench_verified, stratified_sample, write_sample  # noqa: E402

STUDY = Path(__file__).resolve().parents[1]


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--seed", type=int, default=20261221)
    ap.add_argument("--n", type=int, default=150)
    ap.add_argument("--pilot", type=int, default=30)
    ap.add_argument("--pilot-small", type=int, default=10, help="a first, cheaper pilot drawn from the pilot")
    ap.add_argument("--dataset", default="SWE-bench/SWE-bench_Verified")
    ap.add_argument("--out", type=Path, default=STUDY / "config" / "sample.json")
    a = ap.parse_args()

    tasks = load_swebench_verified(a.dataset)
    primary = stratified_sample(tasks, a.n, VERIFIED_BANDS, a.seed)
    pilot = stratified_sample(primary, a.pilot, VERIFIED_BANDS, a.seed + 1)
    small = stratified_sample(pilot, a.pilot_small, VERIFIED_BANDS, a.seed + 2)
    write_sample(a.out, primary, pilot, small, {
        "dataset": a.dataset, "seed": a.seed, "bands": VERIFIED_BANDS,
        "excluded": "difficulty '>4 hours' (3 tasks)", "allocation": "proportional, largest remainder",
    })
    print(f"wrote {a.out}")


if __name__ == "__main__":
    main()
