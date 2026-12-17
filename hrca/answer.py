"""回放每条判断所引用的查询，生成带证据的根因和传播关系。"""

from enum import Enum
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


class FaultKind(str, Enum):
    pod_failure = "pod_failure"
    pod_unavailable = "pod_unavailable"
    network_delay = "network_delay"
    network_loss = "network_loss"
    network_partition = "network_partition"
    network_corrupt = "network_corrupt"
    network_duplicate = "network_duplicate"
    network_bandwidth_limit = "network_bandwidth_limit"
    http_aborted = "http_aborted"
    http_slow = "http_slow"
    http_payload_modified = "http_payload_modified"
    http_response_status_modified = "http_response_status_modified"
    cpu_stress = "cpu_stress"
    jvm_thread_cpu_stress = "jvm_thread_cpu_stress"
    mem_stress = "mem_stress"
    jvm_heap_stress = "jvm_heap_stress"
    jvm_gc_pressure = "jvm_gc_pressure"
    jvm_method_exception = "jvm_method_exception"
    jvm_jdbc_exception = "jvm_jdbc_exception"
    jvm_method_latency = "jvm_method_latency"
    jvm_jdbc_latency = "jvm_jdbc_latency"
    jvm_method_mutated = "jvm_method_mutated"
    dns_resolution_failed = "dns_resolution_failed"
    dns_resolution_wrong = "dns_resolution_wrong"
    clock_skew = "clock_skew"


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Evidence(StrictModel):
    kind: Literal["metric", "trace", "log"]
    sql: str = Field(min_length=1)


class RootCause(StrictModel):
    service: str = Field(min_length=1)
    fault_kind: FaultKind
    evidence: list[Evidence] = Field(min_length=1)


class Propagation(StrictModel):
    from_service: str = Field(alias="from", min_length=1)
    to: str = Field(min_length=1)
    evidence: list[Evidence] = Field(min_length=1)


class Diagnosis(StrictModel):
    root_causes: list[RootCause]
    propagation: list[Propagation]


FAULT_KINDS = tuple(item.value for item in FaultKind)


class EvidenceSelectionError(ValueError):
    """证据已回放，但当前条目需要改选证据或调整判断。"""

    def __init__(self, path, evidence_refs, reason):
        self.path = path
        super().__init__(f"{reason}。当前引用：{', '.join(evidence_refs)}。请改选证据或调整该项判断")


def _items_by_key(items, keys):
    indexed = {tuple(item[k] for k in keys): item for item in items}
    if len(indexed) != len(items):
        raise ValueError(f"同一答案重复列出相同的 {keys}")
    return indexed


def export_selected_answer(selection: dict, telemetry) -> dict:
    """只接受在本案例中实际查询过、且复核时仍返回数据的证据。"""
    if not selection.get("root_causes"):
        raise EvidenceSelectionError("root_causes", [], "最终综合必须提供至少一个有依据的根因")
    services = telemetry.service_names()
    replayed = {}
    answer = {"root_causes": [], "propagation": []}
    for group, keys in (("root_causes", ("service", "fault_kind")), ("propagation", ("from", "to"))):
        locked = _items_by_key(selection[group], keys)
        for index, (key, item) in enumerate(locked.items()):
            names = key[:1] if group == "root_causes" else key
            if any(name not in services for name in names):
                raise ValueError(f"正式结果出现未在遥测中观察到的服务：{names}")
            evidence = []
            # 每个判断内按仲裁证据编号去重；同一证据用于不同判断时分别保留。
            refs = list(dict.fromkeys(item["evidence_refs"]))
            for ref in refs:
                if ref not in replayed:
                    try:
                        replayed[ref] = telemetry.verify(ref)
                    except ValueError as exc:
                        raise ValueError(f"证据 {ref} 无法复核：{exc}") from exc
                proof = replayed[ref]
                if proof["rows"]:
                    evidence.append({"kind": proof["kind"], "sql": proof["sql"]})
            if not evidence:
                raise EvidenceSelectionError(f"{group}[{index}].evidence_refs", refs,
                                             f"{key} 引用的查询回放均未返回数据")
            if group == "propagation" and not any(e["kind"] in ("trace", "metric") for e in evidence):
                raise EvidenceSelectionError(f"{group}[{index}].evidence_refs", refs,
                                             f"传播边 {key} 回放后缺少返回数据的指标或调用证据")
            answer[group].append({**dict(zip(keys, key)), "evidence": evidence})
    return Diagnosis.model_validate(answer).model_dump(mode="json", by_alias=True)
