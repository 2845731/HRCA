"""四类 agent 共用调查循环；角色权限、已收到的证据和每次真实工具结果在此核对。"""

import copy
import json
import re
import threading
import time
from functools import lru_cache
from pathlib import Path

from clients.json_output import parse_dsml_tool_calls, parse_model_json
from clients.minimax_client import UnsupportedToolCallingError
from output_contract import FAULT_KINDS
from state import Budget, Limit, Records, dump, refs_in, report
from tools.telemetry import TOOL_HELP, Telemetry
from .l1_context import L1Context, QueryHistory
from .model_input import render_context
from .tool_schemas import build_session_tools

NOTE_HELP = "记录简短进展：finding、next_step 是非空文字；evidence_refs 引用已有结果，可为空。不产生新证据。"
PROMPT_DIR = Path(__file__).resolve().parents[1] / "prompts"


def model_dump(value):
    """仅紧凑序列化模型输入；保留所有值、顺序和原有 JSON 校验语义。"""
    return json.dumps(value, ensure_ascii=False, default=str, allow_nan=False, separators=(",", ":"))


def build_compact_catalog(catalog):
    """Dynamically summarize real Parquet schemas without hardcoded column whitelists."""
    raw_tables = (catalog or {}).get("tables", {})
    tables = {}
    for name, info in raw_tables.items():
        cols = info.get("columns") or {}
        entry = {"row_count": info.get("row_count")}
        if name.startswith("abnormal_"):
            normal_name = "normal_" + name[len("abnormal_"):]
            normal_cols = (raw_tables.get(normal_name) or {}).get("columns")
            if normal_cols is not None and normal_cols == cols:
                entry["same_schema_as"] = normal_name
                tables[name] = entry
                continue
        if len(cols) <= 24:
            entry["columns"] = dict(cols)
        else:
            names = list(cols.keys())
            entry["column_names"] = names[:32]
            entry["column_count"] = len(names)
            entry["columns_truncated"] = len(names) > 32
        tables[name] = entry
    return {
        "windows": (catalog or {}).get("windows", {}),
        "tables": tables,
        "note": (
            '字段名与类型来自本案例真实 Parquet schema；含点字段在 SQL 中须整体加双引号（如 "attr.span_kind"），'
            '勿用保留字 window 作未加引号别名（可用 win 或 "window"）。宽表可用 inspect_telemetry(action=columns,table=...) 查看完整类型。'
        ),
    }


def _messages_char_size(messages):
    total = 0
    for msg in messages:
        content = msg.get("content")
        if isinstance(content, str):
            total += len(content)
        for tc in msg.get("tool_calls") or ():
            fn = tc.get("function") or {}
            total += len(str(fn.get("name", ""))) + len(str(fn.get("arguments", "")))
    return total


def _stable_action_schema_names(role, actions):
    """Keep Meta arbitrate tool schemas constant across turns even as followups/pages reach 0."""
    if role == "meta" and "conclude" in actions:
        return ("conclude", "view_family_tasks", "view_symptoms", "followup")
    return tuple(actions)


@lru_cache(maxsize=2)
def synthesis_tokenizer(path):
    """仅在明确配置本地文件时加载；缺失依赖或文件时明确报错。"""
    try:
        from tokenizers import Tokenizer
        return Tokenizer.from_file(str(Path(path)))
    except Exception as exc:
        raise StageFailure(f"无法加载配置的综合 token 计数文件：{exc}") from exc


class Invalid(ValueError):
    """A malformed action the agent can correct without losing the case."""


class StageFailure(Exception):
    """The agent could not produce a valid action after specific feedback."""


class NoProgress(Exception):
    """当前调查在停止查询后仍未作出决定；不表示遥测已经证明没有故障。"""

    def __init__(self, message, details=None):
        super().__init__(message)
        self.details = details or {}


def require(condition, message):
    if not condition:
        raise Invalid(message)


def reason(obj):
    text = obj.get("reason")
    require(isinstance(text, str) and text.strip(), "必须给出本次动作的具体 reason")
    return text.strip()


@lru_cache(maxsize=1)
def fault_kind_guide():
    """只读项目内的通用说明；核对类型覆盖，不读取案例或评分结果。"""
    guide = (PROMPT_DIR / "fault_kinds.md").read_text(encoding="utf-8-sig")
    headings = re.findall(r"^### `([a-z_]+)`", guide, re.MULTILINE)
    if len(headings) != len(FAULT_KINDS) or set(headings) != set(FAULT_KINDS):
        raise RuntimeError("fault_kinds.md 必须为 FAULT_KINDS 中的每个类型保留一个 ### `类型名` 标题")
    return guide


@lru_cache(maxsize=1)
def fault_kind_sections():
    parts = re.split(r"(?=^### `[a-z_]+`)", fault_kind_guide(), flags=re.MULTILINE)
    return {re.match(r"### `([a-z_]+)`", part).group(1): part.split("\n## ")[0].strip()
            for part in parts[1:]}


def fault_kind_summary():
    """每轮保留全部类型及其含义，详细区分方法由调查或审核按需读取。"""
    lines = []
    for name in FAULT_KINDS:
        meaning = re.search(r"\*\*中文含义\*\*：([^\n]+)", fault_kind_sections()[name])
        if not meaning:
            raise RuntimeError(f"故障类型 {name} 缺少中文含义")
        lines.append(f"- `{name}`：{meaning.group(1)}")
    return "\n".join(lines)


@lru_cache(maxsize=6)
def prompt(role):
    """加载精简运行提示词；完整 Pro 说明保留供阅读，六个调用角色分别缓存。"""
    prompt_role = "synthesis" if role == "synthesis_lookup" else role
    filename = prompt_role + "_runtime.md"
    raw = (PROMPT_DIR / filename).read_text(encoding="utf-8-sig")
    parts = raw.split("\n---USER---\n")
    if len(parts) != 2 or "{{context}}" not in parts[1]:
        raise RuntimeError(f"{filename} 缺少唯一的 ---USER--- 分隔行或 {{context}} 占位")
    options = "\n".join(f"- `{kind}`" for kind in FAULT_KINDS)
    parts[0] = parts[0].replace("{{fault_kind_options}}", options)
    if "{{fault_kind_guide}}" in parts[0]:
        parts[0] = parts[0].replace("{{fault_kind_guide}}", fault_kind_summary())
    return parts


class Runtime:
    def __init__(self, case_dir, out, model, cfg, handle):
        self.cfg, self.model, self.handle = cfg, model, handle
        self.provider_failure = None
        self.provider_stop = threading.Event()
        self.evidence_choices = EvidenceChoices(handle)
        self.records, self.budget = Records(out), Budget(cfg)
        self.tele = Telemetry(case_dir, out)
        self.names = self.tele.service_names()
        self.catalog = self.tele.catalog
        self.compact_catalog = build_compact_catalog(self.catalog)

    def service(self, name):
        require(isinstance(name, str) and name in self.names, f"遥测中没有这个服务名：{name!r}")
        return name

    def refs(self, values, available, *, empty=False):
        """核对编号确实来自当前会话，并且对应本案例的有效、非空工具结果。"""
        require(
            isinstance(values, list) and all(isinstance(i, str) for i in values),
            "evidence_refs 必须是引用编号列表",
        )
        values = list(dict.fromkeys(values))
        require(empty or values, "此项必须引用实际读过的证据")
        for ref in values:
            require(ref in available, f"当前会话未收到证据 {ref}")
            try:
                item = self.tele.evidence(ref)  # 读已登记的查询；正式导出才重新执行 SQL。
            except (KeyError, ValueError) as exc:
                raise Invalid(f"找不到证据 {ref}") from exc
            require(
                isinstance(item, dict) and item.get("sql") and item.get("rows"),
                f"{ref} 没有可复查的非空数据，不能作为支持证据",
            )
        return values

    def preview(self, ids):
        """层间传递小份真实样本；完整结果由编号重查，不把模型文字当作原始证据。"""
        cfg = getattr(self, "cfg", None)
        max_refs = max(1, int(getattr(cfg, "evidence_preview_refs", 12)))
        max_rows = max(1, int(getattr(cfg, "evidence_preview_rows", 4)))
        preview = {}
        for ref in list(dict.fromkeys(ids))[:max_refs]:
            item = self.tele.evidence(ref)
            rows = [
                {key: (v[:400] + "…" if isinstance(v, str) and len(v) > 400 else v) for key, v in row.items()}
                for row in item["rows"][:max_rows]
            ]
            preview[ref] = {
                "kind": item["kind"],
                "rows": rows,
                "saved_rows": len(item["rows"]),
                "result_truncated": item.get("truncated", False),
            }
        return preview


class EvidenceChoices:
    """案例内固定编号；只负责对应关系，证据权限仍由每个会话的 seen 决定。"""

    def __init__(self, handle):
        self.handle = handle
        self.lock = threading.RLock()
        self.by_ref = {}
        self.by_choice = {}

    def available(self, seen):
        with self.lock:
            for ref in sorted(seen):
                if ref not in self.by_ref:
                    choice = f"{self.handle}-e{len(self.by_ref) + 1}"
                    self.by_ref[ref] = choice
                    self.by_choice[choice] = ref
            return {self.by_ref[ref]: ref for ref in sorted(seen)}


class Session:
    def __init__(self, rt, role, agent_id, *, chain=None, inherited=(), neighbors=None, investigation=None):
        self.rt, self.role, self.id, self.chain = rt, role, agent_id, chain
        self.reseed_budget = False
        self.seen = set(inherited)
        self.neighbors = copy.deepcopy(neighbors or {})
        self.investigation = None
        if role == "l1":
            self.investigation = copy.deepcopy(investigation) if investigation is not None else L1Context()
        self.query_history = self.investigation if self.investigation is not None else QueryHistory()
        self.history = []
        self.consecutive_repeats = 0
        self.last_repeated_query = None
        self.failures, self.bad_actions = [], 0
        self.l1_review_failures = 0
        self.correction = ""
        self.read_refs = set()
        self.data_queries = 0
        self.progress_chain = None
        self.progress_stage = self.role
        self.last_final_action_only = False
        self.seed_round_calls = 0
        self.seed_round_cap = None
        self.seed_round_cap_reached = False
        self.l1_calls_total = 0
        self.l1_calls_since_review = 0
        self.l1_can_submit_now = False
        self.l1_final_allowed_actions = None
        self._budget_close_notice = ""
        self.allowed_tools = {
            **({"replay_evidence": TOOL_HELP["replay_evidence"]} if role == "meta" else TOOL_HELP),
            "record_progress": NOTE_HELP,
        }
        if role in {"l1", "l2"}:
            free_guide = bool(getattr(rt.cfg, "free_fault_guide", True))
            cost_note = "不消耗工具额度。" if free_guide else "消耗一次工具额度。"
            self.allowed_tools["read_fault_guide"] = (
                "读取通用故障类型说明：fault_kinds 为 1 至 5 个正式类型名；"
                f"返回支持线索和区分方法，不是案例观测，不产生证据，{cost_note}"
            )
        if role == "l1":
            self.evidence_choices = getattr(rt, "evidence_choices", None) or EvidenceChoices(rt.handle)
            self.allowed_tools["record_progress"] += " L1 可用 evidence_choice_ids 选择当前可用证据。"
            self.allowed_tools["replay_evidence"] += " L1 可用 evidence_choice_id 选择当前可用证据。"
        # v007 append-only multi-turn conversation state (KV prefix cache stability).
        self._mt_messages = []
        self._mt_signature = None
        self._mt_tools = None
        self._mt_last_state = None
        self._mt_sent_refs = set()
        self._mt_open_control_call_id = None
        self._mt_pending_text_results = []
        self._mt_history_len = 0
        self._mt_tools_disabled = False

    def reset_conversation(self):
        """Reset append-only message buffer cleanly (e.g. on phase change or compaction)."""
        self._mt_messages = []
        self._mt_signature = None
        self._mt_tools = None
        self._mt_last_state = None
        self._mt_sent_refs = set()
        self._mt_open_control_call_id = None
        self._mt_pending_text_results = []
        self._mt_history_len = len(self.history)

    def resolve_l1_choices(self, action, offered):
        """只转换 L1 协议明确允许的位置；原始动作与其他角色不受影响。"""
        converted = copy.deepcopy(action)
        used = {}

        def resolve(choice):
            require(isinstance(choice, str) and choice in offered,
                    f"当前会话未提供证据选择编号 {choice!r}，请从 available_evidence_choices 中选择")
            ref = offered[choice]
            require(ref in self.seen, f"当前会话未收到证据 {ref}")
            used[choice] = ref
            return ref

        def list_field(obj):
            if not isinstance(obj, dict) or "evidence_choice_ids" not in obj:
                return
            choices = obj.pop("evidence_choice_ids")
            require(isinstance(choices, list), "evidence_choice_ids 必须是短编号列表")
            refs = [resolve(choice) for choice in choices]
            if "evidence_refs" in obj:
                old = obj["evidence_refs"]
                require(isinstance(old, list) and all(isinstance(ref, str) for ref in old),
                        "evidence_refs 必须是引用编号列表")
                require(set(old) == set(refs), "短编号与完整 evidence_refs 不一致，请只选一组证据")
            obj["evidence_refs"] = refs

        op = converted.get("action")
        if op == "tool":
            args = converted.get("args")
            if isinstance(args, dict) and converted.get("tool") == "record_progress":
                list_field(args)
            elif isinstance(args, dict) and converted.get("tool") == "replay_evidence" and "evidence_choice_id" in args:
                choice = args.pop("evidence_choice_id")
                ref = resolve(choice)
                require("evidence_ref" not in args or args["evidence_ref"] == ref,
                        "短编号与完整 evidence_ref 不一致，请只选一份证据")
                args["evidence_ref"] = ref
        else:
            list_field(converted)
            for key in ("root", "symptom", "edge", "target_symptom"):
                list_field(converted.get(key))
            edges_field = converted.get("edges")
            if isinstance(edges_field, list):
                for edge_item in edges_field:
                    list_field(edge_item)
            annotations = converted.get("new_symptoms")
            if isinstance(annotations, list):
                for annotation in annotations:
                    try:
                        list_field(annotation)
                    except Invalid as exc:
                        if isinstance(annotation, dict):
                            annotation["annotation_error"] = str(exc)
            diagnosis = converted.get("fault_diagnosis")
            if isinstance(diagnosis, dict) and isinstance(diagnosis.get("candidates"), list):
                for candidate in diagnosis["candidates"]:
                    list_field(candidate)

        if used:
            text_objects = [(converted, ("reason",))]
            if isinstance(converted.get("symptom"), dict):
                text_objects.append((converted["symptom"], ("description",)))
            if op == "tool" and converted.get("tool") == "record_progress" and isinstance(converted.get("args"), dict):
                text_objects.append((converted["args"], ("finding", "next_step")))
            for obj, fields in text_objects:
                for field in fields:
                    value = obj.get(field)
                    if not isinstance(value, str):
                        continue
                    for choice, ref in offered.items():
                        if ref not in self.seen:
                            continue
                        pattern = r"(?<![A-Za-z0-9_-])" + re.escape(choice) + r"(?![A-Za-z0-9_-])"
                        value = re.sub(pattern, lambda match: f"{match.group()}（{ref}）", value)
                    obj[field] = value
        return converted, used

    def note(self, kind, data):
        self.history.append({"event": kind, "data": data})
        self.rt.records.event(self.id, kind, data)

    def progress(self, kind, **fields):
        report(
            self.rt,
            kind,
            chain=self.progress_chain,
            stage=self.progress_stage,
            role=self.role,
            agent_id=self.id,
            **fields,
        )

    def _record_rejection(self, problem, consecutive_errors):
        self.correction = " ".join(str(problem).split())[:300]
        self.note("action_rejected", str(problem))
        self.progress(
            "action_rejected", status="rejected", consecutive_errors=consecutive_errors, reason=self.correction
        )

    def reject(self, problem, *, action=None):
        if self.role == "l1" and action == "review":
            self.l1_review_failures += 1
            self._record_rejection(problem, self.l1_review_failures)
            max_retries = self.rt.cfg.max_l1_review_retries
            if self.l1_review_failures > max_retries:
                raise StageFailure(
                    f"L1 送审动作连续 {self.l1_review_failures} 次未通过校验"
                    f"（首次失败后最多额外纠错 {max_retries} 次），最后一项：{self.correction}"
                )
            return
        self.bad_actions += 1
        self._record_rejection(problem, self.bad_actions)
        if self.bad_actions >= 3:
            raise StageFailure(f"连续 3 个无效动作，最后一项：{self.correction}")

    def accepted(self):
        """只有查询取得新信息，或控制动作通过所属阶段的完整检查，才结束这段连续错误。"""
        self.bad_actions = 0
        self.l1_review_failures = 0
        self.correction = ""
        self.consecutive_repeats = 0
        self.last_repeated_query = None

    def query_control(self):
        limit = self.rt.cfg.max_consecutive_repeated_queries
        return {
            "consecutive_repeats": self.consecutive_repeats,
            "max_consecutive_repeated_queries": limit,
            "decision_required": self.consecutive_repeats >= limit,
            "last_repeated_query": copy.deepcopy(self.last_repeated_query),
            "reason": (
                "连续重复读取已达上限；本轮停止查询，请用已有证据完成本阶段决定，不得编造结果。"
                if self.consecutive_repeats >= limit else ""
            ),
        }

    def repeated(self, name, args, record, *, executed=False):
        """只数连续重复读取；JSON 纠错和笔记不会清零，成功的新查询/控制动作才清零。"""
        self.consecutive_repeats += 1
        self.last_repeated_query = {
            "tool": name,
            "args": copy.deepcopy(args),
            "query_no": record["query_no"],
            "evidence_refs": sorted(refs_in(record["result"])),
        }
        control = self.query_control()
        self.progress(
            "query_repeated" if executed else "tool_reused",
            tool=name,
            status=record["result"].get("status"),
            query_no=record["query_no"],
            reuse_count=record["reuse_count"],
            target={
                k: args[k]
                for k in ("operation", "action", "component", "table", "metric", "window", "direction")
                if isinstance(args.get(k), str)
            },
            consecutive_repeats=self.consecutive_repeats,
            max_consecutive_repeated_queries=self.rt.cfg.max_consecutive_repeated_queries,
        )
        if control["decision_required"]:
            self.note("query_decision_required", control)
            self.progress(
                "query_decision_required",
                reason=control["reason"],
                consecutive_repeats=self.consecutive_repeats,
                max_consecutive_repeated_queries=self.rt.cfg.max_consecutive_repeated_queries,
            )

    def _preview_tool_result(self, raw_result):
        max_rows = max(1, int(getattr(self.rt.cfg, "tool_preview_rows", 20)))
        both_rows = max(1, int(getattr(self.rt.cfg, "tool_preview_both_rows", 10)))
        result = dict(raw_result)
        if result.get("details", {}).get("window") == "both" and "windows" in result:
            result.pop("rows", None)
            result["windows"] = {
                window: {
                    **item,
                    "rows": item.get("rows", [])[:both_rows],
                    "preview_only": True,
                }
                for window, item in result["windows"].items()
            }
        if "catalog" in result:
            result["catalog"] = self.rt.compact_catalog
        for field in ("rows", "edges"):
            rows = result.get(field)
            if isinstance(rows, list) and len(rows) > max_rows:
                result[field] = rows[:max_rows]
                result[field + "_preview"] = f"只展示前{max_rows}/{len(rows)}项；缩小条件可查看其余记录"
                if field == "edges":
                    result["other_neighbors"] = [
                        {
                            k: v
                            for k, v in r.items()
                            if k in {"caller", "callee", "window", "evidence_refs"}
                        }
                        for r in rows[max_rows:]
                    ]
        return result

    def recent(self):
        """完整记录在 events.jsonl。模型看原始数值样本、引用与截断标记，不反复接收宽表目录。"""
        view = []
        for event in self.history[-8:]:
            kind, value = event["event"], event["data"]
            if kind == "tool_result":
                value = {**value, "result": self._preview_tool_result(value["result"])}
            view.append({"event": kind, "data": value})
        return view

    def _tool(self, data):
        name, args = data.get("tool"), data.get("args")
        require(
            isinstance(name, str) and name in self.allowed_tools and isinstance(args, dict),
            "该角色没有这个工具，或 args 不符合说明",
        )
        if name == "read_fault_guide":
            names = args.get("fault_kinds")
            require(isinstance(names, list) and 1 <= len(names) <= 5
                    and all(isinstance(n, str) and n in FAULT_KINDS for n in names),
                    "fault_kinds 必须包含 1 至 5 个正式类型名")
        if name == "record_progress":
            require(
                all(isinstance(args.get(k), str) and args[k].strip() for k in ("finding", "next_step")),
                "进展笔记需要 finding 与 next_step，不记录内部推理",
            )
            ids = args.get("evidence_refs", [])
            require(
                isinstance(ids, list) and all(isinstance(r, str) and r in self.seen for r in ids),
                "笔记只引用本会话收到的证据",
            )
            call_no = self.rt.budget.tool(self.chain, supplement=self.reseed_budget)
            started = time.monotonic()
            self.progress("tool_start", tool=name, call_no=call_no)
            note_status = "failed"
            try:
                self.note("progress_note", args)
                if self.investigation is not None:
                    self.investigation.notes.append(copy.deepcopy(args))
                note_status = "recorded"
            finally:
                self.progress(
                    "tool_end",
                    tool=name,
                    call_no=call_no,
                    elapsed_seconds=time.monotonic() - started,
                    status=note_status,
                    evidence_count=0,
                )
            return False  # 笔记本身没有取得新观测。
        if name == "replay_evidence":
            require(args.get("evidence_ref") in self.seen, "只能重放已交给本会话的证据")
        signature = (name, json.dumps(args, sort_keys=True, ensure_ascii=False, allow_nan=False))
        previous = self.query_history.reusable(signature)
        if name != "replay_evidence":
            cached = previous
            if cached:
                if name != "read_fault_guide":
                    self.rt.tele.check_current()
                if name == "query_graph" and getattr(self, "branch_frontier", None) is not None:
                    self.branch_frontier.observe(self.chain, self.branch_chain["revision"], args, cached["result"])
                cached["reuse_count"] += 1
                self.note(
                    "tool_result",
                    {
                        "tool": name,
                        "args": args,
                        "result": copy.deepcopy(cached["result"]),
                        "reused": True,
                        "new_observation": False,
                        "query_no": cached["query_no"],
                        "reuse_count": cached["reuse_count"],
                        "message": (
                            "返回这项查询已有的结果，未重新执行工具、未新增证据或工具开销。"
                        ),
                    },
                )
                self.repeated(name, args, cached)
                return False
        is_free_guide = name == "read_fault_guide" and bool(getattr(self.rt.cfg, "free_fault_guide", True))
        if is_free_guide:
            call_no = self.rt.budget.tools
        else:
            call_no = self.rt.budget.tool(self.chain, supplement=self.reseed_budget)
        started = time.monotonic()
        target = {
            k: args[k]
            for k in ("operation", "action", "component", "table", "metric", "window", "direction")
            if isinstance(args.get(k), str)
        }
        self.progress("tool_start", tool=name, call_no=call_no, target=target)
        try:
            if name == "read_fault_guide":
                names = args.get("fault_kinds")
                result = {
                    "status": "ok",
                    "guide": {n: fault_kind_sections()[n] for n in names},
                    "evidence_refs": [],
                    "budget_free": is_free_guide,
                    "note": "通用类型说明，不是案例观测。" + ("不消耗工具额度。" if is_free_guide else ""),
                }
            else:
                result = self.rt.tele.call(name, args)
        except Exception as exc:
            result = {"status": "technical_failure", "error": f"{type(exc).__name__}: {exc}"}
        except BaseException as exc:
            self.progress(
                "tool_end",
                tool=name,
                call_no=call_no,
                target=target,
                status="interrupted",
                elapsed_seconds=time.monotonic() - started,
                error_type=type(exc).__name__,
            )
            raise
        summary = result if isinstance(result, dict) else {}
        self.progress(
            "tool_end",
            tool=name,
            call_no=call_no,
            target=target,
            status=summary.get("status", "invalid_result"),
            elapsed_seconds=time.monotonic() - started,
            row_count=len(summary["rows"]) if isinstance(summary.get("rows"), list) else None,
            edge_count=len(summary["edges"]) if isinstance(summary.get("edges"), list) else None,
            evidence_count=len(refs_in(summary)),
            truncated=bool(summary.get("truncated", False)),
        )
        require(isinstance(result, dict), "工具没有返回对象")
        if name == "query_graph" and getattr(self, "branch_frontier", None) is not None:
            self.branch_frontier.observe(self.chain, self.branch_chain["revision"], args, result)
        self.query_history.remember(signature, name, args, result, self.id, data.get("reason", ""))
        if self.role == "seed":
            self.query_history.queries[signature]["seed_round"] = getattr(self, "seed_round", None)
        success = result.get("status") in {"ok", "no_observations"}
        returned = refs_in(result)
        repeated_replay = (
            name == "replay_evidence" and previous is not None
            and (previous["result"].get("status") in {"ok", "no_observations"} or not success)
        )
        progressed = success and not repeated_replay
        if success:
            if name != "read_fault_guide" and (name != "inspect_telemetry" or args.get("action") == "rows"):
                self.data_queries += 1
            self.seen.update(returned)
            self.read_refs.update(returned)
            if name == "query_graph":
                for e in result.get("edges", []):
                    if e.get("window") in {"normal", "abnormal"} and e.get("caller") and e.get("callee"):
                        key = tuple(sorted((e["caller"], e["callee"])))
                        existing = self.neighbors.setdefault(key, [])
                        fact = {k: e.get(k) for k in ("caller", "callee", "window", "evidence_refs")}
                        if fact not in existing:
                            existing.append(fact)
        else:
            self.failures.append({"tool": name, "args": args, "result": result})
        self.note("tool_result", {"tool": name, "args": args, "result": result})
        if repeated_replay:
            record = self.query_history.queries[signature]
            record["reuse_count"] += 1
            self.repeated(name, args, record, executed=True)
        return progressed

    def synthesis_request(self, context):
        """构造与实际综合请求一致的提示词，供请求前估算。"""
        system, template = prompt(self.role)
        system += "\n本轮只输出一个 JSON 对象，不调用工具。"
        payload = {"case_handle": self.rt.handle, **context,
                   "format_feedback": [v for v in self.history if v["event"] == "action_rejected"][-2:],
                   "incident_description": getattr(self.rt.cfg, "incident_description", "")}
        if self.correction:
            payload["本轮纠错指令"] = f"请纠正这一处：{self.correction}。只返回符合本阶段协议的一个完整 JSON 对象。"
        serialized, instruction = render_context(payload, self.rt.cfg)
        return system + instruction, template.replace("{{context}}", serialized)

    def synthesis_size(self, context, *, request=None):
        """已配置本地分词器则计数，否则使用 UTF-8 字节保守估算。"""
        system, user = self.synthesis_request(context) if request is None else request
        cfg = self.rt.cfg
        path = getattr(cfg, "synthesis_tokenizer_file", None)
        if path:
            tokenizer = synthesis_tokenizer(path)
            estimated = len(tokenizer.encode(system, add_special_tokens=False).ids) + len(
                tokenizer.encode(user, add_special_tokens=False).ids)
            method = "configured_tokenizer_text_count_excluding_message_wrapper"
        else:
            estimated = len(system.encode("utf-8")) + len(user.encode("utf-8"))
            method = "utf8_bytes_conservative_estimate_not_exact"
        limit = cfg.synthesis_context_limit - cfg.synthesis_output_reserve - cfg.synthesis_context_margin
        return {"estimated_input_tokens": estimated, "method": method,
                "input_budget": limit, "fits": estimated <= limit}

    def _use_call_turn(self, synthesis):
        if getattr(self.rt.model, "supports_call_turn", False) is not True:
            return False
        cfg = self.rt.cfg
        native = bool(getattr(cfg, "native_tool_calls", False)) and not self._mt_tools_disabled and not synthesis
        multi = bool(getattr(cfg, "multi_turn_messages", False))
        return native or multi

    def _build_full_payload(self, context, allowed_actions, final_only, control, offered):
        payload = {
            "case_handle": self.rt.handle,
            "catalog": self.rt.compact_catalog,
            "fault_kinds": list(FAULT_KINDS) if self.role != "seed" else [],
            **context,
            "budget": self.rt.budget.snapshot(),
            "final_action_only": final_only,
            "query_control": control,
            "allowed_control_actions": allowed_actions,
            "available_refs": sorted(self.seen),
            "history": self.recent(),
        }
        if self.investigation is not None:
            payload["investigation_summary"] = self.investigation.summary(
                context["chain"], self.neighbors
            )
            frontier_view = getattr(self, "branch_frontier_view", None)
            if frontier_view is not None:
                payload["branch_frontier"] = frontier_view()
        elif self.role == "seed":
            payload["investigation_summary"] = self.query_history.query_summary()
        if self.role == "l1":
            payload["available_evidence_choices"] = [
                {"choice_id": choice, "evidence_ref": ref} for choice, ref in offered.items()
            ]
        payload["incident_description"] = getattr(self.rt.cfg, "incident_description", "")
        if self._budget_close_notice:
            payload["budget_close_notice"] = self._budget_close_notice
        if self.correction:
            payload["本轮纠错指令"] = (
                f"请纠正这一处：{self.correction}。请只返回符合本阶段协议的合法动作。"
            )
        return payload

    def _build_mt_initial_and_delta(self, context, actions, allowed_actions, final_only, control, offered,
                                    *, use_tools, multi_turn, synthesis):
        """Maintain strict append-only ``self._mt_messages`` for KV prefix caching."""
        base_system, template = prompt(self.role)
        schema_actions = _stable_action_schema_names(self.role, actions)
        if synthesis:
            sig = (self.role, "synthesis", id(context.get("working_set")))
        else:
            sig = (self.role, tuple(sorted(self.allowed_tools)), schema_actions, bool(use_tools), False)

        compact_limit = max(32_000, int(getattr(self.rt.cfg, "multi_turn_compact_chars", 240_000)))
        history_cleared = (not synthesis) and (len(self.history) < self._mt_history_len)
        must_reset = (
            not multi_turn
            or not self._mt_messages
            or self._mt_signature != sig
            or history_cleared
            or _messages_char_size(self._mt_messages) > compact_limit
        )

        if must_reset:
            self._mt_messages = []
            self._mt_signature = sig
            self._mt_last_state = None
            self._mt_sent_refs = set()
            self._mt_open_control_call_id = None
            self._mt_pending_text_results = []
            if synthesis:
                static_sys = base_system + "\n本轮只输出一个 JSON 对象，不调用工具。"
                self._mt_tools = None
                payload = {
                    "case_handle": self.rt.handle,
                    "incident_description": getattr(self.rt.cfg, "incident_description", ""),
                    **context,
                    "format_feedback": [v for v in self.history if v["event"] == "action_rejected"][-2:],
                }
                if self.correction:
                    payload["本轮纠错指令"] = f"请纠正这一处：{self.correction}。只返回符合本阶段协议的一个完整 JSON 对象。"
                init_user = template.replace("{{context}}", model_dump(payload)) + f"\n当前角色编号：{self.id}"
                self._mt_messages = [
                    {"role": "system", "content": static_sys},
                    {"role": "user", "content": init_user},
                ]
                self._mt_last_state = {
                    "phase": context.get("phase"),
                    "allowed_actions": list(context.get("allowed_actions", [])),
                    "lookup_calls_used": context.get("lookup_calls_used"),
                    "formal_attempts_used": context.get("formal_attempts_used"),
                }
            else:
                if use_tools:
                    self._mt_tools = build_session_tools(self.allowed_tools, schema_actions, role=self.role)
                    parallel_hint = (
                        "同一轮可并行发起多个只读查询工具调用以节省轮次；控制动作请单独一轮调用。"
                        if getattr(self.rt.cfg, "parallel_tool_calls", True)
                        else "每轮调用一个工具或控制动作。"
                    )
                    static_sys = (
                        base_system
                        + "\n本会话已启用标准 function/tool calling：请直接通过 tools 调用只读查询工具或本阶段控制动作。"
                        + parallel_hint
                        + "若需引用证据，请严格使用本会话已获得的编号。"
                    )
                else:
                    self._mt_tools = None
                    static_sys = (
                        base_system
                        + "\n可用工具（程序实际提供的参数）：\n"
                        + model_dump(self.allowed_tools)
                        + "\n允许的控制动作："
                        + ", ".join(schema_actions)
                    )
                payload = self._build_full_payload(context, allowed_actions, final_only, control, offered)
                init_user = template.replace("{{context}}", model_dump(payload)) + f"\n当前角色编号：{self.id}"
                if final_only:
                    init_user += (
                        "\n[本轮约束] 停止所有工具调用（含重放、指南与笔记），只允许控制动作："
                        + ", ".join(allowed_actions)
                    )
                self._mt_messages = [
                    {"role": "system", "content": static_sys},
                    {"role": "user", "content": init_user},
                ]
                self._mt_sent_refs = set(self.seen)
                frontier_rev = (payload.get("branch_frontier") or {}).get("frontier_revision")
                self._mt_last_state = {
                    "context_fp": {
                        k: model_dump(v) for k, v in context.items()
                        if k not in {"seed_and_target_samples", "evidence_samples", "working_set"}
                    },
                    "allowed_control_actions": list(allowed_actions),
                    "frontier_revision": frontier_rev,
                }
            self._mt_history_len = len(self.history)
            return

        # Close any pending control tool_call before appending next user turn (OpenAI protocol invariant).
        if self._mt_open_control_call_id is not None:
            tool_ack = (
                {"status": "rejected", "error": self.correction}
                if self.correction
                else {"status": "accepted"}
            )
            self._mt_messages.append({
                "role": "tool",
                "tool_call_id": self._mt_open_control_call_id,
                "content": model_dump(tool_ack),
            })
            self._mt_open_control_call_id = None

        if synthesis:
            delta = {
                "phase": context.get("phase"),
                "allowed_actions": context.get("allowed_actions"),
                "lookup_calls_used": context.get("lookup_calls_used"),
                "lookup_calls_max": context.get("lookup_calls_max"),
                "formal_attempts_used": context.get("formal_attempts_used"),
                "formal_attempts_max": context.get("formal_attempts_max"),
                "meta_returns_left": context.get("meta_returns_left"),
            }
            if context.get("original_objects"):
                delta["original_objects"] = context["original_objects"]
            if context.get("validation_feedback"):
                delta["validation_feedback"] = context["validation_feedback"]
            if self.correction:
                delta["本轮纠错指令"] = f"请纠正这一处：{self.correction}。只返回一个完整 JSON 对象。"
            self._mt_messages.append({
                "role": "user",
                "content": "状态更新（working_set 保持不变，请直接基于前文与本轮新增材料决策）：\n" + model_dump(delta),
            })
            self._mt_history_len = len(self.history)
            return

        # Build compact incremental user delta containing ONLY changed fields.
        prev = self._mt_last_state or {}
        prev_fp = prev.get("context_fp") or {}
        delta = {"budget": self.rt.budget.snapshot()}
        new_fp = dict(prev_fp)
        for key, value in context.items():
            if key in {"seed_and_target_samples", "evidence_samples", "working_set"}:
                continue
            fp = model_dump(value)
            if prev_fp.get(key) != fp:
                delta[key] = value
                new_fp[key] = fp
        if list(allowed_actions) != prev.get("allowed_control_actions"):
            delta["allowed_control_actions"] = list(allowed_actions)
        new_refs = sorted(self.seen - self._mt_sent_refs)
        if new_refs:
            if self.role == "l1":
                ref_to_choice = {ref: choice for choice, ref in offered.items()}
                delta["new_evidence_choices"] = [
                    {"choice_id": ref_to_choice[r], "evidence_ref": r}
                    for r in new_refs if r in ref_to_choice
                ]
            else:
                delta["new_available_refs"] = new_refs
            self._mt_sent_refs.update(new_refs)
        frontier_rev = prev.get("frontier_revision")
        frontier_view_fn = getattr(self, "branch_frontier_view", None)
        if self.investigation is not None and frontier_view_fn is not None:
            fv = frontier_view_fn()
            if fv.get("frontier_revision") != frontier_rev:
                delta["branch_frontier"] = fv
                frontier_rev = fv.get("frontier_revision")
        if control.get("consecutive_repeats", 0) > 0:
            delta["query_control"] = control
        if final_only:
            delta["final_action_only"] = True
            delta["stop_tools_instruction"] = (
                "本轮停止所有工具调用（含重放、指南与笔记），只允许控制动作："
                + ", ".join(allowed_actions)
            )
            if self._budget_close_notice:
                delta["budget_close_notice"] = self._budget_close_notice
        if self._mt_pending_text_results:
            delta["tool_results"] = self._mt_pending_text_results
            self._mt_pending_text_results = []
        if self.correction:
            delta["本轮纠错指令"] = f"请纠正这一处：{self.correction}。"
        self._mt_last_state = {
            "context_fp": new_fp,
            "allowed_control_actions": list(allowed_actions),
            "frontier_revision": frontier_rev,
        }
        # Ensure strict user/assistant alternation when prior turn failed before appending assistant.
        if self._mt_messages and self._mt_messages[-1].get("role") == "user":
            self._mt_messages.append({"role": "assistant", "content": ""})
        self._mt_messages.append({
            "role": "user",
            "content": "状态更新：\n" + model_dump(delta),
        })
        self._mt_history_len = len(self.history)

    def _convert_tool_call(self, name, args_obj, offered):
        """Convert one OpenAI function tool_call into canonical internal action dict."""
        if name in self.allowed_tools:
            args = dict(args_obj)
            why = args.pop("reason", "")
            if not isinstance(why, str):
                why = str(why)
            action = {"action": "tool", "tool": name, "args": args, "reason": why.strip() or f"调用 {name}"}
        else:
            action = {"action": name, **args_obj}
        if self.role == "l1":
            action, used = self.resolve_l1_choices(action, offered)
            if used:
                self.rt.records.event(self.id, "evidence_choice_resolved", {
                    "choices": [{"choice_id": choice, "evidence_ref": ref}
                                for choice, ref in used.items()]
                })
        return action

    def _assistant_msg_from_turn(self, turn):
        msg = {"role": "assistant", "content": turn.get("content") or ""}
        if turn.get("tool_calls"):
            msg["tool_calls"] = copy.deepcopy(turn["tool_calls"])
            if not msg["content"]:
                msg["content"] = None
        if isinstance(turn.get("reasoning_content"), str) and turn["reasoning_content"]:
            msg["reasoning_content"] = turn["reasoning_content"]
        return msg

    def _apply_soft_budget(self, actions, final_only, synthesis):
        """在达到 Seed 单轮软上限或 L1 链软上限时平稳进入 final_action_only 收口，保留审核与提交余量。"""
        self._budget_close_notice = ""
        if synthesis:
            return final_only, list(actions)
        if self.role == "seed":
            self.seed_round_calls += 1
            cap = getattr(self, "seed_round_cap", None)
            if cap is not None and self.seed_round_calls >= cap:
                final_only = True
                self.seed_round_cap_reached = True
                self._budget_close_notice = (
                    f"本轮 Seed 调查已达模型调用上限（{cap} 次），请停止所有工具查询，"
                    "立即基于已有证据调用 propose_seeds 提交候选起点，为 L1/L2 留出充足调查预算。"
                )
            return final_only, list(actions)
        if self.role == "l1" and "review" in actions:
            self.l1_calls_total += 1
            self.l1_calls_since_review += 1
            can_submit = bool(getattr(self, "l1_can_submit_now", False))
            unrev_cap = getattr(self.rt.cfg, "l1_unreviewed_soft_model_calls", None)
            total_cap = getattr(self.rt.cfg, "l1_chain_soft_model_calls", None)
            if not final_only:
                if not can_submit and unrev_cap is not None and self.l1_calls_since_review >= unrev_cap:
                    final_only = True
                    self._budget_close_notice = (
                        f"本链未送审探索已达软上限（{unrev_cap} 次），请停止工具查询，"
                        "立即基于已有证据调用 review 送审（或 reseed/stop），确保在预算内完成审核与提交。"
                    )
                elif total_cap is not None and self.l1_calls_total >= total_cap:
                    final_only = True
                    self._budget_close_notice = (
                        f"本链累计调用已达软上限（{total_cap} 次），请停止工具查询并立即收口："
                        + ("当前版本已有有效审核，请直接调用 submit（或 reseed/stop）。"
                           if can_submit else "请立即调用 review 送审（或 reseed/stop）。")
                    )
            else:
                self._budget_close_notice = (
                    "已进入预留的收口决定轮，请停止所有工具查询："
                    + ("当前版本已有有效审核，请立即调用 submit（或 reseed/stop）。"
                       if can_submit else "请立即调用 review 送审（或 reseed/stop），系统已为 L2 审核与最终提交预留额度。")
                )
            if final_only and getattr(self, "l1_final_allowed_actions", None):
                filtered = [a for a in actions if a in self.l1_final_allowed_actions]
                return final_only, (filtered or list(actions))
            return final_only, list(actions)
        if self.role == "meta" and final_only:
            return final_only, [a for a in actions if a in {"select", "conclude"}]
        return final_only, list(actions)

    def _step_call_turn(self, context, actions, *, slot=None, synthesis=False):
        """Native tool_calls + append-only multi-turn execution loop."""
        cfg = self.rt.cfg
        multi_turn = bool(getattr(cfg, "multi_turn_messages", False))
        json_failures = 0
        max_json_retries = cfg.max_json_retries
        while True:
            if self.rt.provider_stop.is_set():
                raise self.rt.provider_failure
            use_tools = bool(getattr(cfg, "native_tool_calls", False)) and not self._mt_tools_disabled and not synthesis
            if synthesis:
                synthesis_request = self.synthesis_request(context)
                size = self.synthesis_size(context, request=synthesis_request)
                if not size["fits"]:
                    raise StageFailure(
                        f"综合请求计数或估算 {size['estimated_input_tokens']}（{size['method']}），"
                        f"超过输入预算 {size['input_budget']}；未发送模型"
                    )
            try:
                with self.rt.budget.lock:
                    budget_role = (
                        ("synthesis_lookup" if self.role == "synthesis_lookup" else "synthesis")
                        if synthesis else self.role
                    )
                    final_only = self.rt.budget.model(
                        budget_role, self.chain, slot, supplement=self.reseed_budget
                    )
                    call_no = self.rt.budget.models
            except Limit:
                if json_failures:
                    self.progress(
                        "json_retry_stopped",
                        status="budget_exhausted",
                        detail=f"已重试 {json_failures - 1}/{max_json_retries} 次；本阶段可用模型额度不足",
                    )
                raise
            control = self.query_control()
            final_only = final_only or control["decision_required"]
            final_only, allowed_actions = self._apply_soft_budget(actions, final_only, synthesis)
            offered = self.evidence_choices.available(self.seen) if (self.role == "l1" and not synthesis) else {}
            self._build_mt_initial_and_delta(
                context, actions, allowed_actions, final_only, control, offered,
                use_tools=use_tools, multi_turn=multi_turn, synthesis=synthesis,
            )
            retry = {"json_retry_no": json_failures, "max_json_retries": max_json_retries} if json_failures else {}
            started = time.monotonic()
            self.progress("model_start", call_no=call_no, status="waiting", **retry)
            outcome = {"status": "interrupted"}
            format_error = None
            turn = None
            try:
                turn = self.rt.model.call_turn(
                    self._mt_messages,
                    tools=self._mt_tools if use_tools else None,
                    tool_choice="auto" if use_tools else None,
                    parallel_tool_calls=bool(getattr(cfg, "parallel_tool_calls", True)) if use_tools else None,
                    agent_id=self.id,
                )
                outcome = {"status": "replied"}
            except UnsupportedToolCallingError:
                self._mt_tools_disabled = True
                self.reset_conversation()
                outcome = {"status": "tools_downgraded"}
                # Immediately continue loop in JSON mode without counting as bad JSON.
                continue
            except ValueError as exc:
                outcome = {"status": "invalid_response", "error_type": type(exc).__name__}
                format_error = f"输出不是有效 JSON 或工具调用：{exc}"
            except Exception as exc:
                self.rt.provider_failure = exc
                self.rt.provider_stop.set()
                outcome = {"status": "provider_failure", "error_type": type(exc).__name__}
                raise
            finally:
                self.progress(
                    "model_end", call_no=call_no, elapsed_seconds=time.monotonic() - started, **outcome, **retry
                )

            if format_error is not None:
                json_failures += 1
                self._record_rejection(format_error, json_failures)
                if synthesis:
                    raise Invalid(format_error)
                if json_failures > max_json_retries:
                    detail = f"最后一项：{self.correction}"
                    self.progress(
                        "json_retry_stopped", status="technical_failure",
                        call_no=call_no, max_json_retries=max_json_retries, detail=detail,
                    )
                    raise StageFailure(f"JSON 纠错重试 {max_json_retries} 次后仍失败，{detail}")
                continue

            tool_calls = turn.get("tool_calls") or []
            if not synthesis and tool_calls:
                if json_failures:
                    json_failures = 0
                    self.correction = ""
                if multi_turn:
                    self._mt_messages.append(self._assistant_msg_from_turn(turn))
                read_calls = [tc for tc in tool_calls if tc["function"]["name"] in self.allowed_tools]
                ctrl_calls = [tc for tc in tool_calls if tc["function"]["name"] not in self.allowed_tools]

                # Case A: Single control action (standard path).
                if not read_calls and len(ctrl_calls) == 1:
                    tc = ctrl_calls[0]
                    fn_name = tc["function"]["name"]
                    raw_args = tc["function"].get("arguments") or "{}"
                    try:
                        parsed_args = parse_model_json(raw_args) if raw_args.strip() else {}
                        require(isinstance(parsed_args, dict), "工具参数必须是 JSON 对象")
                        json.dumps(parsed_args, allow_nan=False)
                        action = self._convert_tool_call(fn_name, parsed_args, offered)
                        self.note("model_action", action)
                        require(action.get("action") in allowed_actions, f"本轮允许动作：{', '.join(allowed_actions)}")
                    except (ValueError, Invalid) as exc:
                        if multi_turn:
                            self._mt_messages.append({
                                "role": "tool", "tool_call_id": tc["id"],
                                "content": model_dump({"status": "invalid_action", "error": str(exc)}),
                            })
                        self.reject(exc, action=fn_name)
                        continue
                    if multi_turn:
                        self._mt_open_control_call_id = tc["id"]
                    if self.role == "l1":
                        self.last_final_action_only = final_only
                    self._mt_history_len = len(self.history)
                    return action

                # Case B: Multiple control actions with no read-only calls -> reject cleanly.
                if not read_calls and len(ctrl_calls) > 1:
                    err = "每轮只能调用一个控制动作（批量延伸可用 extend.edges 传 1~3 条连续边）"
                    if multi_turn:
                        for tc in ctrl_calls:
                            self._mt_messages.append({
                                "role": "tool", "tool_call_id": tc["id"],
                                "content": model_dump({"status": "rejected", "error": err}),
                            })
                    self.reject(err)
                    continue

                # Case C: One or more read-only tool calls (possibly mixed with deferred control calls).
                if control["decision_required"]:
                    if multi_turn:
                        for tc in tool_calls:
                            self._mt_messages.append({
                                "role": "tool", "tool_call_id": tc["id"],
                                "content": model_dump({"status": "blocked", "error": control["reason"]}),
                            })
                    raise NoProgress(
                        "连续重复读取已达上限，要求用已有证据作决定后仍请求查询；当前调查未完成。",
                        control,
                    )
                if final_only:
                    err = "这是预留的最终决定轮，不能再发起工具查询"
                    if multi_turn:
                        for tc in tool_calls:
                            self._mt_messages.append({
                                "role": "tool", "tool_call_id": tc["id"],
                                "content": model_dump({"status": "blocked", "error": err}),
                            })
                    self.reject(err, action="tool")
                    continue

                any_progressed = False
                first_error = None
                budget_hit = False
                raise_budget = False
                for tc in tool_calls:
                    tc_id = tc["id"]
                    fn_name = tc["function"]["name"]
                    if fn_name not in self.allowed_tools:
                        if multi_turn:
                            self._mt_messages.append({
                                "role": "tool", "tool_call_id": tc_id,
                                "content": model_dump({
                                    "status": "deferred",
                                    "message": "已先执行同轮只读工具；请结合返回结果后再单独调用该控制动作。",
                                }),
                            })
                        continue
                    if budget_hit:
                        if multi_turn:
                            self._mt_messages.append({
                                "role": "tool", "tool_call_id": tc_id,
                                "content": model_dump({
                                    "status": "tool_budget_exhausted",
                                    "message": "工具额度已用完，跳过本轮剩余工具调用。",
                                }),
                            })
                        continue
                    raw_args = tc["function"].get("arguments") or "{}"
                    try:
                        parsed_args = parse_model_json(raw_args) if raw_args.strip() else {}
                        require(isinstance(parsed_args, dict), "工具参数必须是 JSON 对象")
                        json.dumps(parsed_args, allow_nan=False)
                        action = self._convert_tool_call(fn_name, parsed_args, offered)
                        self.note("model_action", action)
                        progressed = self._tool(action)
                        any_progressed = any_progressed or progressed
                        if multi_turn:
                            last_ev = self.history[-1] if self.history else None
                            if last_ev and last_ev["event"] == "tool_result":
                                ev_data = last_ev["data"]
                                body = {"result": self._preview_tool_result(ev_data["result"])}
                                if ev_data.get("reused"):
                                    body["reused"] = True
                                    body["message"] = ev_data.get("message", "")
                            else:
                                body = {"status": "recorded"}
                            self._mt_messages.append({
                                "role": "tool", "tool_call_id": tc_id,
                                "content": model_dump(body),
                            })
                    except Limit:
                        budget_hit = True
                        self.note("tool_budget_exhausted", "当前调查可用的工具额度已用完（部分额度可能预留给补种）；用已有证据决定或明确停止。")
                        if multi_turn:
                            self._mt_messages.append({
                                "role": "tool", "tool_call_id": tc_id,
                                "content": model_dump({
                                    "status": "tool_budget_exhausted",
                                    "message": "工具额度已用完；请依据已有证据决定或明确停止。",
                                }),
                            })
                        if self.history[-3:-2] and self.history[-3]["event"] == "tool_budget_exhausted":
                            raise_budget = True
                    except (ValueError, Invalid) as exc:
                        if first_error is None:
                            first_error = exc
                        if multi_turn:
                            self._mt_messages.append({
                                "role": "tool", "tool_call_id": tc_id,
                                "content": model_dump({"status": "invalid_tool_call", "error": str(exc)}),
                            })
                if raise_budget:
                    raise Limit("tool_budget_exhausted")
                if any_progressed:
                    self.accepted()
                elif first_error is not None:
                    self.reject(first_error, action="tool")
                self._mt_history_len = len(self.history)
                continue

            # Plain text response path (synthesis, native_tool_calls=False, or text fallback).
            content = turn.get("content") or ""
            # Multi-call DeepSeek DSML fallback when a model outputs XML invokes as text.
            if not synthesis:
                dsml_list = parse_dsml_tool_calls(content)
                if len(dsml_list) > 1 and all(d["name"] in self.allowed_tools for d in dsml_list):
                    if json_failures:
                        json_failures = 0
                        self.correction = ""
                    if multi_turn:
                        self._mt_messages.append({"role": "assistant", "content": content})
                    if control["decision_required"]:
                        raise NoProgress(
                            "连续重复读取已达上限，要求用已有证据作决定后仍请求查询；当前调查未完成。",
                            control,
                        )
                    if final_only:
                        self.reject("这是预留的最终决定轮，不能再发起工具查询", action="tool")
                        continue
                    summaries = []
                    any_prog = False
                    for item in dsml_list:
                        try:
                            act = self._convert_tool_call(item["name"], item["arguments"], offered)
                            self.note("model_action", act)
                            any_prog = self._tool(act) or any_prog
                            last_ev = self.history[-1]["data"] if self.history and self.history[-1]["event"] == "tool_result" else None
                            summaries.append({
                                "tool": item["name"],
                                "result": self._preview_tool_result(last_ev["result"]) if last_ev else {"status": "recorded"},
                            })
                        except Limit:
                            self.note("tool_budget_exhausted", "当前调查可用的工具额度已用完（部分额度可能预留给补种）；用已有证据决定或明确停止。")
                            summaries.append({"tool": item["name"], "status": "tool_budget_exhausted"})
                            break
                        except Invalid as exc:
                            summaries.append({"tool": item["name"], "error": str(exc)})
                    if any_prog:
                        self.accepted()
                    if multi_turn:
                        self._mt_pending_text_results.extend(summaries)
                    self._mt_history_len = len(self.history)
                    continue

            try:
                action = parse_model_json(content)
                if not isinstance(action, dict):
                    raise ValueError("模型必须返回单个 JSON 对象")
                json.dumps(action, allow_nan=False)
            except ValueError as exc:
                json_failures += 1
                fmt_err = f"输出不是有效 JSON：{exc}"
                self._record_rejection(fmt_err, json_failures)
                if multi_turn:
                    self._mt_messages.append({"role": "assistant", "content": content[:2000] if content else ""})
                if synthesis:
                    raise Invalid(fmt_err)
                if json_failures > max_json_retries:
                    detail = f"最后一项：{self.correction}"
                    self.progress(
                        "json_retry_stopped", status="technical_failure",
                        call_no=call_no, max_json_retries=max_json_retries, detail=detail,
                    )
                    raise StageFailure(f"JSON 纠错重试 {max_json_retries} 次后仍失败，{detail}")
                continue

            if json_failures:
                json_failures = 0
                self.correction = ""
            if multi_turn:
                self._mt_messages.append({"role": "assistant", "content": content})
            self.note("model_action", action)
            try:
                if synthesis:
                    self._mt_history_len = len(self.history)
                    return action
                if self.role == "l1":
                    action, used = self.resolve_l1_choices(action, offered)
                    if used:
                        self.rt.records.event(self.id, "evidence_choice_resolved", {
                            "choices": [{"choice_id": choice, "evidence_ref": ref}
                                        for choice, ref in used.items()]
                        })
                if action.get("action") != "tool":
                    require(action.get("action") in allowed_actions, f"本轮允许动作：{', '.join(allowed_actions)}")
                    if self.role == "l1":
                        self.last_final_action_only = final_only
                    self._mt_history_len = len(self.history)
                    return action
                if control["decision_required"]:
                    raise NoProgress(
                        "连续重复读取已达上限，要求用已有证据作决定后仍请求查询；当前调查未完成。",
                        control,
                    )
                require(not final_only, "这是预留的最终决定轮，不能再发起工具查询")
                try:
                    if self._tool(action):
                        self.accepted()
                    if multi_turn and self.history and self.history[-1]["event"] == "tool_result":
                        ev_data = self.history[-1]["data"]
                        self._mt_pending_text_results.append({
                            "tool": ev_data["tool"],
                            "reused": bool(ev_data.get("reused")),
                            "result": self._preview_tool_result(ev_data["result"]),
                        })
                except Limit:
                    self.note("tool_budget_exhausted", "当前调查可用的工具额度已用完（部分额度可能预留给补种）；用已有证据决定或明确停止。")
                    if self.history[-3:-2] and self.history[-3]["event"] == "tool_budget_exhausted":
                        raise
            except Invalid as exc:
                self.reject(exc, action=action.get("action") if isinstance(action, dict) else None)
            self._mt_history_len = len(self.history)

    def step(self, context, actions, *, slot=None, synthesis=False):
        """工具动作实际执行后再送回模型；有控制决定时返回所属上层，不转交链的写权限。"""
        self.progress_chain = context.get("chain")
        self.progress_stage = "synthesis" if synthesis else self.role
        if self._use_call_turn(synthesis):
            return self._step_call_turn(context, actions, slot=slot, synthesis=synthesis)

        system, template = prompt(self.role)
        system += (
            "\n本轮只输出正式答案对象，不调用工具。"
            if synthesis
            else "\n可用工具（程序实际提供的参数）：\n"
            + model_dump(self.allowed_tools)
            + "\n允许的控制动作："
            + ", ".join(actions)
        )
        json_failures = 0
        max_json_retries = self.rt.cfg.max_json_retries
        while True:
            if self.rt.provider_stop.is_set():
                raise self.rt.provider_failure
            if synthesis:
                synthesis_request = self.synthesis_request(context)
                size = self.synthesis_size(context, request=synthesis_request)
                if not size["fits"]:
                    raise StageFailure(f"综合请求计数或估算 {size['estimated_input_tokens']}（{size['method']}），超过输入预算 {size['input_budget']}；未发送模型")
            try:
                with self.rt.budget.lock:
                    budget_role = ("synthesis_lookup" if self.role == "synthesis_lookup" else "synthesis") if synthesis else self.role
                    final_only = self.rt.budget.model(
                        budget_role, self.chain, slot, supplement=self.reseed_budget
                    )
                    call_no = self.rt.budget.models
            except Limit:
                if json_failures:
                    self.progress(
                        "json_retry_stopped",
                        status="budget_exhausted",
                        detail=f"已重试 {json_failures - 1}/{max_json_retries} 次；本阶段可用模型额度不足",
                    )
                raise
            control = self.query_control()
            final_only = final_only or control["decision_required"]
            final_only, allowed_actions = self._apply_soft_budget(actions, final_only, synthesis)
            if synthesis:
                call_system, user = synthesis_request
            else:
                offered = self.evidence_choices.available(self.seen) if self.role == "l1" else {}
                payload = self._build_full_payload(context, allowed_actions, final_only, control, offered)
                serialized, instruction = render_context(payload, self.rt.cfg)
                user = template.replace("{{context}}", serialized)
                call_system = system + instruction
            if final_only and not synthesis:
                call_system += (
                    "\n本轮停止所有工具调用，包括证据重放和进展记录。只允许控制动作："
                    + ", ".join(allowed_actions)
                    + "。请依据已有证据决定；未解决的问题如实说明。"
                )
            retry = {"json_retry_no": json_failures, "max_json_retries": max_json_retries} if json_failures else {}
            started = time.monotonic()
            self.progress("model_start", call_no=call_no, status="waiting", **retry)
            outcome = {"status": "interrupted"}
            format_error = None
            try:
                action = self.rt.model.call(call_system, user, agent_id=self.id)
                outcome = {"status": "replied"}
            except ValueError as exc:
                outcome = {"status": "invalid_response", "error_type": type(exc).__name__}
                format_error = f"输出不是有效 JSON：{exc}"
            except Exception as exc:
                self.rt.provider_failure = exc
                self.rt.provider_stop.set()
                outcome = {"status": "provider_failure", "error_type": type(exc).__name__}
                raise
            finally:
                self.progress(
                    "model_end", call_no=call_no, elapsed_seconds=time.monotonic() - started, **outcome, **retry
                )
            if format_error is not None:
                json_failures += 1
                self._record_rejection(format_error, json_failures)
                if synthesis:
                    raise Invalid(format_error)
                if json_failures > max_json_retries:
                    detail = f"最后一项：{self.correction}"
                    self.progress(
                        "json_retry_stopped",
                        status="technical_failure",
                        call_no=call_no,
                        max_json_retries=max_json_retries,
                        detail=detail,
                    )
                    raise StageFailure(f"JSON 纠错重试 {max_json_retries} 次后仍失败，{detail}")
                continue
            if json_failures:
                json_failures = 0
                self.correction = ""
            self.note("model_action", action)
            try:
                if synthesis:
                    return action
                require(isinstance(action, dict), "必须返回 JSON 对象")
                if self.role == "l1":
                    action, used = self.resolve_l1_choices(action, offered)
                    if used:
                        self.rt.records.event(self.id, "evidence_choice_resolved", {
                            "choices": [{"choice_id": choice, "evidence_ref": ref}
                                        for choice, ref in used.items()]
                        })
                if action.get("action") != "tool":
                    require(action.get("action") in allowed_actions, f"本轮允许动作：{', '.join(allowed_actions)}")
                    if self.role == "l1":
                        self.last_final_action_only = final_only
                    return action
                if control["decision_required"]:
                    raise NoProgress(
                        "连续重复读取已达上限，要求用已有证据作决定后仍请求查询；当前调查未完成。",
                        control,
                    )
                require(not final_only, "这是预留的最终决定轮，不能再发起工具查询")
                try:
                    if self._tool(action):
                        self.accepted()
                except Limit:
                    self.note("tool_budget_exhausted", "当前调查可用的工具额度已用完（部分额度可能预留给补种）；用已有证据决定或明确停止。")
                    if self.history[-3:-2] and self.history[-3]["event"] == "tool_budget_exhausted":
                        raise
            except Invalid as exc:
                self.reject(exc, action=action.get("action") if isinstance(action, dict) else None)


def text_field(obj, key):
    v = obj.get(key)
    require(isinstance(v, str) and v.strip(), f"{key} 需要具体文字")
    return v.strip()


def object_list(obj, key):
    items = obj.get(key)
    require(isinstance(items, list) and all(isinstance(x, dict) for x in items), f"{key} 必须为对象列表")
    return items


def status_for(exc):
    return (
        "budget_exhausted"
        if isinstance(exc, Limit)
        else "investigation_stopped"
        if isinstance(exc, NoProgress)
        else "technical_failure"
    )


def evidence_scopes(case, refs):
    """Read stored metadata only; free SQL is not parsed into invented request scopes."""
    rows = []
    for ref in refs:
        evidence = case.rt.tele.evidence(ref)
        details = evidence.get("details") or {}
        rows.append({"evidence_ref": ref, "data_version": evidence.get("data_version"),
                     "truncated": bool(evidence.get("truncated")),
                     "query": {k: copy.deepcopy(details[k]) for k in
                               ("tool", "window", "operation", "component_filter", "trace_id", "start", "end")
                               if k in details},
                     "request_scope_status": "scope_unknown"})
    return rows


def checked_symptom(case, obj, session):
    require(isinstance(obj, dict), "symptom 必须是对象或 null")
    result = {
        "service": case.rt.service(obj.get("service")),
        "description": text_field(obj, "description"),
        "evidence_refs": case.rt.refs(obj.get("evidence_refs"), session.seen),
    }
    for key in ("operation", "anomaly_kind", "scope"):
        if key in obj and obj[key] is not None:
            require(isinstance(obj[key], str) and bool(obj[key].strip()), f"{key} 必须是非空文字")
            result[key] = obj[key].strip()
    result["evidence_scopes"] = evidence_scopes(case, result["evidence_refs"])
    return result


def abnormal_refs(case, refs, cache=None):
    for ref in refs:
        _, _, sources = (case.rt.tele.validated_evidence(ref) if cache is None
                         else case.rt.tele.validated_evidence(ref, cache=cache))
        if any(name.startswith("abnormal_") for name in sources):
            return True
    return False
