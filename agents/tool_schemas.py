"""OpenAI-compatible JSON Schema tool definitions for v007 native tool calling.

Schemas are kept deterministic and session-static so provider-side KV prefix
caching hits cleanly across all turns of a Session.
"""

from __future__ import annotations

from contracts.output_contract import FAULT_KINDS

_FAULT_KIND_LIST = list(FAULT_KINDS)

_RANGE_SCHEMA = {
    "type": "object",
    "properties": {
        "start": {"type": "string", "description": "UTC ISO timestamp (inclusive)."},
        "end": {"type": "string", "description": "UTC ISO timestamp (exclusive)."},
    },
    "additionalProperties": False,
}

_STRING_ARRAY = {"type": "array", "items": {"type": "string"}}


def _fn(name: str, description: str, properties: dict, required: list[str] | None = None) -> dict:
    schema = {
        "type": "object",
        "properties": properties,
    }
    if required:
        schema["required"] = required
    return {
        "type": "function",
        "function": {
            "name": name,
            "description": description,
            "parameters": schema,
        },
    }


def _evidence_props(is_l1: bool) -> dict:
    props = {
        "evidence_refs": {**_STRING_ARRAY, "description": "本会话可用完整证据编号列表 (E-...)。"},
    }
    if is_l1:
        props["evidence_choice_ids"] = {
            **_STRING_ARRAY,
            "description": "L1 短证据编号列表 (来自 available_evidence_choices)。",
        }
    return props


def _symptom_schema(is_l1: bool, *, nullable: bool = False) -> dict:
    obj = {
        "type": ["object", "null"] if nullable else "object",
        "properties": {
            "service": {"type": "string"},
            "description": {"type": "string"},
            "operation": {"type": "string"},
            "anomaly_kind": {"type": "string"},
            "scope": {"type": "string"},
            **_evidence_props(is_l1),
        },
        "required": ["service", "description"],
    }
    return obj


def _edge_schema(is_l1: bool) -> dict:
    return {
        "type": "object",
        "properties": {
            "from": {"type": "string", "description": "候选故障影响源服务。"},
            "to": {"type": "string", "description": "候选受影响服务（未访问过）。"},
            **_evidence_props(is_l1),
        },
        "required": ["from", "to"],
    }


def _new_symptoms_prop(is_l1: bool) -> dict:
    if not is_l1:
        return {}
    return {
        "new_symptoms": {
            "type": "array",
            "description": "可选：随主动作附带登记其他服务的新发现异常（须引用异常窗口证据）。",
            "items": _symptom_schema(True),
        }
    }


def telemetry_tool_schema(name: str, *, is_l1: bool = False) -> dict:
    reason_prop = {"reason": {"type": "string", "description": "简短查询目的。"}}
    if name == "inspect_telemetry":
        return _fn(
            "inspect_telemetry",
            "查看十表目录/字段/服务名/原始行。表名为 normal|abnormal + _metrics|_metrics_sum|_metrics_histogram|_traces|_logs。",
            {
                "action": {"type": "string", "enum": ["inventory", "columns", "components", "rows"]},
                "table": {"type": "string"},
                "fields": _STRING_ARRAY,
                "component": {"type": "string"},
                "start": {"type": "string"},
                "end": {"type": "string"},
                "filters": {"type": "object", "description": "{真实字段名: 标量值}。"},
                "limit": {"type": "integer", "minimum": 1, "maximum": 100},
                **reason_prop,
            },
            ["action"],
        )
    if name == "query_telemetry":
        return _fn(
            "query_telemetry",
            '自由只读 DuckDB SELECT / WITH...SELECT。含点字段须双引号（如 "attr.span_kind"）；勿用保留字 window 作未加引号别名（请用 win 或 "window"）。',
            {
                "sql": {"type": "string", "description": "单条 SELECT 或 WITH...SELECT。"},
                "parameters": {"type": "array", "description": "按 ? 顺序绑定的标量参数列表。"},
                "kind": {"type": "string", "enum": ["metric", "trace", "log"]},
                "limit": {"type": "integer", "minimum": 1, "maximum": 100},
                **reason_prop,
            },
            ["sql"],
        )
    if name == "analyze_metrics":
        return _fn(
            "analyze_metrics",
            '两窗指标分析：operation=rank|compare|series。source=metrics|metrics_sum|metrics_histogram|all（all 仅用于 rank，一次横扫全部非空指标表并按指标前缀分组返回 top 偏差及各表独立可重放证据）。',
            {
                "operation": {"type": "string", "enum": ["rank", "compare", "series"]},
                "source": {"type": "string", "enum": ["metrics", "metrics_sum", "metrics_histogram", "all"]},
                "component": {"type": "string"},
                "metric": {"type": "string"},
                "attrs": {"type": "object"},
                "method": {"type": "string", "enum": ["robust", "zscore"]},
                "threshold": {"type": "number"},
                "min_normal": {"type": "integer"},
                "consecutive": {"type": "integer"},
                "transform": {"type": "string"},
                "window": {"type": "string", "enum": ["normal", "abnormal", "both"]},
                "normal_range": _RANGE_SCHEMA,
                "abnormal_range": _RANGE_SCHEMA,
                "limit": {"type": "integer", "minimum": 1, "maximum": 100},
                **reason_prop,
            },
            ["operation"],
        )
    if name == "analyze_traces":
        return _fn(
            "analyze_traces",
            "调用链分析：operations|operations_compare|request|pairs。耗时输出均为毫秒（原始 duration 为纳秒）。",
            {
                "operation": {"type": "string", "enum": ["operations", "operations_compare", "request", "pairs"]},
                "window": {"type": "string", "enum": ["normal", "abnormal", "both"]},
                "component": {"type": "string"},
                "span_operation": {"type": "string"},
                "span_kind": {"type": "string"},
                "trace_id": {"type": "string"},
                "start": {"type": "string"},
                "end": {"type": "string"},
                "normal_range": _RANGE_SCHEMA,
                "abnormal_range": _RANGE_SCHEMA,
                "limit": {"type": "integer", "minimum": 1, "maximum": 100},
                **reason_prop,
            },
            ["operation"],
        )
    if name == "analyze_logs":
        return _fn(
            "analyze_logs",
            "日志分析：search（原文）|compare（按两窗覆盖时长归一化比较模板频率）。",
            {
                "operation": {"type": "string", "enum": ["search", "compare"]},
                "window": {"type": "string", "enum": ["normal", "abnormal", "both"]},
                "component": {"type": "string"},
                "trace_id": {"type": "string"},
                "text": {"type": "string"},
                "level": {"type": "string"},
                "template": {"type": "string"},
                "start": {"type": "string"},
                "end": {"type": "string"},
                "normal_range": _RANGE_SCHEMA,
                "abnormal_range": _RANGE_SCHEMA,
                "limit": {"type": "integer", "minimum": 1, "maximum": 100},
                **reason_prop,
            },
            ["operation"],
        )
    if name == "query_graph":
        return _fn(
            "query_graph",
            "查跨服务父子调用邻居。window=both 且 include_compare=true 时附两窗边级延迟/错误率/请求数对照；无边时附该服务在 traces 与其他表的覆盖元数据。",
            {
                "component": {"type": "string"},
                "window": {"type": "string", "enum": ["abnormal", "normal", "both"]},
                "direction": {"type": "string", "enum": ["incoming", "outgoing", "both"]},
                "include_compare": {"type": "boolean", "description": "window=both 时是否附加两窗边级统计对照（默认 true）。"},
                "start": {"type": "string"},
                "end": {"type": "string"},
                "normal_range": _RANGE_SCHEMA,
                "abnormal_range": _RANGE_SCHEMA,
                "limit": {"type": "integer", "minimum": 1, "maximum": 100},
                **reason_prop,
            },
            ["component"],
        )
    if name == "replay_evidence":
        props = {
            "evidence_ref": {"type": "string", "description": "已有 E-... 证据编号。"},
            **reason_prop,
        }
        if is_l1:
            props["evidence_choice_id"] = {"type": "string", "description": "L1 单个短证据编号。"}
        return _fn("replay_evidence", "按证据编号重跑原始表 SQL。", props, None if is_l1 else ["evidence_ref"])
    if name == "record_progress":
        return _fn(
            "record_progress",
            "记录简短调查进展（不产生新证据）。",
            {
                "finding": {"type": "string"},
                "next_step": {"type": "string"},
                **_evidence_props(is_l1),
                **reason_prop,
            },
            ["finding", "next_step"],
        )
    if name == "read_fault_guide":
        return _fn(
            "read_fault_guide",
            "免费读取 1~5 个正式故障类型的通用区分指南（不消耗工具额度，不产生案例证据）。",
            {
                "fault_kinds": {
                    "type": "array",
                    "items": {"type": "string", "enum": _FAULT_KIND_LIST},
                    "minItems": 1,
                    "maxItems": 5,
                },
                **reason_prop,
            },
            ["fault_kinds"],
        )
    raise ValueError(f"Unknown telemetry tool schema: {name}")


def control_action_schema(name: str, *, role: str) -> dict:
    is_l1 = role == "l1"
    if name == "propose_seeds":
        return _fn(
            "propose_seeds",
            "提交本轮候选起点与已观测症状列表，结束本轮 Seed 调查。",
            {
                "seeds": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "service": {"type": "string"},
                            "evidence_refs": _STRING_ARRAY,
                            "reason": {"type": "string"},
                            "target_symptom_index": {"type": "integer", "minimum": 0},
                            "responds_to": _STRING_ARRAY,
                        },
                        "required": ["service", "evidence_refs", "reason"],
                    },
                },
                "symptoms": {"type": "array", "items": _symptom_schema(False)},
                "reason": {"type": "string"},
            },
            ["seeds", "symptoms", "reason"],
        )
    if name == "choose_symptom":
        return _fn(
            "choose_symptom",
            "仅在 target_symptom 为空时绑定本分支固定目标症状。",
            {
                "symptom": _symptom_schema(is_l1),
                "reason": {"type": "string"},
                **_new_symptoms_prop(is_l1),
            },
            ["symptom", "reason"],
        )
    if name == "extend":
        return _fn(
            "extend",
            "从链尾沿已观测邻接延伸 1 条边（edge）或 1~3 条连续边（edges）。from→to 为候选故障影响方向。",
            {
                "edge": _edge_schema(is_l1),
                "edges": {
                    "type": "array",
                    "minItems": 1,
                    "maxItems": 3,
                    "items": _edge_schema(is_l1),
                    "description": "可选批量延伸：1~3 条首尾相连的已观测边（与 edge 二选一）。",
                },
                "reason": {"type": "string"},
                **_new_symptoms_prop(is_l1),
            },
            ["reason"],
        )
    if name == "fork":
        return _fn(
            "fork",
            "从链内节点 at 开辟同 Seed 的独立子链。",
            {
                "at": {"type": "string"},
                "edge": _edge_schema(is_l1),
                "target_symptom": _symptom_schema(is_l1, nullable=True),
                "reason": {"type": "string"},
                **_new_symptoms_prop(is_l1),
            },
            ["at", "edge", "reason"],
        )
    if name == "backtrack":
        return _fn(
            "backtrack",
            "回退到链尾之前的节点 at，撤回其后节点与边。",
            {
                "at": {"type": "string"},
                "reason": {"type": "string"},
                **_new_symptoms_prop(is_l1),
            },
            ["at", "reason"],
        )
    if name == "review":
        return _fn(
            "review",
            "固定当前链版本并提交给 L2 独立审核（建议先延伸 1~3 条已查证边后集中送审）。",
            {
                "root": {
                    "type": ["object", "null"],
                    "properties": {
                        "service": {"type": "string"},
                        "fault_kind": {"type": ["string", "null"], "enum": _FAULT_KIND_LIST + [None]},
                        **_evidence_props(is_l1),
                    },
                    "required": ["service", "fault_kind"],
                },
                "fault_diagnosis": {
                    "type": "object",
                    "properties": {
                        "observed_phenomenon": {"type": "string"},
                        "candidates": {
                            "type": "array",
                            "maxItems": 3,
                            "items": {
                                "type": "object",
                                "properties": {
                                    "fault_kind": {"type": "string", "enum": _FAULT_KIND_LIST},
                                    "status": {"type": "string", "enum": ["plausible", "needs_check"]},
                                    "reason": {"type": "string"},
                                    **_evidence_props(is_l1),
                                },
                                "required": ["fault_kind", "status", "reason"],
                            },
                        },
                        "missing_evidence": {"type": "string"},
                        "next_check": {"type": "string"},
                    },
                    "required": ["observed_phenomenon", "candidates", "missing_evidence", "next_check"],
                },
                "symptom": _symptom_schema(is_l1, nullable=True),
                **_evidence_props(is_l1),
                "reason": {"type": "string"},
                **_new_symptoms_prop(is_l1),
            },
            ["root", "fault_diagnosis", "symptom", "reason"],
        )
    if name == "submit":
        return _fn(
            "submit",
            "提交当前已有有效 L2 审核的链版本。",
            {
                "reason": {"type": "string"},
                "use_reviewed_version": {"type": "boolean"},
                "confirm_no_contradiction": {"type": "boolean"},
                **_new_symptoms_prop(is_l1),
            },
            ["reason"],
        )
    if name == "reseed":
        return _fn(
            "reseed",
            "结束本链并建议一个不同起点服务供 Seed 独立评估。",
            {
                "suggested_service": {"type": "string"},
                **_evidence_props(is_l1),
                "observed_calls": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "caller": {"type": "string"},
                            "callee": {"type": "string"},
                            "window": {"type": "string", "enum": ["normal", "abnormal"]},
                            "evidence_refs": _STRING_ARRAY,
                        },
                        "required": ["caller", "callee", "window", "evidence_refs"],
                    },
                },
                "proposed_impact": {
                    "type": ["object", "null"],
                    "properties": {"from": {"type": "string"}, "to": {"type": "string"}},
                    "required": ["from", "to"],
                },
                "counter_evidence_refs": _STRING_ARRAY,
                "next_check": {"type": "string"},
                "reason": {"type": "string"},
                **_new_symptoms_prop(is_l1),
            },
            ["suggested_service", "reason"],
        )
    if name == "stop":
        return _fn(
            "stop",
            "无法继续且不宜提交时终止本链。",
            {
                "disposition": {"type": "string", "enum": ["insufficient_evidence", "rejected", "withdrawn"]},
                **_evidence_props(is_l1),
                "reason": {"type": "string"},
                **_new_symptoms_prop(is_l1),
            },
            ["disposition", "reason"],
        )
    if name == "continue_family":
        return _fn(
            "continue_family",
            "在 family_review 阶段继续调查一个已展示待办 task_id。",
            {
                "task_id": {"type": "string"},
                "next_check": {"type": "string"},
                "target_symptom": _symptom_schema(is_l1, nullable=True),
                "reason": {"type": "string"},
            },
            ["task_id", "next_check", "reason"],
        )
    if name == "finish_family":
        return _fn(
            "finish_family",
            "在 family_review 阶段结束当前页全部待办，并逐项说明暂缓原因。",
            {
                "deferred_tasks": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {"task_id": {"type": "string"}, "reason": {"type": "string"}},
                        "required": ["task_id", "reason"],
                    },
                },
                "reason": {"type": "string"},
            },
            ["deferred_tasks", "reason"],
        )
    if name == "audit":
        return _fn(
            "audit",
            "L2 提交对当前链版本的独立审核。对未变且上次已获 support（无 direction_mismatch）的前缀边可设 reuse_previous_support=true（或填 reuse_review_id）增量复用。",
            {
                "component_verdict": {
                    "type": "object",
                    "properties": {
                        "service": {"type": "string"},
                        "verdict": {"type": "string", "enum": ["support", "contradict", "unknown"]},
                        "evidence_refs": _STRING_ARRAY,
                        "reason": {"type": "string"},
                    },
                    "required": ["service", "verdict", "evidence_refs", "reason"],
                },
                "fault_kind_verdict": {
                    "type": "object",
                    "properties": {
                        "fault_kind": {"type": ["string", "null"], "enum": _FAULT_KIND_LIST + [None]},
                        "verdict": {"type": "string", "enum": ["support", "contradict", "unknown"]},
                        "evidence_refs": _STRING_ARRAY,
                        "reason": {"type": "string"},
                    },
                    "required": ["fault_kind", "verdict", "evidence_refs", "reason"],
                },
                "edge_verdicts": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "edge_id": {"type": "string"},
                            "reuse_previous_support": {
                                "type": "boolean",
                                "description": "仅可用于与上次有效审核完全一致且上次已获 support 且无 direction_mismatch 的前缀边。",
                            },
                            "reuse_review_id": {"type": "string"},
                            "assessed_direction": {
                                "type": ["array", "null"],
                                "items": {"type": "string"},
                                "minItems": 2,
                                "maxItems": 2,
                            },
                            "verdict": {"type": "string", "enum": ["support", "contradict", "unknown"]},
                            "mechanism": {"type": "string"},
                            "scope": {"type": "string"},
                            "evidence_refs": _STRING_ARRAY,
                            "reason": {"type": "string"},
                        },
                        "required": ["edge_id"],
                    },
                },
                "score": {"type": "number", "minimum": 0, "maximum": 1},
                "doubts": _STRING_ARRAY,
                "recommendation": {"type": "string", "enum": ["keep", "query", "backtrack", "new_seed"]},
                "reason": {"type": "string"},
            },
            ["component_verdict", "fault_kind_verdict", "edge_verdicts", "score", "doubts", "recommendation", "reason"],
        )
    if name == "followup":
        return _fn(
            "followup",
            "Meta 向 L1 或 Seed 派发一项具体补查。",
            {
                "target_type": {"type": "string", "enum": ["l1", "seed"]},
                "chain_id": {"type": ["string", "null"]},
                "task_id": {"type": "string"},
                "target_symptom_index": {"type": "integer", "minimum": 0},
                "evidence_refs": _STRING_ARRAY,
                "question": {"type": "string"},
                "reason": {"type": "string"},
            },
            ["target_type", "chain_id", "question", "reason"],
        )
    if name == "view_family_tasks":
        return _fn(
            "view_family_tasks",
            "查看某个种子的下一页传播待办。",
            {"seed_id": {"type": "string"}, "offset": {"type": "integer", "minimum": 0}},
            ["seed_id", "offset"],
        )
    if name == "view_symptoms":
        return _fn(
            "view_symptoms",
            "查看下一页整案已登记症状。",
            {"offset": {"type": "integer", "minimum": 0}},
            ["offset"],
        )
    if name == "conclude":
        return _fn(
            "conclude",
            "Meta 结案并交接给 Synthesis（不输出最终根因列表或传播图）。",
            {
                "branch_assessments": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "chain_id": {"type": "string"},
                            "revision": {"type": "integer", "minimum": 0},
                            "assessment": {"type": "string"},
                        },
                        "required": ["chain_id", "revision", "assessment"],
                    },
                },
                "open_issues": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {"issue": {"type": "string"}, "reason": {"type": "string"}},
                        "required": ["issue", "reason"],
                    },
                },
                "propagation_gap_assessments": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "seed_id": {"type": "string"},
                            "task_id": {"type": "string"},
                            "disposition": {
                                "type": "string",
                                "enum": ["already_checked", "contradicted", "insufficient_evidence", "budget_limited", "deferred"],
                            },
                            "reason": {"type": "string"},
                        },
                        "required": ["seed_id", "task_id", "disposition", "reason"],
                    },
                },
                "symptom_assessments": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "symptom_index": {"type": "integer", "minimum": 0},
                            "status": {"type": "string", "enum": ["explained", "unresolved", "contradicted", "deferred"]},
                            "chain_id": {"type": "string"},
                            "revision": {"type": "integer", "minimum": 0},
                            "reason": {"type": "string"},
                        },
                        "required": ["symptom_index", "status", "reason"],
                    },
                },
                "confidence_scores": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "chain_id": {"type": "string"},
                            "revision": {"type": "integer", "minimum": 0},
                            "conclusion_ref": {"type": "string"},
                            "conclusion_confidence": {"type": "number", "minimum": 0, "maximum": 1},
                            "reason": {"type": "string"},
                        },
                    },
                },
                "termination_reason": {"type": "string"},
            },
            ["branch_assessments", "open_issues", "termination_reason"],
        )
    if name == "select":
        return _fn(
            "select",
            "Legacy Meta 选择最终根因与传播边。",
            {
                "root_causes": {"type": "array", "items": {"type": "object"}},
                "propagation": {"type": "array", "items": {"type": "object"}},
                "reason": {"type": "string"},
            },
            ["root_causes", "propagation", "reason"],
        )
    raise ValueError(f"Unknown control action schema: {name}")


def build_session_tools(allowed_tools: dict, actions: list[str] | tuple[str, ...], *, role: str) -> list[dict]:
    """Build deterministic OpenAI ``tools`` list: sorted telemetry tools + stage control actions."""
    is_l1 = role == "l1"
    tools = [telemetry_tool_schema(name, is_l1=is_l1) for name in sorted(allowed_tools)]
    for action_name in actions:
        tools.append(control_action_schema(action_name, role=role))
    return tools
