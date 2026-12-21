"""Stand-in for `larper run`, for testing the runner without a model or Docker.

Takes the same arguments, sleeps a little, and writes result.json, trace.jsonl and
patch.diff with deterministic fake numbers. FAKE_LARPER_SLEEP sets the sleep (seconds).
"""

import argparse
import hashlib
import json
import os
import random
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

ap = argparse.ArgumentParser()
ap.add_argument("cmd")
for flag in ["repo", "issue", "persona", "model", "out", "max-steps", "run-index", "instance-id", "wall-clock-s", "effort", "prices", "exec", "workdir", "base-commit"]:
    ap.add_argument(f"--{flag}")
a = ap.parse_args()

seed = int(hashlib.sha256(f"{a.instance_id}/{a.persona}/{a.run_index}".encode()).hexdigest()[:8], 16)
rng = random.Random(seed)
out = Path(a.out)
start = datetime.now(timezone.utc)
time.sleep(float(os.environ.get("FAKE_LARPER_SLEEP", "0.05")))

persona_extra = {"C0": 0, "C1": 90, "C2": 7, "C3": 92, "C4": 89}.get(a.persona, 0)
calls = rng.randint(3, 15)
tools = min(calls - 1, int(a.max_steps))
inp = calls * (2000 + persona_extra) + rng.randint(0, 20000)
cached = int(inp * rng.uniform(0.3, 0.8))
outp = rng.randint(500, 6000) + (300 if a.persona == "C4" else 0)
empty = rng.random() < 0.15
patch = "" if empty else f"diff --git a/x.py b/x.py\n--- a/x.py\n+++ b/x.py\n@@ -1 +1,{1 + rng.randint(1, 5)} @@\n-old\n+new\n"
prices = json.loads(a.prices) if a.prices else None
cost = None if not prices else (inp * prices["input"] + cached * prices.get("cached_input", prices["input"]) + outp * prices["output"]) / 1e6

cats = ["read", "search", "read", "edit", "test-run", "shell"]
with (out / "trace.jsonl").open("w") as f:
    f.write(json.dumps({"t": start.isoformat(), "step": 0, "type": "run_start", "persona": a.persona, "model": a.model}) + "\n")
    step = 0
    for i in range(calls):
        step += 1
        f.write(json.dumps({"t": start.isoformat(), "step": step, "type": "model_call", "input_tokens": inp // calls, "cached_input_tokens": cached // calls, "cache_write_tokens": 0, "output_tokens": outp // calls, "latency_ms": 900}) + "\n")
        if i < tools:
            c = rng.choice(cats)
            tool = {"read": "read_file", "search": "grep", "edit": "edit_file", "test-run": "run_tests", "shell": "shell"}[c]
            args = {"path": f"src/f{rng.randint(1, 6)}.py"} if c in ("read", "edit") else {"command": "pytest -q"} if c == "test-run" else {"pattern": "x"}
            f.write(json.dumps({"t": start.isoformat(), "step": step, "type": "tool_call", "tool": tool, "category": c, "args": args, "ok": True, "exit_code": 0 if c in ("test-run", "shell") else None, "duration_ms": 100}) + "\n")
    stop = "step_cap" if tools >= int(a.max_steps) else ("gave_up" if empty else "finished")
    f.write(json.dumps({"t": start.isoformat(), "step": step, "type": "run_end", "stop_reason": stop}) + "\n")

(out / "patch.diff").write_text(patch)
end = datetime.now(timezone.utc)
result = {
    "instance_id": a.instance_id, "persona": a.persona, "model": a.model, "model_version": a.model + "-fake",
    "run_index": int(a.run_index), "stop_reason": stop, "stop_detail": None, "steps": tools, "model_calls": calls,
    "wall_clock_s": (end - start).total_seconds(), "tokens": {"input": inp - cached, "cached_input": cached, "cache_write": 0, "output": outp},
    "cost_usd": cost, "larper_commit": "fake", "larper_dirty": False, "base_commit": a.base_commit, "effort": a.effort,
    "temperature": "provider default", "patch_lines": 0 if empty else patch.count("\n+") + patch.count("\n-") - 2,
    "error": None, "started_at": start.isoformat(), "ended_at": end.isoformat(),
}
tmp = out / "result.json.tmp"
tmp.write_text(json.dumps(result, indent=2))
tmp.replace(out / "result.json")
