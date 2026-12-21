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
from studylib.tasks import Task, allocate, stratified_sample  # noqa: E402
import analyze  # noqa: E402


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


if __name__ == "__main__":
    unittest.main()
