"""Only native function calls can request execution. Synthesis is data-only."""

import json
from typing import Any

from jsonschema import Draft202012Validator
from langchain_core.messages import ToolCall
from pydantic import BaseModel, ConfigDict, TypeAdapter

from agents.loop import Invalid, require


class Response(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    reason: str


class Lookup(Response):
    request_original_objects: list[str]


class Review(Response):
    request_meta_review: dict[str, Any]


class Answer(Response):
    root_causes: list[dict[str, Any]]
    propagation: list[dict[str, Any]]


# Domain validators also check source revisions, path prefixes and evidence.
synthesis_response = TypeAdapter(Lookup | Review | Answer)
arguments = TypeAdapter(dict[str, Any], config=ConfigDict(strict=True, allow_inf_nan=False))


def checked_calls(raw: list[dict], tools: list[dict]) -> list[ToolCall]:
    """Validate the batch before the first query can affect a budget."""
    require(raw, "Expected a native tool call, not a text response.")
    schemas = {t["function"]["name"]: t["function"]["parameters"] for t in tools}
    seen = set()
    calls = []
    for item in raw:
        call_id = item.get("id")
        require(isinstance(call_id, str) and call_id and call_id not in seen,
                "Missing or duplicate tool call ID.")
        seen.add(call_id)
        fn = item.get("function")
        require(item.get("type") == "function" and isinstance(fn, dict), "Expected a function call.")
        name = fn.get("name")
        require(isinstance(name, str) and name in schemas, f"Unavailable function: {name}")
        args = arguments.validate_json(fn.get("arguments") or "")
        require("action" not in args or "action" in schemas[name].get("properties", {}),
                "The function name determines the action.")
        json.dumps(args, allow_nan=False)
        error = next(Draft202012Validator(schemas[name]).iter_errors(args), None)
        if error:
            raise Invalid(f"{name}{error.json_path}: {error.message}")
        calls.append(ToolCall(name=name, args=args, id=call_id, type="tool_call"))
    return calls
