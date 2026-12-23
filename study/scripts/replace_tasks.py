"""Replace sampled tasks whose gold patch fails in this environment, by a fixed seeded rule.

    study/.venv/bin/python study/scripts/replace_tasks.py [--dry-run]

Reads config/gold_validation.json (from `run.py validate`) and rewrites config/sample.json:
each failed task is swapped, in primary, pilot and pilot_small alike, for the next task of the
same difficulty band in a seeded order of the tasks outside the primary sample. Swaps are logged
in sample.json's "replacements". The new tasks are not validated yet: run `validate` again,
then this script again, until `validate` reports every task resolving.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from studylib.tasks import load_swebench_verified, replace_failed  # noqa: E402

STUDY = Path(__file__).resolve().parents[1]


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--sample", type=Path, default=STUDY / "config" / "sample.json")
    ap.add_argument("--gold", type=Path, default=STUDY / "config" / "gold_validation.json")
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args()
    sample = json.loads(a.sample.read_text(encoding="utf-8"))
    gold = json.loads(a.gold.read_text(encoding="utf-8"))
    made = replace_failed(sample, load_swebench_verified(sample["dataset"]), gold)
    for r in made:
        print(f"{r['band']:18s} {r['out']} -> {r['in']}  ({r['reason']})")
    if not made:
        print("nothing to replace")
    elif not a.dry_run:
        a.sample.write_text(json.dumps(sample, indent=2) + "\n", encoding="utf-8", newline="\n")
        print(f"wrote {a.sample}; now run `run.py validate` on the configs that use the new tasks")
    return 0


if __name__ == "__main__":
    sys.exit(main())
