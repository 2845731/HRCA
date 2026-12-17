"""Role graph: model → ordered reads → model, or one decision → owner."""

from dataclasses import dataclass
from functools import lru_cache
from time import monotonic
from typing import Literal, TypedDict

from langchain_core.messages import ToolCall
from langgraph.graph import END, START, StateGraph
from langgraph.runtime import Runtime

from agents.loop import Invalid, NoProgress, Session, StageFailure, require
from clients.errors import LLMConfigurationError
from clients.minimax_client import UnsupportedToolCallingError
from .protocol import checked_calls, synthesis_response


@dataclass(frozen=True)
class TurnContext:
    session: Session
    payload: dict
    actions: tuple[str, ...]
    slot: object
    synthesis: bool


class TurnState(TypedDict, total=False):
    failures: int
    route: Literal["retry", "read", "decide", "answer"]
    calls: list[ToolCall]
    offered: dict
    final_only: bool
    action: dict


def request(session, number, tools):
    """Share the v007 transport, including audit, retries and provider routing."""
    started = monotonic()
    session.progress("model_start", call_no=number, status="waiting")
    status = "interrupted"
    try:
        reply = session.rt.model.call_turn(
            session._mt_messages, tools=tools,
            tool_choice="auto" if tools else None,
            parallel_tool_calls=session.rt.cfg.parallel_tool_calls if tools else None,
            agent_id=session.id,
        )
        status = "replied"
        return reply
    except ValueError:
        status = "invalid_response"
        raise
    except Exception as exc:
        status = "provider_failure"
        if isinstance(exc, UnsupportedToolCallingError):
            exc = LLMConfigurationError("LangGraph requires a provider with native tool calling.")
        session.rt.provider_failure = exc
        session.rt.provider_stop.set()
        raise exc
    finally:
        session.progress("model_end", call_no=number, status=status,
                         elapsed_seconds=monotonic() - started)


def model(state: TurnState, runtime: Runtime[TurnContext]) -> dict:
    ctx = runtime.context
    session = ctx.session
    cfg = session.rt.cfg
    number, use_tools, control, final, allowed, offered = session.prepare_turn(
        ctx.payload, ctx.actions, slot=ctx.slot, synthesis=ctx.synthesis,
        json_failures=state["failures"],
    )
    tools = None
    if not ctx.synthesis:
        if not use_tools:
            raise LLMConfigurationError("Native function calls are required.")
        names = set(allowed)
        if not final:
            names.update(session.allowed_tools)
        tools = [t for t in session._mt_tools if t["function"]["name"] in names]
        if not tools:
            raise StageFailure("No valid action remains in this role.")
    try:
        reply = request(session, number, tools)
        raw = reply.get("tool_calls") or []
        if ctx.synthesis:
            require(not raw, "Synthesis cannot execute tools.")
            response = synthesis_response.validate_json(reply.get("content") or "")
            result = {"route": "answer", "action": response.model_dump()}
        else:
            if control["decision_required"] and any(
                (item.get("function") or {}).get("name") in session.allowed_tools for item in raw
            ):
                raise NoProgress("Repeated queries after a mandatory decision.", control)
            calls = checked_calls(raw, tools)
            reads = any(call["name"] in session.allowed_tools for call in calls)
            require(reads or len(calls) == 1, "Submit only one control action per turn.")
            result = {"route": "read" if reads else "decide", "calls": calls,
                      "offered": offered, "final_only": final}
    except ValueError as exc:
        failures = state["failures"] + 1
        session._record_rejection(exc, failures)
        if ctx.synthesis:
            raise Invalid(session.correction) from exc
        if failures > cfg.max_json_retries:
            raise StageFailure(session.correction) from exc
        return {"route": "retry", "failures": failures}

    if state["failures"]:
        session.correction = ""
    if cfg.multi_turn_messages:
        session._mt_messages.append(session._assistant_msg_from_turn(reply))
    return {**result, "failures": 0}


def read_tools(state: TurnState, runtime: Runtime[TurnContext]) -> dict:
    # Identical queries share a cache and a repeat counter. Defer mixed
    # control calls until the agent has seen the new evidence.
    session = runtime.context.session
    calls = state["calls"]
    session.dispatch_reads(
        [{"id": c["id"], "function": {"name": c["name"]}} for c in calls],
        state["offered"], multi_turn=session.rt.cfg.multi_turn_messages,
        validated={c["id"]: c["args"] for c in calls},
    )
    return {"calls": []}


def decide(state: TurnState, runtime: Runtime[TurnContext]) -> dict:
    session = runtime.context.session
    call, = state["calls"]
    if session.rt.cfg.multi_turn_messages:
        session._mt_open_control_call_id = call["id"]
    try:
        action = session._convert_tool_call(call["name"], call["args"], state["offered"])
    except ValueError as exc:
        session.reject(exc, action=call["name"])
        return {"route": "retry"}
    session.note("model_action", action)
    if session.role == "l1":
        session.last_final_action_only = state["final_only"]
    session._mt_history_len = len(session.history)
    return {"action": action}


def answer(state: TurnState, runtime: Runtime[TurnContext]) -> dict:
    session = runtime.context.session
    session.note("model_action", state["action"])
    session._mt_history_len = len(session.history)
    return {"action": state["action"]}


@lru_cache(maxsize=1)
def turn_graph():
    builder = StateGraph(TurnState, context_schema=TurnContext)
    builder.add_node("model", model)
    builder.add_node("read_tools", read_tools)
    builder.add_node("decision", decide)
    builder.add_node("synthesis_response", answer)
    builder.add_edge(START, "model")
    builder.add_conditional_edges(
        "model", lambda state: state["route"],
        {"retry": "model", "read": "read_tools", "decide": "decision", "answer": "synthesis_response"},
    )
    builder.add_edge("read_tools", "model")
    builder.add_conditional_edges(
        "decision", lambda state: state["route"], {"retry": "model", "decide": END},
    )
    builder.add_edge("synthesis_response", END)
    return builder.compile(name="AgentTurn")


def run_turn(session, context, actions, *, slot=None, synthesis=False):
    ctx = TurnContext(session, context, tuple(actions), slot, synthesis)
    result = turn_graph().invoke(
        {"failures": 0}, context=ctx,
        config={"run_name": session.id, "recursion_limit": 2 * session.rt.cfg.max_model_calls + 4},
    )
    return result["action"]
