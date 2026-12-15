"""本地答案格式的严格校验与评测检查，不访问真实模型或数据。"""

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import evaluate
from local_answer_contract import LOCAL_FORMAT, LocalAgentRCAOutput


class AnswerFormatTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="rca_answer_format_")
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        self.output = self.base / "out"
        self.output.mkdir()
        self.case_data = self.base / "data"
        self.case_data.mkdir()
        manifest = {"status": "completed", "has_answer": True}
        (self.output / "run_manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
        (self.output / "process.json").write_text(json.dumps(manifest), encoding="utf-8")
        self.batch_row = {"status": "completed", "has_answer": True}
        self.local = {
            "root_causes": [{"service": "A", "fault_kind": "network_delay", "evidence": [
                {"kind": "trace", "sql": "SELECT 1"}]}],
            "propagation": [{"from": "A", "to": "B", "evidence": [
                {"kind": "trace", "sql": "SELECT 2"}]}],
        }
        self.truth = {
            "system": "fixture", "applicable": True,
            "faults": [{"role": "required", "service": "a", "services": {"a"}, "kind": "network_delay"}],
            "edges": {("a", "b")}, "nodes": {"a", "b"}, "alarms": {"b"},
            "network": [], "also_accept": 0,
        }

    def grade(self, answer):
        (self.output / "agent_answer.json").write_text(json.dumps(answer), encoding="utf-8")
        with patch.object(evaluate, "label_context", return_value=self.truth), \
                patch.object(evaluate, "replay_sql", return_value=(1.0, {"OK": 2}, 2, 2)):
            return evaluate.grade_case("case", self.output, self.case_data, self.batch_row, {})

    def test_local_format_is_scored(self):
        row = self.grade(self.local)
        self.assertTrue(row["valid"])
        self.assertEqual(row["sql_counts"], {"OK": 2})
        self.assertEqual(row["metrics"]["SQLExec"], 1.0)

    def test_contract_is_strict_and_not_guessed(self):
        LocalAgentRCAOutput.model_validate(self.local)
        mixed = json.loads(json.dumps(self.local))
        mixed["root_causes"][0]["evidence"][0]["claim"] = "Extra field"
        self.assertFalse(self.grade(mixed)["valid"])

    def test_unknown_batch_format_rejected(self):
        run = self.base / "run"
        run.mkdir()
        meta = {"pipeline": "hierarchical_v1", "planned_cases": ["case"],
                "dataset_root": str(self.base), "answer_format": "unknown"}
        (run / "run_metadata.json").write_text(json.dumps(meta), encoding="utf-8")
        (run / "summary.json").write_text(json.dumps({"status": "completed", "cases": [
            {"case": "case", **self.batch_row}]}), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "未知答案格式"):
            evaluate.evaluate(run)

    def test_batch_metadata_selects_local_format(self):
        run = self.base / "run_local"
        case = run / "case"
        case.mkdir(parents=True)
        (self.base / "cases").mkdir(exist_ok=True)
        meta = {"pipeline": "hierarchical_v1", "planned_cases": ["case"],
                "dataset_root": str(self.base), "answer_format": LOCAL_FORMAT}
        (run / "run_metadata.json").write_text(json.dumps(meta), encoding="utf-8")
        (run / "summary.json").write_text(json.dumps({"status": "completed", "cases": [
            {"case": "case", **self.batch_row}]}), encoding="utf-8")
        (case / "run_manifest.json").write_text(json.dumps(self.batch_row), encoding="utf-8")
        (case / "process.json").write_text(json.dumps(self.batch_row), encoding="utf-8")
        (case / "agent_answer.json").write_text(json.dumps(self.local), encoding="utf-8")
        with patch.object(evaluate, "label_context", return_value=self.truth), \
                patch.object(evaluate, "replay_sql", return_value=(1.0, {"OK": 2}, 2, 2)):
            report_path = evaluate.evaluate(run)
        self.assertTrue(report_path.is_file())
        self.assertIn("正式答案：1", report_path.read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
