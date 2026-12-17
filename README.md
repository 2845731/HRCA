# HierarchicalRCA

**A Multi-Agent Framework for Joint Root-Cause Diagnosis and Fault Propagation Reconstruction**

[中文](#中文) · [快速开始](#快速开始) · [English](#english) · [Results](#results-from-the-paper) · [Quickstart](#quickstart) · [Python](workflow.py) · [LangGraph](hrca_graph/graph.py) · [Prompts](prompts/)

**故障从哪里开始，又是怎样一路传到前端的？** HierarchicalRCA 通过五类智能体协作，联合分析指标、调用链和日志，找出发生故障的服务、判定故障类型，并重建从根因到各个症状的传播路径。每个根因、每一跳都有可复查的证据。

**Where did the fault start, and how did it reach each affected service?** Five agent roles work together to identify faulty services and fault types, trace the impact across microservices, and link every finding to a replayable query.

[![HierarchicalRCA architecture: Seed proposes origins, L1 explores branches, L2 reviews each hop, Meta directs follow-ups, and Synthesis reconstructs the propagation graph.](assets/architecture.png)](assets/architecture.png)

## 中文

### 一次酒店搜索，1,659.8 毫秒花在了哪里？

在论文图 6 的 Hotel Reservation 案例中，`/hotels` 的响应时间从 7.24 毫秒升至 1,723.9 毫秒，错误率仍为零。调查从三个候选服务开始：`geo`、`search` 和 `otel-collector`。

智能体对照了 **65 对调用方和服务端的请求记录**。`search` 的平均等待时间为 **1,659.8 毫秒**，而 `geo` 的平均处理时间仅为 **0.155 毫秒**。

调用链和日志中的时间戳揭示了关键线索：从 `search` 发出调用到 `geo` 开始处理，时间差的中位数从 0.18 毫秒升至 1,638.7 毫秒。大部分新增延迟发生在 `geo` 开始处理请求之前。

HierarchicalRCA 将根因定位为 **`geo` 的网络延迟**。综合诊断智能体把两个调查分支各自找到的一跳连接起来，还原了延迟传回前端的完整路径：

```text
请求调用    frontend ──→ search ──→ geo
故障传播    frontend ←── search ←── geo
```

### 五类智能体如何重建传播图

[架构图](assets/architecture.png)展示了另一个例子：支付服务变慢，前端请求超时，后台任务也停滞了。两个症状是否来自同一个故障？中间经过了哪些服务？

| 智能体 | 调查过程 |
| --- | --- |
| [Seed · 发现候选根因](agents/seed.py) | 对比正常与异常时段的指标、调用链和日志，将服务自身的处理耗时与等待下游的时间分开，提出候选根因并记录待解释的症状。 |
| [L1 · 追踪传播路径](agents/l1.py) | 并行调查不同候选。沿真实调用关系找到 `payment → checkout → frontend` 时，把通往 `worker` 的线索列为[待查分支](agents/l1_frontier.py)。 |
| [L2 · 独立审核](agents/l2.py) | 针对具体路径版本独立查证，分别判断根因服务、故障类型和每一跳的影响方向。例如，核对 `checkout` 增加的等待时间是否落在 `payment` 处理请求的时段内。 |
| [Meta · 统筹补查](agents/meta.py) | 将已审核路径与全案症状逐一对照。前端超时得到解释后，继续安排调查：后台任务是否也在等待支付服务？ |
| [Synthesis · 综合诊断](agents/synthesis.py) | 从历次调查和审核记录中选取有证据支持的路径，合并两条分支，完整保留 `checkout` 这个中间服务。 |

最终，**同一个根因解释了两条传播路径**：`payment → checkout → frontend` 和 `payment → worker`。导出前，[证据校验程序](contracts/output_contract.py)会重放各项结论引用的查询语句（SQL），检查能否取回对应的数据。读者可以从每条传播边回到支持它的指标或调用记录。

### 论文实验结果

我们在 **OpenRCA 2.0** 的 Train Ticket、OTel Demo 和 Hotel Reservation 三个系统上评估了 **455 个故障案例**，其中 **437 个案例**带有跨服务传播标注。

为了衡量系统能否在**同一个案例**中既找准根因、又还原传播路径，我们提出了 **Root-Gated Node F1 和 Root-Gated Edge F1**。F1 同时衡量预测的准确性和完整性。我们逐例核对根因服务及其对应的故障类型：全部正确时，保留该案例的节点或有向边 F1；否则计零。最后对 437 个传播案例求平均。

在论文表 4 测试的四种语言模型上，HierarchicalRCA 的根因完全匹配率和两项联合评分均领先 Deep Research 与适配版 Claude Code。以 **DeepSeek 4.1 Flash** 为例：

| 方法 | 根因完全匹配率 | Root-Gated Node F1 | Root-Gated Edge F1 |
| --- | ---: | ---: | ---: |
| Deep Research | 26.59% | 23.64% | 21.14% |
| Claude Code（适配版） | 29.23% | 26.46% | 26.11% |
| **HierarchicalRCA** | **47.91%** | **41.78%** | **37.73%** |

我们还使用 GLM-5.3-Flash 分别检验了两项设计的作用（论文表 6）：

- **保留并补查分支**：在 347 个传播分叉点中，系统能找全所有下游传播边的分叉点从 23 个增至 **99 个**，达到原来的 **4.3 倍**。
- **独立审核传播方向**：加入 L2 审核后，传播方向错误率从 8.37% 降至 **4.25%**。

### 快速开始

在仓库根目录使用 Python 3.11 或更高版本运行以下命令。

**无需密钥，先运行对照案例。** [内置案例](tests/test_engine_parity.py)用固定的模型回复驱动两个版本，实际读取遥测数据、审核传播路径、返回 Meta 复查并重放证据查询。

```bash
python -m pip install -r hrca_graph/requirements.txt
python -m unittest discover -s tests -v
```

**分析 OpenRCA 2.0 案例。** 将[数据集](https://huggingface.co/datasets/anon-ops/ops-lite)放在 `../OpenRCA_v2_dataset/`，使程序从其中的 `cases/` 目录读取案例。参照 [.env.example](.env.example) 在仓库根目录创建私有的 `.env`，填写 `RCA_MINIMAX_API_KEY`，也可以设置同名环境变量。

两个版本共用[五类智能体](agents/)、[数据查询工具](tools/)和[证据校验规则](contracts/)。任选一种执行方式：

```bash
# 原生 Python：从 workflow.py 跟踪一次案例的完整调度
python -m pip install -r requirements.txt
python run.py --primary-only --limit 1

# LangGraph：用案例图组织调查与补查，用对话图处理模型和工具调用
python -m pip install -r hrca_graph/requirements.txt
python -m hrca_graph --primary-only --limit 1
```

以上命令只将第一个案例的遥测样本发送给 MiniMax 主接口，调用可能产生费用。两个入口默认使用中文提示词；加 `--prompt-language en` 切换到英文。在 LangGraph 版中，[案例图](hrca_graph/graph.py)安排各阶段的调查和补查，[对话图](hrca_graph/turns.py)接收模型发出的结构化工具调用，[校验参数](hrca_graph/protocol.py)后执行查询，按调用编号返回证据。

**查看诊断结果。** 打开 `result/<批次>/summary.json` 选择案例。在对应案例目录中，`agent_answer.json` 将根因和传播边与查询语句放在一起，`prediction.json` 给出服务节点、传播边和所选调查链。打开 `stages/` 可以查看每次路径修订、L2 审核和 Meta 补查。

<details>
<summary>数据目录、提示词、批次续跑与离线评测</summary>

- **数据**：每个 `cases/<案例名>/` 包含十份 Parquet 文件。将 `normal_` 和 `abnormal_` 分别与 `metrics`、`metrics_sum`、`metrics_histogram`、`traces`、`logs` 组合，例如 `abnormal_traces.parquet`。用 `--dataset-root` 指向包含 `cases/` 的目录。重复使用 `--case` 可指定多个案例；省略案例选择参数时运行全部案例。
- **提示词**：[21 对中英文文件](prompts/)中，每次运行使用五份角色模板和一份[故障类型指南](prompts/fault_kinds.md)。中文模板为 `*_runtime.md`，英文模板为 `*_runtime_EN.md`。批次目录中的 `prompt_snapshot/` 保存本次使用的六份文件。
- **配置**：在[运行设置](configs/settings.py)中调整调查参数。配置三个密钥并去掉 `--primary-only` 可启用备用接口。第一个备用接口是第三方服务 `pool1.alphaai.cyou`，启用前请核对[模型服务配置](configs/llm_config.py)。
- **复查**：`phase4_output/evidence_replay.json` 记录每条引用查询的重放结果。[离线评测](evaluation/)读取各案例的 `label.json`、`causal_graph.json` 和 `injection.json`。

将 `RUN` 换成实际批次名。续跑时沿用原来的执行入口、数据目录、提示词语言和接口配置。

```bash
python run.py --primary-only --run-dir result/RUN --resume
python -m evaluation result/RUN
```

</details>

## English

### Where did 1,659.8 milliseconds go?

In the Hotel Reservation incident in Figure 6 of our paper, latency on `/hotels` rose from 7.24 ms to 1,723.9 ms. The error rate stayed at zero. Three services emerged as possible origins: `geo`, `search`, and `otel-collector`.

The agents examined **65 matched pairs of client and server spans**. On average, `search` waited **1,659.8 ms** for `geo`, while the handler in `geo` ran for just **0.155 ms**.

Comparing traces with log timestamps revealed where the time went: the median gap between the call from `search` and the start of processing in `geo` had grown from 0.18 ms to 1,638.7 ms.

HierarchicalRCA diagnosed **network delay at `geo`** and joined two independently investigated hops to trace the delay back to the user:

```text
Service calls    frontend ──→ search ──→ geo
Fault impact     frontend ←── search ←── geo
```

### How the five roles reconstruct a propagation graph

The [architecture figure](assets/architecture.png) illustrates a second incident. A payment service slows down, frontend requests time out, and background jobs stall. Do both symptoms share an origin? Which services carried the delay?

| Role | Investigation |
| --- | --- |
| [Seed · Find candidate origins](agents/seed.py) | Compare metrics, traces, and logs across normal and incident windows. Separate local processing time from time spent waiting on dependencies, then propose origins and record symptoms. |
| [L1 · Explore paths](agents/l1.py) | Investigate candidates in parallel. While tracing `payment → checkout → frontend`, keep the lead toward `worker` in a [queue of open branches](agents/l1_frontier.py). |
| [L2 · Audit each hop](agents/l2.py) | Independently assess the service, fault type, and direction of each hop in a specific path revision. Did the extra wait at `checkout` coincide with the time `payment` spent processing the request? |
| [Meta · Direct follow-ups](agents/meta.py) | Compare reviewed paths with the observed symptoms. Once the frontend timeout is explained, ask whether the stalled jobs were also waiting on `payment`. |
| [Synthesis · Assemble the diagnosis](agents/synthesis.py) | Draw on the complete revision and review history. Merge supported branches while preserving intermediate services such as `checkout`. |

**One diagnosis explains both paths:** `payment → checkout → frontend` and `payment → worker`. Before export, the [evidence checker](contracts/output_contract.py) replays the cited SQL queries and checks that they return observations. Readers can trace each edge back to the metric or trace records that support it.

### Results from the paper

We evaluated HierarchicalRCA on **455 OpenRCA 2.0 incidents** across Train Ticket, OTel Demo, and Hotel Reservation. **437 incidents** include annotated cross-service propagation.

We introduced **Root-Gated Node F1 and Root-Gated Edge F1** to measure whether a method gets the diagnosis and propagation graph right **on the same incident**. F1 balances precision and recall. Each incident earns its node or directed-edge F1 score when the full set of root services and fault types is correct, and zero otherwise. We average over all 437 propagation incidents.

Across all four language models in Table 4, HierarchicalRCA led both general-purpose agents on exact match and both root-gated scores. Results with **DeepSeek 4.1 Flash**:

| Method | Root-cause exact match | Root-Gated Node F1 | Root-Gated Edge F1 |
| --- | ---: | ---: | ---: |
| Deep Research | 26.59% | 23.64% | 21.14% |
| Claude Code (adapted) | 29.23% | 26.46% | 26.11% |
| **HierarchicalRCA** | **47.91%** | **41.78%** | **37.73%** |

Table 6 isolates two design choices on GLM-5.3-Flash:

- **Tracking open branches and following up** helped the agents recover every outgoing edge at **99 of 347** branch points, up from 23 without this mechanism.
- **Independent L2 review** nearly halved the direction error rate, from 8.37% to **4.25%**.

### Quickstart

Run these commands from the repository root with Python 3.11 or later.

**Try the investigation without an API key.** The [built-in incident](tests/test_engine_parity.py) uses scripted model replies. Both engines read telemetry, review the path, return to Meta for a second look, and replay the evidence queries.

```bash
python -m pip install -r hrca_graph/requirements.txt
python -m unittest discover -s tests -v
```

**Run an OpenRCA 2.0 incident.** Place the [dataset](https://huggingface.co/datasets/anon-ops/ops-lite) in `../OpenRCA_v2_dataset/`. Set `RCA_MINIMAX_API_KEY` in your environment or a private `.env` file based on [.env.example](.env.example).

Choose either engine. Both use the same five agent roles, [telemetry tools](tools/), and [output checks](contracts/).

```bash
# Native Python: follow the investigation in workflow.py
python -m pip install -r requirements.txt
python run.py --primary-only --limit 1 --prompt-language en

# LangGraph: explore the case and agent-turn graphs
python -m pip install -r hrca_graph/requirements.txt
python -m hrca_graph --primary-only --limit 1 --prompt-language en
```

These commands send telemetry samples from the first incident to the primary MiniMax endpoint. Live requests may incur charges. Omit `--prompt-language en` for the original Chinese templates. In the LangGraph engine, the [case graph](hrca_graph/graph.py) coordinates follow-ups, while the [turn graph](hrca_graph/turns.py) handles native function calls, [validates arguments](hrca_graph/protocol.py), and returns evidence by call ID.

**Inspect the diagnosis.** Start at `result/<run>/summary.json` and open a case directory. Read `agent_answer.json` for the queries behind each finding and `prediction.json` for the services, directed edges, and selected chains. Explore `stages/` to follow each path revision, independent review, and follow-up.

<details>
<summary>Dataset layout, prompts, resuming a run, and offline evaluation</summary>

- **Data.** Each `cases/<case>/` directory contains ten Parquet files. Pair each prefix (`normal_`, `abnormal_`) with `metrics`, `metrics_sum`, `metrics_histogram`, `traces`, and `logs`, for example `abnormal_traces.parquet`. Set `--dataset-root` to the parent of `cases/`. Repeat `--case` to select cases by name, or omit the case selectors to run the full dataset.
- **Prompts.** The [prompt library](prompts/) contains 21 Chinese–English pairs. Each run uses five role templates (`*_runtime.md` or `*_runtime_EN.md`) and a [fault-type guide](prompts/fault_kinds_EN.md). The run directory stores all six files in `prompt_snapshot/`.
- **Configuration.** Adjust the [investigation settings](configs/settings.py) or [model endpoints](configs/llm_config.py). Configuring all three keys and omitting `--primary-only` enables failover. The first fallback sends requests to a third party, `pool1.alphaai.cyou`.
- **Evidence and evaluation.** Inspect query outcomes in `phase4_output/evidence_replay.json`. [Offline evaluation](evaluation/) uses each incident’s `label.json`, `causal_graph.json`, and `injection.json`.

Replace `RUN` with your run directory name. Use the same engine, dataset, language, and provider options when resuming.

```bash
python run.py --primary-only --prompt-language en --run-dir result/RUN --resume
python -m evaluation result/RUN
```

</details>
