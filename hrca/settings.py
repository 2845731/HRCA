"""模型、数据集和各阶段的诊断预算。"""

from dataclasses import dataclass
from pathlib import Path

PROJECT = Path(__file__).resolve().parents[1]
DATASET = PROJECT.parent / "OpenRCA_v2_dataset"
RESULTS = PROJECT / "result"
TRACE_BUCKET_SECONDS = 5

# MiniMax 的 OpenAI 兼容接口。密钥只从环境变量或项目根目录的 .env 读取。
MODEL = "MiniMax-M3"
BASE_URL = "https://api.minimaxi.com/v1"
TIMEOUT_SECONDS = 600
MAX_RETRIES = 3
MAX_OUTPUT_TOKENS = 131_072


@dataclass(frozen=True)
class Settings:
    # 指定案例文件夹名；空元组表示不按名称筛选。
    case_names: tuple[str, ...] = ()
    # 未指定 case_names 时，最多选取多少个案例；None 表示不限制。
    case_limit: int | None = None
    incident_description: str = ""  # 用户提供的故障现象；留空表示不额外提供文字描述。
    # 同时运行的案例数；每个案例都有自己独立的调查次数和预算。
    case_workers: int = 8

    # 只去重同一次请求内完全一致的 JSON 对象；不删证据、不做模型摘要。
    context_exact_dedup: bool = True
    # 稳定内容前置、动态状态后置，帮助服务端自动前缀缓存；不省略字段。
    context_prefix_cache: bool = True
    native_tool_calls: bool = True
    parallel_tool_calls: bool = True
    multi_turn_messages: bool = True
    multi_turn_compact_chars: int = 240_000
    retry_jitter: bool = True
    free_fault_guide: bool = True
    tool_preview_rows: int = 20
    tool_preview_both_rows: int = 10
    evidence_preview_refs: int = 12
    evidence_preview_rows: int = 4
    synthesis_brief_reason_chars: int = 360
    # 同一批次所有案例共享的模型请求并发上限。
    http_max_concurrent_requests: int = 32

    # 首次 Seed 调查最多产生多少个候选起点；实际数量可能更少。
    initial_candidates: int = 4
    # 每个案例的候选起点总上限，包含首次 Seed 和后续补种。
    max_candidates: int = 8
    # 单个案例同时运行的 L1 调查任务数；不是整个批次的并发总数。
    # 设为 2 可避免多条候选链同时争抢共享预算而在送审前集体耗尽（批次仍由 case_workers 保持并发）。
    l1_workers: int = 2
    # 每个 L1 调查族的累计链数上限，包含初始链、fork 分支及补查新建的子链。
    chains_per_l1: int = 10
    branch_frontier_enabled: bool = True  # 是否共享同一调查族发现的分支线索。
    branch_frontier_summary_limit: int = 24  # 每次呈现给 L1 的分支线索摘要条目上限。
    # 每条调查链最多延伸的边数，即服务之间最多走多少跳；起点本身不算一跳。
    max_hops: int = 8
    # 每条调查链最多交给 L2 审核多少次；包含首次审核及后续重新审核。
    reviews_per_chain: int = 300
    # L1 的 review 送审动作首次校验失败后，最多额外纠错多少次；不是 L2 审核次数。
    max_l1_review_retries: int = 5
    # 每个案例首次 Seed 之外，最多补种多少轮；例如 2 表示最多 1 次首次 + 2 轮补种。
    seed_rounds: int = 5
    # 单轮初次 Seed 调查的模型调用软上限（达到后强制进入 final_action_only 提交 propose_seeds，不阻断补种轮）。
    # None 表示不限制；补种轮自动取 min(该值, max(12, 该值 // 2))。
    seed_max_model_calls: int | None = 36
    # 单条 L1 链在未获得新一轮 L2 审核前的探索模型调用软上限（达到后强制送审/止损，避免无限查工具耗尽预算）。
    l1_unreviewed_soft_model_calls: int | None = 28
    # 单条 L1 链累计模型调用软上限（达到后若已审核则强制 submit，未审核则强制 review→submit）。
    l1_chain_soft_model_calls: int | None = 44

    # 每个案例所有阶段共用的工具调用总上限；预留额度也包含在此上限内。
    max_tool_calls: int = 500
    # 每个案例所有阶段共用的模型调用总上限；预留额度也包含在此上限内。
    max_model_calls: int = 260
    # 从模型总预算中预留给 Meta 和 Synthesis 的额度，包含下方综合预留，不是额外次数。
    meta_reserve: int = 40
    # Meta 决策时为 Synthesis 回查和正式答案预留的模型调用额度，属于 meta_reserve 的一部分。
    # 须至少等于 synthesis_lookup_max + synthesis_max_attempts；meta_reserve 还须多留至少 1 次给 Meta。
    meta_synthesis_reserve: int = 24

    # Synthesis 正式答案最多生成多少次，包含首次生成及校验失败后的重试；格式错误也计入。
    synthesis_max_attempts: int = 8
    # 每一轮 Synthesis 回查最多调用模型多少次，所有轮次仍共享案例总预算。
    synthesis_lookup_max: int = 3
    # 综合缺少根因时，最多额外将具体问题交回 Meta 多少次；每次都包含原始 reason。
    synthesis_max_meta_returns: int = 3
    # 每次综合回流最多派发多少项 Meta 补查；与常规 meta_followups 分开计数。
    synthesis_recovery_followups_per_round: int = 3
    # 最终答案首次提交校验失败后，最多额外纠错多少次；3 表示最多提交 4 次。
    synthesis_final_max_retries: int = 3
    # 以下三个值是 token 额度，不是调用次数；综合输入预算由上下文上限减去输出预留及余量。
    synthesis_context_limit: int = 1_000_000  # 模型上下文总上限，包含输入与输出。
    synthesis_output_reserve: int = 131_072  # 为单次综合输出预留的 token 数。
    synthesis_context_margin: int = 32_768  # 为消息封装和计数误差预留的 token 数。
    synthesis_tokenizer_file: str | None = None  # 可选 tokenizer.json 路径；None 表示不指定。

    # 从案例总预算中为补种及其后续 L1 调查预留额度；不是额外预算，0 表示不预留。
    reseed_model_reserve: int = 24  # 预留的模型调用次数。
    reseed_tool_reserve: int = 24  # 预留的工具调用次数。
    # 每个案例 Meta 最多派发多少次 followup；L1 补查和 Seed 补种共用此上限。
    # 派发给 Seed 时还受 seed_rounds、max_candidates 和剩余预算约束。
    meta_followups: int = 8
    # 非 Synthesis 阶段的模型回复 JSON 首次格式错误后，最多额外重试多少次；受模型预算限制。
    # Synthesis 的格式错误由 synthesis_max_attempts 或 synthesis_lookup_max 分别计数。
    max_json_retries: int = 8
    # 连续重复读取达到该次数后，停止继续查询，要求 Agent 根据已有证据作阶段决定。
    max_consecutive_repeated_queries: int = 5

CONFIG = Settings()


def validate_config(config):
    """在读取数据和请求模型之前检查并发、预算和预留额度。"""
    if (
        min(
            config.case_workers,
            config.l1_workers,
            config.initial_candidates,
            config.chains_per_l1,
            config.reviews_per_chain,
            config.max_hops,
            config.max_model_calls,
            config.max_tool_calls,
        )
        < 1
    ):
        raise ValueError("并发、初始起点、路径长度和调查预算必须大于 0")
    if (
        config.initial_candidates > config.max_candidates
        or not 2 <= config.meta_reserve < config.max_model_calls
    ):
        raise ValueError("请检查候选上限及 Meta 的调用预留")
    if (type(config.reseed_model_reserve) is not int or type(config.reseed_tool_reserve) is not int
            or config.reseed_model_reserve < 0 or config.reseed_tool_reserve < 0
            or config.reseed_model_reserve + config.meta_reserve >= config.max_model_calls
            or config.reseed_tool_reserve >= config.max_tool_calls):
        raise ValueError("请检查补种模型及工具预留，预留须小于相应总预算")
    if config.max_json_retries < 0:
        raise ValueError("JSON 格式纠错重试次数不能为负数")
    if (type(config.synthesis_max_attempts) is not int or config.synthesis_max_attempts < 1
            or type(config.synthesis_lookup_max) is not int or config.synthesis_lookup_max < 1
            or type(config.synthesis_max_meta_returns) is not int or config.synthesis_max_meta_returns < 0
            or type(config.synthesis_final_max_retries) is not int or config.synthesis_final_max_retries < 0
            or type(config.synthesis_recovery_followups_per_round) is not int or config.synthesis_recovery_followups_per_round < 1
            or config.meta_synthesis_reserve < max(config.synthesis_max_attempts + config.synthesis_lookup_max,
                                                    1 + config.synthesis_final_max_retries)
            or config.meta_reserve < config.meta_synthesis_reserve + 1):
        raise ValueError("须为回查、最终综合及一次 Meta 结案在案例总预算内预留调用次数")
    if (min(config.synthesis_context_limit, config.synthesis_output_reserve,
            config.synthesis_context_margin) < 1
            or config.synthesis_output_reserve + config.synthesis_context_margin >= config.synthesis_context_limit):
        raise ValueError("请检查综合上下文、输出预留及余量设置")
    if MAX_OUTPUT_TOKENS > config.synthesis_output_reserve:
        raise ValueError("综合阶段预留的输出长度不能小于模型单次输出上限")
    if type(config.max_consecutive_repeated_queries) is not int or config.max_consecutive_repeated_queries < 1:
        raise ValueError("连续重复查询上限必须为正整数")
    if (type(config.context_exact_dedup) is not bool or type(config.context_prefix_cache) is not bool):
        raise ValueError("上下文传输优化开关须为布尔值")
    if type(config.http_max_concurrent_requests) is not int or not 1 <= config.http_max_concurrent_requests <= 64:
        raise ValueError("HTTP 请求槽上限须为 1 至 64 的整数；请依据实际接口额度配置")
    for field_name in ("seed_max_model_calls", "l1_unreviewed_soft_model_calls", "l1_chain_soft_model_calls"):
        value = getattr(config, field_name, None)
        if value is not None and (type(value) is not int or value < 1):
            raise ValueError(f"{field_name} 必须为正整数或 None")
