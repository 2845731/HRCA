<h1 align="center">HierarchicalRCA</h1>

<p align="center">
  <strong>A Multi-Agent Framework for Joint Root-Cause Diagnosis and Fault Propagation Reconstruction</strong>
</p>

<p align="center">
  <strong>English</strong> · <a href="README.zh-CN.md"><strong>简体中文</strong></a>
  <br>
  <a href="#method">Method</a> ·
  <a href="#case-study">Case study</a> ·
  <a href="#results">Results</a> ·
  <a href="#quickstart">Quickstart</a> ·
  <a href="#inspect-a-run">Inspect a run</a>
</p>

**HierarchicalRCA** uses metrics, traces, and logs to answer two questions about a microservice incident: **What failed, and how did the fault spread?** Five agent roles identify the faulty services and fault types, reconstruct a directed graph of the impact, and attach replayable queries to each root cause and each hop.

A slow `payment` service can cause both a frontend timeout and a stalled background job. The agents trace the delay along two paths: through `checkout` to `frontend`, and directly to `worker`.

[![Five agent roles investigate the payment incident. L1 tracks parallel branches, L2 checks each hop, Meta follows up on the stalled job, and Synthesis joins both paths.](assets/architecture.png)](assets/architecture.png)

*Figure 2. The payment incident, from two symptoms to one diagnosis. Arrows in the final graph follow the impact of the fault.*

**Study highlights.** We evaluated HierarchicalRCA on **455 OpenRCA 2.0 incidents**. Across four language models, it outperformed Deep Research and adapted Claude Code on root-cause exact match and both measures of joint diagnosis. [See the results](#results) or [try both implementations without an API key](#quickstart).

## Method

### Five roles, one investigation history

Each candidate origin gets its own investigation. Agents working on a path can focus on a single request, while the agents responsible for the whole incident can compare competing explanations across paths.

| Paper | Agent and source | What the agent does | Prompt |
| :--- | :--- | :--- | :--- |
| §3.2 | [Seed](agents/seed.py) | Compares normal and incident windows, records symptoms, and proposes candidate origins. | [Seed](prompts/seed_runtime_EN.md) |
| §3.3 | [L1 · Explore](agents/l1.py) | Investigates one candidate in parallel with the others. Saves each path revision and [tracks branches](agents/l1_frontier.py) still to explore. | [L1](prompts/l1_runtime_EN.md) |
| §3.4 | [L2 · Review](agents/l2.py) | Independently checks the proposed root, fault type, and direction of each hop in one revision. Records a separate assessment. | [L2](prompts/l2_runtime_EN.md) |
| §3.5 | [Meta · Coordinate](agents/meta.py) | Compares the reviewed paths with all symptoms and assigns specific follow-up questions to L1 or Seed. | [Meta](prompts/meta_runtime_EN.md) |
| §3.6 | [Synthesis](agents/synthesis.py) | Selects root causes and combines supported hops from the full history, including earlier and unfinished paths. Can ask Meta to revisit a decision. | [Synthesis](prompts/synthesis_runtime_EN.md) |

### How do we tell which way a fault traveled?

`checkout` calls `payment`. If `checkout` sends a surge of requests that overloads `payment`, the impact follows the call. If `payment` slows down and makes `checkout` wait, the impact runs the other way. L2 compares matched caller and server timings, checks the caller’s own processing time, and examines competing explanations such as workload changes.

[![L1 extends payment to checkout by adding frontend. L2 reviews the longer path and supports the first hop while leaving the second open.](assets/path-review.png)](assets/path-review.png)

*Figure 3. A review belongs to one path revision. Extending the path starts a fresh review and keeps the previous revision and its evidence available.*

### How do we keep a second branch in view?

Once `payment → checkout → frontend` explains the timeout, the stalled job still needs an explanation. Meta asks L1 to check whether `worker` was also waiting on `payment`. L1 can explore that branch separately and keep the first path intact.

[![Meta can pursue an open branch, investigate an unexplained symptom, compare fault types, or ask Seed for another origin.](assets/meta-follow-up.png)](assets/meta-follow-up.png)

*Figure 4. Meta chooses a follow-up based on the outstanding question, then checks the updated history against the symptoms.*

**Assembling the graph.** [Synthesis](agents/synthesis.py) records which revision supplied each edge. If it selects `checkout → frontend` from `payment → checkout → frontend`, it also retains `payment → checkout`. This rule preserves intermediate services when branches merge. Before export, the [evidence checker](contracts/output_contract.py) reruns the cited SQL queries. Each root and edge must have a query that returns data, and each edge must cite a metric or a trace.

## Case study

### Where did 1,659.8 milliseconds go?

In the Hotel Reservation incident in §4.7, `/hotels` latency rose from **7.24 ms to 1,723.9 ms** while the error rate stayed at zero. Seed proposed three candidates: `geo`, `search`, and `otel-collector`.

1. **Check the request path.** L2 found no calls involving `otel-collector` in either time window. Its processor usage peaked three minutes after the slowdown began. The investigation turned back to `geo`.
2. **Separate waiting from processing.** The agents matched 65 calls to their server-side traces. The mean wait at `search` was **1,659.8 ms**, yet the mean processing time at `geo` was just **0.155 ms**.
3. **Locate the delay.** Synthesis asked Meta to revisit the timestamps. The median gap between the call from `search` and the start of processing at `geo` had grown from 0.18 ms to **1,638.7 ms**. Most of the extra time elapsed before the handler started, pointing to **network delay at `geo`**.

[![Ten steps in the Hotel Reservation investigation. A timing review connects two partial paths and identifies network delay at geo.](assets/hotel-reservation.png)](assets/hotel-reservation.png)

*Figure 6. Synthesis joins the hop from investigation `S01-C01` with the hop from `S02-C01`. Together they explain the full delay path.*

```text
Service calls    frontend ──→ search ──→ geo
Fault impact     frontend ←── search ←── geo
Root cause                               geo (network_delay)
```

## Results

We evaluated **455 incidents** from Train Ticket (275), OpenTelemetry Demo (32), and Hotel Reservation (148). Of these, **437** include annotated cross-service propagation.

**How often do we get the cause and the graph right together?** We introduced **Root-Gated Node F1** and **Root-Gated Edge F1** to answer this question. F1 balances precision and recall for the predicted services or directed edges. Each incident earns its graph score only when the complete set of root services and fault types is correct. Otherwise it earns zero. We average over all 437 cascading incidents.

**DeepSeek 4.1 Flash (Table 4).** Compared with adapted Claude Code, the stronger of the two baselines on these metrics, HierarchicalRCA gained **18.68 percentage points** in root-cause exact match and **11.62 points** in Root-Gated Edge F1.

| Method | Root-cause exact match | Root-Gated Node F1 | Root-Gated Edge F1 |
| :--- | ---: | ---: | ---: |
| Deep Research | 26.59% | 23.64% | 21.14% |
| Claude Code (adapted) | 29.23% | 26.46% | 26.11% |
| **HierarchicalRCA** | **47.91%** | **41.78%** | **37.73%** |

**Which design choices matter?** In the GLM-5.3-Flash experiments (Table 6), the agents recovered every outgoing edge at **99 of 347** branch points, up from **23** without branch tracking and follow-up. Independent L2 review reduced the direction error rate from **8.37% to 4.25%**.

<details>
<summary><strong>HierarchicalRCA across all four language models · Table 4</strong></summary>

| Language model | Root-cause exact match | Root-cause F1 | Root-Gated Node F1 | Root-Gated Edge F1 |
| :--- | ---: | ---: | ---: | ---: |
| DeepSeek 4.1 Flash | 47.91% | 51.76% | 41.78% | 37.73% |
| MiniMax-M3.1-Flash | 36.26% | 40.86% | 30.04% | 26.14% |
| MiniMax-M3 | 38.46% | 42.27% | 32.27% | 26.76% |
| GLM-5.3-Flash | 38.02% | 42.42% | 32.45% | 28.13% |

</details>

<details>
<summary><strong>Which investigations contributed to the final answers? · Figure 7</strong></summary>

[![Flow of 1,736 investigation chains across 455 MiniMax-M3 incidents, including independent reviews, follow-ups, and selection for synthesis.](assets/investigation-histories.png)](assets/investigation-histories.png)

On MiniMax-M3, Synthesis drew on **731 of 1,736** investigated chains: 328 that received targeted follow-up and 403 that did not. It returned to Meta 28 times across 27 incidents. We count each chain once across all its revisions.

</details>

## Quickstart

Use **Python 3.11 or later** and run the commands from the repository root.

### Try both engines without an API key

The [built-in incident](tests/test_engine_parity.py) uses a small, temporary telemetry dataset and scripted model replies. The LangGraph requirements include the native Python dependencies.

```bash
python -m pip install -r hrca_graph/requirements.txt
python -m unittest discover -s tests -v
```

**Expected outcome:** the tests finish with `OK`. In the example, `search` calls `rate`, but a network delay at `rate` affects `search`. Both engines must agree on the root cause, the edge `rate → search`, and the evidence queries. The test exercises one return from Synthesis to Meta. To save a run for inspection, use the live example below.

### Run an OpenRCA 2.0 incident

1. Place the [OpenRCA 2.0 dataset](https://huggingface.co/datasets/anon-ops/ops-lite) at `../OpenRCA_v2_dataset/`, or set `--dataset-root` to the directory **containing** `cases/`.
2. Set `RCA_MINIMAX_API_KEY` in the environment or in a private `.env` file using [.env.example](.env.example).
3. Choose one engine below. Both commands send telemetry samples from one incident to the primary MiniMax endpoint and may incur charges. They select the English prompts explicitly. Omit `--prompt-language en` to use the original Chinese prompts.

**Native Python** — follow the investigation, review, and synthesis loop in [workflow.py](workflow.py).

```bash
python -m pip install -r requirements.txt
python run.py --primary-only --limit 1 --prompt-language en
```

**LangGraph** — follow the [case graph](hrca_graph/graph.py) through investigation, Meta review, and synthesis. The [turn graph](hrca_graph/turns.py) receives native tool calls, [validates their arguments](hrca_graph/protocol.py), and returns results by call ID.

```bash
python -m pip install -r hrca_graph/requirements.txt
python -m hrca_graph --primary-only --limit 1 --prompt-language en
```

Both engines share the [five agent roles](agents/), [telemetry tools](tools/), and [output checks](contracts/).

<details>
<summary><strong>Dataset layout, case selection, and configuration</strong></summary>

- Each `cases/<case>/` contains ten Parquet files. Combine each prefix (`normal_` and `abnormal_`) with `metrics`, `metrics_sum`, `metrics_histogram`, `traces`, and `logs`. For example, [trace comparisons](tools/trace_graph.py) use `normal_traces.parquet` and `abnormal_traces.parquet`.
- Replace `--limit 1` with `--case NAME` to select an incident. Repeat `--case` for more incidents or omit both selectors for the full dataset. See the [command-line options](runtime/cli.py).
- The [prompt library](prompts/) contains 21 Chinese–English pairs. Each run uses five role templates (`*_runtime.md` or `*_runtime_EN.md`) and a [fault-type guide](prompts/fault_kinds_EN.md). The run directory stores all six in `prompt_snapshot/`.
- See [investigation settings](configs/settings.py) and [model endpoints](configs/llm_config.py). Configuring all three keys and omitting `--primary-only` enables failover. The first fallback routes requests to a third party, `pool1.alphaai.cyou`.

</details>

## Inspect a run

Open `result/<run>/summary.json` to choose an incident. In `result/<run>/<case>/`, start with a reported edge and follow it back to the observations.

| Question | File | What to look for |
| :--- | :--- | :--- |
| What failed and where did the impact travel? | `prediction.json` | `root_causes`, `service_nodes`, `service_edges`, and `selected_chains` |
| What supports each finding? | `agent_answer.json` | The evidence type and SQL query for each root and directed edge |
| Which path supplied the edge? | `stages/synthesis/decision.json` | `source_chain_id`, `source_revision`, and `evidence_refs` |
| Did the query retrieve data? | `phase4_output/evidence_replay.json` | The query and its `has_rows` flag, indexed by evidence reference |

For example, chain `S01-C01` at revision `2` maps to `stages/l1/S01-C01/v002.json`. Compare that snapshot with the reviews in `stages/l2/S01-C01/` and the incident-wide assessment in `stages/meta/conclusion.json`. If Synthesis requested a second look, the first follow-up assessment is in `stages/meta/recovery_01/conclusion.json`.

### Evaluate saved predictions or resume a batch

Replace `RUN` with the run directory name. The [offline evaluator](evaluation/__main__.py) reads `label.json`, `causal_graph.json`, and `injection.json` from the dataset and writes a Markdown report in the run directory.

```bash
python -m evaluation result/RUN
```

To resume an interrupted batch, use the same engine, dataset, language, and provider settings. The [batch runner](runtime/batch.py) reruns unfinished incidents. For the native Python example:

```bash
python run.py --primary-only --prompt-language en --run-dir result/RUN --resume
```
