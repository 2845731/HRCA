## Fault kind guide

Use this guide to help L1 propose root cause hypotheses, L2 assess them, and Meta compare reviewed findings. It does not replace telemetry from the current case. During final synthesis, Meta must copy only the fault kinds already selected, not use this guide to diagnose the case again.

### How to use this guide

- Compare the same operation on the same component in the normal and abnormal windows before deciding which fault kind best explains the change. You may propose a hypothesis when concrete evidence supports it but some uncertainty remains. Do not pick a fault kind arbitrarily when all you know is that a service slowed down or reported errors.
- The supporting clues below are observations worth checking. No single clue confirms a diagnosis, and you do not need every clue. Describe supporting evidence, counterevidence, and missing observations separately. Do not demand direct proof of fault injection or low-level packet fields that the available data cannot provide. When some signals were not collected, compare the candidate explanations against the authorized telemetry you do have (metrics, traces, and logs), identify the best fit, and report the remaining uncertainties.
- Use the fault names in the public output vocabulary. You may investigate several independent faults at once, but do not report competing explanations of the same uncertain fault as separate root causes. Anomaly magnitude, the number of branches, and the model's own confidence scores cannot substitute for evidence of the fault kind.
- Use only the two sets of telemetry authorized for this case: normal and abnormal. Do not read labels, injection records, ground-truth propagation graphs, or manifests containing answers. Do not guess the answer from the case ID, directory order, a particular service name, fault frequencies, or past scores. Neither this guide nor its sources may be used as evidence_refs.
- Query threads, restarts, retransmissions, resolved addresses, response bodies, and other details mentioned below only if the authorized telemetry actually contains them. First use inspect_telemetry to check the tables and fields. Report gaps instead of capturing new packets, accessing the cluster, or injecting faults. The source links are for maintainers to verify the guide; they do not grant agents additional external access.

### Pitfalls to avoid when reading the data

- **Units and samples**: In analyze_traces, fields such as duration_ms and mean_child_ms are already in milliseconds. Do not convert them again as if they were nanoseconds. Check the units of raw fields first. For a metric histogram, sum/count is a mean, not the duration of an individual call. The P95 of transformed values returned by a tool is not the 95th percentile of the events in the histogram. Before comparing counters, check whether they represent cumulative or interval values and account for resets. Compare rates when window lengths differ.
- **Matching requests**: Compare the same operation, caller, and callee. Check trace and span identities and account for retries. Client duration minus server duration can include queueing, connection setup, retries, and differences in instrumentation scope. It does not measure network latency alone. Clocks on different hosts may also be offset. Subtracting every child span's duration from a parent span's duration subtracts overlapping intervals more than once. Do not calculate self-time that way.
- **Missing data**: Sampling, filtering, incomplete coverage, or collection failures can leave gaps in spans, logs, or metrics. Check actual requests from callers, other components in the same window, and availability observations. An empty query result alone does not establish a service outage or network interruption.
- **Attributing the origin**: The component that waits longest or logs the first error may only be affected by a fault elsewhere. Follow the same request to find where the wait or error originated. A network or HTTP fault can occur between the two endpoints. Do not assign it to either endpoint solely from the call direction. If attribution is uncertain, record the uncertainty rather than changing this chain's starting point on your own.
- **Common causes**: Changes in request volume, operation mix, shared hosts, or other dependencies can affect several components at once. Check these factors before interpreting simultaneous anomalies as fault propagation.

## Pods and containers

A Pod is a Kubernetes execution unit that hosts a group of containers. Distinguish the following two options according to the public evaluation vocabulary, not the literal wording of their English names.

### `pod_failure` — Pod or container termination

- **Meaning**: The public mapping assigns PodKill and ContainerKill to this kind. A Pod or container is terminated; a controller may subsequently recreate or restart it.
- **Supporting clues**: Telemetry shows termination, a restart, or a change of instance identity, accompanied by failed requests or a gap in service records followed by recovery. Recovery together with a lifecycle change is more informative than an empty window alone.
- **Common alternatives**: pod_unavailable, network isolation, collector failure, and a restart caused by memory exhaustion. A restart is an outcome, not necessarily the initiating fault. If a memory fault is visible, check which event came first.
- **How to distinguish**: Inspect available termination or restart logs, instance identifiers, and request time series. Check whether the same instance served requests before and after recovery. A short window, no observed recovery, or missing lifecycle fields cannot individually rule out this kind.

### `pod_unavailable` — Sustained inability of a Pod to serve requests normally

- **Meaning**: The public mapping assigns PodFailure to this kind. A Pod is made unavailable for a period of time without necessarily being deleted or restarted.
- **Supporting clues**: The application remains unable to serve requests despite continued demand, with corroborating anomalies in readiness, available replicas, or application health.
- **Common alternatives**: pod_failure, network isolation, and missing telemetry. Several faults can reduce available replicas to zero. A container may still show Running during some faults; that status does not establish application health.
- **How to distinguish**: Check application requests, probe or readiness records, and lifecycle changes for recovery within the window. Unavailability lasting until the end of the window is only a clue. Do not use a hard duration threshold to separate these two kinds. If the evidence does not distinguish them, say that both remain possible.

## Network transport

The Transmission Control Protocol (TCP) retransmits, orders, and deduplicates packets. Application symptoms do not map one-to-one to underlying packet faults.

### `network_delay` — Network transmission delay

- **Meaning**: Data takes longer to travel along a network path.
- **Supporting clues**: End-to-end wait time increases on the same call path, with little change in the corresponding server-side processing time. A concurrent change in an available network measurement, such as round-trip time, strengthens this explanation.
- **Common alternatives**: http_slow, network_loss, a bandwidth limit, client queueing, and slow server processing. A fixed latency plateau can also result from a timeout setting or a wait within a method.
- **How to distinguish**: Compare durations at both ends of the same request. Check available retry, network, and queueing records, and compare other paths to the same service. If the only observation is a difference between client and server durations, do not claim to have measured network latency.

### `network_loss` — Packet loss

- **Meaning**: Some transmitted packets do not reach the receiver.
- **Supporting clues**: Available loss or retransmission counters increase alongside more retries, higher tail latency, or a higher failure rate on the corresponding call path.
- **Common alternatives**: network_corrupt, network_partition, congestion, and application-initiated retries. Retransmissions have several causes. A staircase pattern in wait times or a few retries alone cannot establish packet loss.
- **How to distinguish**: Check interval changes in available network counters, the affected direction, and the proportion of successful requests. Distinguish transport-layer retransmissions from new application requests. If the authorized telemetry lacks packet-level fields, compare available retransmission or loss counts, failure rates, and tail latency patterns against other network fault kinds and record what remains uncertain.

### `network_partition` — Network isolation or loss of reachability

- **Meaning**: Some communication paths between specified nodes or components are cut off. This may affect only one direction or one group of destinations.
- **Supporting clues**: Widespread connection failures or timeouts persist on one path while the target still serves requests via other paths. This points to a path problem rather than a complete target outage.
- **Common alternatives**: pod_unavailable, DNS resolution failure, severe packet loss, and connection refusal. Missing spans at the destination do not prove isolation.
- **How to distinguish**: Compare different callers of the same target, both traffic directions, and name resolution results. Check authorized logs for the stage at which the connection failed. If only one path failed and no comparison is available, do not claim to have distinguished isolation from service unavailability.

### `network_corrupt` — Packet corruption

- **Meaning**: A packet's contents are damaged in transit. Integrity checks may cause it to be discarded, triggering retransmission.
- **Supporting clues**: Existing packet checksum errors or corruption records match retransmissions or connection errors on the same path. TCP can mask corruption, leaving only slow responses or timeouts visible to the application.
- **Common alternatives**: network_loss, network device errors, and http_payload_modified. Increases in a generic errors counter or in retransmissions are not specific to corruption.
- **How to distinguish**: Check the exact definitions of available network error fields and how they changed. If only timeouts or retransmissions are visible, you cannot reliably distinguish loss from corruption. For an anomalous application payload, investigate application-layer rewriting first rather than attributing it directly to packet corruption.

### `network_duplicate` — Packet duplication

- **Meaning**: A network path creates extra copies of packets.
- **Supporting clues**: Packet-level observations show duplicates, or a network counter explicitly measures duplicate packets, on the affected path.
- **Common alternatives**: Packet reordering, duplicate acknowledgments caused by loss, and application retries. TCP can generate duplicate acknowledgments (ACKs) for several reasons. Repeated logs, duplicate spans, and repeated application requests are not direct proof of packet duplication.
- **How to distinguish**: Distinguish original packets, retransmitted packets, and new application requests. Without fields that track duplicate packets, do not equate ordinary application retries with duplication. In `fault_diagnosis`, compare competing explanations such as delay and loss, and describe the missing observations. TCP deduplication can also prevent the application from visibly executing a request twice.

### `network_bandwidth_limit` — Network bandwidth limitation

- **Meaning**: The rate at which a network path can carry data is restricted.
- **Supporting clues**: Throughput is constrained despite sufficient demand. Larger requests or responses take disproportionately longer to transfer, without a comparable increase in server-side processing time.
- **Common alternatives**: network_delay, packet loss, insufficient service processing capacity, and lower request volume. Lower throughput alone does not establish a bandwidth limit.
- **How to distinguish**: Compare byte rates and call durations under comparable request sizes, traffic directions, and concurrency. Calculate them only when the available telemetry contains the necessary measurements. If size or demand information is missing, state that you cannot determine whether bandwidth was actually limiting throughput.

## HTTP requests and responses

Hypertext Transfer Protocol (HTTP) faults concern request and response handling. Read HTTP status codes separately from generic error statuses in traces.

### `http_aborted` — Interrupted HTTP request or response

- **Meaning**: An HTTP exchange stops before normal completion, either during the request or during the response.
- **Supporting clues**: A call closes prematurely, a connection resets, a response is only partially read, or an operation is canceled. The corresponding service processing and caller failure can be matched to the same request.
- **Common alternatives**: Process exit, network isolation, client cancellation on timeout, and a complete application error response. Receiving an error status code in a complete response does not mean the connection was interrupted.
- **How to distinguish**: Inspect available traces and error logs to identify the failure stage, whether the caller received a complete response, and whether the server finished processing the request. A single reset or cancellation still warrants checking network and lifecycle causes.

### `http_slow` — Delayed HTTP exchange

- **Meaning**: An HTTP request or response encounters additional waiting along its processing path. Not every slow endpoint belongs to this kind.
- **Supporting clues**: The delay is concentrated in an identifiable HTTP exchange or phase, while the corresponding internal application processing remains relatively stable. Comparisons with other paths support this scope.
- **Common alternatives**: network_delay, network_loss, client queueing, and jvm_method_latency. A slow HTTP span locates the symptom but does not distinguish these mechanisms.
- **How to distinguish**: Compare both ends of the same request, HTTP methods and paths, and the start or completion of the response if recorded. Check internal spans and network observations as well. An increase in end-to-end duration alone cannot establish that the delay occurred at the HTTP layer.

### `http_payload_modified` — Rewritten HTTP content or request target

- **Meaning**: The public vocabulary covers replacement or modification of a response body as well as changes to the request path or HTTP method. It is not limited to response bodies.
- **Supporting clues**: The path, method, or content recorded at opposite ends of the same request differs in a way normal processing cannot explain. The difference coincides with parsing errors, validation failures, or anomalous business outcomes.
- **Common alternatives**: Legitimate routing rewrites, differences in request parameters, changes in business data, jvm_method_mutated, and packet corruption. A parsing error or a single “not found” response is insufficient.
- **How to distinguish**: Match both ends of the same request. Compare the recorded paths, methods, or content with equivalent behavior in the normal window. If raw body fields are missing, do not invent the contents. Compare candidate explanations using differences in paths or methods, parsing or validation errors, and the normal window. State what evidence is missing.

### `http_response_status_modified` — Rewritten HTTP response status code

- **Meaning**: The HTTP response status code is replaced. The caller may see a different status from the one the application originally produced.
- **Supporting clues**: For the same request, the server-side application outcome or response log conflicts with the HTTP status code recorded by the caller. The discrepancy is absent from the normal window.
- **Common alternatives**: An actual application error, a gateway-generated error, an authentication or authorization failure, and differences in how trace statuses are assigned. A cluster of error codes does not itself establish rewriting.
- **How to distinguish**: Compare HTTP status codes at both ends, identify where the application error originated, and inspect available proxy records. Do not infer tampering by directly comparing a generic span status with an HTTP status code.

## Resources and the Java Virtual Machine

CPU stands for central processing unit, JVM for Java Virtual Machine, and GC for garbage collection. Identify the runtime from telemetry first. Do not classify ordinary anomalies in a non-Java service as JVM faults.

### `cpu_stress` — CPU resource pressure

- **Meaning**: Heavy use of CPU resources in a container or its host environment affects application execution.
- **Supporting clues**: Changes in CPU usage, quota throttling, or run queue length coincide with processing delays and exceed the variation seen under comparable normal load.
- **Common alternatives**: Increased request volume, jvm_thread_cpu_stress, garbage collection, and higher CPU usage caused by retries. Low CPU usage does not automatically rule out short bursts of pressure or quota effects.
- **How to distinguish**: Inspect available CPU time series, resource limits, throughput, and retries. Check whether pressure preceded or followed the anomaly. Use process or thread information to locate the source of consumption when available. Do not classify a fault from one high utilization sample.

### `jvm_thread_cpu_stress` — CPU pressure from threads in a Java process

- **Meaning**: Threads within a Java process consume enough CPU to interfere with other work in that process.
- **Supporting clues**: JVM process or thread CPU usage rises. Existing thread stacks or samples that identify a persistent source of CPU consumption provide stronger evidence.
- **Common alternatives**: cpu_stress, normal application computation, and garbage collection pressure. More threads do not imply CPU pressure. JVM and container CPU usage can rise together; normal container CPU usage is not a prerequisite for this diagnosis.
- **How to distinguish**: Compare process and container CPU usage over the same interval, in the same units, and with the same accounting for CPU cores. Inspect available thread or GC records. If telemetry covers only container CPU and lacks process or thread metrics, weigh competing explanations carefully against runtime characteristics and record the gap.

### `mem_stress` — Container or system memory pressure

- **Meaning**: Memory usage reduces the resources available to a container or system and may lead to memory reclamation, failed allocations, or process termination.
- **Supporting clues**: Under comparable load, memory usage stays close to the effective limit, accompanied by memory pressure signals, allocation failures, or out-of-memory (OOM) records.
- **Common alternatives**: jvm_heap_stress, normal cache growth, and file caching. Filesystem usage measures disk space, not memory pressure.
- **How to distinguish**: Check available working set and resident memory measurements, memory limits, and out-of-memory logs. For Java services, distinguish heap memory, off-heap memory, and memory used by other processes. Slow growth or a single page fault does not establish a fault.

### `jvm_heap_stress` — Java runtime memory pressure

- **Meaning**: Memory inside the Java runtime comes under pressure, often because heap space is scarce. The public mapping groups JVMMemoryStress under this kind, and the underlying mechanism also supports stack pressure. Do not ignore the actual location of the anomaly just because the name contains heap.
- **Supporting clues**: Heap usage approaches the heap limit and remains high after garbage collection, or existing logs explicitly identify Java heap or stack allocation problems.
- **Common alternatives**: mem_stress, jvm_gc_pressure, growth in application memory use, and a stack overflow caused by recursion. OutOfMemoryError can also originate in off-heap or native memory; it does not necessarily mean the heap is exhausted.
- **How to distinguish**: Inspect the full cause of the exception, available heap usage and limits, and the change before and after collection. For a stack overflow, check existing method stacks for recursion. An exception name alone cannot establish artificially induced memory pressure.

### `jvm_gc_pressure` — Pressure from Java garbage collection

- **Meaning**: Garbage collection takes substantial time or introduces pauses that disrupt application processing.
- **Supporting clues**: Anomalous GC counts, durations, or fractions of time spent paused coincide with request stalls. Interpret cumulative counters and histograms correctly.
- **Common alternatives**: jvm_heap_stress, higher allocation volume, and CPU pressure. Heap pressure can trigger GC first; do not automatically count subsequent GC activity as an independent root cause.
- **How to distinguish**: Compare available GC time series, changes in heap usage, and request timing. Check the sequence of events and how much memory collection reclaimed. Without GC observations, “all endpoints are slow” is not sufficient to diagnose garbage collection pressure.

## Java methods and database interfaces

JDBC stands for Java Database Connectivity. A JDBC span covers a client-side call and does not necessarily measure database server execution time.

### `jvm_method_exception` — Java method exception

- **Meaning**: An exception occurs during execution of a Java method and changes the normal control flow.
- **Supporting clues**: A new exception class, stack location, or failure event appears in the same method and can be linked to the current request failure.
- **Common alternatives**: jvm_jdbc_exception, an exception wrapping a downstream failure, and normal application validation. A top-level method logging an exception does not establish that it originated there.
- **How to distinguish**: Inspect the available exception chain in full, the original throw site, method spans, and downstream results. Check whether the same sort of exception was present in the normal window. Do not base the diagnosis on the ERROR log level alone.

### `jvm_jdbc_exception` — Java database interface exception

- **Meaning**: A Java database client call throws an exception that can be localized to the JDBC call path.
- **Supporting clues**: The exception chain or trace events explicitly identify a database client operation and match the corresponding request failure.
- **Common alternatives**: A database server fault, network connection failure, connection pool exhaustion, a genuine constraint violation, and an ordinary method exception. A connection pool validation failure may simply reflect an unreachable downstream service.
- **How to distinguish**: Inspect available exception causes, database error codes or statement types, connection pool observations, and database-side telemetry. Identify whether the exception occurred during connection, execution, or commit. A JDBC error alone cannot rule out the network or database as the actual source of the fault.

### `jvm_method_latency` — Java method execution delay

- **Meaning**: Additional waiting or processing delay occurs within the execution scope of a particular Java method.
- **Supporting clues**: The same method takes longer for comparable requests, and recorded child calls do not account for the increase. Comparisons with other methods help locate the delay.
- **Common alternatives**: jvm_jdbc_latency, thread queueing, lock waits, CPU or GC pressure, and unrecorded dependency calls. A slower method does not identify the cause of the delay within it.
- **How to distinguish**: Examine the method and its child calls within the same request, accounting correctly for overlapping intervals. Check available resource, thread, and log data. If parent or child records are incomplete, do not attribute all unobserved time to a fault in the method itself.

### `jvm_jdbc_latency` — Java database interface call delay

- **Meaning**: A Java database client call incurs additional delay.
- **Supporting clues**: Delay concentrates in comparable JDBC execution or commit operations and matches waiting in the higher-level request. Relatively stable database-side processing strengthens an explanation on the client path.
- **Common alternatives**: A genuinely slow query, database lock waits, connection pool waits, network delay, and jvm_method_latency. A repository-layer method name or a slow JDBC span alone cannot establish a client-side delay.
- **How to distinguish**: Compare available client, database, connection pool, and similar-query records. Separate borrowing a connection from executing a statement and committing a transaction. Without database-side observations, keep attribution open rather than automatically treating a database dependency as a root cause within the application.

### `jvm_method_mutated` — Changed return value or behavior of a Java method

- **Meaning**: A method's return value or runtime behavior changes, producing a result inconsistent with the original business logic.
- **Supporting clues**: Given comparable inputs and dependency results, a method's actual output or the subsequent control-flow branch is anomalous. Available records locate the difference in that method.
- **Common alternatives**: http_payload_modified, legitimate changes in data, cache differences, and method exceptions. An incorrect business outcome does not automatically mean a method was modified.
- **How to distinguish**: Compare inputs, method outputs, dependency responses, and final HTTP results in the authorized records. A normal internal result that changes in transit points more toward the HTTP path. If inputs or outputs were not observed, do not infer a specific return value.

## Name resolution and time

The Domain Name System (DNS) resolves names to addresses.

### `dns_resolution_failed` — Name resolution failure

- **Meaning**: No usable resolution result is available for the target name. The connection may not have reached the target service.
- **Supporting clues**: Authorized logs or trace events explicitly record a nonexistent domain, a resolution timeout, or a resolver error for the target of the failed request.
- **Common alternatives**: A target outage, network unreachability, an incorrect domain name, and dns_resolution_wrong. A generic “connection failed” message is not evidence of DNS failure.
- **How to distinguish**: Check whether failure occurred during resolution or connection. Compare the actual name queried with similar requests in the normal window. An available address does not mean resolution just succeeded for this request; it may have come from a cache.

### `dns_resolution_wrong` — Name resolves to the wrong target

- **Meaning**: Resolution returns an address, but that address does not identify the intended target of this request.
- **Supporting clues**: Available resolution or connection records show that the request went to the wrong target, with a normal name mapping or service identity record for comparison.
- **Common alternatives**: Legitimate load balancing, address rotation, a stale cache, and an application configuration error. Neither a changed address nor a certificate error alone establishes an incorrect resolution.
- **How to distinguish**: Compare resolution results for the same name with the actual connection peer and its identity. If you see only a connection timeout and have no address evidence, you cannot distinguish incorrect resolution from general unreachability.

### `clock_skew` — System or process clock offset

- **Meaning**: The clock of a process or system shifts relative to other components. This can affect time-based decisions, expiration checks, and the apparent order of events across services.
- **Supporting clues**: Multiple related requests show a consistent cross-component time offset, or available time synchronization or token timestamp validation records corroborate it.
- **Common alternatives**: Collection delay, time zone or unit errors, asynchronous processing, and different instrumentation points. A negative time difference, an expired token, or a single anomalous span cannot individually establish this fault kind.
- **How to distinguish**: Normalize units and time zones first. Distinguish event time from collection time, then compare several groups of related requests against a normal baseline. Some clock offsets leave recorded durations unchanged, so do not require negative durations.

## Sources and scope

Use the project's FAULT_KINDS as the authority for fault names. The public sources below help verify their meanings and the general mechanisms involved. The supporting clues, common alternatives, and checks for distinguishing them are investigative guidance based on these sources. They are not sufficient conditions specified by the paper, and they do not use individual case answers or fault frequencies. The primary signals described in the paper do not guarantee that the corresponding metrics were collected in every case.

- [OpenRCA 2.0, public fault definitions in Appendices C.2–C.3](https://arxiv.org/html/2606.27154v1#A3.SS3): in particular, check the two Pod options and the meanings grouped under the HTTP and JVM fault kinds.
- [Chaos Mesh: Pod faults](https://chaos-mesh.org/docs/simulate-pod-chaos-on-kubernetes/); [Kubernetes: Pod lifecycle and readiness](https://kubernetes.io/docs/concepts/workloads/pods/pod-lifecycle/).
- [Chaos Mesh: Network faults](https://chaos-mesh.org/docs/simulate-network-chaos-on-kubernetes/); [RFC 5681, Section 3.2: different causes of duplicate acknowledgments](https://www.rfc-editor.org/rfc/rfc5681.html#section-3.2).
- [Chaos Mesh: HTTP faults](https://chaos-mesh.org/docs/simulate-http-chaos-on-kubernetes/); [DNS faults](https://chaos-mesh.org/docs/simulate-dns-chaos-on-kubernetes/); [time faults](https://chaos-mesh.org/docs/simulate-time-chaos-on-kubernetes/).
- [Chaos Mesh: Resource stress](https://chaos-mesh.org/docs/simulate-heavy-stress-on-kubernetes/); [JVM faults](https://chaos-mesh.org/docs/simulate-jvm-application-chaos/); [Oracle: Diagnosing Java memory problems](https://docs.oracle.com/en/java/javase/25/troubleshoot/troubleshooting-memory-leaks.html).
- [OpenTelemetry: Metrics data model](https://opentelemetry.io/docs/specs/otel/metrics/data-model/). Check the project's tool descriptions for actual parameters, returned fields, and units.

When maintaining this guide, update only the public meanings of fault kinds and general investigation methods. Do not add individual cases, fixed fault assignments for particular services, test set distributions, heuristics based on past hit rates, or sample answers. Run the local prompt tests after changes. Assess actual accuracy separately under a fixed evaluation setup.
