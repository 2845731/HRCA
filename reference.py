"""原项目适配边界。模型参数在本项目配置，复用已有重试、审计和输出契约。"""

import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path
from settings import BASELINE, PROJECT

_MALFORMED_ERRORS = {
    "LLM 思考内容未完整结束；不能将其当成最终答案",
    "LLM 只返回了思考内容，没有最终答案",
    "LLM 返回了空内容",
}


def prepare_imports():
    """优先用当前环境；本机默认 Anaconda 与参考 .venv 同版本，可复用已装包。"""
    for root in (PROJECT,):
        if str(root) not in sys.path:
            sys.path.append(str(root))
    venv = BASELINE / ".venv"
    cfg = venv / "pyvenv.cfg"
    if os.name == "nt" and cfg.is_file():
        fields = dict(line.split(" = ", 1) for line in cfg.read_text().splitlines() if " = " in line)
        same_version = fields.get("version", "").split(".")[:2] == list(map(str, sys.version_info[:2]))
        if same_version:
            packages = venv / "Lib/site-packages"
            if str(packages) not in sys.path:
                sys.path.append(str(packages))
            if Path(sys.prefix) == venv and not importlib.util.find_spec("pandas"):
                sys.path.append(str(Path(sys.base_prefix) / "Lib/site-packages"))


prepare_imports()


def use_installed_runtime(script):
    """供两个无参数入口使用。缺少分析库时切换到已有环境，不安装或修改任何包。"""
    if all(importlib.util.find_spec(name) for name in ("duckdb", "sqlglot", "pyarrow", "pandas")):
        return
    runtime = BASELINE / ".venv/Scripts/python.exe"
    if runtime.is_file() and runtime.resolve() != Path(sys.executable).resolve():
        raise SystemExit(subprocess.call([str(runtime), "-B", str(Path(script).resolve()), *sys.argv[1:]]))
    raise SystemExit("缺少分析依赖，请使用 README 指定的本机 Python 或安装 requirements.txt。")


def load_project_client(runtime_context=None):
    """用本项目参数组装原客户端，不复制重试循环，也不加载旧实验的模型配置。"""
    from openai import OpenAI
    from llm_config import PROVIDERS, load_credentials
    from clients import minimax_client

    secrets = load_credentials()
    with minimax_client._LOCK:
        minimax_client._SECRETS.update(secrets.values())
    clients = []
    for row in PROVIDERS:
        sdk = OpenAI(
            api_key=secrets[row["provider"]],
            base_url=row["base_url"],
            timeout=row["timeout_seconds"],
            max_retries=0,  # 只使用原客户端的显式重试，避免两层重试叠加。
        )
        clients.append(minimax_client.MiniMaxClient(
            sdk,
            row["model"],
            provider=row["provider"],
            extra_body=row["extra_body"],
            settings=row,
            runtime_context=runtime_context,
        ))
    return minimax_client.FallbackClient(clients, max_rounds=1)


def _stage_for(agent_id: str) -> str:
    return "meta" if agent_id.startswith(("meta", "synthesis")) else "investigation"


class Model:
    """每案例创建独立客户端；通过 per-instance runtime_context 避免并发修改 os.environ。"""

    supports_call_turn = True

    def __init__(self, output_dir, case_name, attempt_id, cfg=None):
        if cfg is None:
            from settings import CONFIG
            cfg = CONFIG
        limit = getattr(cfg, "http_max_concurrent_requests", 4)
        if type(limit) is not int or not 1 <= limit <= 64:
            raise ValueError("http_max_concurrent_requests 必须是 1 至 64 的整数")
        self.context_prefix_cache = getattr(cfg, "context_prefix_cache", False)
        out = Path(output_dir)
        self.runtime_context = {
            "case_name": case_name,
            "attempt_id": attempt_id,
            "audit_dir": str(out / "llm_calls"),
            "cache_dir": str(out / "llm_cache"),
            "slot_dir": str(PROJECT / ".runtime/request_slots"),
            "max_concurrent_requests": limit,
            "compact_audit": bool(getattr(cfg, "audit_compact_writes", True)),
            "retry_jitter": bool(getattr(cfg, "retry_jitter", True)),
        }
        # Batch-constant slot limit retained in env for compatibility with legacy callers/tests.
        os.environ["PEARLRCA_LLM_MAX_CONCURRENT_REQUESTS"] = str(limit)
        self.client = load_project_client(runtime_context=self.runtime_context)

    def call(self, system: str, user: str, *, agent_id: str) -> dict:
        from clients.json_output import parse_model_json

        stage = _stage_for(agent_id)
        try:
            role = f"当前角色编号：{agent_id}"
            request_user = f"{user}\n{role}" if self.context_prefix_cache else f"{role}\n{user}"
            text = self.client.chat(system, request_user, stage=stage)
        except RuntimeError as exc:
            if str(exc) in _MALFORMED_ERRORS:
                raise ValueError("未得到完整最终 JSON，请只返回一个完整对象") from exc
            raise
        result = parse_model_json(text)
        if not isinstance(result, dict):
            raise ValueError("模型必须返回单个 JSON 对象")
        json.dumps(result, allow_nan=False)
        return result

    def call_turn(
        self,
        messages: list[dict],
        *,
        tools: list[dict] | None = None,
        tool_choice=None,
        parallel_tool_calls: bool | None = None,
        response_format=None,
        agent_id: str,
    ) -> dict:
        """Multi-turn request returning ``{content, tool_calls, finish_reason, returned_model, usage}``."""
        stage = _stage_for(agent_id)
        try:
            return self.client.chat_messages(
                messages,
                tools=tools,
                tool_choice=tool_choice,
                parallel_tool_calls=parallel_tool_calls,
                response_format=response_format,
                stage=stage,
            )
        except RuntimeError as exc:
            if str(exc) in _MALFORMED_ERRORS:
                raise ValueError("未得到完整最终回复或工具调用") from exc
            raise
