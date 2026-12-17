"""独立验证：检查指定版本的根因、每条边与连续前段。"""

import copy
import math
from runtime import state
from runtime.state import refs_in
from .loop import Invalid, reason, require, object_list, abnormal_refs


def verdict(case, obj, session):
    require(isinstance(obj, dict), "每项审核判断必须是对象")
    value = obj.get("verdict")
    require(isinstance(value, str) and value in {"support", "contradict", "unknown"},
            "verdict 只能是 support/contradict/unknown")
    return {
        "verdict": value,
        "reason": reason(obj),
        "evidence_refs": case.rt.refs(obj.get("evidence_refs"), session.seen, empty=value == "unknown"),
    }


def _reusable_prefix_map(c):
    """C3: Unchanged prefix edges that already received forward L2 support in reviewed_checkpoint."""
    checkpoint = c.get("reviewed_checkpoint")
    if not isinstance(checkpoint, dict):
        return {}
    old_chain = checkpoint.get("chain") or {}
    old_review = checkpoint.get("review") or {}
    if old_review.get("status") != "reviewed" or old_chain.get("revision") != old_review.get("revision"):
        return {}
    old_edges = old_chain.get("edges") or []
    old_verdicts = old_review.get("edge_verdicts") or []
    cur_edges = c.get("edges") or []
    reusable = {}
    for i, cur in enumerate(cur_edges):
        if i >= len(old_edges) or i >= len(old_verdicts):
            break
        old_e = old_edges[i]
        old_v = old_verdicts[i]
        if (
            old_e.get("from") != cur.get("from")
            or old_e.get("to") != cur.get("to")
            or list(old_e.get("evidence_refs") or []) != list(cur.get("evidence_refs") or [])
        ):
            break
        if old_v.get("verdict") == "support" and not old_v.get("direction_mismatch"):
            reusable[i] = {
                "review_id": old_review.get("review_id"),
                "revision": old_review.get("revision"),
                "verdict_record": copy.deepcopy(old_v),
            }
        else:
            break
    return reusable


def _tables_from_query(record):
    """Infer queried telemetry table names purely from recorded tool name/args/details."""
    tool = record.get("tool")
    args = record.get("args") or {}
    result = record.get("result") or {}
    details = result.get("details") or {}
    found = set()
    if tool == "query_telemetry":
        for t in details.get("tables") or ():
            if isinstance(t, str):
                found.add(t)
    elif tool == "inspect_telemetry" and args.get("action") == "rows":
        tbl = args.get("table")
        if isinstance(tbl, str):
            found.add(tbl)
    elif tool == "analyze_metrics":
        src = args.get("source", "metrics")
        srcs = ("metrics", "metrics_sum", "metrics_histogram") if src == "all" else (src,)
        w = args.get("window", "both") if args.get("operation") == "series" else "both"
        wins = ("normal", "abnormal") if w == "both" else (w,)
        for s_name in srcs:
            for w_name in wins:
                found.add(f"{w_name}_{s_name}")
    elif tool == "analyze_traces":
        w = "both" if args.get("operation") == "operations_compare" else args.get("window", "abnormal")
        wins = ("normal", "abnormal") if w == "both" else (w,)
        for w_name in wins:
            found.add(f"{w_name}_traces")
    elif tool == "analyze_logs":
        w = "both" if args.get("operation", "compare") == "compare" else args.get("window", "abnormal")
        wins = ("normal", "abnormal") if w == "both" else (w,)
        for w_name in wins:
            found.add(f"{w_name}_logs")
    elif tool == "query_graph":
        w = args.get("window", "abnormal")
        wins = ("normal", "abnormal") if w == "both" else (w,)
        for w_name in wins:
            found.add(f"{w_name}_traces")
    return found


def origin_modality_coverage(case, cid):
    """C2: Generic, fault-kind-agnostic table coverage summary from session query histories."""
    catalog = getattr(getattr(case, "rt", None), "catalog", None)
    raw_tables = catalog.get("tables", {}) if isinstance(catalog, dict) else {}
    nonempty = sorted(
        tbl for tbl, info in raw_tables.items()
        if isinstance(info, dict) and (info.get("row_count") or 0) > 0
    )
    queried = set()
    sessions = [
        getattr(case, "walkers", {}).get(cid),
        getattr(case, "reviewers", {}).get(cid),
        getattr(case, "seed_agent", None),
    ]
    for sess in sessions:
        qh = getattr(sess, "query_history", None)
        queries = getattr(qh, "queries", None)
        if not isinstance(queries, dict):
            continue
        for rec in queries.values():
            if not isinstance(rec, dict):
                continue
            status = (rec.get("result") or {}).get("status")
            if status in {"ok", "no_observations"}:
                queried.update(_tables_from_query(rec))
    nonempty_set = set(nonempty)
    queried_nonempty = sorted(queried & nonempty_set)
    unqueried_nonempty = sorted(nonempty_set - queried)
    return {
        "nonempty_tables": nonempty,
        "queried_tables": queried_nonempty,
        "unqueried_nonempty_tables": unqueried_nonempty,
    }


def audit(case, c, request):
    """审核输入是本版本快照和 L1 提出的具体疑问；结果只发回此链的 L1。"""
    cid, rev = c["chain_id"], c["revision"]
    s = case.reviewers[cid]
    # A revised snapshot gets a fresh inspection, with earlier records still saved.
    s.history = []
    s.accepted()
    s.seen.update(refs_in(state.view(c)))
    s.seen.update(request["evidence_refs"])
    previous = request.get("previous_review_context")
    previous_refs = refs_in(previous) | set((previous or {}).get("new_evidence_refs_since_last_review", []))
    reusable_prefix = _reusable_prefix_map(c)
    for info in reusable_prefix.values():
        previous_refs.update(info["verdict_record"].get("evidence_refs") or [])
    s.seen.update(previous_refs)
    facts = case.rt.preview(request["evidence_refs"] + sorted(refs_in(state.view(c))) + sorted(previous_refs))
    reusable_summary = [
        {
            "edge_id": f"E{i + 1:02d}",
            "from": c["edges"][i]["from"],
            "to": c["edges"][i]["to"],
            "previous_review_id": info["review_id"],
        }
        for i, info in sorted(reusable_prefix.items())
    ]
    while True:
        a = s.step(
            {
                "mode": "audit",
                "chain": state.view(c),
                "edge_catalog": [{"edge_id": f"E{i + 1:02d}", **edge}
                                 for i, edge in enumerate(c["edges"])],
                "reusable_prefix_edges": reusable_summary,
                "origin_modality_coverage": origin_modality_coverage(case, cid),
                "symptoms": case.symptom_snapshot(s.seen),
                "review_request": {k: v for k, v in request.items() if k != "previous_review_context"},
                "previous_review_context": previous,
                "evidence_samples": facts,
            },
            ["audit"],
            slot="audit",
        )
        try:
            cache = {}
            result = {
                "chain_id": cid,
                "revision": rev,
                "review_id": f"{cid}-R{len(c['reviews'])+1:02d}",
                "status": "reviewed",
                "l2_id": s.id,
                "reason": reason(a),
            }
            rows = object_list(a, "edge_verdicts")
            require(len(rows) == len(c["edges"]), "审核必须逐项覆盖本版本全部有向边")
            checked = []
            for i, (edge, row) in enumerate(zip(c["edges"], rows)):
                require(row.get("edge_id") == f"E{i + 1:02d}", "审核须按 edge_catalog 的 edge_id 顺序覆盖")
                wants_reuse = (row.get("reuse_previous_support") is True) or bool(row.get("reuse_review_id"))
                if wants_reuse:
                    require(
                        i in reusable_prefix,
                        f"{row['edge_id']} 不是上次有效审核中未变更且正向 support 的连续前缀边，不能复用，须完整审核",
                    )
                    prior = reusable_prefix[i]
                    if row.get("reuse_review_id"):
                        require(
                            row["reuse_review_id"] == prior["review_id"],
                            f"reuse_review_id 必须等于上次有效审核编号 {prior['review_id']}",
                        )
                    old_v = prior["verdict_record"]
                    old_refs = case.rt.refs(list(old_v.get("evidence_refs") or []), s.seen)
                    require(
                        abnormal_refs(case, old_refs, cache=cache),
                        "复用的前缀边支持证据必须包含异常窗口证据",
                    )
                    custom_reason = row.get("reason")
                    merged_reason = (
                        custom_reason.strip()
                        if isinstance(custom_reason, str) and custom_reason.strip()
                        else old_v.get("reason", f"复用 {prior['review_id']} 已支持的未变更前缀边")
                    )
                    checked.append({
                        "from": edge["from"],
                        "to": edge["to"],
                        "verdict": "support",
                        "reason": merged_reason,
                        "evidence_refs": old_refs,
                        "edge_id": row["edge_id"],
                        "assessed_direction": [edge["from"], edge["to"]],
                        "assessed_verdict": "support",
                        "direction_mismatch": False,
                        "mechanism": str(old_v.get("mechanism") or "unchanged_supported_prefix").strip(),
                        "scope": str(old_v.get("scope") or "unknown").strip(),
                        "reused_from_review_id": prior["review_id"],
                    })
                    continue

                claim = verdict(case, row, s)
                direction = row.get("assessed_direction")
                pair = [edge["from"], edge["to"]]
                require(direction == pair or direction == pair[::-1]
                        or (direction is None and claim["verdict"] == "unknown"),
                        "assessed_direction 须为实际判断的 [影响源,受影响端]；unknown 可为 null")
                mechanism = row.get("mechanism", "")
                require(isinstance(mechanism, str) and
                        (bool(mechanism.strip()) or claim["verdict"] == "unknown"), "明确判断需要简短传播机制")
                scope = row.get("scope", "unknown")
                require(isinstance(scope, str) and bool(scope.strip()), "scope 须说明操作/请求范围，未知写 unknown")
                if claim["verdict"] == "support":
                    require(
                        abnormal_refs(case, claim["evidence_refs"], cache=cache), "仅正常窗口证据不能支持本次的异常传播"
                    )
                assessed_verdict = claim["verdict"]
                mismatch = direction is not None and direction != pair
                if mismatch:
                    # A claim about the reverse direction is not support (nor automatically
                    # contradiction) for this chain edge. Never rewrite the chain here.
                    claim["verdict"] = "unknown"
                checked.append({"from": edge["from"], "to": edge["to"], **claim,
                                "edge_id": row["edge_id"], "assessed_direction": direction,
                                "assessed_verdict": assessed_verdict, "direction_mismatch": mismatch,
                                "mechanism": mechanism.strip(), "scope": scope.strip()})
            result["edge_verdicts"] = checked
            component = a.get("component_verdict")
            require(isinstance(component, dict) and component.get("service") == c["nodes"][0],
                    "component_verdict.service 必须是本链起点")
            component_v = verdict(case, component, s)
            if component_v["verdict"] == "support":
                require(abnormal_refs(case, component_v["evidence_refs"], cache=cache),
                        "支持故障来源组件需引用异常窗口证据")
            result["component_verdict"] = {"service": c["nodes"][0], **component_v}
            fault = a.get("fault_kind_verdict")
            kind = (c.get("root") or {}).get("fault_kind")
            require(isinstance(fault, dict) and "fault_kind" in fault and fault["fault_kind"] == kind,
                    "fault_kind_verdict.fault_kind 必须与本次根因类型一致；未提出时为 null")
            fault_v = verdict(case, fault, s)
            require(kind is not None or fault_v["verdict"] == "unknown",
                    "未提交具体故障类型时只能审核为 unknown")
            if fault_v["verdict"] == "support":
                require(abnormal_refs(case, fault_v["evidence_refs"], cache=cache),
                        "支持故障类型需引用异常窗口证据")
            result["fault_kind_verdict"] = {"fault_kind": kind, **fault_v}
            prefix = c["nodes"][:1]
            for edge in checked:
                if edge["verdict"] != "support":
                    break
                prefix.append(edge["to"])
            score = a.get("score")
            require(
                type(score) in (int, float) and math.isfinite(score) and 0 <= score <= 1,
                "score 必须是 0 至 1 之间的有限数值",
            )
            require(
                isinstance(a.get("doubts"), list) and all(isinstance(d, str) for d in a["doubts"]),
                "doubts 必须是文字列表",
            )
            require(a.get("recommendation") in {"keep", "query", "backtrack", "new_seed"}, "未知审核建议")
            result.update(
                supported_prefix=prefix,
                score=score,
                doubts=a["doubts"],
                recommendation=a["recommendation"],
            )
            break
        except Invalid as exc:
            s.reject(exc)
    s.accepted()
    case.rt.budget.release(cid, "audit")
    case.walkers[cid].seen.update(s.seen)
    result["available_refs_at_review"] = sorted(case.walkers[cid].seen)
    c["last_review"] = result
    c["reviews"].append(result)
    c["reviewed_checkpoint"] = {"chain": state.view(c), "review": copy.deepcopy(result)}
    # B1: Queue unverified reverse-edge hint into the family's BranchFrontier on direction_mismatch.
    seed_id = (c.get("seed") or {}).get("seed_id")
    frontiers = getattr(case, "branch_frontiers", None)
    frontier = frontiers.get(seed_id) if isinstance(frontiers, dict) and seed_id else None
    if frontier is not None and hasattr(frontier, "suggest_reverse"):
        for edge in checked:
            if edge.get("direction_mismatch") and edge.get("assessed_direction") == [edge["to"], edge["from"]]:
                frontier.suggest_reverse(
                    edge["to"],
                    edge["from"],
                    result["review_id"],
                    edge.get("reason", ""),
                    source_chain=cid,
                    source_revision=rev,
                    evidence_refs=edge.get("evidence_refs", []),
                )
    case.rt.records.save(f"l1/{cid}/reviewed_checkpoint.json", c["reviewed_checkpoint"])
    case.rt.records.save(f"l2/{cid}/{result['review_id']}.json", result)
    case.rt.records.event(c["l1_id"], "review_received", {"chain_id": cid, "revision": rev, "review": result})
