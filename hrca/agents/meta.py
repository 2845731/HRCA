"""综合各条链的审核意见，安排补查或将结论交给 Synthesis。"""

import copy
import math

from hrca import state
from hrca.state import refs_in
from .loop import Invalid, require


def submitted_view(c):
    """仅显式提交旧版时选择该快照；调查中的当前版本始终不被覆盖。"""
    checkpoint = c.get("submitted_checkpoint") if c["status"] == "submitted" else None
    if not checkpoint:
        return c
    return {**c, **checkpoint["chain"], "status": "submitted", "last_review": checkpoint["review"]}


def meta_chains(case):
    return [
        {
            **state.view(submitted_view(c)),
            "reason": c["reason"],
            "last_review": submitted_view(c)["last_review"],
            "last_decision": c["decisions"][-1] if c["decisions"] else None,
            **({"unreviewed_proposals": c["unreviewed_proposals"]} if c.get("unreviewed_proposals") else {}),
            **({"unreviewed_revision": c["revision"]} if c.get("submitted_checkpoint") and c["status"] == "submitted" else {}),
        }
        for c in case.ordered()
    ]


def investigation_questions(case):
    """索引已有调查线索；问题本身不代表冲突未解决或故障已经成立。"""
    questions = []
    for original in case.ordered():
        c = submitted_view(original)
        cid, revision = c["chain_id"], c["revision"]
        root = c.get("root") or {}
        diagnosis = c.get("fault_diagnosis") or {}
        candidates = diagnosis.get("candidates") or []
        if len(candidates) > 1 or (root and root.get("fault_kind") is None):
            questions.append({
                "type": "fault_diagnosis",
                "chain_id": cid, "revision": revision,
                "service": root.get("service") or (c.get("nodes") or [None])[0],
                "candidates": copy.deepcopy(candidates),
                "missing_evidence": diagnosis.get("missing_evidence"),
                "next_check": diagnosis.get("next_check"),
                "source": "当前链版本的 fault_diagnosis；候选及缺口需结合后续证据核对",
            })
        # 优先寻找与当前主张不同的最近有效审核；确保版本与审核严格对应。
        for review in reversed(original.get("reviews", [])):
            if (review.get("status") != "reviewed" or type(review.get("revision")) is not int
                    or review["revision"] >= revision):
                continue
            try:
                old = _version(case, cid, review.get("revision"))
            except (Invalid, OSError, ValueError):
                continue
            old_root = old.get("root") or {}
            if (old_root.get("service") == root.get("service") and root.get("service")
                    and old_root.get("fault_kind") != root.get("fault_kind")):
                questions.append({
                    "type": "changed_fault_kind", "chain_id": cid, "revision": revision,
                    "service": root["service"], "current_root": copy.deepcopy(c.get("root")),
                    "current_review": copy.deepcopy(c.get("last_review")),
                    "previous_revision": review["revision"], "previous_root": copy.deepcopy(old.get("root")),
                    "previous_review_id": review.get("review_id"),
                    "previous_fault_kind_verdict": copy.deepcopy(review.get("fault_kind_verdict")),
                    "source": "历史版本与其审核；变化不自动表示存在未解决冲突",
                })
                break
    for request in case.requests:
        response = request.get("response") or {}
        if response.get("status") in {"pending", "failed", "technical_failure", "budget_exhausted", "not_dispatched"}:
            questions.append({
                "type": "supplement_request", "request_id": request.get("request_id"),
                "chain_id": request.get("chain_id"), "suggested_service": request.get("suggested_service"),
                "reason": request.get("reason"), "evidence_refs": request.get("evidence_refs", []),
                "response": copy.deepcopy(response),
                "source": "已有补种请求及其实际返回",
            })
    return questions


def _version(case, chain_id, revision):
    """核对结案引用来自本案例实际保存的链版本。"""
    require(isinstance(chain_id, str) and chain_id in case.chains, "结案引用了不存在的链")
    require(type(revision) is int and revision >= 0, "链版本必须是非负整数")
    snapshot = case.rt.records.version(chain_id, revision)
    require(snapshot is not None, "结案引用的链版本不存在")
    return snapshot


def _explains_symptom(case, chain, symptom):
    """Validate structural coverage; a different interface cannot borrow root-only support."""
    target = chain.get("target_symptom") or {}
    service = symptom["service"]
    same_observation = (target.get("service") == service
                        and bool(set(target.get("evidence_refs", [])) & set(symptom["evidence_refs"])))
    for key in ("operation", "anomaly_kind", "scope"):
        if symptom.get(key) and target.get(key) != symptom[key]:
            same_observation = False
    for review in case.chains[chain["chain_id"]].get("reviews", []):
        if review.get("revision") != chain["revision"] or review.get("status") != "reviewed":
            continue
        component = review.get("component_verdict") or {}
        if component.get("verdict") != "support":
            continue
        if service == chain["nodes"][0]:
            if set(component.get("evidence_refs", [])) & set(symptom["evidence_refs"]):
                return "root_local"
        elif same_observation and service in chain["nodes"]:
            pos = chain["nodes"].index(service)
            supported = {(e["from"], e["to"]) for e in review.get("edge_verdicts", [])
                         if e.get("verdict") == "support" and not e.get("direction_mismatch")}
            if all((e["from"], e["to"]) in supported for e in chain["edges"][:pos]) and pos <= len(chain["edges"]):
                return "reviewed_path"
    return None


def check_conclusion(case, action, priority_gaps=None, coverage=None, symptom_page=None, displayed_tasks=None):
    require(isinstance(action, dict) and action.get("action") == "conclude", "需要 conclude 决定")
    require(isinstance(action.get("termination_reason"), str) and action["termination_reason"].strip(),
            "需要说明结束调查的原因")
    for key in ("branch_assessments", "open_issues"):
        require(isinstance(action.get(key), list) and all(isinstance(x, dict) for x in action[key]),
                f"{key} 必须是对象列表")
    for item in action["branch_assessments"]:
        _version(case, item.get("chain_id"), item.get("revision"))
        require(isinstance(item.get("assessment"), str) and item["assessment"].strip(), "分支评估需要说明")
    scores, validation_issues = [], []
    optional_scores = action.get("confidence_scores", [])
    if not isinstance(optional_scores, list):
        validation_issues.append({"field": "confidence_scores", "error": "已忽略非列表辅助评分"})
        optional_scores = []
    for i, item in enumerate(optional_scores):
        try:
            require(isinstance(item, dict), "评分须为对象")
            chain = _version(case, item.get("chain_id"), item.get("revision"))
            root = chain.get("root")
            valid = {f"edge:{e['from']}|{e['to']}" for e in chain.get("edges", [])}
            if root and root.get("fault_kind") is not None:
                valid.add(f"root:{root['service']}|{root['fault_kind']}")
            require(isinstance(item.get("conclusion_ref"), str) and item["conclusion_ref"] in valid,
                    "辅助评分引用不属于该版本")
            value = item.get("conclusion_confidence")
            require(type(value) in (float, int) and math.isfinite(value) and 0 <= value <= 1,
                    "置信度须为 0 至 1 的有限数")
            require(isinstance(item.get("reason"), str) and item["reason"].strip(), "评分缺少理由")
            scores.append(copy.deepcopy(item))
        except Invalid as exc:
            validation_issues.append({"field": f"confidence_scores[{i}]", "error": str(exc)})
    for item in action["open_issues"]:
        require(all(isinstance(item.get(k), str) and item[k].strip() for k in ("issue", "reason")),
                "未解决问题需要具体问题和原因")
    # 兼容旧版 Meta 输出；模型遗漏的条目按未处理留痕，不能解释成已核查。
    priority_gaps = priority_gaps or []
    assessments = action.get("propagation_gap_assessments", [])
    require(isinstance(assessments, list) and all(isinstance(x, dict) for x in assessments),
            "propagation_gap_assessments 必须是对象列表")
    expected = {(g["seed_id"], g["task_id"]) for g in priority_gaps}
    expected.update(displayed_tasks or {})
    provided = set()
    for item in assessments:
        require(isinstance(item.get("seed_id"), str) and isinstance(item.get("task_id"), str),
                "传播缺口须填写真实 seed_id 和 task_id")
        key = (item.get("seed_id"), item.get("task_id"))
        require(key in expected and key not in provided,
                f"传播缺口编号须来自本轮已展示任务且不可重复；合法编号：{sorted(expected)}")
        if displayed_tasks and key in displayed_tasks:
            task_source = displayed_tasks[key]
            _version(case, task_source[0], task_source[1])
        require(item.get("disposition") in {"already_checked", "contradicted", "insufficient_evidence",
                                             "budget_limited", "deferred"},
                "传播缺口处置须为 already_checked、contradicted、insufficient_evidence、budget_limited 或 deferred")
        require(isinstance(item.get("reason"), str) and item["reason"].strip(), "传播缺口需要具体处置理由")
        provided.add(key)
    assessments = copy.deepcopy(assessments)
    for gap in priority_gaps:
        if (gap["seed_id"], gap["task_id"]) not in provided:
            assessments.append({"seed_id": gap["seed_id"], "task_id": gap["task_id"],
                                "disposition": "deferred",
                                "reason": "结案记录未逐项给出处置；该缺口仍待核查。"})
    symptom_page = symptom_page or {"items": [], "total": 0, "truncated": False}
    symptom_items = action.get("symptom_assessments", [])
    require(isinstance(symptom_items, list) and all(isinstance(x, dict) for x in symptom_items),
            "symptom_assessments 必须是对象列表")
    expected_symptoms = {item["symptom_index"] for item in symptom_page["items"]}
    all_symptoms = getattr(case, "symptoms", [])
    assessed = set()
    for item in symptom_items:
        index = item.get("symptom_index")
        require(type(index) is int and 0 <= index < len(all_symptoms) and index not in assessed,
                "symptom_index 必须来自整案症状列表且不可重复")
        require(item.get("status") in {"explained", "unresolved", "contradicted", "deferred"},
                "症状状态须为 explained、unresolved、contradicted 或 deferred")
        require(isinstance(item.get("reason"), str) and item["reason"].strip(), "症状评估需要具体理由")
        if item["status"] == "explained":
            chain = _version(case, item.get("chain_id"), item.get("revision"))
            explanation = _explains_symptom(case, chain, all_symptoms[index])
            if explanation is None:
                item = dict(item, status="unresolved", reason=item["reason"] +
                            "；程序未确认同一观测范围的根因支持或连续支持路径，保留未决。")
                validation_issues.append({"field": f"symptom_assessments[{index}]",
                                          "error": "解释范围或审核支持不足"})
            else:
                item = dict(item, explanation_kind=explanation)
            # Change the saved assessment, without rewriting the model's original event.
            symptom_items = [item if x.get("symptom_index") == index else x for x in symptom_items]
        assessed.add(index)
    symptom_items = copy.deepcopy(symptom_items)
    for item in symptom_page["items"]:
        if item["symptom_index"] not in assessed:
            symptom_items.append({"symptom_index": item["symptom_index"], "status": "unresolved",
                                  "reason": "结案记录未逐项评估该症状；是否已解释仍待核查。"})
    for index in range(len(all_symptoms)):
        if index not in expected_symptoms and index not in assessed:
            symptom_items.append({"symptom_index": index, "status": "unresolved",
                                  "reason": "此症状不在结案时展示页；是否已解释仍待核查。"})
    conclusion = {k: copy.deepcopy(action[k]) for k in
                  ("branch_assessments", "open_issues", "termination_reason")}
    conclusion["confidence_scores"] = scores
    conclusion["validation_issues"] = validation_issues
    conclusion["propagation_gap_assessments"] = assessments
    conclusion["priority_propagation_gaps"] = copy.deepcopy(priority_gaps)
    conclusion["family_coverage"] = copy.deepcopy(coverage or [])
    conclusion["symptom_coverage"] = copy.deepcopy(symptom_page)
    conclusion["symptom_coverage"]["all_items"] = [
        {**copy.deepcopy(symptom), "symptom_index": index}
        for index, symptom in enumerate(all_symptoms)
    ]
    conclusion["symptom_assessments"] = symptom_items
    return conclusion


def family_coverage(case, page_offsets=None):
    """汇总各候选起点已发现的传播待办；未知或受限不等于传播被否定。"""
    result = []
    page_offsets = page_offsets or {}
    limit = max(1, getattr(case.cfg, "branch_frontier_summary_limit", 12))
    for seed_id, ids in case.families.items():
        frontier = case.branch_frontiers.get(seed_id)
        if frontier is None:
            continue
        family = [case.chains[cid] for cid in ids if cid in case.chains]
        # 家族汇总先取全量以保证计数准确，再限制送入模型的条目数。
        view = frontier.family_summary(family, case.symptoms, case.meta.seen, limit=None)
        items = view.get("items", [])
        counts = {}
        for task in items:
            status = task.get("status", "pending")
            counts[status] = counts.get(status, 0) + 1
        verdict_counts = {"support": 0, "contradict": 0, "unknown": 0}
        for task in items:
            verdict = task.get("review_verdict")
            if verdict in verdict_counts:
                verdict_counts[verdict] += 1
        open_items = [task for task in items if task.get("status") in
                      {"pending", "in_progress", "unresolved", "deferred"}]
        compact = []
        offset = page_offsets.get(seed_id, 0)
        # 调查状态变化可能缩短列表；将游标收回到有效页。
        if offset >= len(open_items):
            offset = max(0, ((len(open_items) - 1) // limit) * limit) if open_items else 0
        for task in open_items[offset:offset + limit]:
            compact.append({k: copy.deepcopy(task[k]) for k in
                            ("task_id", "at", "neighbor", "source_chain_id", "source_revision", "source_status",
                             "status", "review_verdict", "reason", "evidence_refs", "symptom_clues", "observations")
                            if k in task})
        decided = [task for task in items if task.get("review_verdict") in {"support", "contradict"}]
        # 展示少量已裁决样例；仅统计 L2 对应版本的结论，并提示样例是否省略。
        decided_samples = [{k: copy.deepcopy(task[k]) for k in
                            ("task_id", "at", "neighbor", "source_chain_id", "source_revision",
                             "status", "review_verdict") if k in task}
                           for task in decided[:min(limit, 3)]]
        result.append({
            "seed_id": seed_id,
            "frontier_revision": view.get("frontier_revision", 0),
            "chains_used": len(ids),
            "chains_limit": case.cfg.chains_per_l1,
            "known_tasks": view.get("total", len(items)),
            "status_counts": counts,
            "review_verdict_counts": verdict_counts,
            "decided_samples": decided_samples,
            "decided_samples_truncated": len(decided_samples) < len(decided),
            "open_tasks": compact,
            "priority_tasks": [copy.deepcopy(task) for task in open_items
                               if task.get("status") in {"pending", "unresolved", "deferred"}
                               and any(clue.get("evidence_refs") for clue in task.get("symptom_clues", []))][:3],
            "open_total": len(open_items),
            "truncated": len(compact) < len(open_items),
            "page_offset": offset,
            "next_offset": offset + limit if offset + limit < len(open_items) else None,
            "query_records": copy.deepcopy(view.get("query_records", []))[:limit],
            "query_total": view.get("query_records_total", len(view.get("query_records", []))),
            "queries_truncated": bool(view.get("query_records_truncated", False))
                                 or len(view.get("query_records", [])) > limit,
            "note": "仅反映已发现的线索；邻接不等于传播，未知或受限不是反证。",
        })
    return result


def symptom_reach_summary(case):
    """C3: Service-agnostic coverage overview across all registered symptoms (zero hardcoded names)."""
    pending_by_service = {}
    frontiers = getattr(case, "branch_frontiers", None) or {}
    families = getattr(case, "families", None) or {}
    meta_seen = getattr(getattr(case, "meta", None), "seen", set())
    for seed_id, frontier in frontiers.items():
        ids = families.get(seed_id, [])
        family = [case.chains[cid] for cid in ids if cid in case.chains]
        view = frontier.family_summary(family, case.symptoms, meta_seen, limit=None)
        for task in view.get("items", []):
            if task.get("status") in {"pending", "unresolved"}:
                svc = task.get("neighbor")
                if svc:
                    pending_by_service[svc] = pending_by_service.get(svc, 0) + 1
    rows = []
    chains = list(case.chains.values())
    for idx, symptom in enumerate(case.symptoms):
        svc = symptom.get("service")
        explainers = [
            c["chain_id"]
            for c in chains
            if _explains_symptom(case, submitted_view(c), symptom) is not None
        ]
        rows.append({
            "symptom_index": idx,
            "service": svc,
            "reached_by_supported_chain": bool(explainers),
            "explained_by_chains": sorted(explainers),
            "pending_frontier_edges_count": pending_by_service.get(svc, 0),
        })
    return rows


def priority_propagation_gaps(coverage, limit=3):
    """仅挑选有已登记症状证据的开放邻居，供 Meta 判断处置；线索不是传播结论。"""
    gaps = []
    for family in coverage:
        for task in family.get("priority_tasks", family.get("open_tasks", [])):
            if task.get("status") not in {"pending", "unresolved", "deferred"}:
                continue
            clues = [clue for clue in task.get("symptom_clues", []) if clue.get("evidence_refs")]
            if not clues:
                continue
            gaps.append({"seed_id": family["seed_id"], **copy.deepcopy(task),
                         "symptom_clues": clues, "chains_used": family["chains_used"],
                         "chains_limit": family["chains_limit"]})
    return gaps[:limit]


def arbitrate(case, *, synthesis_feedback=None, recovery_history=None):
    """全局比较与回溯；结案只交接调查，不选择最终答案。"""
    handoff_reported = False
    page_offsets = {}
    symptom_offset = 0
    # 查看摘要也消耗模型调用。限制每轮仲裁翻页，并避免在相同范围来回翻页。
    page_turns = 0
    page_turn_limit = 4
    visited_family_pages = set()
    visited_symptom_pages = set()
    displayed_tasks = {}
    page_notice = ""
    while True:
        if case.finalize_only and not handoff_reported:
            case.handoff_to_meta()
            handoff_reported = True
        chains = meta_chains(case)
        questions = investigation_questions(case)
        case.meta.seen.update(refs_in(chains) | refs_in(case.symptoms)
                              | refs_in(case.investigation_stops) | refs_in(case.requests) | refs_in(questions)
                              | refs_in(getattr(case, "seed_graph_handoffs", {}))
                              | refs_in(synthesis_feedback or {}))
        coverage = family_coverage(case, page_offsets)
        priority_gaps = priority_propagation_gaps(coverage)
        for family in coverage:
            for task in family["open_tasks"] + [g for g in priority_gaps if g["seed_id"] == family["seed_id"]]:
                displayed_tasks[(family["seed_id"], task["task_id"])] = (
                    task["source_chain_id"], task["source_revision"])
            family.pop("priority_tasks", None)
        symptom_limit = max(1, getattr(case.cfg, "branch_frontier_summary_limit", 12))
        if symptom_offset >= len(case.symptoms):
            symptom_offset = max(0, ((len(case.symptoms) - 1) // symptom_limit) * symptom_limit) if case.symptoms else 0
        symptom_page = {
            "items": [{**copy.deepcopy(case.symptoms[i]), "symptom_index": i}
                      for i in range(symptom_offset, min(len(case.symptoms), symptom_offset + symptom_limit))],
            "total": len(case.symptoms), "page_offset": symptom_offset,
            "next_offset": symptom_offset + symptom_limit if symptom_offset + symptom_limit < len(case.symptoms) else None,
            "truncated": len(case.symptoms) > symptom_limit,
        }
        investigated_targets = {t.get("target_symptom_index") for t in case.followups}
        priority_symptoms = []
        slots = max(0, 3 - len(priority_gaps))
        if slots and case.symptoms:
            for row in reversed(case.symptom_snapshot()):
                if row["symptom_index"] in investigated_targets:
                    continue
                if any(_explains_symptom(case, submitted_view(c), row) for c in case.chains.values()):
                    continue
                priority_symptoms.append(row)
                if len(priority_symptoms) >= slots:
                    break
        visited_family_pages.update((family["seed_id"], family["page_offset"]) for family in coverage)
        visited_symptom_pages.add(symptom_offset)
        for family in coverage:
            family["unvisited_page_offsets"] = [
                off for off in range(0, family["open_total"], symptom_limit)
                if (family["seed_id"], off) not in visited_family_pages
            ]
        symptom_unvisited = [
            off for off in range(0, len(case.symptoms), symptom_limit)
            if off not in visited_symptom_pages
        ]
        symptom_page["unvisited_page_offsets"] = symptom_unvisited
        has_unvisited_family_pages = any(family["unvisited_page_offsets"] for family in coverage)
        has_unvisited_symptom_pages = bool(symptom_unvisited)
        recovery_no = synthesis_feedback.get("meta_return_no") if synthesis_feedback else None
        used_recovery = sum(t.get("recovery_no") == recovery_no for t in case.followups) if recovery_no else 0
        normal_used = sum(not t.get("recovery_no") for t in case.followups)
        left = (case.cfg.synthesis_recovery_followups_per_round - used_recovery
                if recovery_no else case.cfg.meta_followups - normal_used)
        left = max(0, left)
        ctx = {
            "mode": "arbitrate", "chains": chains, "symptoms": symptom_page["items"],
            "seed_rounds": case.rounds, "followups": case.followups,
            "followups_left": 0 if case.finalize_only else left,
            "supplement_requests": case.requests, "investigation_stops": case.investigation_stops,
            "open_investigation_questions": questions,
            "family_coverage": coverage,
            "priority_propagation_gaps": priority_gaps,
            "priority_unexplained_symptoms": priority_symptoms,
            "symptom_coverage": symptom_page,
            "symptom_reach_summary": symptom_reach_summary(case),
            "page_turns_left": max(0, page_turn_limit - page_turns),
            "finalize_only": case.finalize_only,
            "synthesis_feedback": copy.deepcopy(synthesis_feedback),
            "recovery_history": copy.deepcopy(recovery_history or []),
        }
        if page_notice:
            ctx["page_notice"] = page_notice
            page_notice = ""
        actions = ["conclude"]
        if not case.finalize_only and page_turns < page_turn_limit:
            if has_unvisited_family_pages:
                actions.append("view_family_tasks")
            if has_unvisited_symptom_pages:
                actions.append("view_symptoms")
        if not case.finalize_only and left:
            actions.append("followup")
        action = case.meta.step(ctx, actions)
        try:
            if action["action"] == "view_symptoms":
                require(bool(symptom_unvisited), "全部症状页均已展示，无需继续翻页，请直接 conclude 或 followup")
                offset = action.get("offset")
                if type(offset) is int and offset in symptom_unvisited:
                    chosen = offset
                else:
                    if type(offset) is int:
                        aligned = (max(0, offset) // symptom_limit) * symptom_limit
                        chosen = aligned if aligned in symptom_unvisited else min(
                            symptom_unvisited, key=lambda x: (abs(x - offset), x)
                        )
                    else:
                        chosen = symptom_unvisited[0]
                    page_notice = (
                        f"请求的症状页 offset={offset!r} 无效或已展示，已自动跳转到尚未展示的有效页 offset={chosen}。"
                    )
                symptom_offset = chosen
                page_turns += 1
                case.meta.accepted()
                continue
            if action["action"] == "view_family_tasks":
                seed_id = action.get("seed_id")
                family = next((item for item in coverage if item["seed_id"] == seed_id), None)
                available_map = {
                    item["seed_id"]: item["unvisited_page_offsets"]
                    for item in coverage if item["unvisited_page_offsets"]
                }
                require(
                    family is not None,
                    f"请选择 family_coverage 中的真实 seed_id；当前有未展示页的家族与合法 offset：{available_map}",
                )
                unvisited = family["unvisited_page_offsets"]
                require(
                    bool(unvisited),
                    f"{seed_id} 已无未展示页；当前有未展示页的家族与合法 offset：{available_map}；若无需翻页请直接 conclude 或 followup",
                )
                offset = action.get("offset")
                if type(offset) is int and offset in unvisited:
                    chosen = offset
                else:
                    if type(offset) is int:
                        aligned = (max(0, offset) // symptom_limit) * symptom_limit
                        chosen = aligned if aligned in unvisited else min(
                            unvisited, key=lambda x: (abs(x - offset), x)
                        )
                    else:
                        chosen = unvisited[0]
                    page_notice = (
                        f"请求的 {seed_id} offset={offset!r} 无效或已展示，已自动跳转到尚未展示的有效页 offset={chosen}。"
                    )
                page_offsets[seed_id] = chosen
                page_turns += 1
                case.meta.accepted()
                continue
            if action["action"] == "followup":
                if recovery_no:
                    case.followup(action, meta_calls_to_keep=1 + case.cfg.meta_synthesis_reserve,
                                  recovery_no=recovery_no)
                else:
                    case.followup(action, meta_calls_to_keep=1 + case.cfg.meta_synthesis_reserve)
                case.meta.accepted()
                continue
            conclusion = check_conclusion(case, action, priority_gaps, coverage, symptom_page, displayed_tasks)
        except Invalid as exc:
            case.meta.reject(exc)
            continue
        case.meta.accepted()
        case.rt.records.event(case.meta.id, "concluded", conclusion)
        case.meta_conclusion = conclusion
        return conclusion
