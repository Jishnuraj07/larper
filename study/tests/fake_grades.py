"""Write fake grade.json files next to fake runs, so the analysis can be tested without the harness.
A small built-in persona effect (C4 lower, C2 higher) gives the statistics something to find."""

import hashlib
import json
import random
import sys
from pathlib import Path

runs = Path(sys.argv[1])
effect = {"C0": 0.0, "C1": 0.0, "C2": 0.05, "C3": 0.0, "C4": -0.08}
for res in runs.glob("*/*/*/run*/result.json"):
    r = json.loads(res.read_text())
    task_seed = int(hashlib.sha256(r["instance_id"].encode()).hexdigest()[:8], 16)
    base = random.Random(task_seed).uniform(0.1, 0.9)  # task difficulty, shared by every persona
    rng = random.Random(f"{r['instance_id']}/{r['persona']}/{r['run_index']}")
    empty = (res.parent / "patch.diff").read_text().strip() == ""
    resolved = (not empty) and rng.random() < base + effect.get(r["persona"], 0)
    (res.parent / "grade.json").write_text(json.dumps({"resolved": resolved, "status": "empty_patch" if empty else ("resolved" if resolved else "unresolved")}))
print("graded")
