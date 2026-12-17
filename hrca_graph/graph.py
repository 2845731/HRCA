"""Case-level graph. Only serializable round data belongs in state."""

from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Literal, TypedDict

from langgraph.graph import END, START, StateGraph
from langgraph.runtime import Runtime

import workflow
from .turns import run_turn


@dataclass(frozen=True)
class CaseContext:
    # One incident owns the telemetry connection, worker pool and shared budgets.
    case: workflow.Incident


class CaseState(TypedDict, total=False):
    round_no: int
    returns: int
    conclusion: dict
    final_mode: bool
    carryover: dict | None
    answer: dict | None
    prediction: dict | None
    route: Literal["recover", "finalize", "done"]


def investigate(state: CaseState, runtime: Runtime[CaseContext]) -> dict:
    # A single scheduler owns Seed requests and L1 families: L2 may send a
    # branch back while other branches are still collecting evidence.
    runtime.context.case.investigate()
    return {"returns": 0, "round_no": 1}


def arbitrate(state: CaseState, runtime: Runtime[CaseContext]) -> dict:
    case = runtime.context.case
    conclusion = case.arbitrate_initial()
    return {"conclusion": conclusion,
            "final_mode": bool(case.finalize_only or not case.rt.budget.can_recovery())}


def synthesize(state: CaseState, runtime: Runtime[CaseContext]) -> dict:
    case = runtime.context.case
    answer, prediction = case.synthesize_round(
        state["conclusion"], state["round_no"], state["returns"],
        state["final_mode"], state.get("carryover"),
    )
    return {
        "answer": answer, "prediction": prediction,
        "route": case.next_step(state["returns"], state["final_mode"]),
        "carryover": case.synthesis_report.get("carryover"),
    }


def recover(state: CaseState, runtime: Runtime[CaseContext]) -> dict:
    returns = state["returns"] + 1
    conclusion, final_mode = runtime.context.case.recover(state["round_no"], returns)
    return {"conclusion": conclusion, "returns": returns, "final_mode": final_mode,
            "round_no": state["round_no"] + 1, "carryover": None}


def finalize(state: CaseState) -> dict:
    # Keep the last draft, but do not grant another investigation budget.
    return {"final_mode": True, "round_no": state["round_no"] + 1}


@lru_cache(maxsize=1)
def case_graph():
    builder = StateGraph(CaseState, context_schema=CaseContext)
    builder.add_node("investigate", investigate)
    builder.add_node("meta", arbitrate)
    builder.add_node("synthesis", synthesize)
    builder.add_node("recover", recover)
    builder.add_node("finalize", finalize)
    builder.add_edge(START, "investigate")
    builder.add_edge("investigate", "meta")
    builder.add_edge("meta", "synthesis")
    builder.add_conditional_edges(
        "synthesis", lambda state: state["route"],
        {"done": END, "recover": "recover", "finalize": "finalize"},
    )
    builder.add_edge("recover", "synthesis")
    builder.add_edge("finalize", "synthesis")
    return builder.compile(name="HRCA")


class GraphIncident(workflow.Incident):
    def diagnose(self):
        if not self.cfg.native_tool_calls:
            raise ValueError("LangGraph requires native_tool_calls=True")
        self.rt.turn_runner = run_turn
        result = case_graph().invoke(
            {"round_no": 1, "returns": 0},
            context=CaseContext(self),
            config={"recursion_limit": 8 + 2 * self.cfg.synthesis_max_meta_returns},
        )
        return result["answer"], result["prediction"]


def run_case(case_dir: Path, output_dir: Path, model, settings, case_handle: str) -> dict:
    return workflow.run_case(case_dir, output_dir, model, settings, case_handle,
                             incident_type=GraphIncident)
