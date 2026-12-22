# Benchmark Contract

This repository is a benchmark harness, not a permanent leaderboard.

Any newly published result from this repo must include:

- snapshot ID listed in `site/src/data/published-snapshots.json`
- benchmark date
- git commit SHA
- git dirty state; published snapshots should come from a clean worktree
- Quarkus platform version when Quarkus lanes are included
- hardware and OS
- container runtime and version
- benchmark preset
- benchmark mode
- Kafka acknowledgement setting
- load generator settings

## Scope

The receiver comparison is only valid when each implementation does the same work:

- parse the same JSON payload
- apply the same validation rules
- apply the same filtering rules
- publish to the same Kafka topic
- return the same HTTP semantics

## Receiver contract v1 — target specification

Use this contract to compare receivers under the same workload. For historical results, refer to the contract and settings at the Git revision recorded with each snapshot.

The [input schema](../schema/rtb-receiver-v1.schema.json) and [raw-request corpus](../tests/conformance/corpus.json) accompany this specification. The schema checks decoded input shape; it cannot enforce raw JSON, HTTP headers, filtering, admission or lifecycle rules. The corpus's offline validator checks fixture consistency, not receiver conformance.

### HTTP and raw input

The measured endpoint is `POST /bid-request`. Health and management endpoints are outside this contract.

- Send exactly one `Content-Type` header with case-insensitive `application/json` and an optional `charset=utf-8` parameter. Quoted `"utf-8"` and optional horizontal whitespace are allowed. Handlers return `415` for other parameters, media types, charsets or duplicate fields. For duplicate `Content-Type` fields only, the Rust receiver's HTTP/1 parser returns `400` before the handler runs. All receivers reject the request without admitting a Kafka record.
- `Content-Encoding` must be absent or one case-insensitive `identity` value. Other or duplicate values return `415`; compressed bodies are not part of this profile.
- The maximum body is **65,536 actual bytes**, including JSON whitespace, excluding HTTP headers. Enforce the limit during reading, including bodies without `Content-Length`; oversized input returns `413`. Exactly 65,536 bytes is allowed. Input is UTF-8 without a byte-order mark. Invalid UTF-8 returns `400`.
- Accept one JSON value followed only by JSON whitespace. Malformed syntax, another value, or trailing non-whitespace returns `400`.
- Reject duplicate decoded object member names at any depth, including escaped spellings of the same name. Reject unpaired Unicode surrogates. Preserve valid Unicode without normalization.
- Check media/content-encoding headers first (`415`), then body size (`413`), then JSON/schema (`400`). This fixes precedence for requests with multiple contract faults without requiring unsupported media to be buffered. Transport-level failures that prevent a complete request are recorded separately.

### Supported business subset

This is a deliberately small benchmark subset, not full OpenRTB. Unknown members are rejected at every object level. No implicit string, number or boolean coercion is allowed.

| Object | Supported members | Rules |
|---|---|---|
| root | `id`, `site`, `app`, `device`, `user` | Non-null object. `id` and `device` required; at least one non-null `site` or `app` object required. Both are allowed. |
| `site` | `id`, `domain` | Optional string members. Empty object is valid. |
| `app` | `id`, `bundle` | Optional string members. Empty object is valid. |
| `device` | `ip`, `os`, `ua`, `lmt` | Required non-null object. Empty input object is valid. |
| `user` | `id` | Optional string member. Empty object is valid. |

Root `id` must be a string of at most 256 Unicode scalar values containing at least one character outside ASCII whitespace U+0009–U+000D and U+0020. Preserve it verbatim, including surrounding whitespace. Optional strings have a maximum of 4,096 scalar values; empty strings are valid. No IP, domain, bundle or user-agent format validation is performed.

Optional `site`, `app`, `user` and their optional string members may be absent or null; null means absent. `device` cannot be null. `device.lmt` is optional and defaults to `0`. When supplied, it must be a JSON number with the exact mathematical value `0` or `1`; integral forms such as `1.0` and `1e0` are valid. Null, boolean and string forms are invalid, as are numbers rounded into this range by a parser. All input violations return `400`.

### Validation, filtering and record value

Validate the entire request before filtering. A valid request is filtered when `device.lmt` is `1` or the literal, case-sensitive `device.ip` starts with `10.10.`. Filtering returns `204` with an empty body and performs no record serialization, producer admission or Kafka call. An invalid request with a matching filter still returns its validation error.

For valid unfiltered input, retain every supported supplied non-null member, including `site.id`, `device.ua`, both site/app objects, empty objects and empty strings. Omit absent/null optional members. Always emit numeric `device.lmt`, using `0` when omitted. Do not add other members or null padding.

Kafka-mode output is compact UTF-8 JSON. Object order and valid JSON escaping may differ, but decoded content must be equivalent; disclose escaping policy and record actual value/key byte lengths in conformance evidence. The key is the UTF-8 encoding of the original root `id`, and the topic is exactly the configured `BENCHMARK_KAFKA_TOPIC`. One logical admission owns one record and one application dispatch operation. Internal client retries do not create new admissions, but may duplicate broker records. Duplicate request IDs remain separate attempts; this contract promises neither deduplication nor exactly-once delivery.

`http-only` performs the same input validation and filtering, returns `200` with JSON content semantically equal to `{"status":"accepted"}`, and does not initialize Kafka or serialize a Kafka record. Kafka modes return the same success body. Error response bodies are diagnostic and need not match across frameworks.

### Admission and delivery boundaries

`enqueue` returns `200` only after a **receiver-owned local pipeline receipt**: capacity is reserved and a complete immutable topic/key/value record is owned by that bounded pipeline. Calling an SDK or creating a promise is not a receipt. Existing send futures must not be relabelled as owned admission without implementing that ownership and capacity boundary.

Serialize before commitment. Failed serialization or internal record preparation returns `500`; unavailable/closed producer, draining intake, capacity exhaustion or failed admission before commitment returns `503`. Each rejects the valid unfiltered admission candidate and increments `admission_rejected`. A failed immediate or deferred admission receipt never produces `200`. Prefer SDK dispatch after local commitment, so rejected candidates cannot dispatch later.

After commitment, an SDK failure—even an immediately failed SDK future—is a terminal failure of admitted work. It increments `client_failed`; it cannot revoke enqueue's admission response. Keep this separate from a pre-commit failed receipt. A delayed client outcome does not delay enqueue's response.

`confirm` uses the same owned admission and returns `200` only for a successful client delivery outcome, with acknowledgements `1` or `all`. A client failure or HTTP outcome deadline returns `503`. An acknowledgement setting of `0` is an unsupported confirm profile and must be rejected before a comparative run. Even a successful client outcome is not an exactly-once guarantee; acknowledgements `1` do not prove replicated durability.

`enqueue` may use acknowledgements `0`; a successful client outcome in that configuration means client-reported completion, not broker acknowledgement or durable delivery. Client-specific buffering, batching, retry and cancellation capabilities must be recorded rather than asserted equivalent.

### Bounds, deadlines and drain

The controlled profile uses these limits for consistent comparisons. Individual receivers may perform better with different settings. If you change a limit, document the new value and apply it to every receiver before testing.

| Bound | Per receiver container |
|---|---|
| Requests preparing a Kafka record | 128 concurrent preparations; reserve before body buffering/preparation |
| Pipeline record capacity | 1,024 reserved/admitted unresolved records |
| Pipeline byte capacity | 16 MiB of encoded key plus value bytes; reserved bytes count too |
| HTTP outcome deadline | 30,000 ms, monotonic, from fully validated unfiltered candidate to response decision |
| Shutdown drain deadline | 30,000 ms from closing intake |
| Termination grace | Drain deadline plus at least 10,000 ms; 40,000 ms by default for bounded teardown and process exit |

Preparation permits apply to all modes so pre-admission request work is bounded consistently; exhaustion returns `503`. Release them only when the temporary body/decoded/serialization work has actually ended or transferred ownership. Rejecting or fencing asynchronous work alone does not release its permit while that work remains live. Body buffers remain subject to the 65,536-byte per-request limit. Capacity is shared across a container's workers/producers, or statically partitioned so their totals do not exceed these bounds. Never allocate the full container budget independently to every worker.

Pipeline exhaustion rejects immediately with `503`; do not wait in an unbounded admission queue. Reserved credits are released for a rejected, fenced candidate. Commitment atomically records immutable ownership and admission. Rejected or timed-out pre-commit work cannot later commit or send. Preparation, reserved/admitted record counts, encoded bytes and actual resident memory are separate measurements; the byte budget alone is not proof of staying inside the container memory limit.

An HTTP timeout or disconnect does not prove cancellation of admitted SDK work. Retain its capacity until a terminal client outcome or confirmed producer teardown; a late outcome settles it once. Keep callback/attempt identity separate from request ID and fence duplicate callbacks. If an adapter can start uncancellable SDK work before commitment, it must demonstrate equivalent fencing/accounting or remain unsupported for this profile.

On shutdown, close intake, reject new candidates with `503`, fence unresolved pre-commit work and drain admitted work to the deadline. Snapshot accounting before/after. A successful drain requires zero live preparations, undecided candidates, reserved credits and outstanding records. A drain with terminal failures is settled work, not successful delivery. Residual work becomes `abandoned_unknown` only after producer teardown prevents further callbacks; it may already have reached Kafka. Report a failed/incomplete drain and its record/byte totals. Do not silently discard it or call it a successful benchmark window.

Required aggregate accounting, by internal attempt identity:

```text
admission_candidates = admitted + admission_rejected + admission_undecided
admitted = client_succeeded + client_failed + abandoned_unknown + outstanding
```

Invalid, filtered and HTTP-only requests are not Kafka admission candidates. A candidate starts after full validation/filtering in a Kafka mode, before serialization. Rejection at the preparation-permit gate occurs before validation and increments a separate `preparation_rejected` counter, not `admission_rejected`. Export HTTP status counts, admission rejection reasons, deadline observations, preparation count, outstanding records/bytes and drain result separately. A confirm timeout can coexist with later `client_succeeded`; HTTP outcomes and client outcomes are different counters. Healthy bounded broker checks require one observed record per admitted attempt; injected-failure/retry checks report observed records without asserting exactly-once counts.

### Optional work and conformance gate

The controlled profile disables per-request access/debug logging, distributed tracing/export, body-size metrics and request latency histograms. Retain the aggregate correctness counters above, bounded error diagnostics and lifecycle logs consistently; use the common load generator for timed HTTP latency. Any operational-telemetry comparison is a separately labelled profile with matched scope. The controlled default is selected by `BENCHMARK_TELEMETRY_PROFILE=controlled`. Comparative runs reject other telemetry profiles until a matched operational scope is defined. Quarkus tracing/Micrometer disabling is fixed at build time; Java artifacts reject a runtime attempt to enable operational telemetry. Other optional operational switches do not establish a matched whole-matrix profile. Kafka SDK metrics and client costs vary by client.

Report each required case as pass, fail or unsupported for every applicable image and mode. An unsupported required behavior blocks the comparison. Use observed admission, client and drain events to determine the outcome of fault tests. A fixed delay alone cannot establish completion. The conformance gate must exercise the native binary and broker integration where applicable and pass before timing.

### Runtime evidence retained before timing

`/benchmark/runtime` separates `requested`, `applied`, `effective`, `status` and `evidence`. A missing public getter leaves `effective` null; a matching environment value alone is not readback. Java uses constructor properties normalized by public `ProducerConfig`; Go reads public Writer fields; Rust additionally records a pre-construction native config readback. Python/KafkaJS retain actual constructor/send arguments and explicit public-getter limits. Producer instances and HTTP execution groups are observed separately from total process threads.

Python lacks a fixed retry-count knob. Node lacks the shared linger/batch-byte and application producer-pool knobs. Go has one Writer and maps requested zero linger to its disclosed minimum 1ns timer because literal zero selects the SDK default. Java/Rust pools do not make the whole matrix support strict-2. Client delivery, retry, queue and socket deadlines remain different mechanisms.

Native heap limits reach the executable through explicit `-Xmx`/`-Xms` arguments, with runner defaults `BENCHMARK_NATIVE_MAX_HEAP=512m` and `BENCHMARK_NATIVE_INITIAL_HEAP=128m`. Running max heap/GC is retained separately from container memory. JVM `MaxHeapSize` and usable `Runtime.maxMemory()` are distinct readbacks; Go's GC soft limit, Node's V8 heap ceiling and Python/Rust allocation models are not equivalent hard heap budgets.

## Benchmark Modes

### Built-image gate before comparative timing

`python3 -m scripts.lib.run_conformance_gate --build` runs the shared raw-input/record corpus,
healthy broker observations, runtime readback, final drains and opt-in fault
schedules against the eight default images in all modes. Select the local C + H2O
image separately with `--services c-h2o-receiver`. The gate uses an isolated owned
Compose project and removes its containers/network/broker volume on completion.
HTTP-only checks run before its broker starts. The fault profile uses one serving
worker, the default 1,024-record/16-MiB/128-preparation bounds and actual 30-second
deadlines; controlled transports prove handler/pipeline behavior separately from
healthy real SDK/broker integration. Adapters require explicit enablement and a
token; they are unavailable in normal profiles and forbidden for timed work.

The normal matrix invokes this gate for its selected image set before starting
benchmark services or warmup. A required failed/missing case, unexpected
unsupported behavior, incomplete accounting/drain or source/image mismatch stops
the matrix. Confirm acknowledgements zero is recorded only as its declared
unsupported startup configuration, with actual failed-process evidence.

The gate labels built images with a source-context digest and retains immutable
image IDs plus the gate/corpus/contract fingerprint and resource envelope.
`BENCHMARK_CONFORMANCE_REPORT=/absolute/path/to/summary.json` may reuse a successful
report only when the current image labels/IDs, source, checker/fixtures, resource
envelope and complete required coverage still match. Reuse verifies evidence; it
does not rebuild images or accept stale reports. Conformance approval does not
establish repeatability, an idle host, SDK equivalence or publication readiness.

Use one mode per run and record it with the results.

`confirm`

- Default mode for this repo.
- The target HTTP `200` requires successful owned admission and a successful Kafka client delivery outcome, as specified above.
- Default Kafka acknowledgement setting is leader ack (`BENCHMARK_KAFKA_ACKS=1`).
- Acknowledgements `0` are unsupported for a confirm comparison. This mode requires the v1 conformance gate before defending a new comparison.

`enqueue`

- The receiver returns HTTP `200` only after its bounded pipeline takes ownership of the record. Dispatch to the Kafka client is a separate step.
- Standard runs use `acks=1` in the background. HTTP success reports local admission. Later delivery can still fail.
- The custom preset retains `acks=0` for enqueue unless overridden. Client completion at zero acknowledgements cannot prove broker receipt.

`http-only`

- The HTTP `200` is returned after request parsing, validation, and filtering.
- The timed receiver bypasses Kafka and record serialization. The preceding conformance checks still exercise Kafka.
- Use this to separate framework and JSON handling cost from Kafka client cost.

## Supported Knobs

Receiver services read these environment variables:

- `BENCHMARK_DELIVERY_MODE=confirm|enqueue|http-only`
- `BENCHMARK_KAFKA_TOPIC=<name>`
- `BENCHMARK_KAFKA_ACKS=0|1|all`
- `BENCHMARK_KAFKA_LINGER_MS=<n>`
- `BENCHMARK_KAFKA_BATCH_BYTES=<n>`
- `BENCHMARK_KAFKA_REQUEST_TIMEOUT_MS=<n>`
- `BENCHMARK_KAFKA_RETRY_BACKOFF_MS=<n>`
- `BENCHMARK_KAFKA_RETRIES=<n>` when the client library supports an explicit retry count
- `BENCHMARK_KAFKA_PRODUCER_POOL_SIZE=<n>` when the lane supports explicit producer slots
- `BENCHMARK_PIPELINE_MAX_RECORDS=1024`
- `BENCHMARK_PIPELINE_MAX_BYTES=16777216` (encoded key plus value bytes)
- `BENCHMARK_PREPARATION_MAX_REQUESTS=128`
- `BENCHMARK_HTTP_OUTCOME_TIMEOUT_MS=30000`
- `BENCHMARK_DRAIN_TIMEOUT_MS=30000`

Node and Python statically divide the three capacity bounds among `HTTP_SERVER_WORKERS`, rounding down. Their state endpoint reports one routed worker; aggregate its final lifecycle snapshots to obtain container totals. Other lanes share one process registry across their workers/producers. `GET /benchmark/state` exports admission/client identities, outstanding bytes, preparation count, HTTP status counts and lifecycle state; it is outside performance timing.

Worker-style runtimes support:

- `HTTP_SERVER_WORKERS=<n>`

Other runtimes use their native concurrency knobs:

- `GOMAXPROCS=<n>` for Go
- `QUARKUS_HTTP_IO_THREADS=<n>` for Quarkus JVM and native

`HTTP_SERVER_WORKERS` is not a universal “CPU thread count”. Depending on the runtime, it can mean worker processes, worker threads, or Reactor Netty I/O workers. `BENCHMARK_RECEIVER_CPUS` is the container CPU budget; the concurrency knobs above control how much parallel work the HTTP stack tries to keep in flight inside that budget.

The load harness supports:

- `BASE_URL`
- `REPEATS`
- `BUILD_IMAGES`
- `BENCHMARK_WORKLOAD=standard|level4`
- `TRAFFIC_RATES`, `PREALLOCATED_VUS` and `MAX_VUS` for custom arrival rates
- `BENCHMARK_PRESET=strict-1|custom`
- `BENCHMARK_FAIRNESS_PROFILE=strict-1|fixed-envelope|idiomatic`
- `BENCHMARK_ENFORCE_PYTHON_RUST_CONFIRM_PARITY=0|1`
- `BENCHMARK_VALIDATE_ONLY=0|1`
- `VUS`
- `DURATION`
- `RATE`
- `WARMUP_DURATION`
- `LMT_PERCENT`
- `BLOCKED_IP_PERCENT`
- `BENCHMARK_RECEIVER_CPUS`
- `BENCHMARK_RECEIVER_MEMORY`
- `BENCHMARK_RECEIVER_STOP_GRACE_SECONDS=40` (runner requires drain time plus 10 seconds)
- `BENCHMARK_KAFKA_CPUS`
- `BENCHMARK_KAFKA_MEMORY`
- `BENCHMARK_RECEIVER_CPUSET`
- `BENCHMARK_KAFKA_CPUSET`

The standard `strict-1` preset uses the same seven receivers and unfiltered traffic in all three modes. Kafka settings apply only when Kafka is enabled.

- `BENCHMARK_DELIVERY_MODE=confirm` by default, or `enqueue` or `http-only`
- `BENCHMARK_KAFKA_ACKS=1`
- `BENCHMARK_FAIRNESS_PROFILE=strict-1`
- `HTTP_SERVER_WORKERS=1`
- `GOMAXPROCS=1`
- `QUARKUS_HTTP_IO_THREADS=1`
- `BENCHMARK_KAFKA_PRODUCER_POOL_SIZE=1`
- `BENCHMARK_KAFKA_TOPIC=bids-strict-1` unless you set a topic explicitly
- `BENCHMARK_KAFKA_TOPIC_PARTITIONS=1`
- `BENCHMARK_KAFKA_RETRIES=0`
- `LMT_PERCENT=0`
- `BLOCKED_IP_PERCENT=0`

This is now the default benchmark preset. It also uses a strict-compatible default service set: Quarkus JVM, Quarkus native, Go, Rust, Python/FastAPI, Spring WebFlux, and Node/Fastify. `spring-virtual-receiver` is intentionally excluded because Spring virtual threads do not expose a clean one-HTTP-lane control; if you explicitly include it with `BENCHMARK_PRESET=strict-1`, the runner fails before building or starting receivers. The preset uses `bids-strict-1` by default so old local `bids` topics with three partitions do not block normal strict runs. The runner still inspects the effective Kafka topic after broker startup and fails before benchmarking if the selected topic is wider than one partition.

`BENCHMARK_PRESET=custom` keeps the runner in manual mode. Use it for producer-pool experiments, fire-and-forget enqueue or fixed resource-envelope comparisons.

When `BENCHMARK_PRESET=custom` and `BENCHMARK_FAIRNESS_PROFILE=fixed-envelope` or `idiomatic` is used, the matrix runner derives a default parallelism from `BENCHMARK_RECEIVER_CPUS` and exports:

- `HTTP_SERVER_WORKERS=ceil(BENCHMARK_RECEIVER_CPUS)`
- `GOMAXPROCS=ceil(BENCHMARK_RECEIVER_CPUS)`
- `QUARKUS_HTTP_IO_THREADS=ceil(BENCHMARK_RECEIVER_CPUS)`

In those profiles it also defaults `BENCHMARK_KAFKA_PRODUCER_POOL_SIZE=2`, `BENCHMARK_KAFKA_TOPIC_PARTITIONS=3`, and `BENCHMARK_KAFKA_RETRIES=5`.

Spring WebFlux maps `HTTP_SERVER_WORKERS` to Reactor Netty’s `reactor.netty.ioWorkerCount` so its event-loop parallelism stays explicit in the matrix.

`spring-virtual-receiver` runs Spring MVC with `spring.threads.virtual.enabled=true`. Spring Boot notes that thread-pool tuning properties do not apply once virtual threads are enabled, so this lane relies on the container CPU limit rather than a service-level worker-count knob.

Kafka producer tuning should be kept aligned across compared services where the client library allows it. This repo now treats these as the baseline producer knobs:

- `BENCHMARK_KAFKA_TOPIC`
- `BENCHMARK_KAFKA_LINGER_MS`
- `BENCHMARK_KAFKA_BATCH_BYTES`
- `BENCHMARK_KAFKA_REQUEST_TIMEOUT_MS`
- `BENCHMARK_KAFKA_RETRY_BACKOFF_MS`
- `BENCHMARK_KAFKA_RETRIES`

The Java, Go, Rust, and Spring lanes support explicit retry count and retry backoff. `aiokafka` exposes retry backoff but not a fixed retry-count knob, so the Python lane still uses `BENCHMARK_KAFKA_REQUEST_TIMEOUT_MS` as its retry budget. KafkaJS does not expose the same cross-request batching controls as the Java, Go, Rust, and aiokafka clients, so the Node lane applies the shared request timeout and retry tuning but can only approximate the rest.

## Fairness Profiles

Do not confuse "same environment variables" with fairness. The same values can create different runtime topologies:

- Python and Node use `HTTP_SERVER_WORKERS` as OS worker processes, and each process creates its own Kafka producer.
- Rust uses `HTTP_SERVER_WORKERS` as Actix worker threads inside one process and uses `BENCHMARK_KAFKA_PRODUCER_POOL_SIZE` for producer slots.
- Go uses `GOMAXPROCS` for scheduler parallelism and currently has one process-level Kafka writer.
- Quarkus and Spring lanes use one process with configurable Java `KafkaProducer` pools.
- Spring virtual threads intentionally do not map cleanly to a fixed worker-count setting.

Use one of these profiles when interpreting results:

`strict-1`

- One HTTP execution lane where the runtime allows it.
- One logical Kafka producer lane.
- One Kafka topic partition, removing client-partitioner skew from the comparison.
- Requested `BENCHMARK_KAFKA_RETRIES=0` for clients with a fixed retry-count control. Python's `aiokafka` does not expose that control, so this setting does not establish zero retries or retry parity across the matrix.
- No filtered traffic (`LMT_PERCENT=0`, `BLOCKED_IP_PERCENT=0`) in `confirm` mode, so the measured requests actually stay on the Kafka-confirm path.
- Best current profile for topology-normalized comparisons.
- Example:

```bash
BENCHMARK_PRESET=strict-1 scripts/run-benchmark-matrix.sh
```

`fixed-envelope`

- Same container CPU and memory budget for every service.
- Runtime-specific concurrency knobs default from `BENCHMARK_RECEIVER_CPUS`.
- `scripts/run-benchmark-matrix.sh` defaults `BENCHMARK_KAFKA_PRODUCER_POOL_SIZE=2` for lanes that support explicit producer slots.
- Good for "what performs best inside this resource envelope" comparisons, but not a pure language or framework comparison.

`idiomatic`

- Each lane uses the most natural production-ish shape inside the same CPU and memory budget.
- This can be useful, but it must be labeled clearly because worker and producer topology may differ materially.

Do not publish a whole-matrix `strict-2` profile until every lane has an explicit and documented way to expose two logical Kafka producer lanes or a defensible equivalent. Under `fixed-envelope`, Rust and the Java lanes default to `BENCHMARK_KAFKA_PRODUCER_POOL_SIZE=2`, Python and Node get one producer per worker process, and Go still uses one process-level writer. That is a valid fixed-envelope experiment, not a strict whole-matrix producer-normalized result.

For Python/Rust `confirm` runs, the matrix fails fast unless `BENCHMARK_FAIRNESS_PROFILE=strict-1`, `HTTP_SERVER_WORKERS=1`, `BENCHMARK_KAFKA_PRODUCER_POOL_SIZE=1`, `BENCHMARK_KAFKA_RETRIES=0`, and `BENCHMARK_KAFKA_TOPIC_PARTITIONS=1`. You can disable that protection with `BENCHMARK_ENFORCE_PYTHON_RUST_CONFIRM_PARITY=0`, but then the result is explicitly not an apples-to-apples throughput comparison. The `strict-1` preset leaves this protection on.

The `strict-1` fairness profile requires one HTTP lane in every mode, even with the custom preset. Kafka modes also require one producer lane, one partition and zero requested retries for clients with a fixed retry count. Before timing, the runner reads `/benchmark/runtime` from each serving process, including every Node and Python worker. It checks telemetry settings, Kafka client configuration, parallelism, producer counts, kernel and Docker limits, queue bounds, deadlines and native or JVM heap settings. It verifies the partition count against the broker for every Kafka profile. Retry algorithms can still differ across clients. The conformance gate tests failure handling separately.

## Kafka Publish Mechanics By Lane

In every lane, `enqueue` returns success once the receiver owns an immutable record in its bounded pipeline. The client may finish before the HTTP response, but only `confirm` waits for the client outcome within the HTTP deadline. A background dispatcher submits each admitted record separately and retains ownership until the client reports an outcome. Batching and retries depend on the Kafka client. The runtime report distinguishes supported controls, constructor arguments and settings read back from the client.

| lane | client library | app payload before send | enqueue behavior | `confirm` waits for | client-side batching and queueing notes | notable caveat |
|---|---|---|---|---|---|---|
| `quarkus-receiver`, `quarkus-receiver-native` | Java `KafkaProducer` pool | owned compact `byte[]` value/key | bounded receipt, then background dispatch | pipeline client outcome from producer callback/failure | Java batching/retry knobs and producer-pool setting | Same application code, distinct JVM/native packaging |
| `spring-receiver` | Java `KafkaProducer` pool | owned compact `byte[]` value/key | bounded receipt, then background dispatch | pipeline client outcome bridged into Reactor | Java batching/retry knobs and producer-pool setting | Reactive HTTP integration remains part of the measured path |
| `spring-virtual-receiver` | Java `KafkaProducer` pool | owned compact `byte[]` value/key | bounded receipt, then background dispatch | pipeline client outcome joined on virtual thread | Java batching/retry knobs and producer-pool setting | Virtual threads do not change the client guarantee |
| `go-receiver` | `segmentio/kafka-go` `Writer` | owned compact `[]byte` value/key | bounded receipt, then background dispatch | `Completion` callback or immediate dispatch error | SDK batch-record cap is `min(pipeline max records, 100)`; byte/timeout controls remain client-specific | Async `WriteMessages(...)` returning nil proves queueing, not delivery; the handler waits on the tracked receipt |
| `rust-receiver` | `librdkafka` `FutureProducer` | owned compact `Vec<u8>` value/key | bounded receipt, then background dispatch | tracked delivery future or immediate SDK failure | librdkafka batching/retry/queue settings | SDK queue acceptance and receiver admission remain distinct |
| `python-receiver` | `aiokafka` `AIOKafkaProducer` | owned compact `bytes` value/key | bounded receipt, then background dispatch | tracked `send`/delivery-future outcome | aiokafka batch/linger/backoff settings | No equivalent fixed retry-count control |
| `node-receiver` | KafkaJS producer | owned compact `Buffer` value/key | bounded receipt, then background dispatch | tracked KafkaJS `send()` promise | No equivalent shared linger/batch-size control | Promise rejection is tracked; unsupported linger/batch/pool controls remain explicit |

Read this table before inferring language quality from `confirm` mode. Once Kafka confirmation stays in the request path, you are benchmarking runtime plus Kafka client behavior plus broker interaction, not just HTTP/framework cost.

## HTTP Execution Model By Lane

The receivers use different execution models. Some handlers return reactive types, some block, and others rely on multiple processes, event loops or thread pools. These differences affect the measured request path. The table shows the default topology. Check each receiver’s `*-runtime.json` file for the settings observed during your run.

| lane | HTTP/runtime model | default service topology in this repo | Kafka publish shape in request path | what the request is actually waiting on in `confirm` | why it can behave differently |
|---|---|---|---|---|---|
| `python-receiver` | FastAPI/Uvicorn asyncio | supervisor plus configured worker processes; producer per Kafka worker | synchronous owned receipt; background async dispatcher | async wait on pipeline receipt's client outcome | Worker processes multiply producer instances |
| `node-receiver` | Fastify/Node event loop | configured cluster workers; producer per Kafka worker | synchronous owned receipt; background async dispatcher | event-loop wait on pipeline receipt's client outcome | Process count and client concurrency both affect the path |
| `rust-receiver` | Actix/Tokio async | configured Actix workers; shared producer pool | owned receipt; background dispatch | async wait on pipeline receipt's client outcome | Worker threads share process/producer state |
| `go-receiver` | Gin/goroutines | one process; `GOMAXPROCS` scheduler parallelism | owned receipt; background dispatch | handler wait on pipeline receipt's client outcome | Scheduler limit does not imply a total thread count |
| `quarkus-receiver`, `quarkus-receiver-native` | RESTEasy Reactive `Uni<Response>` | configured I/O parallelism; application producer pool | owned receipt/future bridged into `Uni` | reactive wait on pipeline receipt's client outcome | JVM/native runtime costs differ |
| `spring-receiver` | WebFlux `Mono<ResponseEntity<?>>` | configured Netty I/O workers; application producer pool | owned receipt/future bridged into Reactor | Reactor wait on pipeline receipt's client outcome | Reactive waiting does not remove Kafka completion cost |
| `spring-virtual-receiver` | MVC/virtual threads | virtual request threads; application producer pool | owned receipt/future | joined pipeline receipt's client outcome | No equivalent explicit server worker-count control |

The practical takeaway is simple:

- `async`, `reactive`, `virtual-thread`, and `blocking` are not interchangeable labels.
- A higher `confirm` score can come from better producer/runtime interaction even when `http-only` is worse.
- A lower `confirm` score does not automatically mean the language is slower; it can mean that this lane parks more expensively, exposes callback overhead, or keeps less useful work in flight.

The local benchmark broker also supports these topic and broker knobs:

- `BENCHMARK_KAFKA_TOPIC_PARTITIONS=<n>`
- `BENCHMARK_KAFKA_TOPIC_REPLICATION_FACTOR=<n>`
- `BENCHMARK_KAFKA_TOPIC_MIN_ISR=<n>`
- `BENCHMARK_KAFKA_TOPIC_RETENTION_MS=<n>`
- `BENCHMARK_KAFKA_TOPIC_MAX_MESSAGE_BYTES=<n>`
- `BENCHMARK_KAFKA_BROKER_NUM_NETWORK_THREADS=<n>`
- `BENCHMARK_KAFKA_BROKER_NUM_IO_THREADS=<n>`
- `BENCHMARK_KAFKA_SOCKET_REQUEST_MAX_BYTES=<n>`

The default local Docker stack is still a single-broker Kafka cluster. That makes it easier to benchmark consistently, but it also means replication-factor settings above `1` only make sense in a different deployment topology.

End-to-end sinker runs also support:

- `SINKER_DLQ_ENABLED=true|false`

## Traffic surge benchmark

Use the [traffic surge benchmark](../QUICKSTART.md#performance-testing) to compare latency and recovery under the same traffic schedule. The standard throughput tests measure how many requests complete at fixed concurrency.

- Run all seven strict-1 receivers in `confirm` mode with one partition, one producer lane, `acks=1`, no intentional filtering and the default resource budgets. The runner requests 0 ms linger and a batch size of 131,072 bytes. Go uses its 1 ns minimum approximation. KafkaJS lacks both shared controls. Inspect the reported settings for each client.
- k6 uses 400 preallocated virtual users with no growth. Each 90-second window holds 3,000 requests/s for 45 seconds, ramps up for 5 seconds, holds 4,500/s for 10 seconds, ramps down for 5 seconds and holds 3,000/s for 25 seconds. This schedules 292,500 arrivals across the [eleven phases](../README.md#variable-traffic-and-recovery).
- First calibrate against a temporary counting responder on the receiver host with one warm-up and one measurement. Use loopback locally or the same private network path as receiver traffic on [two AWS instances](AWS_LEVEL4.md). Verify independent request counts and require each phase within 1% of its planned volume.
- Warm each receiver twice for 10 seconds at 3,000/s on the same process. Retain initial conditioning misses in `*-condition.json`. The second warm-up must achieve 2,970–3,030 requests/s for 9.9–10.1 seconds with full acceptance and no warnings or reported drops. Exclude both warm-ups from measured work.
- Run three measurements per receiver. Require peak and final starts within 1% of target, valid timing, full acceptance, zero measured drops and successful delivery and drain. Preserve failed windows. Report latency before, during and after the surge. Passing the workload establishes neither a latency guarantee nor a capacity limit.
- Use a fresh Kafka topic. The runner checks that the initial log end is zero and that the final offset matches successful producer completions, including warm-ups. This checks aggregate volume only.

## Sustained load

The [local sustained campaign](../README.md#sustained-load-at-5-ms-p99) runs k6, a warmed receiver and Kafka on a single host. The [experimental AWS campaign](AWS_SUSTAINED.md) runs k6 on a separate host. Both test the seven `strict-1` receivers individually. These are Quarkus JVM, Quarkus Native, Go, Rust, Python FastAPI, Spring WebFlux and Node.js Fastify. Spring MVC with virtual threads is outside this profile.

Both campaigns use the [surge benchmark's](#traffic-surge-benchmark) unfiltered payload and Kafka settings, with 400 fixed k6 virtual users. Each receiver has 2 CPUs and 768 MiB. Kafka has 2 CPUs and 1 GiB. Confirm mode waits for the leader acknowledgement with one partition and one producer lane. The runner requests 0 ms linger and a 131,072-byte batch. Check each client's effective settings, particularly Go's 1 ns minimum and KafkaJS's lack of both controls. Keep the checkout unchanged throughout the campaign.

The optional local `--h2o-only` and [AWS `--run-h2o-only`](AWS_SUSTAINED.md#run-c--h2o-only) trials apply these controls and scoring rules to C with one H2O event loop and one librdkafka producer. Both use port 8079. AWS also binds the receiver to the private target address for k6. Each produces a separate report covering C + H2O alone.

**Schedule.** Run each receiver once in the order above. Schedule independent arrivals at **8,000 requests/s for three minutes** per receiver. The seven measured windows total 21 minutes. Calibration and warm-ups bring scheduled traffic to 31 minutes 30 seconds locally and 32 minutes 40 seconds on AWS. Allow additional time for setup, builds, conformance, drain and cleanup.

Before each measurement, warm the counting responder for 10 seconds at 3,000 requests/s, then check k6 for one minute at 10,000 requests/s. The independent count must agree and the minute must pass. Local trials calibrate over loopback before conformance checks. AWS runs an initial 70-second route check before any builds and recalibrates over the private route after each receiver's conformance checks.

Start a fresh broker and receiver, check the actual image and runtime controls, then condition and warm the process twice for 10 seconds at 3,000 requests/s as in the surge test. Only the second warm-up must qualify. Exclude both from measured latency.

**Scoring.** Group requests by their start time in consecutive 60-second intervals. Include late completions in their original minute. Each minute must have p99 HTTP duration ≤ 5 ms, starts within 1% of schedule and activity within 600 ms of both ends. Require HTTP 200 for every request, zero dropped or unfinished iterations, reconciled admissions, Kafka completions and log offsets, successful drain and no container restarts. A single slow minute fails the trial even when the overall p99 passes.

**Outcomes.** A qualified trial that meets the target earns `PASS`. A qualified miss earns `FAIL`. Both let the next receiver proceed. A `COMPLETE` campaign has a score for every scheduled receiver, including any failures. This comparison describes the observed load on each setup. One pass cannot establish capacity, failure order or repeatability.

Dropped starts leave a trial unscored. The campaign can record `RECEIVER_HOLD` and continue to the next receiver's calibration even if a minute falls below 475,200 starts. Add up the shortfalls below that floor across all three minutes. The reported drops must cover that sum, and starts plus drops must be within 1% of the full schedule. Each minute must still meet the timing checks and stay at or below 484,800 starts.

Continuation also requires a documented k6 threshold exit, HTTP 200 for every start and successful calibration, delivery, resource and cleanup checks. The drop count alone cannot identify the cause. If all scheduled trials finish and any receiver has `RECEIVER_HOLD`, the campaign reports `PARTIAL` and exits nonzero.

Shared or ambiguous failures stop the campaign with `HOLD`. Earlier outcomes are retained and later receivers are marked `NOT_RUN`. Examples include unreliable timing, failed calibration, missing evidence, unsettled delivery and unhealthy containers. The same applies if Kafka averages at least 1.8 CPUs, reaches 95% of its memory budget in a sample or reports throttling for at least 1% of the requested duration. Check the affected trial's `matrix.log` before retrying.

**Reading the output.** By default, each local campaign gets a new private directory under `~/.local/state/rtb-ingress-benchmark`. Set `OUT_DIR` to another parent outside the checkout if needed. `campaign.json` records the schedule, observations and per-receiver outcomes. Per-trial `runs.csv` and `trial.json` use CPU counters through settlement and report receiver and Kafka memory separately. The first, last, average and highest Docker samples describe the measured window through settlement. Short spikes can escape sampling. These values cover the whole container and cannot identify JVM heap usage or GC pauses. The runner does not add results to the published dashboard.

### Local Go producer diagnostics

Use `python3 -m scripts.go_kafka_diagnostic --check` to validate the two configurations without starting traffic. On a quiet local host, use `python3 -m scripts.go_kafka_diagnostic --run` to compare Kafka confirmation at 10,000 requests/s. The four three-minute trials request 0, 1, 1 and 0 ms linger in that order. Go maps zero to 1 ns. Both settings keep the 100-record cap, 128 KiB batch limit, 400 fixed VUs and 5 ms HTTP p99 requirement in every minute. Each trial uses the sustained calibration, warm-up and delivery checks.

Open the printed `comparison.json` to compare each pair. Positive throughput differences favour 1 ms. Negative p99 differences mean lower latency with 1 ms. A failed minute stays visible even if the second trial passes. A `HOLD` stops the sequence and withholds paired differences.

The `producer` measurements exclude warm-up. `batch_records.histogram[n]` counts acknowledged batches containing exactly `n` records. `queue_us` measures each record from entry into the writer until its produce request starts, including metadata lookup, batching and scheduling. `ack_us` measures each batch's transport round trip through the broker response. Timing p99 values are histogram upper bounds. A null bound means the percentile exceeded the last bucket. These instrumented trials measure the effect of linger at one offered rate and cannot establish maximum throughput.

## Execution Rules

- Compare only one benchmark mode at a time.
- Keep Kafka topology, topic configuration, and downstream consumers constant across compared services.
- Run at least one warmup and at least three measured runs.
- Keep the receiver and Kafka resource budgets fixed across compared services.
- Label the benchmark preset (`strict-1` or `custom`) before publishing or comparing rankings.
- Label the fairness profile (`strict-1`, `fixed-envelope`, or `idiomatic`) before publishing or comparing rankings.
- Keep Python/Rust `confirm` comparisons under the default guardrails unless you are deliberately running a non-normalized topology experiment.
- Do not call a `confirm` result a language-speed result unless you have also shown compatible `http-only` and producer-normalized evidence.
- For sinker or end-to-end runs, record whether DLQ was enabled.
- Record p50, p95, p99, throughput, non-2xx/non-204 responses, and resource usage.
- Do not compare results across different hardware without saying so explicitly.
- Do not leave historical winners in docs without the date and the run metadata.
- Do not promote a result captured from a dirty worktree. Dirty runs are useful for upgrade reconnaissance, not published baselines.

## Default Workflow

Build and run the matrix with the conservative defaults:

```bash
scripts/run-benchmark-matrix.sh
```

That is equivalent to:

```bash
BENCHMARK_PRESET=strict-1 scripts/run-benchmark-matrix.sh
```

The default local resource budget is:

- receiver: `2.0` CPUs and `768m`
- Kafka: `2.0` CPUs and `1g`

Measure asynchronous admission with standard leader acknowledgements.

```bash
BENCHMARK_DELIVERY_MODE=enqueue scripts/run-benchmark-matrix.sh
```

Use the custom preset for fire-and-forget ingress.

```bash
BENCHMARK_PRESET=custom BENCHMARK_DELIVERY_MODE=enqueue BENCHMARK_KAFKA_ACKS=0 scripts/run-benchmark-matrix.sh
```

Run HTTP-only mode explicitly:

```bash
BENCHMARK_DELIVERY_MODE=http-only scripts/run-benchmark-matrix.sh
```

Run a single target manually with k6:

```bash
BASE_URL=http://localhost:8072 VUS=200 DURATION=45s k6 run k6/load-test.js
```

Results generated by the runner are written under `results/<timestamp>/` and include:

- per-run k6 summaries
- per-run Docker stats for the receiver and Kafka when Kafka is part of the mode
- `runs.csv`
- `summary.csv`
- `summary.md`
- `summary.json`
- `mode-comparison.csv` when the collator finds a compatible run in the opposite delivery mode

The runner records the Quarkus platform version and git dirty state in `run-meta.txt`;
the collator carries that into `summary.md` and `summary.json`. Published site refreshes
reject explicit dirty snapshots. Legacy result summaries that predate `git_dirty` fall
back to the committed `site-data.json` snapshot when available; use
`BENCHMARK_SITE_ALLOW_LEGACY_UNKNOWN_DIRTY=1` only when intentionally preserving a
pre-metadata published result without that fallback. Do not use
`BENCHMARK_SITE_ALLOW_DIRTY_PUBLISH=1` for legacy unknown metadata.

### Measurement boundaries

Use a local Docker Unix socket. The runner waits for each worker to settle after warm-up and each k6 window. It reconciles HTTP 200 counts against new admissions and successful client completions for Kafka modes, then checks the final drain. HTTP-only has zero Kafka admissions. The per-window counts in `runs.csv` exclude warm-up.

For `cpu_method=counter-through-settlement`, each window uses the change in Docker CPU time from just before k6 until receiver work settles. Efficiency divides HTTP requests by the receiver and broker CPU seconds combined, excluding the load generator. CLI samples supply memory and peak CPU diagnostics. Historical runs used sampled CPU percentages. Compare only like methods.

The collated summary includes raw throughput and normalized views.

- `req/s / receiver CPU limit`
- `req/s / receiver GiB limit`
- `req/s / measured stack avg core`
- `req/s / measured stack avg GiB`
- estimated Kafka-added latency when a matching `http-only` or Kafka-enabled comparison run exists
