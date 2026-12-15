# `v007_process_level_propagation` 增量优化说明

本目录从 `v006_process_level_propagation` 独立复制改造（`v006` 源码与历史结果保持完全未动，`v007/Result/` 初始为空）。
完整保留五角色层级因果 RCA 核心架构：`Seed → L1 (BranchFrontier) ↔ L2 独立审核 → Meta → Synthesis`，保持来源路径绑定、连续前段约束（Eq. 1）、逐边原表可重放 SQL 证据（`SQL Exec`）与**零标签泄漏 / 零硬编码过拟合**原则。

## 三大支柱、9 项增量改动

### Pillar A：协议规范化、KV 缓存复用与运行开销优化
- **A1. 原生 `tool_calls` 与容错解析回退**
  - 新增 `agents/tool_schemas.py`：为只读遥测工具与各角色控制动作提供标准 OpenAI JSON Schema `tools`（会话内保持静态以稳定前缀缓存）。
  - `agents/loop.py` + `clients/minimax_client.py` + `reference.py`：支持单轮并行返回多个只读 `tool_calls`（`parallel_tool_calls=True`），在同一次逻辑模型调用内串行执行并返回完整 `role:"tool"` 响应；网关若 HTTP 400 不支持 `parallel_tool_calls` 或 `tools` 则自动降级回 JSON 文本模式。
  - 升级 `clients/json_output.py`：支持前导/尾随说明 + Markdown ```` ```json ... ``` ```` 代码块（优先最后有效块）、顶层平衡 `{...}` 扫描（严格拒绝截断的未闭合外层 JSON）、DeepSeek `<｜DSML｜invoke>` XML 标签回退，以及冗余 `\'` 转义修复。
- **A2. Append-only 多轮 `messages[]` 前缀缓存**
  - `Session._build_mt_initial_and_delta()` 在会话内固定 `messages[0]`（静态 `system`，不再动态切换 `TRANSPORT_INSTRUCTION` 或把 `final_only` 拼入 `system`）与 `messages[1]`（初始上下文）；后续轮次仅追加 compact `user` 状态增量与 `assistant`/`tool` 消息，保证严格字节级前缀一致与 `user`/`assistant` 交替约束。
  - Synthesis 回查/修复同样复用静态 `working_set` 前缀。超过 `multi_turn_compact_chars`（默认 `240,000`）时安全压缩重建。
- **A3. 审计 I/O 瘦身、线程安全上下文与重试抖动**
  - `_AuditWriter(..., compact=True)` 将每次 LLM 调用的原子写盘从 4–5 次降至最多 **2 次**（轻量 start stub + 终态快照），并对重复 `system` 与 `tools` 按 SHA-256 去重存入 `llm_calls/_blobs/`；`read_audit_record()` 自动还原完整字段，完全兼容既有统计脚本。
  - `reference.Model` 改为通过 `runtime_context` 逐实例传入 `case_name`/`attempt_id`/`stage`/`audit_dir`/`cache_dir`/`slot_dir`，消除 `case_workers > 1` 并发改写全局 `os.environ` 的竞态。
  - `_retry_delay(..., jitter=True)` 对指数退避叠加 `0.8×–1.3×` 随机抖动。

### Pillar B：正确性修复、动态 Schema 与提示词精简
- **B1. `direction_mismatch` 冲突闭环与反向待查提示**
  - `agents/synthesis.py`：`_edge_conflicts()` 覆盖**所有** `direction_mismatch=True`（修复原版漏掉 `assessed_verdict="unknown"` 的缺陷）；`check_draft()` 禁止导出存在未解决 `direction_mismatch` 的边，除非另有已审核快照正向 `support`（且无 `direction_mismatch`）并附合法 `conflict_resolution`。
  - `agents/l2.py` + `agents/l1_frontier.py`：L2 检出反向 `direction_mismatch` 时，自动调用 `frontier.suggest_reverse()` 登记**未验证**的 `pending` 反向候选提示（绝不自动翻链或伪造 `support`）。
- **B2. 动态 Parquet Schema 与 SQL 安全函数补充**
  - `agents/loop.py`（`build_compact_catalog()`）：移除硬编码 `common` 白名单（修复原版列 `"body"` 而非真实 `"message"`、且遗漏 `"attr.*"` 带点列的问题），直接读取真实 Parquet schema 并在 `abnormal_*` 与 `normal_*` 一致时以 `same_schema_as` 去重。
  - `tools/telemetry.py`：在工具说明中明确提示勿用保留字 `window` 作未加引号别名（改用 `win` 或 `"window"`），并补充常见纯只读 DuckDB 聚合/窗口/字符串函数至 `SAFE_FUNCTIONS`。
- **B3. 运行提示词精简与免费 `read_fault_guide`**
  - 精简 `prompts/{l1,l2,meta,synthesis}_runtime.md`（合计 `47,966 B → 16,451 B`，减少 **65.7%** 冗余字节），保留全部契约与测试断言。
  - `read_fault_guide` 默认不消耗工具预算（`free_fault_guide=True`），仍受重复查询检测保护。
  - 对 `prompts/fault_kinds.md` 做轻量、领域中立的表述校准（不引入任何数据集名称、服务名或硬编码阈值）。

### Pillar C：Schema 无关观测密度与编排提效
- **C1. 方向中立、异常度排序的 `BranchFrontier`**
  - 移除按 `path` 字母序截断导致的后序服务系统性丢失，改为按 `(status != "pending", not symptom_clues, not has_observed_edge_anomaly, -anomaly_score, len(path), path)` 排序（undirected pair 对称分值，完全方向中立），默认展示上限 `branch_frontier_summary_limit=24`（原 `12`）。
- **C2. 更高信息密度的通用只读工具**
  - `analyze_metrics(source="all", operation="rank")`：一次横扫全部非空指标表，按指标名首个分隔符前缀动态分组（零硬编码指标名），各表保留独立可重放 SQL `evidence_ref`。
  - `query_graph(window="both", include_compare=True)`：直接附加两窗边级延迟/错误率/请求量对照（`edge_comparisons`）；无边时附加 `component_trace_coverage`（两窗 span 数 + 实际出现该服务的表清单，零数据库/厂商名硬编码）。
  - 放宽预览截断：`tool_preview_rows=20`（原 8）、`tool_preview_both_rows=10`（原 4）、`evidence_preview_refs=12`（原 8）、`evidence_preview_rows=4`（原 2）。
  - L2 输入附加通用的 `origin_modality_coverage`（本案非空表已查/未查清单，与故障类型解耦）。
- **C3. 编排减往返**
  - L1 `extend` 支持 `edge`（1 条）或 `edges`（1–3 条首尾相连的已观测边）批量延伸，短编号 `evidence_choice_ids` 同步兼容；支持先延伸 1–3 跳再集中首次 `review`。
  - L1 `fork` 去重检查 `_submitted_view` 并阻止无新增证据时重复 `fork` 已被 L2 `contradict` 的同边。
  - L2 `audit` 支持对未变更且上次已获正向 `support` 的连续前缀边使用 `reuse_previous_support: true`（或 `reuse_review_id`）增量复用，程序自动展开为标准完整 verdict 记录。
  - Meta 新增服务无关的 `symptom_reach_summary`（全案已登记症状的连续支持链覆盖与待办边计数）。
  - Synthesis 工作集理由摘录默认提升至 `synthesis_brief_reason_chars=360`（原 `160`），`synthesis_lookup_max` 调整为 `3`（原 `8`）并引导批量回查。

## 新增配置开关（`settings.py`）
均可独立切换为 `False` / 原值，用于 ISSTA 消融实验对照：
- `native_tool_calls: bool = True`
- `parallel_tool_calls: bool = True`
- `multi_turn_messages: bool = True`
- `multi_turn_compact_chars: int = 240_000`
- `audit_compact_writes: bool = True`
- `retry_jitter: bool = True`
- `free_fault_guide: bool = True`
- `branch_frontier_summary_limit: int = 24`
- `synthesis_lookup_max: int = 3`
- `synthesis_brief_reason_chars: int = 360`
- `tool_preview_rows: int = 20` / `tool_preview_both_rows: int = 10`
- `evidence_preview_refs: int = 12` / `evidence_preview_rows: int = 4`

## 离线测试命令
```powershell
python -B -m unittest discover -s tests -q
python -B -m unittest tests.test_v007_upgrades -v
```
