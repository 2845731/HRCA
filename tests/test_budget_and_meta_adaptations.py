"""Offline unit tests for Seed cap, L1 graceful budget closure, Meta pagination tolerance, and resume compatibility."""

import copy
from dataclasses import replace
import json
from pathlib import Path
import tempfile
import threading
import types
import unittest
from unittest.mock import Mock, patch

from agents import l1, l2, loop, meta, seed
import batch_resume
import llm_config
import run as run_mod
from settings import CONFIG
from state import Budget, Records
from workflow import Incident


class FakeTelemetry:
    def __init__(self):
        self.catalog = {"tables": {"abnormal_traces": {"row_count": 5, "columns": {"time": "TIMESTAMP"}}}, "windows": {}}
        self.items = {
            "E-seed": {"kind": "trace", "sql": "SELECT 1 FROM abnormal_traces", "rows": [{"s": "svc-a"}]},
            "E-ab": {"kind": "trace", "sql": "SELECT 2 FROM abnormal_traces", "rows": [{"s": "svc-b"}]},
        }

    def service_names(self):
        return {"svc-a", "svc-b"}

    def evidence(self, ref):
        return self.items[ref]

    def validated_evidence(self, ref, cache=None):
        item = self.items[ref]
        return item["kind"], item["sql"], ["abnormal_traces"]

    def check_current(self):
        return None

    def call(self, name, args):
        return {"status": "ok", "rows": [{"s": "svc-a"}], "evidence_refs": ["E-seed"]}


class SeedAndL1SoftBudgetTests(unittest.TestCase):
    def _make_runtime(self, td, cfg, model):
        rt = loop.Runtime.__new__(loop.Runtime)
        rt.cfg = cfg
        rt.model = model
        rt.handle = "case_0001"
        rt.provider_failure = None
        rt.provider_stop = threading.Event()
        rt.evidence_choices = loop.EvidenceChoices(rt.handle)
        rt.records = Records(Path(td))
        rt.budget = Budget(cfg)
        rt.tele = FakeTelemetry()
        rt.names = rt.tele.service_names()
        rt.catalog = rt.tele.catalog
        rt.compact_catalog = loop.build_compact_catalog(rt.catalog)
        return rt

    def test_seed_round_cap_forces_propose_seeds_and_resets_for_supplement(self):
        with tempfile.TemporaryDirectory(prefix="rca_seed_cap_") as td:
            cfg = replace(CONFIG, seed_max_model_calls=3, native_tool_calls=False, multi_turn_messages=False)
            seen_final_flags = []
            responses = [
                # Turn 1: tool call (ok)
                {"action": "tool", "tool": "inspect_telemetry", "args": {"action": "rows", "table": "abnormal_traces"}, "reason": "r1"},
                # Turn 2: tool call (ok)
                {"action": "tool", "tool": "analyze_traces", "args": {"operation": "operations_compare"}, "reason": "r2"},
                # Turn 3 (cap=3 -> final_action_only=True): proposes seed
                {
                    "action": "propose_seeds",
                    "seeds": [{"service": "svc-a", "evidence_refs": ["E-seed"], "reason": "candidate"}],
                    "symptoms": [{"service": "svc-a", "description": "slow", "evidence_refs": ["E-seed"]}],
                    "reason": "done initial",
                },
            ]

            class StubModel:
                supports_call_turn = False

                def call(self, system, user, *, agent_id=""):
                    seen_final_flags.append('"final_action_only":true' in user or '"final_action_only": true' in user)
                    return responses.pop(0)

            rt = self._make_runtime(td, cfg, StubModel())
            case = Incident.__new__(Incident)
            case.rt, case.cfg, case.out = rt, cfg, Path(td)
            case.seeds, case.symptoms, case.requests, case.rounds = [], [], [], []
            case.active_seed_ids = set()
            case.seed_agent = loop.Session(rt, "seed", "seed")
            case.seed_agent.progress = Mock()
            case.register_symptoms = lambda rows, sess, **kw: {"symptom_indices": [], "annotation_errors": []}

            fresh = seed.seed_round(case, [])
            self.assertEqual(len(fresh), 1)
            self.assertEqual(seen_final_flags, [False, False, True])
            self.assertTrue(case.seed_agent.seed_round_cap_reached)
            self.assertEqual(case.seed_agent.seed_round_calls, 3)

            # Next supplement round gets a fresh counter (not stuck at 3).
            case.seed_agent.seed_round_calls = 99
            responses.append({
                "action": "propose_seeds",
                "seeds": [],
                "symptoms": [],
                "reason": "no new candidate for Q001",
            })
            req = {"request_id": "Q001", "reason": "check other", "evidence_refs": ["E-seed"]}
            case.requests.append(req)
            case.resolve_request = Mock()
            seen_final_flags.clear()
            seed.seed_round(case, [req])
            self.assertEqual(seen_final_flags, [False])
            self.assertEqual(case.seed_agent.seed_round_calls, 1)

    def test_l1_reserved_review_audit_response_gracefully_closes_when_free_budget_is_zero(self):
        with tempfile.TemporaryDirectory(prefix="rca_l1_graceful_") as td:
            cfg = replace(
                CONFIG,
                max_model_calls=20,
                meta_reserve=6,
                meta_synthesis_reserve=5,
                reseed_model_reserve=0,
                seed_rounds=0,
                native_tool_calls=False,
                multi_turn_messages=False,
                l1_unreviewed_soft_model_calls=None,
                l1_chain_soft_model_calls=None,
            )
            calls_log = []
            review_action = {
                "action": "review",
                "root": {"service": "svc-a", "fault_kind": "network_delay", "evidence_refs": ["E-seed"]},
                "fault_diagnosis": {
                    "observed_phenomenon": "latency jump",
                    "candidates": [{"fault_kind": "network_delay", "status": "plausible", "reason": "slow", "evidence_refs": ["E-seed"]}],
                    "missing_evidence": "none",
                    "next_check": "done",
                },
                "symptom": None,
                "reason": "send for L2 audit",
            }
            audit_action = {
                "action": "audit",
                "edge_verdicts": [],
                "component_verdict": {"service": "svc-a", "verdict": "support", "reason": "supported", "evidence_refs": ["E-seed"]},
                "fault_kind_verdict": {"fault_kind": "network_delay", "verdict": "support", "reason": "supported", "evidence_refs": ["E-seed"]},
                "score": 0.9,
                "doubts": [],
                "recommendation": "keep",
                "reason": "verified",
            }
            submit_action = {"action": "submit", "reason": "submit audited chain"}
            queue = [review_action, audit_action, submit_action]

            class StubModel:
                supports_call_turn = False

                def call(self, system, user, *, agent_id=""):
                    calls_log.append((agent_id, '"final_action_only":true' in user or '"final_action_only": true' in user))
                    return queue.pop(0)

            rt = self._make_runtime(td, cfg, StubModel())
            case = Incident.__new__(Incident)
            case.rt, case.cfg, case.out = rt, cfg, Path(td)
            case.seeds, case.symptoms, case.requests, case.rounds = [], [], [], []
            case.chains, case.walkers, case.reviewers, case.families = {}, {}, {}, {}
            case.branch_frontiers, case.frontier_dispatches = {}, {}
            case.investigation_stops = []
            case.reseed_events = None
            case.seed_agent = loop.Session(rt, "seed", "seed")

            seed_obj = {"seed_id": "S01", "service": "svc-a", "reason": "root", "evidence_refs": ["E-seed"], "round": 1}
            chain = l1.make_chain(case, seed_obj, 1)
            self.assertTrue(rt.budget.reserve(chain["chain_id"]))
            self.assertEqual(rt.budget.holds[chain["chain_id"]], {"review", "audit", "response"})

            # Exhaust ALL free investigation budget before L1 ever reviews!
            rt.budget.models = cfg.max_model_calls - cfg.meta_reserve - 3
            self.assertEqual(rt.budget._free(), 0)

            # Step 1: L1 gets its reserved "review" turn -> dispatches L2 audit on reserved "audit" turn.
            l1.walk_step(case, chain)
            self.assertEqual(chain["status"], "exploring")
            self.assertEqual(chain["last_review"]["status"], "reviewed")
            self.assertEqual(rt.budget.holds[chain["chain_id"]], {"response"})

            # Step 2: L1 gets its reserved "response" turn -> submits cleanly!
            l1.walk_step(case, chain)
            self.assertEqual(chain["status"], "submitted")
            self.assertEqual(calls_log, [
                ("l1:S01:S01-C01", True),
                ("l2:S01-C01", True),
                ("l1:S01:S01-C01", True),
            ])

    def test_l1_unreviewed_soft_cap_triggers_final_review_actions(self):
        with tempfile.TemporaryDirectory(prefix="rca_l1_soft_") as td:
            cfg = replace(
                CONFIG,
                l1_unreviewed_soft_model_calls=2,
                l1_chain_soft_model_calls=10,
                native_tool_calls=False,
                multi_turn_messages=False,
            )
            captured_allowed = []
            queue = [
                {"action": "tool", "tool": "inspect_telemetry", "args": {"action": "rows", "table": "abnormal_traces"}, "reason": "t1"},
                {"action": "stop", "disposition": "insufficient_evidence", "reason": "close on soft cap"},
            ]

            class StubModel:
                supports_call_turn = False

                def call(self, system, user, *, agent_id=""):
                    # Capture allowed_control_actions from serialized payload
                    for marker in ('"allowed_control_actions":', '"allowed_control_actions": '):
                        if marker in user:
                            part = user.split(marker, 1)[1]
                            arr = part[: part.index("]") + 1]
                            captured_allowed.append(json.loads(arr))
                            break
                    return queue.pop(0)

            rt = self._make_runtime(td, cfg, StubModel())
            case = Incident.__new__(Incident)
            case.rt, case.cfg, case.out = rt, cfg, Path(td)
            case.seeds, case.symptoms, case.requests, case.rounds = [], [], [], []
            case.chains, case.walkers, case.reviewers, case.families = {}, {}, {}, {}
            case.branch_frontiers, case.frontier_dispatches = {}, {}
            case.investigation_stops = []
            seed_obj = {"seed_id": "S01", "service": "svc-a", "reason": "root", "evidence_refs": ["E-seed"], "round": 1}
            chain = l1.make_chain(case, seed_obj, 1)
            rt.budget.reserve(chain["chain_id"])

            l1.walk_step(case, chain)
            self.assertEqual(chain["status"], "insufficient_evidence")
            # Turn 1 allowed all actions; Turn 2 (soft cap=2) restricted to review/reseed/stop!
            self.assertIn("extend", captured_allowed[0])
            self.assertEqual(captured_allowed[1], ["review", "reseed", "stop"])


class MetaPaginationToleranceTests(unittest.TestCase):
    def test_meta_hides_exhausted_pages_and_snaps_invalid_offset(self):
        with tempfile.TemporaryDirectory(prefix="rca_meta_page_") as td:
            cfg = replace(CONFIG, branch_frontier_summary_limit=2, native_tool_calls=False, multi_turn_messages=False)
            case = Incident.__new__(Incident)
            case.cfg, case.out = cfg, Path(td)
            case.seeds, case.requests, case.rounds = [], [], []
            case.chains, case.families, case.branch_frontiers = {}, {}, {}
            case.followups, case.investigation_stops = [], []
            case.recovery_history, case.finalize_only = [], False
            case.meta_conclusion = {}
            # 3 symptoms with page size 2 -> pages are offset 0 (shown initially) and offset 2 (unvisited)
            case.symptoms = [
                {"service": f"svc-{i}", "description": f"err {i}", "evidence_refs": ["E-seed"], "symptom_index": i}
                for i in range(3)
            ]
            rt = loop.Runtime.__new__(loop.Runtime)
            rt.cfg, rt.handle, rt.budget = cfg, "case_0001", Budget(cfg)
            rt.records = Records(Path(td))
            rt.tele = FakeTelemetry()
            rt.compact_catalog, rt.provider_stop, rt.provider_failure = {}, threading.Event(), None
            rt.model = Mock()
            case.rt = rt
            case.meta = loop.Session(rt, "meta", "meta:arbitrate")
            case.meta.progress = Mock()

            seen_actions = []
            seen_notices = []
            replies = [
                # Turn 1: model passes misaligned offset=1 -> should auto-snap to offset=2 without rejection!
                {"action": "view_symptoms", "offset": 1, "reason": "next page"},
                # Turn 2: no unvisited pages left -> conclude
                {
                    "action": "conclude",
                    "branch_assessments": [],
                    "open_issues": [],
                    "propagation_gap_assessments": [],
                    "symptom_assessments": [],
                    "termination_reason": "done",
                },
            ]

            def fake_step(ctx, actions, **kwargs):
                seen_actions.append(list(actions))
                seen_notices.append(ctx.get("page_notice"))
                return replies.pop(0)

            with patch.object(case.meta, "step", side_effect=fake_step):
                conclusion = meta.arbitrate(case)

            self.assertEqual(conclusion["termination_reason"], "done")
            self.assertEqual(case.meta.bad_actions, 0)
            # Turn 1: has unvisited symptom page [2], no family pages -> view_symptoms offered, view_family_tasks hidden!
            self.assertIn("view_symptoms", seen_actions[0])
            self.assertNotIn("view_family_tasks", seen_actions[0])
            # Turn 2: offset 2 was snapped & visited -> neither page action offered, and page_notice was attached!
            self.assertNotIn("view_symptoms", seen_actions[1])
            self.assertNotIn("view_family_tasks", seen_actions[1])
            self.assertIn("offset=2", seen_notices[1])


class ConfigAndResumeCompatibilityTests(unittest.TestCase):
    def test_current_config_and_low_thinking_provider_are_valid(self):
        run_mod.validate_config(CONFIG)
        self.assertEqual(CONFIG.max_model_calls, 260)
        self.assertEqual(CONFIG.max_tool_calls, 500)
        self.assertEqual(CONFIG.l1_workers, 2)
        self.assertEqual(CONFIG.seed_max_model_calls, 36)
        self.assertEqual(CONFIG.l1_unreviewed_soft_model_calls, 28)
        self.assertEqual(CONFIG.l1_chain_soft_model_calls, 44)
        primary = llm_config.PROVIDERS[0]
        self.assertEqual(primary["extra_body"]["reasoning_effort"], "low")
        self.assertTrue(primary["extra_body"]["reasoning_split"])

    def test_resume_accepts_older_batch_with_different_config_and_hashes(self):
        with tempfile.TemporaryDirectory(prefix="rca_resume_compat_") as td:
            root = Path(td) / "batch"
            root.mkdir()
            names = ["case-ok", "case-be", "case-tf"]
            (root / "run_metadata.json").write_text(json.dumps({
                "pipeline": "hierarchical_v1",
                "planned_cases": names,
                "dataset_root": str(Path(td) / "ds"),
                "code_sha256": {"settings.py": "0" * 64},
            }), encoding="utf-8")
            (root / "effective_config.json").write_text(json.dumps({
                "max_model_calls": 200, "max_tool_calls": 400, "l1_workers": 8,
            }), encoding="utf-8")
            rows = [
                {"case": "case-ok", "case_handle": "case_0001", "status": "partial", "has_answer": True},
                {"case": "case-be", "case_handle": "case_0002", "status": "budget_exhausted", "has_answer": False},
                {"case": "case-tf", "case_handle": "case_0003", "status": "technical_failure", "has_answer": False},
            ]
            (root / "summary.json").write_text(json.dumps({
                "status": "completed_with_issues", "planned": 3, "cases": rows, "not_started": 0,
            }), encoding="utf-8")
            for row in rows:
                d = root / row["case"]
                d.mkdir()
                (d / "run_manifest.json").write_text(json.dumps(row), encoding="utf-8")
                (d / "process.json").write_text(json.dumps({"status": row["status"], "has_answer": row["has_answer"]}), encoding="utf-8")
                if row["has_answer"]:
                    (d / "agent_answer.json").write_text("{}", encoding="utf-8")
                    (d / "prediction.json").write_text("{}", encoding="utf-8")

            meta_loaded, summary_loaded = batch_resume.load_batch(root)
            selected = batch_resume.select_cases(root, meta_loaded, summary_loaded, resume=True)
            self.assertEqual(selected, [("case-be", "case_0002"), ("case-tf", "case_0003")])


if __name__ == "__main__":
    unittest.main()
