# HRCA · Hierarchical Causal Root Cause Analysis

[中文](#中文) · [English](#english)

HRCA 对比微服务正常和异常时段的指标、调用链与日志，找出可能的根因服务、故障类型和传播路径，并为每项判断附上可复查的查询语句。

HRCA compares metrics, traces and logs from normal and incident windows to identify likely root causes, fault types and propagation paths. Each finding includes the queries behind it.

[![HRCA 架构：候选生成、路径调查、逐段审核、补查与综合诊断 / HRCA architecture: candidate origins, path investigation, review, follow-up and synthesis](assets/architecture.png)](assets/architecture.png)

## 中文

### 如何判断故障传播方向

图中，结账服务（C）调用支付服务（P）。如果支付变慢，结账就可能等得更久。调用方向是 **C → P**，故障影响却可能沿 **P → C** 传播。要判断这条路径是否成立，还得看结账服务自身的处理时间、其他下游调用和请求量是否也发生了变化。

| 角色 | 处理过程 |
| --- | --- |
| Seed · 提出候选 | 从超时、任务停滞等症状出发，查询正常和异常时段的数据，提出候选根因服务。 |
| L1 · 调查路径 | 从每个候选服务出发，沿实际观测到的服务调用关系调查可能的传播路径。 |
| L2 · 审核证据 | 逐段核对传播方向、等待时间和其他可能原因，把审核意见交回 L1。 |
| Meta · 安排补查 | 比较已审核的路径，找出仍未解释的症状，安排补查或结束调查。 |
| Synthesis · 综合诊断 | 结合历次调查和审核结果选择根因与路径。程序重新执行所引用的查询，核对证据后再输出答案。 |

[工作流程](hrca/workflow.py) · [五个角色](hrca/agents/) · [数据查询](hrca/tools/) · [运行时提示词](hrca/prompts/) · [参数设置](hrca/settings.py)

### 运行第一个案例

使用 Python 3.11 或更高版本，在仓库根目录执行：

```bash
python -m pip install -r requirements.txt
```

默认模型为 MiniMax-M3。在仓库根目录的 `.env` 文件中填写一行 `RCA_MINIMAX_API_KEY=你的密钥`，或设置同名环境变量。只需一个密钥。模型会收到查询结果中的数据样本，运行前请确认这些数据可以发送给模型服务。

请自行准备 OpenRCA v2 数据集。程序直接读取 `cases/` 下的案例目录，不需要标签或 `manifest.jsonl`。每个案例包含以下 10 个 Parquet 数据文件，分别存放正常和异常时段的观测记录：

```text
OpenRCA_v2_dataset/
└── cases/
    └── case_001/
        ├── normal_traces.parquet
        ├── abnormal_traces.parquet
        ├── normal_logs.parquet
        ├── abnormal_logs.parquet
        ├── normal_metrics.parquet
        ├── abnormal_metrics.parquet
        ├── normal_metrics_sum.parquet
        ├── abnormal_metrics_sum.parquet
        ├── normal_metrics_histogram.parquet
        └── abnormal_metrics_histogram.parquet
```

默认情况下，`OpenRCA_v2_dataset` 与 `HRCA` 两个目录并列。建议先运行按目录名排序的第一个案例：

```bash
python run.py --limit 1
```

数据集在其他位置时，`--dataset-root` 指向包含 `cases/` 的目录。将 `case_001` 换成实际目录名；可重复使用 `--case` 选择多个案例。

```bash
python run.py --dataset-root ../OpenRCA_v2_dataset --case case_001
```

直接执行 `python run.py` 默认会运行全部案例。每例最多调用模型 260 次、查询工具 500 次，模型服务可能收费。预算与并发数在 [settings.py](hrca/settings.py) 中设置。

### 查看结果

终端会打印本次运行的目录。先看 `result/<批次>/summary.json` 中每个案例的 `status` 和 `has_answer`。若状态为 `partial`，说明部分调查或审核未完成；若为 `technical_failure`，请查看失败原因。

当 `has_answer` 为 `true` 时，打开 `result/<批次>/<案例>/agent_answer.json`：

- `root_causes` 列出根因服务和故障类型。
- `propagation` 用 `from` 和 `to` 表示影响从哪个服务传到哪个服务。空列表表示未确认传播关系。
- 每项的 `evidence` 包含证据类型和可在同一案例上重新执行的结构化查询语言（SQL）语句。

## English

### How HRCA checks propagation

In the figure, Checkout (C) calls Payment (P). A slower payment operation can make Checkout wait longer. The call goes **C → P**, but the impact may travel **P → C**. HRCA checks Checkout’s own processing time, its other calls and changes in workload before accepting that explanation.

| Role | Responsibility |
| --- | --- |
| Seed | Compares both time windows and proposes candidate services for symptoms such as timeouts or stalled jobs. |
| L1 | Investigates possible propagation paths from each candidate along observed service calls. |
| L2 | Reviews the direction and timing of each hop, checks competing explanations and returns feedback to L1. |
| Meta | Compares reviewed paths, identifies unexplained symptoms and requests follow-up work or closes the investigation. |
| Synthesis | Selects roots and paths from the investigation history. HRCA replays the cited queries before exporting the diagnosis. |

[Workflow](hrca/workflow.py) · [Agents](hrca/agents/) · [Telemetry tools](hrca/tools/) · [Runtime prompts](hrca/prompts/) · [Settings](hrca/settings.py)

### Run one case

Use Python 3.11 or later. From the repository root, install the dependencies:

```bash
python -m pip install -r requirements.txt
```

The default model is MiniMax-M3. Put `RCA_MINIMAX_API_KEY=your-key` in a `.env` file in the repository root, or set the environment variable of the same name. Only one key is required. Query samples are sent to the model provider; use data you can share with it.

Supply the OpenRCA v2 dataset separately. By default, place `OpenRCA_v2_dataset/` next to the `HRCA/` repository. HRCA reads case directories directly, without labels or a manifest. Each `cases/<case>/` directory needs ten Parquet files: one `normal_` and one `abnormal_` file for each of `traces`, `logs`, `metrics`, `metrics_sum` and `metrics_histogram`. For example, the two trace files are `normal_traces.parquet` and `abnormal_traces.parquet`.

Start with the first case in directory-name order:

```bash
python run.py --limit 1
```

To select a specific case, point `--dataset-root` at the directory containing `cases/` and replace `case_001` with a real directory name. Repeat `--case` to select more cases.

```bash
python run.py --dataset-root ../OpenRCA_v2_dataset --case case_001
```

By default, `python run.py` runs **all cases**. Each case allows up to 260 model calls and 500 tool calls. Model usage may incur charges. Set budgets and concurrency in [settings.py](hrca/settings.py).

### Read the results

The command prints the run directory. Check each case’s `status` and `has_answer` in `result/<run>/summary.json`. A `partial` result means some investigation or review steps did not finish. For `technical_failure`, check the recorded error or completion reason.

When `has_answer` is `true`, open `result/<run>/<case>/agent_answer.json`:

- `root_causes` lists services and fault types.
- `propagation` lists directed impact edges as `from` and `to`. An empty list means no propagation edge was established.
- Each item includes `evidence` with the observation type and a Structured Query Language (SQL) statement that can be replayed on the same case.
