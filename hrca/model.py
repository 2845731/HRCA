"""One OpenAI-compatible chat client per case, shared by its investigation threads."""

import copy
import hashlib
import json
import os
import random
import threading
import time
import uuid

from dotenv import dotenv_values
from openai import APIError, OpenAI

from .json_output import _strip_think_optional, final_answer, parse_model_json
from .settings import BASE_URL, MAX_OUTPUT_TOKENS, MAX_RETRIES, MODEL, PROJECT, TIMEOUT_SECONDS, TRACE_BUCKET_SECONDS


class ModelError(RuntimeError):
    """Stop scheduling cases after the provider exhausts its retries."""


class UnsupportedToolCallingError(RuntimeError):
    """The session can retry in JSON mode without native tools."""


def load_key():
    name = "RCA_MINIMAX_API_KEY"
    local = dotenv_values(PROJECT / ".env", encoding="utf-8-sig", interpolate=False)
    key = (local.get(name) or os.getenv(name) or "").strip()
    if not key:
        raise ModelError(f"请在项目根目录的 .env 或环境变量中设置 {name}")
    return key


def _anonymize_value(value, case_name):
    if not case_name:
        return value
    if isinstance(value, str):
        return value.replace(case_name, "anonymous-case")
    if isinstance(value, dict):
        return {k: _anonymize_value(v, case_name) for k, v in value.items()}
    if isinstance(value, list):
        return [_anonymize_value(v, case_name) for v in value]
    return value


def _normalize_tool_calls(raw_tool_calls):
    normalized = []
    for idx, tc in enumerate(raw_tool_calls or []):
        if isinstance(tc, dict):
            tc_id = tc.get("id") or f"call_{idx}_{uuid.uuid4().hex[:8]}"
            fn = tc.get("function") or {}
            fn_name = fn.get("name", "")
            fn_args = fn.get("arguments", "{}")
        else:
            tc_id = getattr(tc, "id", None) or f"call_{idx}_{uuid.uuid4().hex[:8]}"
            fn = getattr(tc, "function", None)
            fn_name = getattr(fn, "name", "") if fn is not None else ""
            fn_args = getattr(fn, "arguments", "{}") if fn is not None else "{}"
        if not isinstance(fn_args, str):
            fn_args = json.dumps(fn_args, ensure_ascii=False, separators=(",", ":"))
        if fn_name:
            normalized.append({
                "id": str(tc_id),
                "type": "function",
                "function": {"name": str(fn_name), "arguments": fn_args},
            })
    return normalized


def _is_parallel_tool_param_error(exc):
    if getattr(exc, "status_code", None) != 400:
        return False
    msg = str(exc).lower()
    return "parallel_tool_calls" in msg


def _is_unsupported_tools_error(exc):
    if getattr(exc, "status_code", None) != 400:
        return False
    msg = str(exc).lower()
    return (
        ("tool" in msg or "function" in msg)
        and any(tok in msg for tok in ("not support", "unsupported", "unknown field", "unrecognized", "invalid_request", "not allowed"))
        and "tool_call_id" not in msg
    )


class Model:
    supports_call_turn = True

    def __init__(self, client, case_name, cfg, slots):
        self.client = client
        self.case_name = case_name
        self.cfg = cfg
        self.slots = slots
        self._parallel = True
        self._cache = {}
        self._lock = threading.Lock()

    def _request(self, request):
        for attempt in range(MAX_RETRIES + 1):
            try:
                with self.slots:
                    response = self.client.chat.completions.create(**request)
                base = getattr(response, "base_resp", None) or {}
                if hasattr(base, "model_dump"):
                    base = base.model_dump()
                if not isinstance(base, dict) or base.get("status_code") in (None, 0):
                    return response
                error = f"provider status {base['status_code']}"
            except APIError as exc:
                if "parallel_tool_calls" in request and _is_parallel_tool_param_error(exc):
                    self._parallel = False
                    del request["parallel_tool_calls"]
                    if attempt < MAX_RETRIES:
                        continue
                if "tools" in request and _is_unsupported_tools_error(exc):
                    raise UnsupportedToolCallingError() from None
                error = f"{type(exc).__name__} (HTTP {getattr(exc, 'status_code', None)})"
            if attempt == MAX_RETRIES:
                raise ModelError(f"{MODEL}: {error} after {attempt + 1} attempts")
            delay = min(2 * 2**attempt, 32)
            time.sleep(delay * random.uniform(0.8, 1.3) if self.cfg.retry_jitter else delay)

    def call_turn(self, messages, *, tools=None, tool_choice=None, parallel_tool_calls=None,
                  response_format=None, agent_id):
        prepared = _anonymize_value(messages, self.case_name)
        footer = f"\n时间字段统一为 UTC；lag_min/history_lag_min 是网格步数，每步 {TRACE_BUCKET_SECONDS} 秒。ServiceTest 是入口观测的聚合症状，不是真实服务。"
        if prepared and prepared[0]["role"] == "system" and footer.strip() not in prepared[0]["content"]:
            prepared[0]["content"] += footer
        request = {
            "model": MODEL,
            "messages": prepared,
            "temperature": 0.7,
            "max_tokens": MAX_OUTPUT_TOKENS,
            "extra_body": {"reasoning_split": True, "reasoning_effort": "low"},
        }
        if tools:
            request["tools"] = tools
            if tool_choice is not None:
                request["tool_choice"] = tool_choice
            if parallel_tool_calls is not None and self._parallel:
                request["parallel_tool_calls"] = bool(parallel_tool_calls)
        if response_format is not None:
            request["response_format"] = response_format

        # Cache repeated requests within this case, without retaining the full input.
        key = hashlib.blake2b(json.dumps(request, ensure_ascii=False, sort_keys=True).encode(),
                              digest_size=20).digest()
        with self._lock:
            if key in self._cache:
                return copy.deepcopy(self._cache[key])

        response = self._request(request)
        if not response.choices:
            raise ModelError(f"{MODEL} 未返回回复")
        choice = response.choices[0]
        finish_reason = getattr(choice, "finish_reason", None)
        if finish_reason in ("length", "content_filter"):
            raise RuntimeError("模型输出被截断或过滤，不能用于诊断")
        msg = choice.message
        if getattr(msg, "refusal", None):
            raise RuntimeError("模型拒绝回答")
        calls = _normalize_tool_calls(getattr(msg, "tool_calls", None))
        raw = getattr(msg, "content", None)
        try:
            content = _strip_think_optional(raw) if calls else final_answer(raw)
        except RuntimeError as exc:
            if not calls:
                raise ValueError("未得到完整最终回复或工具调用") from exc
            content = ""
        usage = getattr(response, "usage", None)
        reasoning = getattr(msg, "reasoning_content", None)
        turn = {
            "content": content,
            "tool_calls": calls,
            "finish_reason": finish_reason,
            "returned_model": getattr(response, "model", None),
            "usage": usage.model_dump(mode="json") if hasattr(usage, "model_dump") else usage,
            "reasoning_content": reasoning if isinstance(reasoning, str) else None,
        }
        with self._lock:
            self._cache[key] = copy.deepcopy(turn)
        return turn

    def call(self, system: str, user: str, *, agent_id: str) -> dict:
        role = f"当前角色编号：{agent_id}"
        user = f"{user}\n{role}" if self.cfg.context_prefix_cache else f"{role}\n{user}"
        turn = self.call_turn([{"role": "system", "content": system}, {"role": "user", "content": user}],
                              agent_id=agent_id)
        result = parse_model_json(turn["content"])
        if not isinstance(result, dict):
            raise ValueError("模型必须返回单个 JSON 对象")
        json.dumps(result, allow_nan=False)
        return result


def open_client(key):
    return OpenAI(api_key=key, base_url=BASE_URL, timeout=TIMEOUT_SECONDS, max_retries=0)
