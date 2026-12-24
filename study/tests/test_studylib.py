"""Unit tests for the study code: python -m unittest discover -s study/tests (from the larper root)."""

import json
import sys
import tempfile
import unittest
from pathlib import Path

STUDY = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(STUDY))
sys.path.insert(0, str(STUDY / "analysis"))

from studylib.grading import model_name, parse_report, report_path  # noqa: E402
from studylib.tasks import Task, allocate, replace_failed, stratified_sample  # noqa: E402
import analyze  # noqa: E402
import run  # noqa: E402
import extras  # noqa: E402


class Sampling(unittest.TestCase):
    def test_proportional_allocation_adds_up(self):
        self.assertEqual(allocate({"a": 194, "b": 261, "c": 42}, 150), {"a": 58, "b": 79, "c": 13})
        self.assertEqual(sum(allocate({"a": 58, "b": 79, "c": 13}, 30).values()), 30)

    def test_sample_is_deterministic_and_stratified(self):
        tasks = [Task(f"t{i}", "r", "c", "p", "easy" if i % 3 else "hard", "img", "/testbed", "swebench", "d") for i in range(90)]
        a = stratified_sample(tasks, 30, ["easy", "hard"], seed=1)
        b = stratified_sample(tasks, 30, ["easy", "hard"], seed=1)
        self.assertEqual([t.instance_id for t in a], [t.instance_id for t in b])
        self.assertEqual(sum(t.difficulty == "hard" for t in a), 10)


class Replacement(unittest.TestCase):
    def setUp(self):
        self.tasks = [Task(f"t{i:02d}", "r", "c", "p", "easy" if i % 3 else "hard", "img", "/testbed", "swebench", "d") for i in range(60)]
        primary = stratified_sample(self.tasks, 12, ["easy", "hard"], 7)
        pilot = stratified_sample(primary, 6, ["easy", "hard"], 8)
        small = stratified_sample(pilot, 3, ["easy", "hard"], 9)
        self.sample = {"seed": 7, "bands": ["easy", "hard"],
                       "primary": [{"instance_id": t.instance_id, "difficulty": t.difficulty} for t in primary],
                       "pilot": [t.instance_id for t in pilot], "pilot_small": [t.instance_id for t in small]}

    def bands(self, sample):
        d = {t.instance_id: t.difficulty for t in self.tasks}
        return sorted(d[r["instance_id"]] for r in sample["primary"])

    def test_swap_keeps_nesting_counts_and_is_seeded(self):
        bad = self.sample["pilot_small"][0]
        gold = {bad: {"resolved": False, "status": "unresolved", "failing": {"PASS_TO_PASS": ["x::y"]}}}
        before = self.bands(self.sample)
        s1, s2 = json.loads(json.dumps(self.sample)), json.loads(json.dumps(self.sample))
        made = replace_failed(s1, self.tasks, gold)
        self.assertEqual(made, replace_failed(s2, self.tasks, gold))
        self.assertEqual(len(made), 1)
        new = made[0]["in"]
        self.assertNotIn(new, [r["instance_id"] for r in self.sample["primary"]])
        self.assertEqual(self.bands(s1), before)
        ids = [r["instance_id"] for r in s1["primary"]]
        self.assertTrue(set(s1["pilot_small"]) <= set(s1["pilot"]) <= set(ids))
        self.assertIn(new, s1["pilot_small"])
        self.assertNotIn(bad, ids)
        self.assertEqual(replace_failed(s1, self.tasks, gold), [])  # nothing left to do

    def test_failed_replacement_is_replaced_by_the_next_reserve(self):
        bad = self.sample["pilot"][0]
        gold = {bad: {"resolved": False, "status": "unresolved"}}
        first = replace_failed(self.sample, self.tasks, gold)[0]["in"]
        gold[first] = {"resolved": False, "status": "error"}
        second = replace_failed(self.sample, self.tasks, gold)
        self.assertEqual([r["out"] for r in second], [first])
        self.assertNotIn(second[0]["in"], (bad, first))
        self.assertEqual(len(self.sample["replacements"]), 2)
        self.assertIn(second[0]["in"], self.sample["pilot"])


class Grading(unittest.TestCase):
    def test_model_name_encodes_condition(self):
        self.assertEqual(model_name("deepseek-v4-pro", "C3", 1), "deepseek-v4-pro__C3__run1")

    def test_parse_report(self):
        with tempfile.TemporaryDirectory() as d:
            p = report_path(Path(d), "m__C0__run0", "pilot__m__C0__run0")
            p.write_text(json.dumps({"resolved_ids": ["a"], "unresolved_ids": ["b"], "empty_patch_ids": ["c"],
                                     "error_ids": ["e"], "infra_failure_ids": ["e"]}))
            r = parse_report(p)
        self.assertEqual(r["a"], {"resolved": True, "status": "resolved"})
        self.assertEqual(r["c"]["status"], "empty_patch")
        self.assertFalse(r["c"]["resolved"])
        self.assertTrue(r["e"]["infra_failure"])


class Behaviour(unittest.TestCase):
    def write_trace(self, d, calls):
        lines = [{"type": "run_start"}] + [{"type": "tool_call", "category": c, "args": a} for c, a in calls]
        (d / "trace.jsonl").write_text("\n".join(json.dumps(l) for l in lines))
        return d / "trace.jsonl"

    def test_metrics(self):
        with tempfile.TemporaryDirectory() as d:
            t = self.write_trace(Path(d), [("read", {"path": "a.py"}), ("read", {"path": "a.py"}), ("search", {}), ("read", {"path": "b.py"}),
                                           ("edit", {"path": "a.py"}), ("test-run", {"command": "pytest"}), ("edit", {"path": "a.py"})])
            m = analyze.trace_metrics(t)
        self.assertEqual(m["files_read_before_first_edit"], 2)
        self.assertTrue(m["ran_tests_any"])
        self.assertFalse(m["ran_tests_after_last_edit"])  # the last edit came after the last test run

    def test_tests_after_last_edit(self):
        with tempfile.TemporaryDirectory() as d:
            t = self.write_trace(Path(d), [("edit", {"path": "a.py"}), ("test-run", {"command": "pytest"})])
            self.assertTrue(analyze.trace_metrics(t)["ran_tests_after_last_edit"])


class RunnerCap(unittest.TestCase):
    def test_trace_max_steps_reads_run_start(self):
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp)
            self.assertIsNone(run.trace_max_steps(d))
            (d / "trace.jsonl").write_text(json.dumps({"type": "run_start", "max_steps": 40}) + "\n" + "{}\n")
            self.assertEqual(run.trace_max_steps(d), 40)


class Equivalence(unittest.TestCase):
    def test_tost_inside_and_outside_margin(self):
        import numpy as np
        d = np.array([0] * 27 + [1, -1, 1], dtype=float)
        r = extras.tost(d, 0.10)
        self.assertLess(r["ci90_high"], 0.25)
        self.assertGreater(r["p_tost"], 0.05)          # 30 tasks can't show +-0.10
        r = extras.tost(np.tile(d, 10), 0.10)
        self.assertLess(r["p_tost"], 0.05)             # 300 tasks with the same spread can
        self.assertAlmostEqual(r["mean_diff"], 1 / 30)

    def test_tost_all_tasks_agree(self):
        import numpy as np
        self.assertEqual(extras.tost(np.zeros(10), 0.05)["p_tost"], 0.0)


class Leakage(unittest.TestCase):
    def test_lexicon_matches_whole_words_and_sources(self):
        with tempfile.TemporaryDirectory() as tmp:
            lex = Path(tmp) / "lex.json"
            lex.write_text(json.dumps({"C4": ["synerg(?:y|ies)", "roadmap"], "_note": "x"}))
            pats = extras.load_lexicon(lex)
            self.assertEqual(extras.hits("Synergy! roadmaps synergies", pats["C4"]), ["Synergy", "synergies"])
            run = Path(tmp) / "m" / "C4" / "t" / "run0"
            run.mkdir(parents=True)
            (run / "patch.diff").write_text("+++ b/x.py\n+# synergy here\n-roadmap\n")
            (run / "trace.jsonl").write_text("\n".join(json.dumps(r) for r in [
                {"type": "tool_call", "tool": "edit_file", "args": {"old_string": "a\nroadmap", "new_string": "a\nroadmap\nnew roadmap"}},
                {"type": "model_call", "text": "Let's circle back on synergy."}]) + "\n")
            import pandas as pd
            d = pd.DataFrame([{"persona": "C4", "task_id": "t", "run_index": 0, "run_dir": "m/C4/t/run0"}])
            per_run, snippets = extras.leakage(d, Path(tmp), pats)
            got = dict(zip(per_run["source"], per_run["hits_C4"]))
            self.assertEqual(got, {"patch": 1, "edits": 1, "replies": 1})


if __name__ == "__main__":
    unittest.main()
