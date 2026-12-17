"""One two-service incident. Fake the model; keep telemetry, review and replay real."""

from dataclasses import replace
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock

import pyarrow as pa
import pyarrow.parquet as pq

from agents.loop import Runtime, Session, StageFailure
from agents.tool_schemas import telemetry_tool_schema
from agents.prompts import ROLES, fault_kind_summary, prompt
from configs.settings import CONFIG
from hrca_graph.graph import run_case as graph_case
from hrca_graph.protocol import checked_calls
from hrca_graph.turns import run_turn
from tools.telemetry import TABLES
from workflow import run_case as native_case


def write_fixture(directory):
    """search calls rate. Inject higher latency in the abnormal window."""
    directory.mkdir()
    for table in TABLES:
        base = 1_700_000_000_000_000_000 + (60_000_000_000 if table.startswith("abnormal") else 0)
        if table.endswith("_traces"):
            rows = []
            for i, gap in enumerate((137, 0, -250)):
                for name, span, parent, offset, kind in (
                    ("search", f"c{i}", "", 0, "Client"),
                    ("rate", f"s{i}", f"c{i}", gap, "Server"),
                ):
                    rows.append({"service_name": name, "trace_id": f"t{i}", "span_id": span,
                                 "parent_span_id": parent, "time": base + i * 1_000_000_000 + offset,
                                 "duration": 40_000_000 if table.startswith("abnormal") else 1_000_000, "span_name": "rate.Rate/GetRates",
                                 "attr.span_kind": kind})
        else:
            rows = []
            for i in range(8):
                row = {"service_name": "rate", "time": base + i * 1_000_000_000}
                if table.endswith("_logs"):
                    row.update(message=f"request failed {i}", level="error", trace_id=f"t{i}")
                else:
                    row.update(metric="requests_total", value=float(i + 1), count=i + 1, sum=2.0 * (i + 1))
                rows.append(row)
        data = pa.Table.from_pylist(rows)
        data = data.set_column(data.schema.get_field_index("time"), "time", data["time"].cast(pa.timestamp("ns")))
        pq.write_table(data, directory / f"{table}.parquet")


def function(name, arguments, call_id):
    return {"type": "function", "id": call_id,
            "function": {"name": name, "arguments": json.dumps(arguments)}}


class ScriptedModel:
    supports_call_turn = True
    actions = ("query_graph", "propose_seeds", "extend", "review", "audit", "submit",
               "conclude", "request_meta_review", "conclude", "answer")

    def __init__(self):
        self.trace = []
        self.refs = []

    def call_turn(self, messages, *, agent_id, tools, **kwargs):
        if len(self.trace) >= len(self.actions):
            raise AssertionError((agent_id, self.trace, messages[-1]["content"][-800:]))
        name = self.actions[len(self.trace)]
        self.trace.append((agent_id, name))
        if name == "propose_seeds":
            reply, = [msg for msg in messages if msg.get("tool_call_id") == "call-1"]
            edge, = json.loads(reply["content"])["result"]["edges"]
            assert (edge["caller"], edge["callee"]) == ("search", "rate")
            self.refs = edge["evidence_refs"]
            assert self.refs
        args = self.arguments(name)
        if name in ("answer", "request_meta_review"):
            assert not tools
            return {"content": json.dumps(args), "tool_calls": []}
        allowed = {item["function"]["name"] for item in tools}
        if name not in allowed:
            raise AssertionError((name, allowed, messages[-1]["content"][-800:]))
        return {"content": "", "tool_calls": [function(name, args, f"call-{len(self.trace)}")]}

    def arguments(self, name):
        refs = self.refs
        root = dict(service="rate", fault_kind="network_delay", evidence_refs=refs)
        impact = {"from": "rate", "to": "search", "evidence_refs": refs}
        symptom = dict(service="search", description="slow lookup", evidence_refs=refs)
        support = dict(verdict="support", evidence_refs=refs, reason="long RPC")
        source = dict(source_chain_id="S01-C01", source_revision=2, reason="reviewed")
        return {
            "query_graph": dict(component="rate", window="abnormal", direction="both", reason="inspect RPC"),
            "propose_seeds": dict(seeds=[dict(service="rate", reason="slow", evidence_refs=refs)],
                                  symptoms=[symptom], reason="one candidate"),
            "extend": dict(edge=impact, reason="caller waits on rate"),
            "review": dict(root=root, symptom=symptom, reason="review this path", fault_diagnosis=dict(
                observed_phenomenon="latency", missing_evidence="none", next_check="review",
                candidates=[dict(fault_kind="network_delay", status="plausible",
                                 reason="slow lookup", evidence_refs=refs)])),
            "audit": dict(component_verdict=dict(service="rate", **support),
                          fault_kind_verdict=dict(fault_kind="network_delay", **support),
                          edge_verdicts=[dict(edge_id="E01", assessed_direction=["rate", "search"],
                                              mechanism="waiting", scope="lookup", **support)],
                          score=0.9, doubts=[], recommendation="keep", reason="reviewed"),
            "submit": dict(reason="submit reviewed path"),
            "conclude": dict(branch_assessments=[dict(chain_id="S01-C01", revision=2, assessment="reviewed")],
                             confidence_scores=[], open_issues=[], termination_reason="covered"),
            "request_meta_review": dict(reason="check direction", request_meta_review=dict(
                question="Any competing path?", checks_already_done="caller and callee",
                expected_change="check for omissions", chain_id="S01-C01", evidence_refs=refs)),
            "answer": dict(root_causes=[dict(**root, **source)], propagation=[dict(**impact, **source)],
                           reason="callee latency propagated back to the caller"),
        }[name]


class EngineParity(unittest.TestCase):
    def test_review_recovery_and_replay(self):
        results = []
        with TemporaryDirectory() as tmp:
            case = Path(tmp) / "incident"
            write_fixture(case)
            for engine, run_case in (("native", native_case), ("langgraph", graph_case)):
                out = Path(tmp) / engine
                model = ScriptedModel()
                report = run_case(case, out, model, replace(CONFIG, engine=engine), "case_0001")
                self.assertEqual(report["status"], "completed", report["completion_reason"])
                self.assertEqual([name for _, name in model.trace], list(model.actions))
                self.assertEqual(report["budget"]["model_calls"], len(model.actions))
                self.assertEqual(len(report["recovery_history"]), 1)
                answer = json.loads((out / "agent_answer.json").read_text(encoding="utf-8"))
                self.assertEqual(answer, report["answer"])
                root, = answer["root_causes"]
                edge, = answer["propagation"]
                self.assertEqual((root["service"], root["fault_kind"]), ("rate", "network_delay"))
                self.assertEqual((edge["from"], edge["to"]), ("rate", "search"))
                self.assertEqual(report["prediction"]["service_edges"], [["rate", "search"]])
                proof = json.loads((out / "phase4_output/evidence_replay.json").read_text(encoding="utf-8"))
                self.assertEqual(set(proof), set(model.refs))
                self.assertTrue(proof and all(p["has_rows"] and p["kind"] == "trace" for p in proof.values()))
                # Evidence IDs are per-run UUIDs; compare the replayed queries and their outcomes.
                queries = sorted((p["kind"], p["sql"], p["has_rows"]) for p in proof.values())
                results.append((answer, queries, model.trace, report["counts"], report["budget"]))
        self.assertEqual(*results)

    def test_prompt_pairs(self):
        for language in ("zh", "en"):
            self.assertEqual(len(fault_kind_summary(language).splitlines()), 25)
            for role in ROLES:
                system, user = prompt(role, language)
                self.assertNotIn("{{fault_kind", system)
                self.assertIn("{{context}}", user)

    def test_graph_never_executes_calls_from_text(self):
        model = Mock()
        model.call_turn.return_value = {
            "content": json.dumps({"action": "tool", "tool": "query_graph",
                                   "args": {"component": "rate"}, "reason": "inspect"}),
            "tool_calls": [],
        }
        with TemporaryDirectory() as tmp:
            case = Path(tmp) / "incident"
            write_fixture(case)
            cfg = replace(CONFIG, engine="langgraph", max_json_retries=0)
            runtime = Runtime(case, Path(tmp) / "out", model, cfg, "case_0001")
            try:
                with self.assertRaisesRegex(StageFailure, "native tool call"):
                    run_turn(Session(runtime, "seed", "seed"), {}, ["propose_seeds"])
                model.call_turn.assert_called_once()
                self.assertEqual(runtime.budget.snapshot()["tool_calls"], 0)
            finally:
                runtime.tele.close()

    def test_graph_rejects_untrusted_calls(self):
        tools = [{"function": {"name": "read", "parameters": {"type": "object"}}}]
        inventory = function("inspect_telemetry", {"action": "inventory"}, "valid")
        self.assertEqual(checked_calls([inventory], [telemetry_tool_schema("inspect_telemetry")])[0]["id"], "valid")
        valid = function("read", {}, "id")
        for calls in ([], [valid, valid], [function("unknown", {}, "a")],
                      [function("read", {"action": "submit"}, "b")]):
            with self.assertRaises(ValueError):
                checked_calls(calls, tools)
