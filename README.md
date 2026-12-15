# Hierarchical Causal RCA

面向微服务故障诊断的层次化多 Agent 根因分析框架（OpenRCA v2 过程级案例）。
Hierarchical multi-agent root-cause analysis framework for microservice incident diagnosis (OpenRCA v2 process-level cases).

![Architecture](docs/architecture.png)

---

## 中文

### 概述

本仓库是层次化因果 RCA 的**精简开源实现**。故障发生后，框架在共享遥测数据（指标 / 调用链 / 日志）上组织一条从全局症状到证据化传播链的诊断流程，最终输出根因服务、故障类型与故障传播路径。

框架由五个角色组成，逐层收敛假设：

| 角色 | 职责 |
| --- | --- |
| **Seed Agent** | 解析观测症状，提出候选根因起点（例如超时 → 支付服务）。 |
| **L1 Agent** | 每个候选起点一个 Agent，沿实际调用关系扩展候选传播链；只重建有证据支撑的边。 |
| **L2 Agent** | 逐边审核链版本：核对调用方向、等待时间、竞争解释与候选根因类型，给出支持 / 回退建议。 |
| **Meta Agent** | 汇总已审核版本，找出仍未解释的症状，决定补查方向或提交结案。 |
| **Synthesis Agent** | 在已审核链上综合最终答案，保留被支持的路径前缀，输出根因与传播关系。 |

所有角色的查询都通过只读取证工具访问同一份遥测数据；证据引用可复查，模型不得凭空生成调用关系或证据编号。

### 目录结构

```text
.
├── agents/          # Seed / L1 / L2 / Meta / Synthesis 及运行循环、上下文传输
├── tools/           # 遥测查询工具（trace graph、指标特征、证据记录与校验）
├── prompts/         # 各角色运行时提示词与故障类型说明
├── clients/         # OpenAI 兼容模型客户端（重试、缓存、调用审计）
├── contracts/       # Agent 输出的 Pydantic 契约
├── data/            # 案例清单与 Parquet 遥测读取（DuckDB）
├── evaluation/      # SQL 证据回放
├── scripts/         # 参考评测指标
├── shared/          # 时间网格工具
├── storage/         # 结果序列化
├── configs/         # 运行时参数（超时、行数上限、并发）
├── docs/            # 架构图
├── result/          # 运行输出（内容不入库，仅保留空目录）
├── run.py           # 批次入口：新建、续跑、重跑
├── evaluate.py      # 离线评测入口
├── workflow.py      # 单案例的阶段编排
├── settings.py      # 数据集路径、预算与开关
├── llm_config.py    # 主备模型配置（密钥走环境变量）
└── tests/           # 离线单元测试
```

### 环境要求

- Python 3.11+
- 可访问的 OpenAI 兼容 Chat Completions 接口

```bash
pip install -r requirements.txt
```

### 配置

1. **密钥**：复制 `.env.example` 为 `.env` 并填写。`llm_config.PROVIDERS` 中每个 provider 都需要对应密钥，否则启动时直接报配置错误；如果只使用一个接口，请把 `PROVIDERS` 精简为一项。

   | 环境变量 | 说明 |
   | --- | --- |
   | `RCA_MINIMAX_API_KEY` | 主接口 |
   | `RCA_MINIMAX_API_KEY_alpha` | 备用接口 1 |
   | `RCA_MINIMAX_API_KEY_ye` | 备用接口 2 |

2. **模型**：在 `llm_config.py` 中修改 `model`、`base_url`、超时与重试策略；顺序即调用优先级，备用接口只接管失败的这一次调用。

3. **数据集与预算**：在 `settings.py` 中设置 `DATASET` 数据集根目录，以及案例并发、跳数、调用预算等；`RESULTS` 固定为项目下的 `result/`。

4. **运行时参数**：`configs/runtime.yaml` 控制 SQL 查询超时、返回行数与 DuckDB 资源上限。

### 数据准备

数据集不随仓库分发。目录约定如下：

```text
<DATASET>/
├── manifest.jsonl           # 每行一个案例：name、system 及标签字段
└── cases/
    └── <case_name>/         # 每个案例 10 张 Parquet 表
        ├── normal_traces.parquet
        ├── abnormal_traces.parquet
        ├── normal_metrics.parquet
        ├── abnormal_metrics.parquet
        ├── normal_logs.parquet
        ├── abnormal_logs.parquet
        ├── normal_metrics_histogram.parquet
        ├── abnormal_metrics_histogram.parquet
        ├── normal_metrics_sum.parquet
        └── abnormal_metrics_sum.parquet
```

### 运行

```bash
python run.py                                  # 新建批次，运行 settings.py 选定的案例
python run.py --run-dir <批次目录> --resume     # 续跑失败及未派发案例
python run.py --run-dir <批次目录> --case <案例>  # 重跑指定案例（可重复）
python run.py --run-dir <批次目录> --rerun-status failed
```

每个批次的输出位于 `result/<时间戳>_<模型名>/`：

```text
result/<run>/
├── run_metadata.json      # 数据集、计划案例、模型配置
├── effective_config.json  # 本次运行的完整配置快照
├── summary.json           # 批次与案例状态汇总
├── run.log                # 运行日志
├── prompt_snapshot/       # 当次使用的提示词快照
└── <case>/
    ├── run_manifest.json
    ├── process.json
    ├── agent_answer.json  # 正式答案：根因与传播链
    └── stages/            # L1/L2/Meta/Synthesis 的分阶段产物
```

### 评测

```bash
python evaluate.py result/<run> [--dataset-root <DATASET>]
```

评测不调用模型、不改动诊断产物，仅回放可执行 SQL 证据并计算指标，输出 `评测结果_<时间戳>_脚本生成.md`。

### 测试

```bash
python -m unittest discover -s tests -v
```

测试全部离线运行，不访问网络、不写入 `result/`。

---

## English

### Overview

This repository is a **minimal open-source implementation** of hierarchical causal root-cause analysis. Given an incident, the framework runs a diagnostic process over shared telemetry (metrics, traces, logs) and finally reports the root-cause service, fault type, and fault-propagation path.

Five roles progressively converge on a hypothesis:

| Role | Responsibility |
| --- | --- |
| **Seed Agent** | Interprets observed symptoms and proposes candidate origins (e.g. timeouts → payment service). |
| **L1 Agent** | One agent per candidate; extends candidate propagation chains along observed call relations, keeping only evidence-backed edges. |
| **L2 Agent** | Reviews each chain revision edge by edge: call direction, waiting time, competing explanations, and fault type; recommends support or rollback. |
| **Meta Agent** | Consolidates reviewed versions, locates still-unexplained symptoms, and decides follow-up investigations or closure. |
| **Synthesis Agent** | Synthesizes the final answer from reviewed chains, preserving supported path prefixes. |

All roles query the same telemetry through read-only evidence tools. Evidence references are replayable; models may not invent call relations or evidence identifiers.

### Repository layout

```text
.
├── agents/          # Seed / L1 / L2 / Meta / Synthesis, runtime loop, context transport
├── tools/           # Telemetry tools (trace graph, metric features, evidence recording/validation)
├── prompts/         # Runtime prompts per role and fault-kind guidance
├── clients/         # OpenAI-compatible client (retry, cache, call audit)
├── contracts/       # Pydantic output contracts
├── data/            # Case manifest and Parquet telemetry access (DuckDB)
├── evaluation/      # SQL evidence replay
├── scripts/         # Reference evaluation metrics
├── shared/          # Time-grid utilities
├── storage/         # Result serialization
├── configs/         # Runtime parameters (timeouts, row limits, concurrency)
├── docs/            # Architecture figure
├── result/          # Run outputs (ignored by git, empty folder kept)
├── run.py           # Batch entry point: new run, resume, rerun
├── evaluate.py      # Offline evaluation entry point
├── workflow.py      # Per-case stage orchestration
├── settings.py      # Dataset path, budgets, feature switches
├── llm_config.py    # Primary/fallback model configuration (keys via env vars)
└── tests/           # Offline unit tests
```

### Requirements

- Python 3.11+
- A reachable OpenAI-compatible Chat Completions endpoint

```bash
pip install -r requirements.txt
```

### Configuration

1. **Keys** — copy `.env.example` to `.env` and fill it in. Every provider in `llm_config.PROVIDERS` must have a key, otherwise startup fails fast; if you use a single endpoint, trim `PROVIDERS` to one entry.

   | Variable | Purpose |
   | --- | --- |
   | `RCA_MINIMAX_API_KEY` | Primary endpoint |
   | `RCA_MINIMAX_API_KEY_alpha` | Fallback endpoint 1 |
   | `RCA_MINIMAX_API_KEY_ye` | Fallback endpoint 2 |

2. **Models** — edit `model`, `base_url`, timeouts, and retry policy in `llm_config.py`. Order defines priority; a fallback takes over only the failed call.

3. **Dataset and budgets** — set `DATASET` (dataset root), case concurrency, hop limits, and call budgets in `settings.py`. `RESULTS` is fixed to the project-local `result/`.

4. **Runtime parameters** — `configs/runtime.yaml` controls SQL timeouts, row limits, and DuckDB resource caps.

### Dataset

The dataset is not distributed with this repository. Expected layout:

```text
<DATASET>/
├── manifest.jsonl           # One case per line: name, system, label fields
└── cases/
    └── <case_name>/         # Ten Parquet tables per case
        ├── normal_traces.parquet
        ├── abnormal_traces.parquet
        ├── normal_metrics.parquet
        ├── abnormal_metrics.parquet
        ├── normal_logs.parquet
        ├── abnormal_logs.parquet
        ├── normal_metrics_histogram.parquet
        ├── abnormal_metrics_histogram.parquet
        ├── normal_metrics_sum.parquet
        └── abnormal_metrics_sum.parquet
```

### Usage

```bash
python run.py                                  # New batch over the cases selected in settings.py
python run.py --run-dir <run> --resume         # Resume failed and not-started cases
python run.py --run-dir <run> --case <case>    # Rerun specific cases (repeatable)
python run.py --run-dir <run> --rerun-status failed
```

Outputs are written to `result/<timestamp>_<model>/`:

```text
result/<run>/
├── run_metadata.json      # Dataset, planned cases, model configuration
├── effective_config.json  # Full configuration snapshot
├── summary.json           # Batch and per-case status
├── run.log                # Run log
├── prompt_snapshot/       # Prompts used by this run
└── <case>/
    ├── run_manifest.json
    ├── process.json
    ├── agent_answer.json  # Final answer: root cause and propagation chain
    └── stages/            # Per-stage artifacts of L1/L2/Meta/Synthesis
```

### Evaluation

```bash
python evaluate.py result/<run> [--dataset-root <DATASET>]
```

Evaluation makes no model calls and does not modify diagnosis artifacts; it replays executable SQL evidence, computes metrics, and writes `评测结果_<timestamp>_脚本生成.md`.

### Tests

```bash
python -m unittest discover -s tests -v
```

All tests run offline: no network access and no writes into `result/`.
