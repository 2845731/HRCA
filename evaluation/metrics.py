"""Service and fault matching, root scores and directed reachability."""

from collections import defaultdict, deque
import json
import re


def norm_service(value):
    value = str(value).strip().lower()
    if value.startswith('ts-'):
        value = value[3:]
    return value.replace('-', '').replace('_', '')

def compact(value):
    return re.sub('[^a-z0-9]', '', str(value or '').lower())

GROUPS = {
 'pod_failure': ['PodKill', 'ContainerKill'],
 'pod_unavailable': ['PodFailure'],
 'network_delay': ['NetworkDelay'], 'network_loss': ['NetworkLoss'],
 'network_partition': ['NetworkPartition'], 'network_corrupt': ['NetworkCorrupt'],
 'network_duplicate': ['NetworkDuplicate'], 'network_bandwidth_limit': ['NetworkBandwidth'],
 'http_aborted': ['HTTPRequestAbort', 'HTTPResponseAbort'],
 'http_slow': ['HTTPRequestDelay', 'HTTPResponseDelay'],
 'http_payload_modified': ['HTTPResponseReplaceBody', 'HTTPResponsePatchBody',
                           'HTTPRequestReplacePath', 'HTTPRequestReplaceMethod'],
 'http_response_status_modified': ['HTTPResponseReplaceCode'],
 'cpu_stress': ['CPUStress'], 'mem_stress': ['MemoryStress'],
 'jvm_thread_cpu_stress': ['JVMCPUStress'], 'jvm_heap_stress': ['JVMMemoryStress'],
 'jvm_gc_pressure': ['JVMGarbageCollector'], 'jvm_method_exception': ['JVMException'],
 'jvm_jdbc_exception': ['JVMMySQLException'], 'jvm_method_latency': ['JVMLatency'],
 'jvm_jdbc_latency': ['JVMMySQLLatency'], 'jvm_method_mutated': ['JVMReturn', 'JVMRuntimeMutator'],
 'dns_resolution_failed': ['DNSError', 'DNSChaos'], 'dns_resolution_wrong': ['DNSRandom'],
 'clock_skew': ['TimeSkew', 'TimeChaos'],
}
KINDS = {compact(s): target for target, sources in GROUPS.items() for s in [target, *sources]}
LOAD = {'loadgenerator', 'loadgen', 'servicetest'}

def norm_kind(value, alias=False):
    key = compact(value)
    if key in ('', 'null', 'none', 'unknown'):
        return '__unknown__'
    if alias:
        key = {'stresscpu': 'cpustress', 'stressmemory': 'memorystress'}.get(key, key)
    return KINDS.get(key, '__unmapped__:' + key)

def prf(pred, gold):
    pred, gold = set(pred), set(gold)
    tp = len(pred & gold)
    p = tp / len(pred) if pred else (1.0 if not gold else 0.0)
    r = tp / len(gold) if gold else 1.0
    return dict(precision=p, recall=r, f1=2*p*r/(p+r) if p+r else 0.0,
                tp=tp, fp=len(pred-gold), fn=len(gold-pred), exact=pred == gold)

def decoded(value):
    if isinstance(value, str):
        try:
            return json.loads(value)
        except (ValueError, TypeError):
            return {}
    return value or {}

def network_endpoints(label, injection, fault):
    """Explicit injection configuration only, never guessing from container names."""
    if not str(fault['chaos_type']).startswith('Network'):
        return [], None
    index = fault['index']
    engine = decoded(injection.get('engine_config'))
    if isinstance(engine, list) and index < len(engine):
        record = engine[index]
        if (isinstance(record, dict) and compact(record.get('chaos_type')) == compact(fault['chaos_type'])
            and isinstance(record.get('app'), str) and isinstance(record.get('target_service'), str)):
            return [record['app'], record['target_service']], 'engine_config[index].app,target_service'
    display = decoded(injection.get('display_config'))
    point = display.get('injection_point', {}) if isinstance(display, dict) else {}
    if (len(label['faults']) == 1 and index == 0 and isinstance(point.get('source_service'), str)
        and isinstance(point.get('target_service'), str)):
        return [point['source_service'], point['target_service']], 'display_config.injection_point'
    return [], 'explicit_network_endpoints_unavailable'

def root_score(roots, faults, typed=True, alias=False, *, prediction_is_standard=False):
    # Legacy callers may supply raw chaos_type values. Formal answers instead
    # already contain paper fault_kind values, which must not be projected again:
    # compact('pod_failure') collides with compact('PodFailure').
    def prediction_kind(root):
        if prediction_is_standard:
            kind = root.get('fault_kind')
            if kind not in GROUPS:
                raise ValueError(f'Unknown standard prediction fault_kind: {kind!r}')
            return kind
        return norm_kind(root.get('chaos_type', root.get('fault_kind')), alias)
    pred = sorted(set((norm_service(r['service']), prediction_kind(r) if typed else '') for r in roots))
    required, optional = [], []
    # The paper grades sets after observable-type projection. Collapse exact duplicate truths.
    seen = set()
    for f in faults:
        key = (f['role'], f['service'], f['kind'] if typed else '')
        if key in seen: continue
        seen.add(key)
        if f['role'] == 'required': required.append(f)
        elif f['role'] == 'optional': optional.append(f)
    def match(pair, f):
        return pair[0] in f['services'] and (not typed or pair[1] == f['kind'])
    assigned = {}
    def augment(i, seen_gold):
        for j, f in enumerate(required):
            if j in seen_gold or not match(pred[i], f): continue
            seen_gold.add(j)
            if j not in assigned or augment(assigned[j], seen_gold):
                assigned[j] = i
                return True
        return False
    for i in range(len(pred)): augment(i, set())
    credited = set(assigned.values())
    ignored = {i for i, p in enumerate(pred) if i not in credited and any(match(p, f) for f in optional)}
    tp, fp, fn = len(credited), len(pred)-len(credited)-len(ignored), len(required)-len(credited)
    precision = tp/(tp+fp) if tp+fp else (1.0 if not required else 0.0)
    recall = tp/len(required) if required else 1.0
    all_hits = {p[0] for p in pred if any(match(p, f) for f in required)}
    return dict(precision=precision, recall=recall,
                f1=2*precision*recall/(precision+recall) if precision+recall else 0.0,
                exact=fp == fn == 0, tp=tp, fp=fp, fn=fn, ignored_optional=len(ignored),
                hit_services=sorted(all_hits))

def reachable(start, alarms, edges, zero=False):
    if zero and start in alarms: return True
    adjacency = defaultdict(list)
    for a, b in edges: adjacency[a].append(b)
    seen, queue = {start}, deque([start])
    while queue:
        a = queue.popleft()
        for b in adjacency[a]:
            if b in seen: continue
            if b in alarms: return True
            seen.add(b)
            queue.append(b)
    return False
