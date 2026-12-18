<h1 align="center">HierarchicalRCA</h1>

<p align="center">
  <strong>微服务根因诊断与故障传播路径重建的多智能体框架</strong>
</p>

<p align="center">
  <a href="README.md"><strong>English</strong></a> · <strong>简体中文</strong>
  <br>
  <a href="#核心方法">核心方法</a> ·
  <a href="#案例分析">案例分析</a> ·
  <a href="#实验结果">实验结果</a> ·
  <a href="#快速开始">快速开始</a> ·
  <a href="#查看诊断结果">查看诊断结果</a>
</p>

**HierarchicalRCA** 通过指标、调用链和日志回答两个问题：**哪个服务出了什么故障？故障又是怎样传到其他服务的？** 五类智能体共同找出根因服务和故障类型，重建故障传播图。读者可以沿着图中的每一跳，重新执行智能体引用的查询，查看支持这项判断的原始记录。

以前端请求超时、后台任务停滞为例。支付服务 `payment` 变慢后，一条路径经过结算服务 `checkout` 影响前端 `frontend`，另一条路径直接影响后台服务 `worker`。

[![支付故障的调查过程：五类智能体从前端超时和后台任务停滞出发，分别追踪、审核和补查两条路径，最后合并成一张传播图。](assets/architecture.png)](assets/architecture.png)

*图 2｜从两个症状追溯到同一个根因。右下角传播图的箭头表示故障影响的方向。*

我们在 **OpenRCA 2.0 的 455 个故障案例**上评估了四种语言模型。无论使用哪一种，HierarchicalRCA 的根因完全匹配率和两项联合评分都高于 Deep Research 和适配版 Claude Code。[查看实验结果](#实验结果) · [免密钥运行对照案例](#快速开始)

## 核心方法

### 五类智能体如何分工

每个候选根因都有独立的调查记录。负责单条路径的智能体可以仔细核对同一次请求在不同服务上的耗时；负责整个案例的智能体则对照所有路径，判断哪些症状已经得到解释、哪些还需要补查。

| 论文章节 | 智能体与源码 | 在调查中做什么 | 中文提示词 |
| :--- | :--- | :--- | :--- |
| §3.2 | [Seed · 发现候选根因](agents/seed.py) | 对比正常与故障时段的指标、调用链和日志，记录症状，提出可能引发故障的服务。 | [Seed](prompts/seed_runtime.md) |
| §3.3 | [L1 · 追踪路径](agents/l1.py) | 每个智能体负责一个候选根因，多条调查并行开展。每次延伸路径都保存新版本，同时记录[尚未调查的分支](agents/l1_frontier.py)。 | [L1](prompts/l1_runtime.md) |
| §3.4 | [L2 · 独立审核](agents/l2.py) | 针对某个版本的路径，分别核对根因服务、故障类型和每一跳的传播方向，单独记录审核结论。 | [L2](prompts/l2_runtime.md) |
| §3.5 | [Meta · 统筹补查](agents/meta.py) | 将已审核路径与全部症状逐一对照，把需要核实的具体问题交给 L1 或 Seed。 | [Meta](prompts/meta_runtime.md) |
| §3.6 | [Synthesis · 综合诊断](agents/synthesis.py) | 综合历次调查记录确定根因，合并有证据支持的传播边。既能查阅早期版本和未完成的路径，也能请 Meta 复查。 | [Synthesis](prompts/synthesis_runtime.md) |

### 调用方向和传播方向为什么可能相反？

`checkout` 向 `payment` 发起请求。如果 `checkout` 的请求量激增，导致 `payment` 过载，故障就沿着调用方向传播。如果是 `payment` 自身处理变慢，让 `checkout` 一直等待，传播方向就反过来。为了区分两种情况，L2 会配对同一次请求的调用端和服务端记录，核对调用端自身的处理时间，并检查请求量是否发生变化。

[![L1 将支付到结算的路径延伸至前端。L2 重新审核后确认第一跳，第二跳仍有待核实。](assets/path-review.png)](assets/path-review.png)

*图 3｜每份审核结论只对应一个路径版本。路径延伸后，新版本需要重新审核，旧版本及其证据仍然可查。*

### 解释了前端超时，怎样找回另一条分支？

`payment → checkout → frontend` 解释了前端超时，却还没解释后台任务为什么停滞。Meta 请 L1 继续核实：`worker` 是否也在等待 `payment`？L1 可以保留原路径，单独调查通往 `worker` 的分支。

[![Meta 决定下一步调查：追踪待查分支、解释遗漏的症状、区分故障类型，或请 Seed 重新寻找候选根因。](assets/meta-follow-up.png)](assets/meta-follow-up.png)

*图 4｜Meta 根据尚未解决的问题安排补查，收到结果后再对照全案症状，决定下一步行动。*

**合并路径时怎样保留中间服务？** Synthesis 为每条传播边记录来源。如果它从 `payment → checkout → frontend` 这条路径中选出 `checkout → frontend`，就必须同时保留前面的 `payment → checkout`。这样，合并分支时也能完整呈现 `checkout` 的作用。导出前，[证据校验程序](contracts/output_contract.py)会重新执行引用的数据库查询，确保每个根因和每一跳都有能查到数据的证据。每条传播边还必须有指标或调用链记录支持。

## 案例分析

### 一次酒店搜索，1,659.8 毫秒花在了哪里？

论文第 4.7 节分析了 Hotel Reservation 系统的一次故障。`/hotels` 的响应时间从 **7.24 毫秒升至 1,723.9 毫秒**，错误率仍为零。Seed 提出了三个候选服务：`geo`、`search` 和 `otel-collector`。

1. **核对请求路径，排除无关服务。** L2 在正常和故障时段都没找到涉及 `otel-collector` 的调用记录，而且它的处理器使用率在请求变慢三分钟后才达到峰值。调查由此转回 `geo`。
2. **区分等待时间与实际处理时间。** 智能体对照了 65 对调用端和服务端的请求记录。`search` 平均等待了 **1,659.8 毫秒**，而 `geo` 处理请求的平均耗时只有 **0.155 毫秒**。
3. **确定延迟发生在哪一段。** Synthesis 请 Meta 复查时间记录。从 `search` 发出请求到 `geo` 开始处理，时间差的中位数从 0.18 毫秒升至 **1,638.7 毫秒**。大部分新增延迟发生在 `geo` 开始处理之前，指向 **`geo` 的网络延迟**。

[![酒店预订案例的十步调查。Meta 复查时间记录后，Synthesis 将两段路径接起来，定位到 geo 的网络延迟。](assets/hotel-reservation.png)](assets/hotel-reservation.png)

*图 6｜两条调查链 `S01-C01` 和 `S02-C01` 分别记录了一跳。Synthesis 把它们接起来，还原出网络延迟从 `geo` 传到前端的完整路径。*

```text
请求调用    frontend ──→ search ──→ geo
故障传播    frontend ←── search ←── geo
故障根因                            geo 网络延迟（network_delay）
```

## 实验结果

我们在 Train Ticket（275 例）、OpenTelemetry Demo（32 例）和 Hotel Reservation（148 例）三个系统上评估了 **455 个故障案例**，其中 **437 例**带有跨服务传播标注。

**怎样衡量系统能否在同一个案例里既找准根因，又还原传播图？** 我们提出了两项联合评分：Root-Gated Node F1 衡量找对了哪些服务，Root-Gated Edge F1 衡量找对了哪些有方向的传播边。F1 是综合精确率与召回率的分数，既看预测里有多少是对的，也看正确答案里有多少被找了出来。只有根因服务和对应故障类型全部匹配、没有多报或漏报，才保留这个案例的节点或边 F1，否则计零。最后对全部 437 个传播案例求平均。

**DeepSeek 4.1 Flash 上的结果（论文表 4）**：与适配版 Claude Code 相比，HierarchicalRCA 的根因完全匹配率提高了 **18.68 个百分点**，Root-Gated Edge F1 提高了 **11.62 个百分点**。

| 方法 | 根因完全匹配率 | Root-Gated Node F1 | Root-Gated Edge F1 |
| :--- | ---: | ---: | ---: |
| Deep Research | 26.59% | 23.64% | 21.14% |
| Claude Code（适配版） | 29.23% | 26.46% | 26.11% |
| **HierarchicalRCA** | **47.91%** | **41.78%** | **37.73%** |

**哪些设计起了作用？** 论文表 6 分别检验了两项设计。在 GLM-5.3-Flash 上，347 个传播分叉点中，智能体在 **23 个**分叉点找全了所有下游传播边；加入分支记录和补查机制后，这个数字增至 **99 个**。引入 L2 独立审核后，传播方向错误率从 **8.37% 降至 4.25%**。

<details>
<summary><strong>HierarchicalRCA 使用四种语言模型的实验结果（论文表 4）</strong></summary>

| 语言模型 | 根因完全匹配率 | 根因 F1 | Root-Gated Node F1 | Root-Gated Edge F1 |
| :--- | ---: | ---: | ---: | ---: |
| DeepSeek 4.1 Flash | 47.91% | 51.76% | 41.78% | 37.73% |
| MiniMax-M3.1-Flash | 36.26% | 40.86% | 30.04% | 26.14% |
| MiniMax-M3 | 38.46% | 42.27% | 32.27% | 26.76% |
| GLM-5.3-Flash | 38.02% | 42.42% | 32.45% | 28.13% |

</details>

<details>
<summary><strong>哪些调查记录支持了最终诊断？（论文图 7）</strong></summary>

[![在 MiniMax-M3 上，455 个案例的 1,736 条调查链经历了独立审核、补查和综合诊断，最终有 731 条被采用。](assets/investigation-histories.png)](assets/investigation-histories.png)

在 MiniMax-M3 上，Synthesis 从 **1,736 条调查链中采用了 731 条**，其中 328 条经过针对性补查，403 条直接来自已有记录。Synthesis 在 27 个案例中共请 Meta 复查了 28 次。同一条调查链的不同版本只计一次。

</details>

## 快速开始

请使用 **Python 3.11 或更高版本**，在仓库根目录运行以下命令。

### 无需密钥，运行两个版本的对照案例

[内置案例](tests/test_engine_parity.py)使用一小组临时生成的指标、调用链和日志数据，以及预先写好的模型回复。LangGraph 版的依赖已经包含原生 Python 版需要的库。

```bash
python -m pip install -r hrca_graph/requirements.txt
python -m unittest discover -s tests -v
```

**预期结果：** 测试通过后，终端显示 `OK`。在这个案例中，`search` 调用 `rate`，`rate` 的网络延迟反过来影响了 `search`。测试会核对两个版本给出的根因、传播边 `rate → search` 和证据查询是否一致，并检查 Synthesis 是否请 Meta 复查了一次。这个案例使用临时目录。要保留完整的调查记录，请运行下面的真实案例。

### 运行 OpenRCA 2.0 案例

1. 将 [OpenRCA 2.0 数据集](https://huggingface.co/datasets/anon-ops/ops-lite)放在 `../OpenRCA_v2_dataset/`，也可以用 `--dataset-root` 指向**包含 `cases/` 的目录**。
2. 设置环境变量 `RCA_MINIMAX_API_KEY`，或参考 [.env.example](.env.example) 把密钥填入私有的 `.env` 文件。
3. 选择下面任一版本。两个命令都只将一个案例的观测数据样本发送给 MiniMax 主接口，调用可能产生费用。两个版本默认使用中文提示词，加上 `--prompt-language en` 即可切换到英文。

**原生 Python 版**：从 [workflow.py](workflow.py) 阅读一次调查如何启动、审核、补查，最后得出诊断。

```bash
python -m pip install -r requirements.txt
python run.py --primary-only --limit 1
```

**LangGraph 版**：这个版本用两张图组织执行过程。[案例图](hrca_graph/graph.py)调度调查、Meta 复查和综合诊断；[对话图](hrca_graph/turns.py)接收模型发出的结构化工具调用，[校验参数](hrca_graph/protocol.py)后执行查询，按调用编号返回结果。

```bash
python -m pip install -r hrca_graph/requirements.txt
python -m hrca_graph --primary-only --limit 1
```

两个版本共用[五类智能体](agents/)、[数据查询工具](tools/)和[结果校验规则](contracts/)。

<details>
<summary><strong>数据目录、案例选择和运行配置</strong></summary>

- 每个 `cases/<案例名>/` 目录包含十份 Parquet 文件。将 `normal_` 和 `abnormal_` 分别与 `metrics`、`metrics_sum`、`metrics_histogram`、`traces`、`logs` 组合。例如，[调用链分析程序](tools/trace_graph.py)对比 `normal_traces.parquet` 和 `abnormal_traces.parquet`。
- 将 `--limit 1` 换成 `--case NAME`，可按名称指定案例。重复使用 `--case` 可指定多个案例，省略两种筛选参数则运行全部案例。详见[命令行参数](runtime/cli.py)。
- [提示词目录](prompts/)包含 21 对中英文文件。每次运行使用五份角色模板（`*_runtime.md` 或 `*_runtime_EN.md`）和一份[故障类型指南](prompts/fault_kinds.md)。这六份文件会保存在批次目录的 `prompt_snapshot/` 下。
- [运行设置](configs/settings.py)和[模型接口配置](configs/llm_config.py)分别控制调查参数与模型服务。配置三个密钥并去掉 `--primary-only` 可启用备用接口。第一个备用接口会将请求发送给第三方服务 `pool1.alphaai.cyou`。

</details>

## 查看诊断结果

先打开 `result/<批次>/summary.json` 选择案例，再进入 `result/<批次>/<案例名>/`。从传播图里任选一条边，就能按以下顺序找到它的来源和证据。

| 想了解什么 | 打开哪个文件 | 重点查看 |
| :--- | :--- | :--- |
| 根因是什么，故障影响了哪些服务？ | `prediction.json` | 根因、服务节点、传播边和被采用的调查链 |
| 每项结论依据什么？ | `agent_answer.json` | 每个根因和每一跳对应的证据类型、数据库查询语句（SQL） |
| 这条边来自哪个版本的路径？ | `stages/synthesis/decision.json` | 调查链编号 `source_chain_id`、版本号 `source_revision` 和证据编号 `evidence_refs` |
| 查询能否取回数据？ | `phase4_output/evidence_replay.json` | 按证据编号找到原查询，查看 `has_rows` 是否为 `true` |

例如，调查链 `S01-C01` 的第 2 版保存在 `stages/l1/S01-C01/v002.json`。可以对照 `stages/l2/S01-C01/` 的独立审核记录和 `stages/meta/conclusion.json` 的全案结论。如果 Synthesis 请 Meta 复查，第一次复查的结论在 `stages/meta/recovery_01/conclusion.json`。

### 离线评测与批次续跑

将 `RUN` 换成实际批次名。[离线评测程序](evaluation/__main__.py)会读取数据集中的 `label.json`、`causal_graph.json` 和 `injection.json`，在批次目录生成 Markdown 格式的评分报告。

```bash
python -m evaluation result/RUN
```

如果批次中途停止，续跑时请沿用原来的执行入口、数据目录、提示词语言和接口配置。[批次运行程序](runtime/batch.py)会重新运行未完成的案例。以原生 Python 版为例：

```bash
python run.py --primary-only --run-dir result/RUN --resume
```
