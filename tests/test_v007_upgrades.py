"""Offline unit tests covering all 9 v007 upgrades (A1-A3, B1-B3, C1-C3).

All tests run purely offline using synthetic Parquet/DuckDB fixtures or stub
models — zero real API calls and zero dataset peeking.
"""

from contextlib import contextmanager
from dataclasses import replace
import datetime as dt
import json
import os
from pathlib import Path
import tempfile
import threading
import types
import unittest
from unittest.mock import Mock, patch

import pyarrow as pa
import pyarrow.parquet as pq

from agents import l1, l2, loop, meta, synthesis
from agents.l1_frontier import BranchFrontier
from agents.tool_schemas import build_session_tools
from clients import minimax_client as mc
from clients.json_output import extract_json_object, parse_dsml_tool_calls, parse_model_json
import reference
from settings import CONFIG
from state import Budget, Records
from tools.telemetry import Telemetry


def _write_synthetic_case(case_dir: Path):
    """Create minimal valid 10-parquet synthetic case for offline tool testing."""
    t0 = dt.datetime(2026, 5, 1, 9, 0, 0, tzinfo=dt.timezone.utc)
    t1 = dt.datetime(2026, 5, 1, 9, 10, 0, tzinfo=dt.timezone.utc)
    n_times = [t0 + dt.timedelta(seconds=10 * i) for i in range(6)]
    a_times = [t1 + dt.timedelta(seconds=10 * i) for i in range(6)]

    # 1. metrics (gauge) - includes a trace-uninstrumented service "svc-store"
    pq.write_table(pa.table({
        "time": pa.array(n_times * 2, type=pa.timestamp("us", tz="UTC")),
        "service_name": ["svc-alpha"] * 6 + ["svc-store"] * 6,
        "metric": ["cpu.usage"] * 6 + ["io.latency"] * 6,
        "value": [10.0, 10.2, 9.8, 10.1, 9.9, 10.0] + [2.0, 2.1, 1.9, 2.0, 2.1, 1.9],
        "unit": ["%"] * 6 + ["ms"] * 6,
    }), case_dir / "normal_metrics.parquet")
    pq.write_table(pa.table({
        "time": pa.array(a_times * 2, type=pa.timestamp("us", tz="UTC")),
        "service_name": ["svc-alpha"] * 6 + ["svc-store"] * 6,
        "metric": ["cpu.usage"] * 6 + ["io.latency"] * 6,
        "value": [10.1, 10.0, 10.2, 9.9, 10.0, 10.1] + [20.0, 22.0, 25.0, 24.0, 26.0, 23.0],
        "unit": ["%"] * 6 + ["ms"] * 6,
    }), case_dir / "abnormal_metrics.parquet")

    # 2. metrics_sum (counter/sum)
    pq.write_table(pa.table({
        "time": pa.array(n_times, type=pa.timestamp("us", tz="UTC")),
        "service_name": ["svc-beta"] * 6,
        "metric": ["net.packets_dropped"] * 6,
        "value": [1.0, 2.0, 3.0, 4.0, 5.0, 6.0],
        "unit": ["1"] * 6,
    }), case_dir / "normal_metrics_sum.parquet")
    pq.write_table(pa.table({
        "time": pa.array(a_times, type=pa.timestamp("us", tz="UTC")),
        "service_name": ["svc-beta"] * 6,
        "metric": ["net.packets_dropped"] * 6,
        "value": [100.0, 200.0, 300.0, 400.0, 500.0, 600.0],
        "unit": ["1"] * 6,
    }), case_dir / "abnormal_metrics_sum.parquet")

    # 3. metrics_histogram (empty table to verify graceful skip in source="all")
    empty_hist = pa.table({
        "time": pa.array([], type=pa.timestamp("us", tz="UTC")),
        "service_name": pa.array([], type=pa.string()),
        "metric": pa.array([], type=pa.string()),
        "count": pa.array([], type=pa.int64()),
        "sum": pa.array([], type=pa.float64()),
        "unit": pa.array([], type=pa.string()),
    })
    pq.write_table(empty_hist, case_dir / "normal_metrics_histogram.parquet")
    pq.write_table(empty_hist, case_dir / "abnormal_metrics_histogram.parquet")

    # 4. traces: svc-alpha -> svc-a-quiet (normal in both) and svc-alpha -> svc-z-slow (10x slower + errors in abnormal)
    def make_traces(base_time, z_dur_ns, z_status):
        rows_t, rows_s, rows_tid, rows_sid, rows_pid, rows_dur, rows_op, rows_kind, rows_st = (
            [], [], [], [], [], [], [], [], []
        )
        for i in range(4):
            ts = base_time + dt.timedelta(seconds=i * 5)
            tid = f"tr-{base_time.minute}-{i}"
            # parent root on svc-alpha
            rows_t.append(ts); rows_s.append("svc-alpha"); rows_tid.append(tid)
            rows_sid.append(f"p-{i}"); rows_pid.append(""); rows_dur.append(10_000_000 + z_dur_ns)
            rows_op.append("GET /api"); rows_kind.append("SERVER"); rows_st.append("OK")
            # child 1: svc-a-quiet (stable 5ms, OK)
            rows_t.append(ts); rows_s.append("svc-a-quiet"); rows_tid.append(tid)
            rows_sid.append(f"ca-{i}"); rows_pid.append(f"p-{i}"); rows_dur.append(5_000_000)
            rows_op.append("GET /quiet"); rows_kind.append("SERVER"); rows_st.append("OK")
            # child 2: svc-z-slow
            rows_t.append(ts); rows_s.append("svc-z-slow"); rows_tid.append(tid)
            rows_sid.append(f"cz-{i}"); rows_pid.append(f"p-{i}"); rows_dur.append(z_dur_ns)
            rows_op.append("GET /slow"); rows_kind.append("SERVER"); rows_st.append(z_status)
        return pa.table({
            "time": pa.array(rows_t, type=pa.timestamp("us", tz="UTC")),
            "service_name": rows_s,
            "trace_id": rows_tid,
            "span_id": rows_sid,
            "parent_span_id": rows_pid,
            "duration": pa.array(rows_dur, type=pa.int64()),
            "span_name": rows_op,
            "attr.span_kind": rows_kind,
            "attr.status_code": rows_st,
        })

    pq.write_table(make_traces(t0, 5_000_000, "OK"), case_dir / "normal_traces.parquet")
    pq.write_table(make_traces(t1, 80_000_000, "ERROR"), case_dir / "abnormal_traces.parquet")

    # 5. logs (uses real column "message", NOT "body")
    pq.write_table(pa.table({
        "time": pa.array([t0], type=pa.timestamp("us", tz="UTC")),
        "service_name": ["svc-store"],
        "level": ["INFO"],
        "message": ["store started ok"],
        "trace_id": [""],
        "span_id": [""],
    }), case_dir / "normal_logs.parquet")
    pq.write_table(pa.table({
        "time": pa.array([t1], type=pa.timestamp("us", tz="UTC")),
        "service_name": ["svc-store"],
        "level": ["ERROR"],
        "message": ["store io stall detected"],
        "trace_id": [""],
        "span_id": [""],
    }), case_dir / "abnormal_logs.parquet")


class PillarAJsonAndToolsTests(unittest.TestCase):
    def test_a1_json_parser_handles_prose_fences_apostrophe_and_dsml(self):
        # Leading/trailing prose + fenced JSON (prefers last valid fence)
        text = (
            "我先参考示例 ```json\n{\"action\":\"old\"}\n``` 然后给出最终动作：\n"
            "```json\n{\"action\":\"stop\",\"disposition\":\"withdrawn\",\"reason\":\"it\\'s done\"}\n```\n谢谢。"
        )
        parsed = extract_json_object(text)
        self.assertEqual(parsed, {"action": "stop", "disposition": "withdrawn", "reason": "it's done"})

        # Prose around balanced depth-0 JSON object
        prose = '先说明 {placeholder}，最终输出：{"action":"submit","reason":"ok"} 以上。'
        self.assertEqual(parse_model_json(prose), {"action": "submit", "reason": "ok"})

        # DeepSeek DSML XML invoke fallback (fullwidth pipes)
        dsml = (
            "查询图邻居"
            "<｜DSML｜function_calls>"
            "<｜DSML｜invoke name=\"query_graph\">"
            "<｜DSML｜parameter name=\"component\" string=\"true\">svc-a</｜DSML｜parameter>"
            "<｜DSML｜parameter name=\"limit\" string=\"false\">10</｜DSML｜parameter>"
            "</｜DSML｜invoke>"
            "</｜DSML｜function_calls>"
        )
        calls = parse_dsml_tool_calls(dsml)
        self.assertEqual(calls, [{"name": "query_graph", "arguments": {"component": "svc-a", "limit": 10}}])
        converted = parse_model_json(dsml)
        self.assertEqual(converted["action"], "tool")
        self.assertEqual(converted["tool"], "query_graph")
        self.assertEqual(converted["args"], {"component": "svc-a", "limit": 10})

        # Truncated outer JSON MUST still fail (must NOT return nested inner {...})
        truncated = '{"action":"extend","edge":{"from":"A","to":"B"},"reason":"unclosed'
        with self.assertRaises(ValueError):
            parse_model_json(truncated)

        # Unclosed think MUST still raise RuntimeError
        with self.assertRaises(RuntimeError):
            parse_model_json("<think>partial")

    def test_a1_a2_parallel_tool_calls_and_strict_prefix_stability(self):
        recorded_requests = []

        class StubModel:
            supports_call_turn = True

            def __init__(self, turns):
                self._turns = list(turns)

            def call_turn(self, messages, *, tools=None, tool_choice=None, parallel_tool_calls=None,
                          response_format=None, agent_id=""):
                # Snapshot exact messages received on each call.
                recorded_requests.append((json.loads(json.dumps(messages)), tools, parallel_tool_calls))
                return self._turns.pop(0)

        turns = [
            # Turn 0: two parallel read-only tool calls in ONE model call
            {
                "content": "",
                "tool_calls": [
                    {"id": "tc_1", "type": "function",
                     "function": {"name": "inspect_telemetry", "arguments": '{"action":"components","reason":"list"}'}},
                    {"id": "tc_2", "type": "function",
                     "function": {"name": "read_fault_guide", "arguments": '{"fault_kinds":["cpu_stress"]}'}},
                ],
                "finish_reason": "tool_calls",
            },
            # Turn 1: single control action call
            {
                "content": "",
                "tool_calls": [
                    {"id": "tc_3", "type": "function",
                     "function": {"name": "stop", "arguments": '{"disposition":"withdrawn","reason":"done"}'}},
                ],
                "finish_reason": "tool_calls",
            },
            # Turn 2 (after control action accepted): another control action
            {
                "content": "",
                "tool_calls": [
                    {"id": "tc_4", "type": "function",
                     "function": {"name": "submit", "arguments": '{"reason":"ok"}'}},
                ],
                "finish_reason": "tool_calls",
            },
        ]
        with tempfile.TemporaryDirectory(prefix="rca_v007_mt_") as td:
            tele = Mock()
            tele.call.return_value = {"status": "ok", "services": ["svc-a"], "evidence_refs": []}
            rt = types.SimpleNamespace(
                cfg=CONFIG,
                model=StubModel(turns),
                budget=Budget(CONFIG),
                handle="h1",
                compact_catalog={"tables": {}, "windows": {}},
                provider_stop=threading.Event(),
                provider_failure=None,
                records=Records(Path(td)),
                tele=tele,
            )
            sess = loop.Session(rt, "l1", "l1:S1:C01", chain="S1-C01")
            sess.progress = Mock()
            ctx = {"mode": "investigate", "chain": {"chain_id": "S1-C01", "revision": 0, "nodes": ["svc-a"], "edges": []}}
            actions = ["choose_symptom", "extend", "fork", "backtrack", "review", "submit", "reseed", "stop"]

            act1 = sess.step(ctx, actions)
            self.assertEqual(act1["action"], "stop")
            # 2 model calls executed 2 tools (1 paid + 1 free read_fault_guide!) + 1 control action
            self.assertEqual(rt.budget.models, 2)
            self.assertEqual(rt.budget.tools, 1)  # read_fault_guide was free!
            tele.call.assert_called_once_with("inspect_telemetry", {"action": "components"})

            # Strict KV-prefix byte stability between turn 0 and turn 1
            msgs0, tools0, par0 = recorded_requests[0]
            msgs1, tools1, par1 = recorded_requests[1]
            self.assertTrue(par0)
            self.assertEqual(tools0, tools1)
            self.assertEqual(msgs1[:len(msgs0)], msgs0)
            # Every tool_call_id has a matching role="tool" message right after assistant
            self.assertEqual([m["role"] for m in msgs1], ["system", "user", "assistant", "tool", "tool", "user"])
            self.assertEqual([msgs1[3]["tool_call_id"], msgs1[4]["tool_call_id"]], ["tc_1", "tc_2"])

            # Next step() closes open control tool_call_id ("tc_3") cleanly before next user delta
            act2 = sess.step(ctx, actions)
            self.assertEqual(act2["action"], "submit")
            msgs2, _, _ = recorded_requests[2]
            self.assertEqual(msgs2[:len(msgs1)], msgs1)
            self.assertEqual(msgs2[-2]["role"], "tool")
            self.assertEqual(msgs2[-2]["tool_call_id"], "tc_3")
            self.assertEqual(json.loads(msgs2[-2]["content"])["status"], "accepted")

    def test_a2_compaction_resets_when_char_limit_exceeded(self):
        msgs_seen = []

        class StubModel:
            supports_call_turn = True

            def call_turn(self, messages, **kwargs):
                msgs_seen.append(len(messages))
                if len(msgs_seen) == 1:
                    return {
                        "content": "",
                        "tool_calls": [{"id": "c1", "type": "function",
                                        "function": {"name": "inspect_telemetry",
                                                     "arguments": '{"action":"components"}'}}],
                    }
                return {"content": "", "tool_calls": [{"id": "c2", "type": "function",
                                                       "function": {"name": "stop",
                                                                    "arguments": '{"disposition":"withdrawn","reason":"end"}'}}]}

        with tempfile.TemporaryDirectory(prefix="rca_v007_cmp_") as td:
            big_services = [f"svc-{i:04d}-" + ("x" * 200) for i in range(200)]
            tele = Mock()
            tele.call.return_value = {"status": "ok", "services": big_services, "evidence_refs": []}
            cfg = replace(CONFIG, multi_turn_compact_chars=32_000)
            rt = types.SimpleNamespace(
                cfg=cfg, model=StubModel(), budget=Budget(cfg), handle="h2",
                compact_catalog={"tables": {}, "windows": {}},
                provider_stop=threading.Event(), provider_failure=None,
                records=Records(Path(td)), tele=tele,
            )
            sess = loop.Session(rt, "l1", "l1:S1:C01", chain="S1-C01")
            sess.progress = Mock()
            ctx = {"mode": "investigate", "chain": {"chain_id": "S1-C01", "revision": 0, "nodes": ["svc-a"], "edges": []}}
            sess.step(ctx, ["stop"])
            # Second call triggered compaction back to fresh [system, user]
            self.assertEqual(msgs_seen, [2, 2])

    def test_a1_tool_schemas_have_zero_name_collision(self):
        tools = build_session_tools(
            {"inspect_telemetry": "", "query_telemetry": "", "analyze_metrics": "",
             "analyze_traces": "", "analyze_logs": "", "query_graph": "",
             "replay_evidence": "", "record_progress": "", "read_fault_guide": ""},
            ["choose_symptom", "extend", "fork", "backtrack", "review", "submit", "reseed", "stop"],
            role="l1",
        )
        names = [t["function"]["name"] for t in tools]
        self.assertEqual(len(names), len(set(names)))
        ext = next(t for t in tools if t["function"]["name"] == "extend")
        self.assertIn("edges", ext["function"]["parameters"]["properties"])

    def test_a3_compact_audit_two_writes_blob_dedup_and_thread_safe_context(self):
        with tempfile.TemporaryDirectory(prefix="rca_v007_audit_") as td:
            folder = Path(td) / "llm_calls"
            sys_text = "STATIC SYSTEM PROMPT " * 200
            tools_payload = [{"type": "function", "function": {"name": "demo"}}]
            with patch.object(mc, "_write_audit_json", wraps=mc._write_audit_json) as writes:
                for cid in ("call-a", "call-b"):
                    w = mc._AuditWriter(folder, cid, compact=True)
                    rec = {"call_id": cid, "audit_revision": 1, "status": "waiting_for_slot",
                           "system": sys_text, "tools": tools_payload, "user": "hello"}
                    w.write(rec)
                    rec.update(audit_revision=2, status="requesting")
                    w.write(rec)
                    rec.update(audit_revision=3, status="response_received")
                    w.write(rec)
                    rec.update(audit_revision=4, status="completed", audit_final=True, answer="{}")
                    w.write(rec, final=True)
            # Exactly 2 atomic JSON writes per call (start stub + terminal snapshot)
            self.assertEqual(writes.call_count, 4)
            # Identical system & tools deduplicated into only 2 blob files total across both calls
            blobs = list((folder / "_blobs").glob("*.json"))
            self.assertEqual(len(blobs), 2)
            # Raw final file omits inline system/tools, while read_audit_record hydrates both
            raw = json.loads((folder / "call-a.json").read_text(encoding="utf-8"))
            self.assertNotIn("system", raw)
            self.assertNotIn("tools", raw)
            hydrated = mc.read_audit_record(folder / "call-a.json")
            self.assertEqual(hydrated["system"], sys_text)
            self.assertEqual(hydrated["tools"], tools_payload)

            # Retry jitter stays within [0.8x, 1.3x]
            for _ in range(20):
                d = mc._retry_delay(2, 32, 2, jitter=True)
                self.assertGreaterEqual(d, 8 * 0.8)
                self.assertLessEqual(d, 8 * 1.3)
            self.assertEqual(mc._retry_delay(2, 32, 2, jitter=False), 8)

    def test_a3_model_does_not_mutate_per_case_env(self):
        fake = Mock(chat=Mock(return_value='{"action":"stop"}'))
        with patch.dict(os.environ, {"PEARLRCA_CASE_NAME": "outer", "PEARLRCA_RUN_STAGE": "outer_stage"}, clear=False), \
             patch.object(reference, "load_project_client", return_value=fake) as loader:
            m = reference.Model(Path("out-case-x"), "secret-case-x", "att-x", cfg=CONFIG)
            m.call("sys", "usr", agent_id="meta:arbitrate")
            self.assertEqual(os.environ["PEARLRCA_CASE_NAME"], "outer")
            self.assertEqual(os.environ["PEARLRCA_RUN_STAGE"], "outer_stage")
            ctx = loader.call_args.kwargs["runtime_context"]
            self.assertEqual(ctx["case_name"], "secret-case-x")
            self.assertTrue(ctx["compact_audit"])
            self.assertTrue(ctx["retry_jitter"])
            self.assertEqual(fake.chat.call_args.kwargs["stage"], "meta")


class PillarBSoundnessAndSchemaTests(unittest.TestCase):
    def test_b1_direction_mismatch_unknown_caught_and_blocked_until_forward_support(self):
        rt = types.SimpleNamespace(
            names={"A", "B"},
            refs=lambda vals, avail, empty=False: list(vals),
            tele=types.SimpleNamespace(
                evidence=lambda r: {"kind": "trace", "sql": "SELECT 1 FROM abnormal_traces", "rows": [{"x": 1}]},
                validated_evidence=lambda r, cache=None: ({}, "SELECT 1", {"abnormal_traces"}),
            ),
        )
        case = types.SimpleNamespace(rt=rt)
        snap_mismatch = {
            "chain": {"chain_id": "C1", "revision": 1, "nodes": ["A", "B"], "edges": [{"from": "A", "to": "B"}]},
            "allowed_evidence_refs": ["E1", "E2"],
            "reviews": [{
                "review_id": "C1-R01", "status": "reviewed", "revision": 1,
                "edge_verdicts": [{
                    "from": "A", "to": "B", "verdict": "unknown",
                    "assessed_direction": ["B", "A"], "assessed_verdict": "unknown",
                    "direction_mismatch": True, "evidence_refs": ["E1"], "reason": "reverse looks plausible",
                }],
            }],
        }
        conflicts = synthesis._edge_conflicts([snap_mismatch])
        self.assertEqual(len(conflicts), 1)
        self.assertEqual(conflicts[0]["kind"], "direction_mismatch")

        # Even WITH conflict_resolution, unresolved direction_mismatch is blocked without forward support!
        draft = {
            "root_causes": [],
            "propagation": [{
                "from": "A", "to": "B", "source_chain_id": "C1", "source_revision": 1,
                "evidence_refs": ["E2"], "reason": "try exporting anyway",
                "conflict_resolution": {"conflict_ids": ["C1-R01:E01"], "basis": "new_evidence", "evidence_refs": ["E2"]},
            }],
            "reason": "draft",
        }
        _, errors, _ = synthesis.check_draft(case, draft, [snap_mismatch], case_evidence_refs=["E1", "E2"])
        self.assertTrue(any("direction_mismatch" in e["message"] for e in errors))

        # Once a reviewed snapshot explicitly supports A -> B forward (direction_mismatch=False), it succeeds with conflict_resolution.
        snap_supported = {
            "chain": {"chain_id": "C1", "revision": 2, "nodes": ["A", "B"], "edges": [{"from": "A", "to": "B"}]},
            "allowed_evidence_refs": ["E1", "E2"],
            "reviews": [{
                "review_id": "C1-R02", "status": "reviewed", "revision": 2,
                "edge_verdicts": [{
                    "from": "A", "to": "B", "verdict": "support",
                    "assessed_direction": ["A", "B"], "assessed_verdict": "support",
                    "direction_mismatch": False, "evidence_refs": ["E2"], "reason": "confirmed forward",
                }],
            }],
        }
        _, errors_ok, _ = synthesis.check_draft(
            case, draft, [snap_mismatch, snap_supported], case_evidence_refs=["E1", "E2"]
        )
        self.assertEqual(errors_ok, [])

    def test_b2_dynamic_compact_catalog_uses_real_columns_and_dedups_abnormal(self):
        with tempfile.TemporaryDirectory(prefix="rca_v007_cat_") as td:
            cdir, odir = Path(td) / "case", Path(td) / "out"
            cdir.mkdir()
            _write_synthetic_case(cdir)
            tele = Telemetry(cdir, odir)
            compact = loop.build_compact_catalog(tele.catalog)
            log_cols = compact["tables"]["normal_logs"]["columns"]
            self.assertIn("message", log_cols)
            self.assertNotIn("body", log_cols)
            trace_cols = compact["tables"]["normal_traces"]["columns"]
            self.assertIn("attr.span_kind", trace_cols)
            self.assertIn("attr.status_code", trace_cols)
            self.assertEqual(compact["tables"]["abnormal_logs"]["same_schema_as"], "normal_logs")
            # Quoted "window" alias and DuckDB analytical window functions validate cleanly
            sql = 'SELECT \'normal\' AS "window", service_name, STRING_AGG(span_name, \',\') AS ops, COUNT(*) OVER (PARTITION BY service_name) AS n FROM normal_traces GROUP BY "window", service_name'
            pub, used = tele.validate(sql)
            self.assertEqual(used, {"normal_traces"})
            self.assertIn("normal_traces", pub)

    def test_b3_prompt_sizes_slimmed_and_free_fault_guide_toggle(self):
        loop.prompt.cache_clear()
        for role, max_bytes in (("l1", 12_000), ("l2", 8_000), ("meta", 8_000), ("synthesis", 8_000)):
            raw = (loop.PROMPT_DIR / f"{role}_runtime.md").read_text(encoding="utf-8-sig")
            self.assertLess(len(raw.encode("utf-8")), max_bytes, f"{role}_runtime.md should stay slim")
        for free_flag, expected in ((True, 0), (False, 1)):
            cfg = replace(CONFIG, free_fault_guide=free_flag)
            rt = types.SimpleNamespace(cfg=cfg, model=Mock(), budget=Budget(cfg),
                                       handle="fg", records=Mock(), tele=Mock())
            sess = loop.Session(rt, "l1", "l1:S1:C01")
            sess.progress = Mock()
            sess._tool({"tool": "read_fault_guide", "args": {"fault_kinds": ["network_loss"]}})
            self.assertEqual(rt.budget.tools, expected)


class PillarCObservationAndOrchestrationTests(unittest.TestCase):
    def test_c1_c2_metrics_all_graph_compare_coverage_and_anomaly_frontier(self):
        with tempfile.TemporaryDirectory(prefix="rca_v007_syn_") as td:
            cdir, odir = Path(td) / "case", Path(td) / "out"
            cdir.mkdir()
            _write_synthetic_case(cdir)
            tele = Telemetry(cdir, odir)

            # C2: analyze_metrics(source="all", operation="rank")
            mres = tele.call("analyze_metrics", {"operation": "rank", "source": "all"})
            self.assertEqual(mres["status"], "ok")
            self.assertEqual(set(mres["sources"].keys()), {"metrics", "metrics_sum", "metrics_histogram"})
            self.assertEqual(mres["sources"]["metrics_histogram"]["status"], "empty_table")
            self.assertEqual(len(mres["evidence_refs"]), 2)
            # Dynamic prefixes derived from metric names (no hardcoded names)
            self.assertIn("io", mres["prefix_groups"])
            self.assertIn("net", mres["prefix_groups"])
            # Every returned evidence ref replays cleanly against original Parquet tables!
            for ref in mres["evidence_refs"]:
                rep = tele.call("replay_evidence", {"evidence_ref": ref})
                self.assertEqual(rep["status"], "ok")

            # C2: query_graph(window="both", include_compare=True)
            gres = tele.call("query_graph", {"component": "svc-alpha", "window": "both", "direction": "outgoing"})
            self.assertEqual(gres["status"], "ok")
            cmps = gres["edge_comparisons"]
            self.assertEqual(cmps[0]["callee"], "svc-z-slow")
            self.assertTrue(cmps[0]["has_anomaly"])
            self.assertFalse(cmps[1]["has_anomaly"])
            self.assertGreater(cmps[0]["anomaly_score"], cmps[1]["anomaly_score"])

            # C1: BranchFrontier ranks anomalous late-alphabet svc-z-slow ahead of quiet svc-a-quiet (direction-neutral)
            frontier = BranchFrontier()
            frontier.observe("S1-C01", 0, {"component": "svc-alpha", "window": "both"}, gres)
            chain = {"chain_id": "S1-C01", "revision": 0, "nodes": ["svc-alpha"], "edges": [],
                     "status": "exploring", "target_symptom": None}
            view = frontier.summary(chain, [chain], [], set(gres["evidence_refs"]))
            self.assertEqual([it["neighbor"] for it in view["items"]], ["svc-z-slow", "svc-a-quiet"])
            # Reverse direction (starting at svc-z-slow) gets the same undirected anomaly metadata!
            rev_chain = {"chain_id": "S2-C01", "revision": 0, "nodes": ["svc-z-slow"], "edges": [],
                         "status": "exploring", "target_symptom": None}
            rev_view = frontier.summary(rev_chain, [rev_chain], [], set(gres["evidence_refs"]))
            self.assertTrue(rev_view["items"][0]["has_observed_edge_anomaly"])

            # C2: component_trace_coverage when service has 0 trace spans
            empty_g = tele.call("query_graph", {"component": "svc-store", "window": "both"})
            self.assertEqual(empty_g["edges"], [])
            cov = empty_g["component_trace_coverage"]
            self.assertEqual(cov["normal_spans"], 0)
            self.assertEqual(cov["abnormal_spans"], 0)
            self.assertIn("abnormal_metrics", cov["present_in_tables"])
            self.assertIn("abnormal_logs", cov["present_in_tables"])

    def test_b1_frontier_suggest_reverse_stays_unverified_pending(self):
        frontier = BranchFrontier()
        frontier.observe("C1", 0, {"component": "B"}, {
            "status": "ok",
            "edges": [{"caller": "A", "callee": "B", "window": "abnormal", "evidence_refs": ["E1"]}],
        })
        frontier.suggest_reverse("B", "A", "C1-R01", "B wait delayed A", evidence_refs=["E1"])
        chain = {"chain_id": "C2", "revision": 0, "nodes": ["B"], "edges": [], "status": "exploring"}
        view = frontier.summary(chain, [chain], [], {"E1"})
        item = view["items"][0]
        self.assertEqual(item["status"], "pending")
        self.assertIsNone(item["review_verdict"])
        self.assertEqual(item["reverse_suggestions"][0]["verified"], False)
        self.assertEqual(item["reverse_suggestions"][0]["review_id"], "C1-R01")

    def test_c3_batch_extend_and_choice_id_resolution(self):
        with tempfile.TemporaryDirectory(prefix="rca_v007_ext_") as td:
            rt = types.SimpleNamespace(
                cfg=CONFIG,
                model=Mock(),
                budget=Budget(CONFIG),
                handle="bx",
                compact_catalog={},
                catalog={"tables": {}},
                names={"A", "B", "C", "D"},
                service=lambda n: n,
                refs=lambda vals, avail, empty=False: list(vals),
                preview=lambda ids: {},
                records=Records(Path(td)),
                provider_stop=threading.Event(),
                provider_failure=None,
                tele=types.SimpleNamespace(evidence=lambda r: {"details": {"tool": "query_graph"}}),
            )
            sess = loop.Session(rt, "l1", "l1:S1:S1-C01", chain="S1-C01", inherited={"E1", "E2"})
            sess.neighbors[("A", "B")] = [{"caller": "A", "callee": "B", "window": "abnormal", "evidence_refs": ["E1"]}]
            sess.neighbors[("B", "C")] = [{"caller": "B", "callee": "C", "window": "abnormal", "evidence_refs": ["E2"]}]
            offered = sess.evidence_choices.available(sess.seen)
            rev_map = {ref: cid for cid, ref in offered.items()}
            resolved, used = sess.resolve_l1_choices({
                "action": "extend",
                "edges": [
                    {"from": "A", "to": "B", "evidence_choice_ids": [rev_map["E1"]]},
                    {"from": "B", "to": "C", "evidence_choice_ids": [rev_map["E2"]]},
                ],
                "reason": "batch 2 hops",
            }, offered)
            self.assertEqual(resolved["edges"][0]["evidence_refs"], ["E1"])
            self.assertEqual(resolved["edges"][1]["evidence_refs"], ["E2"])
            self.assertEqual(len(used), 2)

            # Run walk_step with batched 2-edge extend
            chain = {
                "chain_id": "S1-C01", "l1_id": "l1:S1", "l2_id": "l2:S1-C01",
                "seed": {"seed_id": "S1", "service": "A", "evidence_refs": ["E1"]},
                "revision": 0, "nodes": ["A"], "edges": [], "root": None, "fault_diagnosis": None,
                "target_symptom": {"service": "C", "description": "slow", "evidence_refs": ["E2"]},
                "symptom": None, "status": "exploring", "reviews": [], "last_review": None,
                "reviewed_checkpoint": None, "submitted_checkpoint": None, "decisions": [],
                "reason": "", "feedback": None,
            }
            sess.step = Mock(return_value=resolved)
            case = types.SimpleNamespace(
                cfg=CONFIG, rt=rt, chains={"S1-C01": chain}, families={"S1": ["S1-C01"]},
                walkers={"S1-C01": sess}, symptoms=[],
                symptom_snapshot=lambda seen=None: [],
                register_symptoms=lambda rows, s, chain=None: {"symptom_indices": [], "annotation_errors": []},
            )
            l1.walk_step(case, chain)
            self.assertEqual(chain["nodes"], ["A", "B", "C"])
            self.assertEqual(len(chain["edges"]), 2)
            self.assertEqual(chain["revision"], 1)

    def test_c2_c3_l2_incremental_reuse_and_modality_coverage_and_reverse_feedback(self):
        with tempfile.TemporaryDirectory(prefix="rca_v007_l2_") as td:
            rt = types.SimpleNamespace(
                cfg=CONFIG,
                budget=Budget(CONFIG),
                records=Records(Path(td)),
                catalog={"tables": {
                    "normal_metrics": {"row_count": 10},
                    "abnormal_metrics": {"row_count": 10},
                    "normal_logs": {"row_count": 5},
                    "abnormal_logs": {"row_count": 5},
                    "normal_metrics_histogram": {"row_count": 0},
                }},
                refs=lambda vals, avail, empty=False: list(vals),
                preview=lambda ids: {},
                tele=types.SimpleNamespace(
                    validated_evidence=lambda r, cache=None: ({}, "SELECT 1", {"abnormal_traces"}),
                ),
            )
            frontier = BranchFrontier()
            walker_qh = loop.QueryHistory()
            walker_qh.remember(("analyze_metrics", "{}"), "analyze_metrics", {"source": "metrics", "operation": "rank"},
                               {"status": "ok", "rows": [], "evidence_refs": ["E1"]}, "l1:S1:C1")
            reviewer = Mock()
            reviewer.id, reviewer.seen, reviewer.history = "l2:C1", set(), []
            reviewer.query_history = loop.QueryHistory()
            captured_ctx = {}

            def fake_step(ctx, actions, slot=None):
                captured_ctx.update(ctx)
                return {
                    "action": "audit",
                    "reason": "reuse E01 and flag E02 reversed",
                    "component_verdict": {"service": "A", "verdict": "support", "evidence_refs": ["E1"], "reason": "ok"},
                    "fault_kind_verdict": {"fault_kind": None, "verdict": "unknown", "evidence_refs": [], "reason": "none"},
                    "edge_verdicts": [
                        {"edge_id": "E01", "reuse_previous_support": True},
                        {"edge_id": "E02", "assessed_direction": ["C", "B"], "verdict": "support",
                         "mechanism": "wait", "scope": "GET /x", "evidence_refs": ["E2"], "reason": "reversed"},
                    ],
                    "score": 0.6,
                    "doubts": [],
                    "recommendation": "backtrack",
                }

            reviewer.step.side_effect = fake_step
            chain = {
                "chain_id": "C1", "l1_id": "l1:S1", "revision": 2,
                "seed": {"seed_id": "S1", "service": "A"},
                "nodes": ["A", "B", "C"], "root": None,
                "edges": [
                    {"from": "A", "to": "B", "evidence_refs": ["E1"]},
                    {"from": "B", "to": "C", "evidence_refs": ["E2"]},
                ],
                "reviews": [{"review_id": "C1-R01", "status": "reviewed", "revision": 1}],
                "reviewed_checkpoint": {
                    "chain": {"chain_id": "C1", "revision": 1, "nodes": ["A", "B"],
                              "edges": [{"from": "A", "to": "B", "evidence_refs": ["E1"]}]},
                    "review": {
                        "review_id": "C1-R01", "status": "reviewed", "revision": 1,
                        "edge_verdicts": [{
                            "edge_id": "E01", "from": "A", "to": "B", "verdict": "support",
                            "assessed_direction": ["A", "B"], "assessed_verdict": "support",
                            "direction_mismatch": False, "mechanism": "latency_wait",
                            "scope": "GET /a", "evidence_refs": ["E1"], "reason": "verified earlier",
                        }],
                    },
                },
            }
            case = types.SimpleNamespace(
                rt=rt,
                reviewers={"C1": reviewer},
                walkers={"C1": types.SimpleNamespace(seen={"E1", "E2"}, query_history=walker_qh)},
                branch_frontiers={"S1": frontier},
                symptom_snapshot=lambda seen=None: [],
            )
            l2.audit(case, chain, {"evidence_refs": ["E2"]})
            # Generic modality coverage shows logs unqueried, empty histogram omitted
            cov = captured_ctx["origin_modality_coverage"]
            self.assertEqual(cov["queried_tables"], ["abnormal_metrics", "normal_metrics"])
            self.assertEqual(cov["unqueried_nonempty_tables"], ["abnormal_logs", "normal_logs"])
            # Reusable prefix expanded to full canonical record
            ev0, ev1 = chain["last_review"]["edge_verdicts"]
            self.assertEqual(ev0["verdict"], "support")
            self.assertEqual(ev0["reused_from_review_id"], "C1-R01")
            self.assertEqual(ev0["mechanism"], "latency_wait")
            self.assertEqual(chain["last_review"]["supported_prefix"], ["A", "B"])
            # Reverse-edge hint queued onto BranchFrontier
            self.assertTrue(ev1["direction_mismatch"])
            self.assertIn(("C", "B"), frontier._reverse_hints)

    def test_c3_meta_symptom_reach_summary_and_synthesis_brief_reason(self):
        frontier = BranchFrontier()
        frontier.observe("C1", 0, {"component": "A"}, {
            "status": "ok",
            "edges": [{"caller": "A", "callee": "Z", "window": "abnormal", "evidence_refs": ["E2"]}],
        })
        chain = {
            "chain_id": "C1", "revision": 1, "nodes": ["A"], "edges": [], "status": "submitted",
            "target_symptom": {"service": "A", "description": "err", "evidence_refs": ["E1"]},
            "reviews": [{"revision": 1, "status": "reviewed",
                         "component_verdict": {"verdict": "support", "evidence_refs": ["E1"]},
                         "edge_verdicts": []}],
        }
        case = types.SimpleNamespace(
            chains={"C1": chain},
            families={"S1": ["C1"]},
            branch_frontiers={"S1": frontier},
            meta=types.SimpleNamespace(seen={"E1", "E2"}),
            symptoms=[
                {"service": "A", "description": "err", "evidence_refs": ["E1"]},
                {"service": "Z", "description": "slow", "evidence_refs": ["E2"]},
            ],
        )
        summary = meta.symptom_reach_summary(case)
        self.assertEqual(len(summary), 2)
        self.assertTrue(summary[0]["reached_by_supported_chain"])
        self.assertFalse(summary[1]["reached_by_supported_chain"])
        self.assertEqual(summary[1]["pending_frontier_edges_count"], 1)

        # Synthesis 360-char excerpt mode preserves up to 360 chars without truncation
        text_300 = "甲" * 300
        self.assertFalse(synthesis._brief_reason(text_300, max_chars=CONFIG.synthesis_brief_reason_chars)["summary_truncated"])
        self.assertTrue(synthesis._brief_reason("甲" * 400, max_chars=CONFIG.synthesis_brief_reason_chars)["summary_truncated"])
        self.assertEqual(CONFIG.synthesis_lookup_max, 3)


if __name__ == "__main__":
    unittest.main()
