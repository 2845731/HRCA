# HierarchicalRCA

**A Multi-Agent Framework for Joint Root-Cause Diagnosis and Fault Propagation Reconstruction**

[中文](#中文) · [English](#english) · [Native v007](workflow.py) · [LangGraph](hrca_graph/graph.py) · [Prompts](prompts/)

微服务的调用方向和故障传播方向可能相反。HierarchicalRCA 对比正常与异常时段的指标、调用链和日志，识别根因服务、故障类型和传播路径，并为每项判断保留可重放的查询。

HierarchicalRCA compares metrics, traces and logs across normal and incident windows. It identifies faulty services and fault types, reconstructs directed propagation paths and attaches replayable queries to each finding.

[![HierarchicalRCA — candidate discovery, parallel investigation, independent review, coordination and synthesis](assets/architecture.png)](assets/architecture.png)

## 中文

### 如何判断故障传播方向

以仓库中的[对照案例](tests/test_engine_parity.py)为例：`search` 调用 `rate`。如果 `rate` 变慢，等待结果的 `search` 也会变慢。调用方向是 **search → rate**，待审核的故障传播方向是 **rate → search**。调用记录只能证明两者存在联系，不能单独确定传播方向。

| 角色 | 输入、职责与输出 |
| --- | --- |
| [Seed · 提出候选](agents/seed.py) | 从遥测数据中找出异常症状和候选根因服务，将已查询的服务关系及证据编号交给 L1。 |
| [L1 · 调查路径](agents/l1.py) | 不同候选并行调查，同一候选的各条链依次推进。沿真实调用关系延伸、分支或回退，固定链版本后送审。 |
| [L2 · 独立审核](agents/l2.py) | 可以补查数据，但不改写 L1 的链。分别审核根因服务、故障类型和每一跳的传播方向。 |
| [Meta · 统筹补查](agents/meta.py) | 检查哪些症状还没有解释，安排补查或结束调查。最终答案由 Synthesis 选择。 |
| [Synthesis · 综合诊断](agents/synthesis.py) | 比较历次调查、审核和未完成的路径，可回查原始记录或请 Meta 再查。合并根因和传播边，保留所选边之前的路径。 |

[证据校验](contracts/output_contract.py)会重新执行每项结论引用的查询。每个根因和每条传播边都要有非空结果；每条传播边还须有指标或调用链证据。

### 选择执行方式

- **复查原算法**：使用 [原版调度](workflow.py)。保留 v007 的多轮对话、模型接口切换和旧模型兼容逻辑。
- **使用 LangGraph**：用[案例图](hrca_graph/graph.py)安排调查、仲裁、综合和补查，用[对话图](hrca_graph/turns.py)处理每个角色的模型请求与工具结果。只有模型接口返回的结构化函数调用才可触发工具；[参数检查](hrca_graph/protocol.py)核对函数名、调用编号和参数。综合阶段只接收结构化答案，不执行工具。

两种方式共用 [五个角色](agents/)、[查询工具](tools/)、[模型客户端](clients/)、[预算和批次管理](runtime/)及[输出规则](contracts/)。为保留 v007 的任务顺序，调查阶段仍由同一个调度器管理候选并发、L2 反馈和补种。LangGraph 版不从回复正文中猜测工具名，也不把文本当作备用工具调用。

### 运行一个案例

在仓库根目录使用 Python 3.11 或更高版本。准备 OpenRCA 2.0 数据集，默认目录为 `../OpenRCA_v2_dataset/cases/<案例名>/`。每个案例需要十份 Parquet 文件：`normal_` 和 `abnormal_` 两个前缀，各配 `metrics`、`metrics_sum`、`metrics_histogram`、`traces`、`logs` 五个文件名，例如 `abnormal_traces.parquet`。诊断不需要标签。

将 [.env.example](.env.example) 复制为 `.env`，填写 `RCA_MINIMAX_API_KEY`，或设置同名环境变量。下列命令只用 MiniMax 主接口，按目录名选择第一个案例。真实运行会向模型发送数据样本，可能产生费用。

```bash
# 原版
python -m pip install -r requirements.txt
python run.py --primary-only --limit 1

# LangGraph 版（包含原版依赖）
python -m pip install -r hrca_graph/requirements.txt
python -m hrca_graph --primary-only --limit 1
```

不指定 `--limit` 或 `--case` 时会运行全部案例。可用 `--dataset-root` 指定包含 `cases/` 的目录，重复使用 `--case` 选择多个案例。只配置主接口密钥时，原有的单密钥命令也能运行。**三个密钥都已配置且未加 `--primary-only` 时，程序按 v007 顺序切换接口**。第一个备用接口是第三方服务 `pool1.alphaai.cyou`。请先核对[接口地址](configs/llm_config.py)，确认数据允许发送到这些服务。只配置了部分备用接口时，程序会在发出请求前提示补齐配置。

### 提示词与实验设置

[提示词目录](prompts/)包含 21 对文件：中文沿用原文件名，英文加 `_EN`。两个版本默认使用五份 `*_runtime.md` 和一份 `fault_kinds.md`。加 `--prompt-language en` 切换为对应的六份英文文件。历史版、Lite 版、Pro 版各五份只供对照。运行时生成的部分状态字段、工具说明与纠错信息保留 v007 的中文。

| 每个案例的设置 | [v007 默认值](configs/settings.py) | 论文 §4.1 |
| --- | ---: | ---: |
| 模型调用上限 `max_model_calls` | 260 | 200 |
| 工具调用上限 `max_tool_calls` | 500 | 400 |
| 首次候选上限 / 含补种的总上限 | 4 / 8 | 4 / 8 |
| 每个候选的调查链上限 / 每条链的跳数上限 | 10 / 8 | 10 / 8 |
| 综合阶段预留的模型调用 / 回到 Meta 的次数上限 | 24 / 3 | 24 / 3 |

若要采用论文的两项调用上限，请在 [Settings](configs/settings.py) 中分别设为 200 和 400。默认模型为 MiniMax-M3，采样温度为 0.7。模型请求失败后的网络重试与算法的逻辑调用分别计数。

### 复查结果

先看 `result/<批次>/summary.json` 中的 `status` 和 `has_answer`。部分调查未完成时标为 `partial`；技术失败不等于没有故障。批次目录保存实际配置和所用提示词，每个案例的 `agent_answer.json` 给出结论与查询，`prediction.json` 给出服务节点、传播边和所选链，`stages/` 保留各阶段记录，`phase4_output/evidence_replay.json` 记录查询是否返回数据。

续跑时保持执行方式、数据目录、提示词语言和接口选择一致。离线评分另需每例的 `label.json`、`causal_graph.json` 和 `injection.json`。将下列 `RUN` 替换为实际批次名。

```bash
python run.py --primary-only --run-dir result/RUN --resume
python -m evaluation result/RUN
```

## English

### How the agents work

In the [test incident](tests/test_engine_parity.py), `search` calls `rate`. A slow response from `rate` can delay its caller. The observed call is **search → rate**, while the proposed impact is **rate → search**. An observed call establishes adjacency, not causality.

1. **[Seed](agents/seed.py)** identifies symptoms and candidate origins, then hands off observed calls and evidence references.
2. **[L1](agents/l1.py)** investigates different origins concurrently and each origin’s branches in sequence. It can extend, fork or backtrack before submitting a specific chain revision.
3. **[L2](agents/l2.py)** independently checks the service, fault type and direction of each hop. It can query telemetry but cannot edit the chain.
4. **[Meta](agents/meta.py)** checks symptom coverage and requests follow-ups or closes the investigation. It does not choose the final predictions.
5. **[Synthesis](agents/synthesis.py)** compares all revisions, including superseded and unfinished work. It can retrieve original records or return a question to Meta. It combines findings while preserving the path leading to each selected edge.

[Export](contracts/output_contract.py) replays the cited queries. Each root and edge needs a nonempty result; every edge also needs metric or trace evidence.

### Run one case

Use Python 3.11+ from the repository root. Place OpenRCA 2.0 in `../OpenRCA_v2_dataset/cases/<case>/`. Each case contains ten Parquet files: pair each prefix (`normal_`, `abnormal_`) with `metrics`, `metrics_sum`, `metrics_histogram`, `traces` and `logs`. Inference does not require labels.

Set `RCA_MINIMAX_API_KEY` in the environment or a private `.env` based on [.env.example](.env.example). The following examples use only the primary MiniMax endpoint. Live requests send telemetry samples to the provider and may incur charges.

```bash
# Native v007
python -m pip install -r requirements.txt
python run.py --primary-only --limit 1

# LangGraph, with the English prompt files
python -m pip install -r hrca_graph/requirements.txt
python -m hrca_graph --primary-only --limit 1 --prompt-language en
```

Use `--dataset-root` for a different parent of `cases/`, or repeat `--case` to select cases by directory name. Without a selector, the runner processes every case. A single primary key also works without a flag. **With all three keys configured, the runner uses v007 provider failover unless you pass `--primary-only`.** Incomplete fallback configurations stop before inference. Review the [routing configuration](configs/llm_config.py) first: the first fallback sends requests to a third party, `pool1.alphaai.cyou`.

### Execution and reproducibility

The [native runner](workflow.py) retains the v007 compatibility path. The [LangGraph case graph](hrca_graph/graph.py) routes investigation, arbitration, synthesis and recovery. A [turn graph](hrca_graph/turns.py) validates native function calls, returns observations by call ID and hands one decision back to the owning agent. It never dispatches tools from generated prose. Synthesis uses a separate data-only response schema. Both engines share the original concurrent investigation scheduler, role logic, evidence checks, clients and budgets.

The [21 prompt pairs](prompts/) use the original Chinese names and an `_EN.md` suffix for English. Only five runtime templates plus the fault guide are active. The other 15 pairs are historical variants. Chinese is the default. The English switch changes the files, not the language of every generated status field or tool description.

The [v007 defaults](configs/settings.py) allow **260 model calls and 500 tool calls** per case. For the limits in §4.1 of the paper, set `max_model_calls=200` and `max_tool_calls=400`. Both configurations allow four initial candidates, eight in total, ten chains per origin and eight hops per chain. Synthesis reserves 24 model calls and can return to Meta up to three times. The default model is MiniMax-M3 at temperature 0.7.

Start with `result/<run>/summary.json`. Each case stores the answer with queries in `agent_answer.json`, the selected graph in `prediction.json`, revisions in `stages/` and replay outcomes in `phase4_output/evidence_replay.json`. Resume with the same engine, dataset, language and provider options. [Offline evaluation](evaluation/) additionally requires `label.json`, `causal_graph.json` and `injection.json` per case.

```bash
python run.py --primary-only --run-dir result/RUN --resume
python -m evaluation result/RUN
```

## 对照检查 · Engine parity

安装 LangGraph 依赖后执行以下命令，无需密钥。测试用固定模型回复驱动两个版本，比较根因、非空传播路径、查询回放、角色调用顺序和预算。它检查流程一致性，不衡量真实模型的诊断准确率。

With the graph dependencies installed, run the scripted incident without credentials. Only the model is simulated; both engines read Parquet data, review the chain, return to Meta and replay the evidence queries.

```bash
python -m unittest discover -s tests -v
```
