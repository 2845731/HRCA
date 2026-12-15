"""只读评测 v006 批次结果，生成标记为脚本生成的 Markdown 报告。

用法：python evaluate.py --run-dir "结果批次目录" [--dataset-root "数据集目录"]
也可用位置参数指定批次目录。仅已结束的案例进入分母；不调用大模型。
"""
import argparse
import hashlib
import json
import sys
from collections import Counter
from datetime import datetime
from pathlib import Path

sys.dont_write_bytecode = True
from reference import use_installed_runtime
if __name__ == "__main__":
    use_installed_runtime(__file__)
import yaml
from filesystem import filesystem_path
from settings import RESULTS
from contracts.agent_output import AgentRCAOutput
from local_answer_contract import LEGACY_FORMAT, LOCAL_FORMAT, LocalAgentRCAOutput
from data.parquet_store import ParquetStore
from scripts import paper_reference_scoring as metrics

TERMINAL_BATCH = {"completed", "completed_with_issues", "stopped", "interrupted"}
FINISHED_CASE = {"completed", "partial", "technical_failure", "budget_exhausted"}
ANSWER_STATUSES = {"completed", "partial", "budget_exhausted"}
OUTCOME = ("EM", "F1", "Precision", "Recall", "AnySvc")
PROCESS = ("PR_positive", "PR_zero", "NodeF1", "EdgeF1")
SYSTEMS = (("ts", "TrainTicket"), ("otel-demo", "OTel Demo"), ("hs", "Hotel Reservation"))


def load(path):
    return json.loads(filesystem_path(path).read_text(encoding="utf-8-sig"))


def file_hash(path):
    path = filesystem_path(path)
    return hashlib.sha256(path.read_bytes()).hexdigest() if path.is_file() else None


def latest_finished(directory):
    candidates = []
    for run in filesystem_path(directory).iterdir() if filesystem_path(directory).is_dir() else ():
        try:
            meta, summary = load(run / "run_metadata.json"), load(run / "summary.json")
            if meta.get("pipeline") == "hierarchical_v1" and summary.get("status") in TERMINAL_BATCH:
                candidates.append((filesystem_path(run / "summary.json").stat().st_mtime_ns, run.name, run))
        except (OSError, ValueError, KeyError, TypeError):
            continue
    if not candidates:
        raise ValueError(f"未找到已结束的 hierarchical_v1 批次：{directory}")
    return max(candidates)[2]


def clean_edges(pairs):
    pairs = {(metrics.norm_service(a), metrics.norm_service(b)) for a, b in pairs}
    return {pair for pair in pairs if pair[0] != pair[1] and not (set(pair) & metrics.LOAD)}


def label_context(directory):
    label, graph, injection = (load(directory / f) for f in ("label.json", "causal_graph.json", "injection.json"))
    faults, network = [], []
    for f in label["faults"]:
        if f["role"] not in {"required", "optional", "not_effective"}:
            raise ValueError(f"未知标签角色：{f['role']}")
        aliases = f.get("also_accept") or []
        if isinstance(aliases, str):
            aliases = [aliases]
        endpoints, source = metrics.network_endpoints(label, injection, f)
        if source:
            network.append({"source": source, "role": f["role"], "type": f["chaos_type"]})
        kind = metrics.norm_kind(f["chaos_type"])
        if kind.startswith("__unmapped__") or kind == "__unknown__":
            raise ValueError(f"无法映射的真实故障类型：{f['chaos_type']}")
        faults.append({"role": f["role"], "service": metrics.norm_service(f["service"]),
                       "services": {metrics.norm_service(s) for s in [f["service"], *aliases, *endpoints]},
                       "kind": kind})
    mapping = graph["component_to_service"]
    def projected(group):
        return {metrics.norm_service(mapping[n["component"] if isinstance(n, dict) else n])
                for n in graph.get(group, [])} - metrics.LOAD
    edges = clean_edges(label["service_edges"])
    return {"system": label["system"], "applicable": label["process_applicable"],
            "faults": faults, "edges": edges, "alarms": projected("alarm_nodes"),
            "nodes": projected("nodes") | {s for e in edges for s in e},
            "network": network, "also_accept": sum(bool(f.get("also_accept")) for f in label["faults"])}


def score_answer(answer, truth):
    roots = answer["root_causes"]
    typed = metrics.root_score(roots, truth["faults"], prediction_is_standard=True)
    service = metrics.root_score(roots, truth["faults"], typed=False)
    outcome = {"EM": float(typed["exact"]), "Precision": typed["precision"],
               "Recall": typed["recall"], "F1": typed["f1"], "AnySvc": float(bool(service["hit_services"]))}
    edges = clean_edges((e["from"], e["to"]) for e in answer["propagation"])
    # 过滤 loadgen 边之后才提取端点；额外保留正式答案中的根因节点。
    nodes = ({metrics.norm_service(r["service"]) for r in roots} | {n for e in edges for n in e}) - metrics.LOAD
    if truth["applicable"]:
        hits = set(service["hit_services"]) - metrics.LOAD
        process = {"NodeF1": metrics.prf(nodes, truth["nodes"])["f1"],
                   "EdgeF1": metrics.prf(edges, truth["edges"])["f1"]}
        for key, zero in (("PR_positive", False), ("PR_zero", True)):
            process[key] = float(any(metrics.reachable(s, truth["alarms"], edges, zero) for s in hits))
    else:
        process = dict.fromkeys(PROCESS)
    return {**outcome, **process}, {k: typed[k] for k in ("tp", "fp", "fn", "ignored_optional")}


def replay_sql(answer, case_dir, runtime):
    """同一案例内相同 SQL 复用结果，仍按证据引用次数汇总。"""
    store = ParquetStore(case_dir, runtime)
    cache, counts = {}, Counter()
    for category in ("root_causes", "propagation"):
        for item in answer[category]:
            for evidence in item["evidence"]:
                sql = evidence["sql"]
                if sql not in cache:
                    try:
                        cache[sql] = "OK" if store.query(sql, evidence_only=True)["has_rows"] else "EMPTY"
                    except Exception:
                        cache[sql] = "SQL_ERROR"
                counts[cache[sql]] += 1
    total = sum(counts.values())
    return (counts["OK"] / total if total else 0.0), dict(counts), len(cache), total


def grade_case(case, output, case_dir, record, runtime, answer_format):
    truth = label_context(case_dir)
    status = record["status"]
    row = {"case": case, "handle": record.get("case_handle", case), "system": truth["system"],
           "status": status, "applicable": truth["applicable"], "valid": False,
           "metrics": {k: 0.0 if k not in PROCESS or truth["applicable"] else None for k in (*OUTCOME, *PROCESS, "SQLExec")},
           "sql_counts": {}, "sql_unique": 0, "sql_total": 0, "network": truth["network"],
           "roles": dict(Counter(f["role"] for f in truth["faults"])), "also_accept": truth["also_accept"]}
    if record.get("has_answer") is not True:
        row["error"] = "批次摘要标记无正式答案"
        return row
    try:
        manifest, process = load(output / "run_manifest.json"), load(output / "process.json")
        valid = (status in ANSWER_STATUSES and record.get("has_answer") is True
                 and manifest.get("has_answer") is True and process.get("has_answer") is True
                 and manifest.get("status") == process.get("status") == status)
        if not valid:
            row["error"] = "无可确认的正式答案（摘要、manifest、process 状态或答案标记不一致）"
            return row
        answer_class = {LEGACY_FORMAT: AgentRCAOutput, LOCAL_FORMAT: LocalAgentRCAOutput}[answer_format]
        answer = answer_class.model_validate(load(output / "agent_answer.json")).model_dump(mode="json", by_alias=True)
    except (OSError, ValueError, KeyError, TypeError) as exc:
        row["error"] = f"正式答案缺失或无效：{exc}"
        return row
    scores, counts = score_answer(answer, truth)
    sql, sql_counts, unique, total = replay_sql(answer, case_dir, runtime)
    row.update(valid=True, metrics={**scores, "SQLExec": sql}, root_counts=counts,
               sql_counts=sql_counts, sql_unique=unique, sql_total=total)
    return row


def pct(value):
    return "—" if value is None else f"{value * 100:.2f}"


def avg(rows, key):
    return sum(r["metrics"][key] for r in rows) / len(rows) if rows else None


def md_cell(value):
    return str(value).replace("|", "\\|").replace("\n", " ").replace("\r", " ")


def render_report(run, meta, summary, dataset_root, rows, excluded):
    process = [r for r in rows if r["applicable"]]
    valid = [r for r in rows if r["valid"]]
    lines = ["# 运行评测结果（脚本生成）", "", f"- 结果目录：`{run}`",
             f"- 数据集：`{dataset_root}`", f"- 批次状态：`{summary.get('status')}`；结果版本：`{summary.get('result_revision', 0)}`",
             f"- 生成时间：{datetime.now().astimezone().isoformat(timespec='seconds')}",
             f"- 已结束案例：{len(rows)}；正式答案：{len(valid)}；无正式答案：{len(rows)-len(valid)}；过程适用：{len(process)}；未结束或未派发：{len(excluded)}。",
             "- 根因指标按已结束案例求平均；过程指标和主表 SQL Exec 按过程适用的已结束案例求平均。无正式答案计 0；未结束和未派发不进入分母。",
             "- 本报告依据 [OpenRCA 2.0 论文](https://arxiv.org/abs/2606.27154) 和本地数据集说明计算，是本地复现结果而非官方 SDK 输出。", "",
             "## 类似 Table 2：整体结果", "", "单位：%；主表 PR 要求至少一条传播边。", "",
             "| 案例数 | EM | F1 | Precision | Recall | AnySvc | PR | Node F1 | Edge F1 | SQL Exec |",
             "|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|"]
    keys = [(rows, k) for k in OUTCOME] + [(process, k) for k in ("PR_positive", "NodeF1", "EdgeF1", "SQLExec")]
    lines += ["| " + " | ".join([str(len(rows))] + [pct(avg(r, k)) for r, k in keys]) + " |", "",
              "## 类似 Table 8：分系统结果", "",
              "| 系统 | 已结束 | 有答案 | 过程案例 | EM | F1 | Precision | Recall | AnySvc | PR | Node F1 | Edge F1 | SQL Exec |",
              "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|"]
    groups = [(label, [r for r in rows if r["system"] == key]) for key, label in SYSTEMS]
    extra = sorted({r["system"] for r in rows} - {key for key, _ in SYSTEMS})
    groups += [(s, [r for r in rows if r["system"] == s]) for s in extra] + [("全部", rows)]
    for name, group in groups:
        pg = [r for r in group if r["applicable"]]
        values = [str(len(group)), str(sum(r["valid"] for r in group)), str(len(pg))]
        values += [pct(avg(group, k)) for k in OUTCOME] + [pct(avg(pg, k)) for k in ("PR_positive", "NodeF1", "EdgeF1", "SQLExec")]
        lines.append("| " + md_cell(name) + " | " + " | ".join(values) + " |")
    lines += ["", "## 运行状态与无答案", "", "| 状态 | 已结束案例 | 有正式答案 | 无正式答案 |", "|---|---:|---:|---:|"]
    for status in sorted({r["status"] for r in rows}):
        group = [r for r in rows if r["status"] == status]
        n = sum(r["valid"] for r in group)
        lines.append(f"| {md_cell(status)} | {len(group)} | {n} | {len(group)-n} |")
    missing = [r for r in rows if not r["valid"]]
    lines += ["", f"过程适用但无正式答案：{sum(r['applicable'] for r in missing)} 例。无答案案例：",
              "", "| 案例编号 | 案例目录 | 状态 | 过程适用 | 原因 |", "|---|---|---|---|---|"]
    for r in missing:
        lines.append(f"| {md_cell(r['handle'])} | {md_cell(r['case'])} | {md_cell(r['status'])} | {'是' if r['applicable'] else '否'} | {md_cell(r.get('error', '未知'))} |")
    if not missing:
        lines.append("| 无 | — | — | — | — |")
    if excluded:
        lines += ["", "未结束或未派发案例不计入指标：", "", "| 案例编号或目录 | 状态 |", "|---|---|"]
        lines += [f"| {md_cell(h)} | {md_cell(s)} |" for h, s in excluded]
    lines += ["", "## PR 的两种口径", "", "| 系统 | 过程案例 | 至少一条传播边 | 允许零跳 |", "|---|---:|---:|---:|"]
    for name, group in groups:
        pg = [r for r in group if r["applicable"]]
        values = [f"{pct(avg(pg, k))}%（{sum(int(r['metrics'][k]) for r in pg)} 例）" if pg else "—" for k in ("PR_positive", "PR_zero")]
        lines.append(f"| {md_cell(name)} | {len(pg)} | {values[0]} | {values[1]} |")
    lines += ["", "PR 使用命中的根因服务作为锚点，不要求故障类型正确；允许零跳表示根因服务本身为真实告警节点也可达。论文未明确限定零跳，本报告两种口径均展示；PR 并不要求路径逐边匹配真实图。", "",
              "## SQL Exec 重放", "", "| 系统 | 过程案例：无答案计 0 | 仅有 SQL 证据的过程案例 | 全部已结束：无答案计 0 | 仅有 SQL 证据的已结束案例 |", "|---|---:|---:|---:|---:|"]
    for name, group in groups:
        pg = [r for r in group if r["applicable"]]
        pg_sql = [r for r in pg if r["valid"] and r["sql_total"]]
        g_sql = [r for r in group if r["valid"] and r["sql_total"]]
        def cell(rr): return f"{pct(avg(rr, 'SQLExec'))}%（{len(rr)} 例）" if rr else "—"
        lines.append(f"| {md_cell(name)} | {cell(pg)} | {cell(pg_sql)} | {cell(group)} | {cell(g_sql)} |")
    for name, group in (("过程适用", process), ("全部已结束", rows)):
        c = sum((Counter(r["sql_counts"]) for r in group), Counter())
        lines += ["", f"{name}：OK {c['OK']}、EMPTY {c['EMPTY']}、SQL_ERROR {c['SQL_ERROR']}，共 {sum(c.values())} 次证据引用；按案例去重 SQL {sum(r['sql_unique'] for r in group)} 条。"]
    zero_ev = sum(r["valid"] and not r["sql_total"] for r in rows)
    lines += ["", f"有正式答案但无 SQL 证据：{zero_ev} 例。先逐案例计算非空执行成功比例，再取案例平均；缺失证据按 0 是本地约定。SQL 重放不判断结果是否支持结论。", "",
              "## 标签、网络故障与计分规则", ""]
    roles = sum((Counter(r["roles"]) for r in rows), Counter())
    networks = [n for r in rows for n in r["network"]]
    nc = Counter(n["type"] for n in networks)
    absent = sum(n["source"] == "explicit_network_endpoints_unavailable" for n in networks)
    lines += [f"- 故障角色记录：required {roles['required']}、optional {roles['optional']}、not_effective {roles['not_effective']}；`also_accept` {sum(r['also_accept'] for r in rows)} 条。required 必须识别；正确匹配 optional 不作根因误报；not_effective 不属于正确根因；also_accept 中的服务可接受。",
              f"- 含网络故障案例：{sum(bool(r['network']) for r in rows)}；网络故障记录：{len(networks)}；未能明确提取双端点：{absent}。类型：" + ("、".join(f"{k} {v}" for k, v in sorted(nc.items())) or "无") + "。",
              "- 网络规则两个明确端点可作为根因服务；故障类型仍需按论文 C.3 可观测类型匹配。未能明确提取端点的故障只使用标签原服务及 also_accept，不猜测容器端点。",
              "- 服务名归一化；预测节点为过滤 loadgen 边后的端点与预测根因服务，真实节点为组件图投影与真实边端点；比较有向边并去除 loadgen 边。",
              "- 数据集 process_applicable=false 的案例只评 outcome。SQL Exec 列为过程指标，主表相应使用过程适用案例；全案例 SQL 单列作为补充。",
              "- 同一真实网络故障对应一个匹配；同时输出两个端点时，一对一匹配可能将额外预测计为误报。是否折叠重复端点、以及 optional 根因是否额外豁免图节点，论文和数据集未明确，本报告不额外放宽。",
              "- 结果是逐案例计算后平均；无正式答案不使用未通过最终校验的中间候选。无结果或中断案例与已结束失败案例分开。", ""]
    return "\n".join(lines)


def evaluate(run, dataset_root=None):
    run = Path(run).resolve()
    meta_path, summary_path = run / "run_metadata.json", run / "summary.json"
    before = {str(p): file_hash(p) for p in (meta_path, summary_path)}
    meta, summary = load(meta_path), load(summary_path)
    if meta.get("pipeline") != "hierarchical_v1" or summary.get("status") not in TERMINAL_BATCH:
        raise ValueError("仅评测已停止或已结束的 hierarchical_v1 批次，运行中的批次请先停止。")
    records = summary["cases"]
    by_case = {r["case"]: r for r in records}
    planned = meta["planned_cases"]
    if (not isinstance(planned, list) or not planned or len(planned) != len(set(planned))
        or any(not isinstance(c, str) or not c or Path(c).name != c or c in {".", ".."} for c in planned)
        or len(by_case) != len(records) or not set(by_case) <= set(planned)):
        raise ValueError("计划案例和批次记录不一致，无法安全评测。")
    if any(r.get("status") == "running" for r in records):
        raise ValueError("批次仍有 running 案例，请先停止运行。")
    answer_format = meta.get("answer_format", LEGACY_FORMAT)
    if answer_format not in (LEGACY_FORMAT, LOCAL_FORMAT):
        raise ValueError(f"未知答案格式：{answer_format}")
    dataset_root = Path(dataset_root or meta["dataset_root"]).resolve()
    case_dir = dataset_root / "cases"
    if not filesystem_path(case_dir).is_dir():
        raise ValueError(f"数据集 cases 目录不存在：{case_dir}")
    runtime_path = Path(__file__).resolve().parent / "configs" / "runtime.yaml"
    runtime = yaml.safe_load(filesystem_path(runtime_path).read_text(encoding="utf-8"))
    rows, excluded = [], []
    selected = [c for c in planned if c in by_case and by_case[c].get("status") in FINISHED_CASE]
    for c in planned:
        r = by_case.get(c)
        if not r or r.get("status") not in FINISHED_CASE:
            excluded.append(((r or {}).get("case_handle", c), (r or {}).get("status", "not_started")))
    for index, case in enumerate(selected, 1):
        output = run / case
        for name in ("run_manifest.json", "process.json", "agent_answer.json"):
            p = output / name
            before[str(p)] = file_hash(p)
        try:
            rows.append(grade_case(case, output, case_dir / case, by_case[case], runtime, answer_format))
        except (OSError, ValueError, KeyError, TypeError) as exc:
            raise ValueError(f"读取案例标签或计算指标失败 {case}：{exc}") from exc
        if index % 25 == 0 or index == len(selected):
            print(f"评测进度：{index}/{len(selected)}", flush=True)
    if not rows:
        raise ValueError("没有已结束案例，未生成报告。")
    changed = [p for p, digest in before.items() if file_hash(p) != digest]
    if changed:
        raise RuntimeError(f"评测期间输入结果发生变化，未生成报告：{changed[0]}")
    report = render_report(run, meta, summary, dataset_root, rows, excluded)
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
    path = run / f"评测结果_{stamp}_脚本生成.md"
    with filesystem_path(path).open("x", encoding="utf-8", newline="\n") as f:
        f.write(report)
    return path


def main():
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("run_directory", nargs="?", type=Path, help="结果批次目录（位置参数）")
    parser.add_argument("--run-dir", type=Path, help="结果批次目录")
    parser.add_argument("--dataset-root", type=Path, help="可选：覆盖批次元数据中的数据集根目录")
    args = parser.parse_args()
    if args.run_dir and args.run_directory:
        parser.error("请只使用 --run-dir 或位置参数指定一个结果目录。")
    path = evaluate(args.run_dir or args.run_directory or latest_finished(RESULTS), args.dataset_root)
    print(f"评测报告已生成：{path}")


if __name__ == "__main__":
    main()
