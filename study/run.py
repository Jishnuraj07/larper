"""Experiment runner: runs the model x persona x task x run matrix with larper's headless mode, then grades.

    python study/run.py run    --config study/config/pilot.yaml [--dry-run]
    python study/run.py grade  --config study/config/pilot.yaml [--regrade]
    python study/run.py status --config study/config/pilot.yaml
    python study/run.py validate --config study/config/pilot.yaml   # grade the gold patches first

Resumable: a run whose result.json exists is skipped, and a run folder without one
(an interrupted run) is cleared and redone. Run order is shuffled with the config's
seed, so time-of-day API drift doesn't line up with one persona. Launching stops
once the spend cap would be crossed; runs already in flight finish and count.
API keys come only from the environment and are never written anywhere.
"""

from __future__ import annotations

import argparse
import json
import random
import shutil
import signal
import subprocess
import sys
import threading
import time
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

import yaml

STUDY = Path(__file__).resolve().parent
LARPER = STUDY.parent
sys.path.insert(0, str(STUDY))

from studylib.grading import check_grader, instance_tests, model_name, parse_report, report_path, run_harness, safe, write_predictions  # noqa: E402
from studylib.tasks import Task, load_sample, tasks_by_id  # noqa: E402

PRICE_KEYS = ("input", "cached_input", "cache_write", "output")


@dataclass
class RunSpec:
    model: str
    prices: dict
    persona: str
    task: Task
    run_index: int
    dir: Path

    @property
    def key(self) -> str:
        return f"{safe(self.model)}/{self.persona}/{self.task.instance_id}/run{self.run_index}"


def study_path(p: str) -> Path:
    path = Path(p)
    return path if path.is_absolute() else STUDY / path


def load_config(path: Path) -> dict:
    cfg = yaml.safe_load(path.read_text(encoding="utf-8"))
    for k in ("name", "tasks", "personas", "models", "runs_per_task", "max_steps", "concurrency", "exec"):
        if k not in cfg:
            raise SystemExit(f"{path}: missing '{k}'")
    cfg.setdefault("runs_per_persona", {})
    cfg.setdefault("spend_cap_usd", None)
    cfg.setdefault("est_cost_per_run_usd", 0.5)
    cfg.setdefault("wall_clock_s", 3600)
    cfg.setdefault("seed", 0)
    cfg.setdefault("docker", {})
    cfg.setdefault("grading", {})
    return cfg


def select_tasks(cfg: dict) -> list[Task]:
    t = cfg["tasks"]
    sample = load_sample(study_path(t["sample_file"]))
    subset = t.get("subset", "pilot")
    if "ids" in t:
        ids = list(t["ids"])
    elif subset == "primary":
        ids = [r["instance_id"] for r in sample["primary"]]
    elif subset in sample and isinstance(sample[subset], list):
        ids = list(sample[subset])  # pilot, pilot_small
    else:
        raise SystemExit(f"unknown task subset {subset!r}; sample.json has primary, pilot, pilot_small")
    if "first_n" in t:
        ids = ids[: int(t["first_n"])]
    if cfg["exec"] == "fake":
        # Tests: no dataset download, just enough of a Task to drive the matrix.
        diff = {r["instance_id"]: r["difficulty"] for r in sample["primary"]}
        return [Task(i, "fake/repo", "0" * 40, f"Fake issue for {i}.", diff.get(i, ""), "none", "/testbed", "swebench", t["dataset"]) for i in ids]
    by_id = tasks_by_id(t["loader"], dataset=t["dataset"])
    missing = [i for i in ids if i not in by_id]
    if missing:
        raise SystemExit(f"{len(missing)} task id(s) not in {t['dataset']}: {missing[:3]}")
    return [by_id[i] for i in ids]


def build_matrix(cfg: dict, tasks: list[Task]) -> list[RunSpec]:
    runs_dir = study_path(cfg.get("runs_dir", "runs"))
    specs = []
    for m in cfg["models"]:
        for persona in cfg["personas"]:
            n = int(cfg["runs_per_persona"].get(persona, cfg["runs_per_task"]))
            for task in tasks:
                for k in range(n):
                    d = runs_dir / safe(m["id"]) / persona / task.instance_id / f"run{k}"
                    specs.append(RunSpec(m["id"], m.get("prices") or {}, persona, task, k, d))
    return specs


def trace_max_steps(d: Path) -> int | None:
    """The tool-call cap a finished run was made under, from its run_start trace event."""
    f = d / "trace.jsonl"
    if not f.exists():
        return None
    with f.open(encoding="utf-8") as fh:
        first = fh.readline()
    try:
        v = json.loads(first).get("max_steps")
    except ValueError:
        return None
    return int(v) if v is not None else None


def read_result(d: Path) -> dict | None:
    f = d / "result.json"
    return json.loads(f.read_text(encoding="utf-8")) if f.exists() else None


def run_cost(result: dict, prices: dict) -> float:
    if result.get("cost_usd") is not None:
        return float(result["cost_usd"])
    t = result.get("tokens") or {}
    if not prices or prices.get("input") is None:
        return 0.0
    return (t.get("input", 0) * prices["input"] + t.get("cached_input", 0) * (prices.get("cached_input") or prices["input"])
            + t.get("cache_write", 0) * (prices.get("cache_write") or prices["input"]) + t.get("output", 0) * prices["output"]) / 1e6


class Log:
    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.f = path.open("a", encoding="utf-8")
        self.lock = threading.Lock()

    def __call__(self, event: str, **kw) -> None:
        rec = {"t": datetime.now(timezone.utc).isoformat(timespec="seconds"), "event": event, **kw}
        with self.lock:
            self.f.write(json.dumps(rec) + "\n")
            self.f.flush()
        print(f"[{rec['t']}] {event} " + " ".join(f"{k}={v}" for k, v in kw.items()), flush=True)


class Runner:
    def __init__(self, cfg: dict, log: Log):
        self.cfg = cfg
        self.log = log
        self.stop = threading.Event()
        self.procs: set[subprocess.Popen] = set()
        self.lock = threading.Lock()
        self.template = study_path(cfg.get("task_template", "config/task_template.md")).read_text(encoding="utf-8")

    def larper_args(self, spec: RunSpec, repo: Path, extra: list[str]) -> list[str]:
        cfg = self.cfg
        cmd = [*cfg.get("larper_cmd", ["node", "bin/larper.mjs"])]
        if cmd and cmd[0] == "python":
            cmd[0] = sys.executable
        prices = {k: spec.prices.get(k) for k in PRICE_KEYS if spec.prices.get(k) is not None}
        return [*cmd, "run", "--repo", str(repo), "--issue", str(spec.dir / "issue.md"),
                "--persona", spec.persona, "--model", spec.model, "--out", str(spec.dir),
                "--max-steps", str(cfg["max_steps"]), "--run-index", str(spec.run_index),
                "--instance-id", spec.task.instance_id, "--wall-clock-s", str(cfg["wall_clock_s"]),
                "--effort", str(cfg.get("effort", "high")),
                *(["--prices", json.dumps(prices)] if prices else []), *extra]

    def call(self, args: list[str], spec: RunSpec) -> int:
        with (spec.dir / "larper.log").open("w", encoding="utf-8") as out:
            p = subprocess.Popen(args, cwd=LARPER, stdout=out, stderr=subprocess.STDOUT)
            with self.lock:
                self.procs.add(p)
            try:
                return p.wait()
            finally:
                with self.lock:
                    self.procs.discard(p)

    def run_one(self, spec: RunSpec) -> dict | None:
        if spec.dir.exists():
            shutil.rmtree(spec.dir)  # an interrupted run: start it over
        spec.dir.mkdir(parents=True)
        (spec.dir / "issue.md").write_text(self.template.replace("{problem_statement}", spec.task.problem_statement), encoding="utf-8", newline="\n")
        started = time.time()
        try:
            if self.cfg["exec"] == "docker":
                from studylib.workspace import DockerWorkspace, write_json

                d = self.cfg["docker"]
                work = study_path(self.cfg.get("work_dir", "work"))
                with DockerWorkspace(spec.task, f"{self.cfg['name']}/{spec.key}", work, d.get("network", "none"), d.get("keep_workspace", False)) as ws:
                    write_json(spec.dir / "workspace.json", ws.describe())
                    code = self.call(self.larper_args(spec, ws.host / "repo", [
                        "--exec", f"docker:{ws.name}", "--workdir", spec.task.workdir, "--base-commit", ws.baseline]), spec)
            else:
                fake_repo = study_path(self.cfg.get("work_dir", "work")) / "fake-repo"
                fake_repo.mkdir(parents=True, exist_ok=True)
                code = self.call(self.larper_args(spec, fake_repo, []), spec)
        except Exception as err:  # setup failures: logged, and retried on the next resume
            self.log("setup_error", run=spec.key, error=str(err)[:500])
            return None
        result = read_result(spec.dir)
        if result is None:
            self.log("no_result", run=spec.key, exit_code=code, seconds=round(time.time() - started))
        return result

    def terminate(self) -> None:
        self.stop.set()
        with self.lock:
            for p in list(self.procs):
                p.terminate()


def cmd_run(cfg: dict, dry_run: bool) -> int:
    real = cfg["exec"] != "fake"
    for m in cfg["models"]:
        missing = [k for k in PRICE_KEYS if (m.get("prices") or {}).get(k) is None]
        if real and missing:
            raise SystemExit(f"Set prices for {m['id']} in the config first (missing: {', '.join(missing)}); the spend cap needs them.")
    if real and cfg["spend_cap_usd"] is None:
        raise SystemExit("Set spend_cap_usd in the config first.")
    tasks = select_tasks(cfg)
    if real:
        for g in {t.grader for t in tasks}:
            check_grader(g)
        gold = load_gold()
        unchecked = [t.instance_id for t in tasks if t.instance_id not in gold]
        broken = [t.instance_id for t in tasks if t.instance_id in gold and not gold[t.instance_id].get("resolved")]
        if unchecked:
            print(f"warning: {len(unchecked)} task(s) not gold-validated yet; run `validate` first: {', '.join(unchecked[:5])}"
                  + (" ..." if len(unchecked) > 5 else ""))
        if broken:
            print(f"warning: the gold patch does not resolve {len(broken)} task(s) here: {', '.join(broken)}")
    specs = build_matrix(cfg, tasks)
    done =[s for s in specs if (s.dir / "result.json").exists()]
    stale = [s.key for s in done if trace_max_steps(s.dir) not in (None, int(cfg["max_steps"]))]
    if stale:
        print(f"error: {len(stale)} finished run(s) in {cfg.get('runs_dir', 'runs')}/ used a different max_steps than "
              f"this config ({cfg['max_steps']}); use another runs_dir. First: {stale[0]}")
        return 2
    pending = [s for s in specs if not (s.dir / "result.json").exists()]
    random.Random(cfg["seed"]).shuffle(pending)
    prices = {m["id"]: m.get("prices") or {} for m in cfg["models"]}
    spent = sum(run_cost(read_result(s.dir) or {}, prices[s.model]) for s in done)
    cap = cfg["spend_cap_usd"]

    print(f"{cfg['name']}: {len(specs)} runs in the matrix, {len(done)} done, {len(pending)} to go; spent ${spent:.4f}" + (f" of ${cap}" if cap is not None else ""))
    if dry_run:
        for s in pending[:20]:
            print("  ", s.key)
        return 0

    log = Log(study_path(cfg.get("runs_dir", "runs")) / "_logs" / f"{cfg['name']}.jsonl")
    runner = Runner(cfg, log)
    log("start", config=cfg["name"], total=len(specs), done=len(done), pending=len(pending), spent=round(spent, 6), cap=cap)

    def on_signal(*_):
        log("interrupted", note="stopping; in-flight runs are killed and redone on resume")
        runner.terminate()

    signal.signal(signal.SIGINT, on_signal)
    if hasattr(signal, "SIGTERM"):
        signal.signal(signal.SIGTERM, on_signal)

    finished_costs: list[float] = []
    capped = False
    queue = list(pending)
    with ThreadPoolExecutor(max_workers=int(cfg["concurrency"])) as pool:
        inflight: dict = {}
        while (queue or inflight) and not runner.stop.is_set():
            est = (sum(finished_costs) / len(finished_costs)) if finished_costs else float(cfg["est_cost_per_run_usd"])
            capped = False
            while queue and len(inflight) < int(cfg["concurrency"]) and not runner.stop.is_set():
                if cap is not None and spent + (len(inflight) + 1) * est > cap:
                    capped = True
                    break
                s = queue.pop(0)
                inflight[pool.submit(runner.run_one, s)] = s
            if capped and not inflight:
                break
            if not inflight:
                continue
            ready, _ = wait(list(inflight), timeout=1.0, return_when=FIRST_COMPLETED)
            for fut in ready:
                s = inflight.pop(fut)
                result = fut.result()
                if result is None:
                    continue
                c = run_cost(result, prices[s.model])
                spent += c
                finished_costs.append(c)
                log("finished", run=s.key, stop=result.get("stop_reason"), steps=result.get("steps"), cost=round(c, 6), spent=round(spent, 6))
        if runner.stop.is_set():
            runner.terminate()

    left = sum(1 for s in specs if not (s.dir / "result.json").exists())
    if runner.stop.is_set():
        log("stopped", reason="interrupted", remaining=left, spent=round(spent, 6))
        return 130
    if left:
        reason = "spend_cap" if capped or (cap is not None and spent >= cap - 1e-9) else "failures"
        log("stopped", reason=reason, remaining=left, spent=round(spent, 6), cap=cap)
        return 3 if reason == "spend_cap" else 1
    log("complete", runs=len(specs), spent=round(spent, 6))
    return 0


def cmd_grade(cfg: dict, regrade: bool) -> int:
    tasks = select_tasks(cfg)
    for g in {t.grader for t in tasks}:
        check_grader(g)
    specs = [s for s in build_matrix(cfg, tasks) if (s.dir / "result.json").exists()]
    groups: dict[tuple, list[RunSpec]] = {}
    for s in specs:
        if regrade or not (s.dir / "grade.json").exists():
            groups.setdefault((s.model, s.persona, s.run_index), []).append(s)
    g = cfg["grading"]
    cwd = STUDY / "grading"
    failed = 0
    for (model, persona, k), group in sorted(groups.items()):
        name = model_name(model, persona, k)
        run_id = f"{cfg['name']}__{safe(name)}"
        pred = cwd / "predictions" / cfg["name"] / f"{safe(name)}.jsonl"
        write_predictions(pred, name, {s.task.instance_id: (s.dir / "patch.diff").read_text(encoding="utf-8") for s in group})
        print(f"grading {name}: {len(group)} run(s)", flush=True)
        r = run_harness(pred, run_id, cfg["tasks"]["dataset"], cwd, int(g.get("max_workers", 4)), int(g.get("timeout", 1800)),
                        [s.task.instance_id for s in group], bool(g.get("modal", False)))
        rep = report_path(cwd, name, run_id)
        if not rep.exists():
            failed += 1
            print(f"  harness produced no report (exit {r.returncode}):\n{(r.stderr or r.stdout)[-2000:]}")
            continue
        status = parse_report(rep)
        for s in group:
            st = status.get(s.task.instance_id, {"resolved": False, "status": "missing"})
            (s.dir / "grade.json").write_text(json.dumps({**st, "harness_run_id": run_id, "model_name_or_path": name,
                                                          "dataset": cfg["tasks"]["dataset"]}, indent=2) + "\n", encoding="utf-8")
        print(f"  resolved {sum(v['resolved'] for v in status.values())}/{len(group)}")
    return 1 if failed else 0


GOLD_FILE = STUDY / "config" / "gold_validation.json"


def load_gold() -> dict:
    return json.loads(GOLD_FILE.read_text(encoding="utf-8")) if GOLD_FILE.exists() else {}


def cmd_validate(cfg: dict, regrade: bool) -> int:
    """Grade each selected task's gold patch in this environment. A task whose gold patch doesn't
    resolve can't be resolved by any run here (live-network tests, stale certificates, ...),
    so it would only lower every persona's rate. Results are merged into config/gold_validation.json."""
    tasks = select_tasks(cfg)
    for g in {t.grader for t in tasks}:
        check_grader(g)
    gold = load_gold()
    todo = [t for t in tasks if regrade or t.instance_id not in gold]
    print(f"{len(tasks)} tasks, {len(tasks) - len(todo)} already validated, {len(todo)} to grade", flush=True)
    g = cfg["grading"]
    cwd = STUDY / "grading"
    if todo:
        run_id = f"gold__{cfg['name']}__{datetime.now(timezone.utc):%Y%m%dT%H%M%S}"
        r = run_harness("gold", run_id, cfg["tasks"]["dataset"], cwd, int(g.get("max_workers", 4)), int(g.get("timeout", 1800)),
                        [t.instance_id for t in todo], bool(g.get("modal", False)))
        rep = report_path(cwd, "gold", run_id)
        if not rep.exists():
            print(f"harness produced no report (exit {r.returncode}):\n{(r.stderr or r.stdout)[-2000:]}")
            return 1
        status = parse_report(rep)
        for t in todo:
            st = status.get(t.instance_id, {"resolved": False, "status": "missing"})
            gold[t.instance_id] = {**st, **instance_tests(cwd, run_id, "gold", t.instance_id), "difficulty": t.difficulty,
                                   "harness_run_id": run_id, "dataset": cfg["tasks"]["dataset"],
                                   "checked_at": datetime.now(timezone.utc).isoformat(timespec="seconds")}
        GOLD_FILE.write_text(json.dumps(dict(sorted(gold.items())), indent=2) + "\n", encoding="utf-8")
    bad = [t for t in tasks if not gold.get(t.instance_id, {}).get("resolved")]
    for t in tasks:
        v = gold[t.instance_id]
        mark = "ok  " if v.get("resolved") else "FAIL"
        extra = "" if v.get("resolved") else " " + "; ".join(f"{k}: {', '.join(x.split('::')[-1] for x in xs)}" for k, xs in v.get("failing", {}).items())
        print(f"{mark} {t.instance_id:45s} {v['status']}{extra}")
    print(f"gold resolves {len(tasks) - len(bad)}/{len(tasks)}")
    return 2 if bad else 0


def cmd_status(cfg: dict) -> int:
    specs = build_matrix(cfg, select_tasks(cfg))
    prices = {m["id"]: m.get("prices") or {} for m in cfg["models"]}
    rows: dict[str, list[int]] = {}
    spent = 0.0
    for s in specs:
        r = read_result(s.dir)
        row = rows.setdefault(f"{s.model}/{s.persona}", [0, 0, 0])
        row[0] += 1
        if r:
            row[1] += 1
            spent += run_cost(r, prices[s.model])
            if (s.dir / "grade.json").exists():
                row[2] += 1
    for k, (n, d, g) in rows.items():
        print(f"{k:40s} done {d}/{n}  graded {g}")
    print(f"spent ${spent:.4f}" + (f" of ${cfg['spend_cap_usd']}" if cfg["spend_cap_usd"] is not None else ""))
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("command", choices=["run", "grade", "status", "validate"])
    ap.add_argument("--config", type=Path, required=True)
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--regrade", action="store_true")
    ap.add_argument("--spend-cap", type=float, help="override spend_cap_usd (e.g. a tiny cap to test stopping)")
    a = ap.parse_args()
    cfg = load_config(a.config)
    if a.spend_cap is not None:
        cfg["spend_cap_usd"] = a.spend_cap
    if a.command == "run":
        return cmd_run(cfg, a.dry_run)
    if a.command == "grade":
        return cmd_grade(cfg, a.regrade)
    if a.command == "validate":
        return cmd_validate(cfg, a.regrade)
    return cmd_status(cfg)


if __name__ == "__main__":
    sys.exit(main())
