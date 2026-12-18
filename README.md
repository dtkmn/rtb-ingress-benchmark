<p>
  <img src="site/src/assets/brand/rtb-ingress-icon.svg" alt="RTB Ingress Benchmark icon" width="72" height="72" />
</p>

# **RTB Ingress Benchmark Harness**

A living benchmark harness for RTB-style ingress services across popular backend runtimes and frameworks.

**Level 4** compares how seven receivers handle the same surge from 3,000 to 4,500 requests/s and recover at 3,000/s. Each HTTP success waits for the Kafka leader's acknowledgement.

For comparisons, [set up two AWS instances](docs/AWS_LEVEL4.md) so k6 has its own CPU and memory. From a clean, published checkout, the following command starts both hosts, collects results and cleans up. Budget about **US$0.83 per hour** in Northern Virginia before extras.

```bash
python3 scripts/run-aws-level4.py --run
```

Use the [local quickstart](QUICKSTART.md#performance-testing) to check your setup without AWS charges. The [standard commands](#run-the-benchmark-from-a-fresh-checkout) measure throughput at fixed concurrency.

## Published historical snapshots

The July 2026 snapshots used the revisions and controls shown below, with average CPU use from periodic samples. The [current benchmark](QUICKSTART.md#performance-testing) defaults to `strict-1` in all three modes and measures CPU seconds from cumulative counters. Compare historical rankings only within each snapshot.

The source of truth for the published dashboard is `site/src/data/site-data.json`.
Local runs under `results/` are scratch data until their snapshot IDs are explicitly promoted through `site/src/data/published-snapshots.json`.

| Mode | Published snapshot | Git SHA | Primary metric | Current published top result |
|------|--------------------|---------|----------------|------------------------------|
| `confirm` | 2026-07-03 (`20260703-225123`, strict-1) | `271b287` | `req/s / measured stack avg core` | Rust / Actix, 25949.22 req/s/core |
| `http-only` | 2026-07-04 (`20260704-152658`, fixed-envelope) | `eabb0d0` | `req/s / measured stack avg core` | Rust / Actix, 47233.18 req/s/core |
| `enqueue` | 2026-07-04 (`20260704-162801`, fixed-envelope) | `eabb0d0` | `req/s / measured stack avg core` | Rust / Actix, 27254.87 req/s/core |

Latest published `confirm` ranking (`20260703-225123`, strict-1):

| Rank | Service | `req/s / measured stack avg core` | Raw `req/s avg` | p95 avg |
|-----:|---------|----------------------------------:|----------------:|--------:|
| 1 | Rust / Actix | 25949.22 | 7282.62 | 17.69 ms |
| 2 | Spring WebFlux | 16441.36 | 7066.73 | 18.32 ms |
| 3 | Quarkus JVM | 14680.41 | 6673.32 | 19.46 ms |
| 4 | Go / Gin | 14204.53 | 6917.08 | 19.73 ms |
| 5 | Quarkus Native | 12178.90 | 6254.72 | 20.98 ms |
| 6 | Python / FastAPI | 8655.38 | 5834.24 | 21.57 ms |
| 7 | Node / Fastify | 3521.52 | 6358.03 | 21.31 ms |

Published snapshot controls:

- **Workload:** `100` VUs for `30s` with `10s` warmup
- **Budget:** receiver `2.0 CPU / 768m`, Kafka `2.0 CPU / 1g`
- **Strict `confirm`:** `BENCHMARK_PRESET=strict-1`, one HTTP lane, one producer lane, one Kafka partition, topic `bids-strict-1`, retries `0`; excludes `spring-virtual-receiver`
- **Latest strict `confirm` metadata:** `git_dirty=false`, Quarkus platform `3.37.1`, Docker `29.6.1`, Compose `5.1.4`
- **`http-only` and `enqueue`:** `BENCHMARK_PRESET=custom`, `BENCHMARK_FAIRNESS_PROFILE=fixed-envelope`, derived parallelism `2`, producer pool `2`, topic `bids` with `3` partitions; includes all 8 receiver lanes
- **Latest fixed-envelope metadata:** `git_dirty=false`, Quarkus platform `3.37.1`, Docker `29.6.1`, Compose `5.3.0`
- **Kafka tuning:** `linger=10ms`, `batch=131072`, `request_timeout=5000ms`, `retry_backoff=100ms`; `confirm` uses `acks=1`, `enqueue` uses `acks=0`
- **Promotion gate:** a local result is not dashboard-published unless its ID is listed in `site/src/data/published-snapshots.json`

Current published takeaways:

- In the latest published strict-1 `confirm` run, Rust led the primary CPU-normalized result at 25949.22 req/s/core and also led raw throughput at 7282.62 req/s.
- Spring WebFlux stayed strong in second at 16441.36 req/s/core; Quarkus JVM ranked third by CPU-normalized efficiency at 14680.41 req/s/core even though Go had higher raw throughput.
- In the latest published fixed-envelope `http-only` run, Rust led both CPU-normalized capacity at 47233.18 req/s/core and raw throughput at 39292.74 req/s.
- In the latest published fixed-envelope `enqueue` run, Rust led both CPU-normalized capacity at 27254.87 req/s/core and raw throughput at 37529.38 req/s; Quarkus JVM ranked second by CPU-normalized efficiency at 17280.18 req/s/core.
- The matched July 4 `http-only` -> `enqueue` delta shows Rust retained 95.51% of raw HTTP-only throughput, Quarkus JVM retained 88.22%, and Node retained 55.15%. That is the point: Kafka-path behavior is not the same question as pure HTTP framework overhead.
- The published set is still mode-specific: `confirm` is the July 3 strict-1 run at `271b287`, while `http-only` and `enqueue` are the July 4 fixed-envelope runs at `eabb0d0`. Do not collapse them into one universal winner.

Publishing policy:

- Local runs are exploratory by default and should not be treated as published baselines automatically.
- Promote a run only when there is a meaningful trigger such as a major runtime/framework upgrade, a request-path change, a Kafka/client tuning change, a new service, or a benchmark-method change.
- Update the published snapshot only when the result is trusted, comparable enough to interpret, and worth calling out.

For the published snapshot data, see the GitHub Pages dashboard and the committed dashboard data snapshot in `site/src/data/site-data.json`. For the rules behind these runs, see [docs/BENCHMARK_CONTRACT.md](docs/BENCHMARK_CONTRACT.md). For the timeline, local exploratory notes, and publication policy, see [docs/BENCHMARK_HISTORY.md](docs/BENCHMARK_HISTORY.md). For the manual MCP-backed seeded API proof, see [docs/MCP_ZAP_SECURITY_GATE.md](docs/MCP_ZAP_SECURITY_GATE.md).

## **1\. What the benchmark measures**

The harness measures HTTP throughput, latency and resource use for synthetic real-time bidding (RTB) requests after warmup. It excludes startup, auction decisions and downstream database writes.

## **2\. Delivery modes**

Each receiver validates `POST /bid-request` and applies the same filters. A valid request with `device.lmt=1` or a `device.ip` starting with `10.10.` returns HTTP 204 without producing a Kafka record. For other valid requests, the meaning of HTTP 200 depends on the mode.

| Mode | What has completed when the receiver returns HTTP 200? |
|---|---|
| `confirm` (default) | The Kafka client has reported success after the partition leader acknowledged the record. |
| `enqueue` | The receiver has accepted the record into its bounded local queue. Kafka delivery can still fail. |
| `http-only` | The request has passed validation and filtering. The receiver skips Kafka. |

The standard Kafka modes both use `acks=1`. Only `confirm` waits for the acknowledgement before returning success.

## **3\. Example load request**

[k6](k6/load-test.js) generates synthetic JSON using a [small subset of OpenRTB](schema/rtb-receiver-v1.schema.json). Send `Content-Type: application/json` and include `id`, `device` and at least one of `site` or `app`. Unknown fields return HTTP 400.

```json
{
  "id": "req-1-0",
  "site": { "id": "site-1", "domain": "cnn.com" },
  "device": {
    "ip": "1.2.2.1",
    "ua": "Mozilla/5.0 (Macintosh; Intel Mac OS X 14_0)",
    "lmt": 0
  }
}
```

## **4\. Architecture Overview**

### System Design

The diagram includes optional components. The standard benchmark sends k6 requests directly to one receiver at a time and leaves the sinker, database and monitoring off.

```mermaid
graph TB
    subgraph "Load Balancer / Ingress"
        LB[Load Balancer<br/>Port 8070-8078]
    end
    
    subgraph "Receiver Layer - High Throughput HTTP Services"
        QR[Quarkus Receiver JVM<br/>:8070]
        QRN[Quarkus Receiver Native<br/>:8071]
        GR[Go Receiver<br/>:8072]
        RR[Rust Receiver<br/>:8073]
        PR[Python Receiver<br/>:8075]
        SR[Spring Receiver WebFlux<br/>:8076]
        SVR[Spring Receiver VT<br/>:8078]
        NR[Node Receiver<br/>:8077]
    end
    
    subgraph "Message Queue"
        K[Apache Kafka KRaft<br/>Topic: bids<br/>3 partitions<br/>No ZooKeeper!]
    end
    
    subgraph "Stream Processing"
        QS[Quarkus Sinker<br/>:8074<br/>Kafka Streams]
    end
    
    subgraph "Data Storage"
        PG[(PostgreSQL<br/>Database)]
    end
    
    subgraph "Observability Stack"
        P[Prometheus<br/>:9090<br/>Metrics]
        G[Grafana<br/>:3000<br/>Dashboards]
        J[Jaeger<br/>:16686<br/>Distributed Tracing]
    end
    
    subgraph "Management Tools"
        KD[Kafdrop<br/>:9000<br/>Kafka UI]
    end
    
    LB --> QR
    LB --> QRN
    LB --> GR
    LB --> RR
    LB --> PR
    LB --> SR
    LB --> SVR
    LB --> NR
    
    QR -->|Reactive Messaging| K
    QRN -->|Reactive Messaging| K
    GR -->|Kafka Producer| K
    RR -->|Kafka Producer| K
    PR -->|Kafka Producer| K
    SR -->|Kafka Producer| K
    SVR -->|Kafka Producer| K
    NR -->|Kafka Producer| K
    
    K --> QS
    QS -->|Persist| PG
    
    QR -.->|Metrics| P
    QRN -.->|Metrics| P
    GR -.->|Metrics| P
    RR -.->|Metrics| P
    QS -.->|Metrics| P
    
    QR -.->|Traces| J
    QRN -.->|Traces| J
    QS -.->|Traces| J
    
    P --> G
    K -.->|Monitor| KD
    
    style QR fill:#4695eb
    style QRN fill:#4695eb
    style GR fill:#00ADD8
    style RR fill:#f74c00
    style K fill:#231F20
    style QS fill:#4695eb
    style PG fill:#336791
    style P fill:#e6522c
    style G fill:#f46800
    style J fill:#60d0e4
    style KD fill:#0c0c0c
```

### Service Comparison

| Service | Port | Technology | Role |
|---------|------|------------|------|
| **quarkus-receiver** | 8070 | Quarkus JVM + Alpine JRE | JVM receiver baseline |
| **quarkus-receiver-native** | 8071 | Quarkus Native (GraalVM) | Native-image receiver baseline |
| **go-receiver** | 8072 | Go + Gin | Go receiver baseline |
| **rust-receiver** | 8073 | Rust + Actix | Rust receiver baseline |
| **python-receiver** | 8075 | Python + FastAPI | Python receiver baseline |
| **spring-receiver** | 8076 | Spring Boot 4 + WebFlux | Reactive Spring receiver baseline |
| **spring-virtual-receiver** | 8078 | Spring Boot 4 + MVC + virtual threads | Blocking Spring receiver baseline |
| **node-receiver** | 8077 | Node 24 + Fastify | JavaScript/TypeScript receiver baseline |
| **quarkus-sinker** | 8074 | Quarkus JVM + Kafka Streams | Downstream sinker and persistence stage |

**All services are built using multi-stage Dockerfiles** - no pre-build steps required!

## **5\. Quick Start**

### Prerequisites
- Docker Engine 28 or later with Docker Compose v2.17+ (or Docker Desktop with these versions). [Older engines can expose loopback ports to the local network](https://docs.docker.com/engine/network/port-publishing/).
- 4GB+ RAM recommended

### Start a local receiver

Use synthetic traffic on a trusted machine. Compose publishes TCP ports on `127.0.0.1` only. Processes on the same machine and containers on the project network can still reach the services. Leave HTTP/3 and QUIC off.

Plain `docker compose up` starts only Kafka. Name the services you need and Compose starts their dependencies automatically.

```bash
# Start the two receivers used in the examples below and their shared Kafka broker
docker compose up -d --build quarkus-receiver go-receiver

# Optional persistence through the sinker and PostgreSQL
docker compose up -d quarkus-sinker

# Build all application images without starting them
docker compose --profile receivers --profile pipeline build
```

For grouped startup, `receivers` selects all receivers, `pipeline` selects the sinker and PostgreSQL, `monitoring` selects Prometheus and Grafana, and `tools` selects Kafdrop. See the [quick start](QUICKSTART.md) for credentials and cleanup. When upgrading, remove the old project's containers with `docker compose --profile '*' down` before starting the selected services. This preserves named volumes.

### Test the Endpoints

The four JVM images retain their distroless Java base and include a pinned, standalone `httpcheck` binary from [Microcheck](https://github.com/tarampampam/microcheck). Their Dockerfiles define the health checks, so Docker Compose inherits them without Java helper classes or a shell. The probe checks the existing HTTP readiness endpoint; Kubernetes continues to use its own HTTP probes. Rebuild the images after changing their health-check configuration.

```bash
# Test Quarkus JVM receiver
curl --noproxy '*' -X POST http://127.0.0.1:8070/bid-request \
  -H "Content-Type: application/json" \
  -d '{"id":"test123","site":{"domain":"example.org"},"device":{}}'

# Test Go receiver
curl --noproxy '*' -X POST http://127.0.0.1:8072/bid-request \
  -H "Content-Type: application/json" \
  -d '{"id":"test456","site":{"domain":"example.org"},"device":{}}'
```

### Optional monitoring

Start Prometheus with `docker compose up -d prometheus` or Kafdrop with `docker compose up -d kafdrop`. Grafana requires login and a `GRAFANA_ADMIN_PASSWORD` secret. Follow the [monitoring instructions](QUICKSTART.md#access-monitoring) before enabling it.

## **6\. Kubernetes Deployment**

The [Helm chart](helm/rtb-ingress-benchmark) provides a sample Kubernetes deployment. Review the [credentials, image pull policy and resource limits](helm/rtb-ingress-benchmark/values.yaml) before installation.

### Prerequisites
- Kubernetes cluster (kind, minikube, EKS, AKS, GKE)
- Helm 3.x
- kubectl configured

### Deploy with Helm

```bash
# Create namespace
kubectl create namespace adtech-demo

# Install the Helm chart
helm install rtb-ingress-benchmark ./helm/rtb-ingress-benchmark \
  --namespace adtech-demo

# Check deployment status
kubectl get pods -n adtech-demo

# Access services (using port-forward for local clusters)
kubectl port-forward -n adtech-demo svc/quarkus-receiver 8070:8070
kubectl port-forward -n adtech-demo svc/prometheus 9090:9090
kubectl port-forward -n adtech-demo svc/grafana 3000:3000
kubectl port-forward -n adtech-demo svc/jaeger 16686:16686
```

### Deploy with ArgoCD (GitOps)

```bash
# Install ArgoCD (if not already installed)
kubectl create namespace argocd
kubectl apply -n argocd -f https://raw.githubusercontent.com/argoproj/argo-cd/stable/manifests/install.yaml

# Create ArgoCD application
kubectl apply -f - <<EOF
apiVersion: argoproj.io/v1alpha1
kind: Application
metadata:
  name: rtb-ingress-benchmark
  namespace: argocd
spec:
  project: default
  source:
    repoURL: https://github.com/dtkmn/rtb-ingress-benchmark
    targetRevision: dev
    path: helm/rtb-ingress-benchmark
  destination:
    server: https://kubernetes.default.svc
    namespace: adtech-demo
  syncPolicy:
    automated:
      prune: true
      selfHeal: true
    syncOptions:
      - CreateNamespace=true
EOF

# Access ArgoCD UI
kubectl port-forward -n argocd svc/argocd-server 8443:443
```

### Local Kubernetes with kind

```bash
# Create kind cluster with port mappings
kind create cluster --name adtech-demo --config kind-config.yaml

# Load local images into kind
kind load docker-image quarkus-receiver:benchmark-local --name adtech-demo
kind load docker-image quarkus-receiver-native:benchmark-local --name adtech-demo
kind load docker-image go-receiver:benchmark-local --name adtech-demo
kind load docker-image rust-receiver:benchmark-local --name adtech-demo
kind load docker-image quarkus-sinker:benchmark-local --name adtech-demo

# Deploy with Helm
helm install rtb-ingress-benchmark ./helm/rtb-ingress-benchmark \
  --namespace adtech-demo --create-namespace
```

### Kubernetes Observability

The Helm chart includes:
- **Prometheus**: Pod-level metrics collection with Kubernetes service discovery
- **Jaeger**: Distributed tracing for request flows (HTTP → Kafka → Database)
- **Health Checks**: Liveness and readiness probes for all services
- **Resource Limits**: Configurable CPU and memory limits

Access Jaeger UI:
```bash
kubectl port-forward -n adtech-demo svc/jaeger 16686:16686
# Open http://localhost:16686
```

### Cloud Deployment Notes

For the standard benchmark on a cloud VM, use the [single-host instructions](QUICKSTART.md#performance-testing). The Kubernetes examples below change the deployment and the measured environment.

For deploying to cloud Kubernetes (EKS, AKS, GKE):

1. **Push images to a container registry**:
   ```bash
   GIT_SHA=$(git rev-parse --short HEAD)
   docker tag quarkus-receiver:benchmark-local your-registry.io/quarkus-receiver:${GIT_SHA}
   docker push your-registry.io/quarkus-receiver:${GIT_SHA}
   ```

2. **Update `values.yaml`**:
   ```yaml
   serviceType: LoadBalancer  # or use Ingress
   applicationImagePullPolicy: IfNotPresent
   quarkusReceiver:
     image: your-registry.io/quarkus-receiver:abc1234
   ```

3. **Use managed services** (optional):
   - AWS MSK (Managed Kafka) instead of in-cluster Kafka
   - AWS RDS (PostgreSQL) instead of in-cluster database
   - AWS Managed Prometheus & Grafana

## **7\. Benchmark Foundation**

This repository is maintained as a living comparison harness. Historical winners in old benchmark runs should be treated as dated unless they are tied to a specific commit, hardware profile, and benchmark mode.

The benchmark contract lives in [docs/BENCHMARK_CONTRACT.md](docs/BENCHMARK_CONTRACT.md). The default comparison mode is now:

- `BENCHMARK_PRESET=strict-1`
- `BENCHMARK_DELIVERY_MODE=confirm`
- `BENCHMARK_KAFKA_ACKS=1`

All three modes use the same seven receivers with one HTTP execution lane each and no intentionally filtered traffic. Both Kafka modes use one producer lane, one partition on `bids-strict-1`, `acks=1` and zero requested fixed-count retries.

Runtime and framework bumps are triggers for fresh measurements, not automatic leaderboard updates. The runner records git dirty state and the Quarkus platform version; do not promote a snapshot unless it came from a clean worktree and the result is material enough to replace the current published baseline.

The `http-only` mode skips Kafka during timing. A fresh conformance check still exercises Kafka before timing.

## **8\. Load Testing**

Run a single target manually:

```bash
BASE_URL=http://localhost:8070 VUS=100 DURATION=30s k6 run k6/load-test.js
BASE_URL=http://localhost:8072 RATE=5000 DURATION=30s PREALLOCATED_VUS=200 MAX_VUS=400 k6 run k6/load-test.js
```

### Run the benchmark from a fresh checkout

Follow the [single-host setup and smoke test](QUICKSTART.md#performance-testing) first. Run one command at a time from the repository root. Use a fresh Compose project name for each run.

```bash
# confirm (default)
COMPOSE_PROJECT_NAME=rtbconfirm scripts/run-benchmark-matrix.sh

# enqueue
COMPOSE_PROJECT_NAME=rtbenqueue BENCHMARK_DELIVERY_MODE=enqueue scripts/run-benchmark-matrix.sh

# http-only
COMPOSE_PROJECT_NAME=rtbhttp BENCHMARK_DELIVERY_MODE=http-only scripts/run-benchmark-matrix.sh
```

The runner builds local images, checks [receiver conformance](tests/conformance/README.md) and runs k6 against one receiver at a time. It checks the running image, resource settings and shutdown records, then writes `results/<timestamp>/summary.md`. The default `strict-1` preset excludes Spring virtual threads because that receiver cannot enforce a single HTTP lane.

The runner handles Kafka topic setup, receiver checks and result collation automatically. The [offline fixture checker](tests/conformance/README.md#check-the-fixtures-and-tools), [full-stack smoke test](QUICKSTART.md#automated-test), dependency checker and dashboard builder serve separate tasks.

### Variable traffic and recovery

After [setup](QUICKSTART.md#performance-testing), run the Level 4 reference workload. k6 schedules new requests independently of response times. The runner calibrates k6, checks conformance and gives each receiver two 10-second warm-ups followed by three 90-second measurements.

```bash
COMPOSE_PROJECT_NAME=rtblevel4 BENCHMARK_WORKLOAD=level4 scripts/run-benchmark-matrix.sh
```

Read `traffic.csv` by request start time. Compare the 10-second holds before the surge (35–45 s), at peak (50–60 s), during recovery (65–75 s) and at the end (80–90 s). Check actual starts/s, p95 and p99 latency, HTTP 503s and other errors. See the [Level 4 contract](docs/BENCHMARK_CONTRACT.md#level-4-reference-workload) for the acceptance checks and Kafka client differences.

For a custom curve, omit `BENCHMARK_WORKLOAD` and supply six positive integer rates in `TRAFFIC_RATES`. k6 holds the first rate for 15 seconds, then ramps for 5 seconds and holds for 10 seconds per subsequent rate. Try `TRAFFIC_RATES=20,50,100,150,50,20 PREALLOCATED_VUS=64` for a small local exercise. The same custom settings work with `k6 run k6/load-test.js` against a running receiver. Leave `VUS`, `RATE`, `DURATION` and k6 executor overrides unset. The pool defaults to 400 virtual users. `MAX_VUS` defaults to `PREALLOCATED_VUS`.

Read the `run_` columns **once per window**. Each phase repeats them.

- `run_dropped_iterations` counts attempts k6 could not start. Any drop fails the run. Check generator headroom and response times before attributing drops to the receiver.
- `run_schedule_delta` is starts plus drops minus the volume planned across all holds and ramps. A positive delta fails. A negative delta must fit within `run_shortfall_limit`.
- `run_first_start_ms` and `run_last_start_ms` measure elapsed time from scenario start. k6 can spend time activating virtual users before it schedules arrivals. The limit subtracts the first arrival interval from the first start time, allows 1 ms for clock precision and caps the delay at 20 ms. It uses the **final** rate and accounts for rounding at the deadline. Older summaries without timing data retain a one-start shortfall limit.

The timing allowance never excuses a dropped, unfinished or failed request. Check that traffic reached the end of the final hold. The phase report remains available when the matrix reaches collation. Successful runs also write `runs.csv`. Variable traffic measures responses to a specified load and produces no capacity ranking or dashboard snapshot. Omit both `BENCHMARK_WORKLOAD` and `TRAFFIC_RATES` to return to the standard benchmark.

### Other delivery modes and resource settings

Use `BENCHMARK_PRESET=custom` for the historical `fixed-envelope` profile. This example includes Spring virtual threads and explicitly sets the custom `enqueue` default of `acks=0`. The client can then report success without a broker acknowledgement.

```bash
COMPOSE_PROJECT_NAME=rtbcustom BENCHMARK_PRESET=custom \
  BENCHMARK_DELIVERY_MODE=enqueue BENCHMARK_KAFKA_ACKS=0 \
  scripts/run-benchmark-matrix.sh
```

Override the default resource budget explicitly when needed:

```bash
BENCHMARK_RECEIVER_CPUS=1.5 BENCHMARK_RECEIVER_MEMORY=512m \
BENCHMARK_KAFKA_CPUS=1.0 BENCHMARK_KAFKA_MEMORY=768m \
scripts/run-benchmark-matrix.sh
```

Make concurrency explicit when you want to compare scheduler behavior instead of framework defaults:

```bash
BENCHMARK_PRESET=custom \
BENCHMARK_FAIRNESS_PROFILE=fixed-envelope \
BENCHMARK_ENFORCE_PYTHON_RUST_CONFIRM_PARITY=0 \
HTTP_SERVER_WORKERS=2 \
GOMAXPROCS=2 \
QUARKUS_HTTP_IO_THREADS=2 \
scripts/run-benchmark-matrix.sh
```

`HTTP_SERVER_WORKERS` is not a literal CPU-thread knob across the whole matrix. In this repo it means worker processes for Python and Node, worker threads for Rust, and Reactor Netty I/O workers for Spring WebFlux. `BENCHMARK_RECEIVER_CPUS` is the actual container CPU budget.

`spring-virtual-receiver` enables Spring Boot virtual threads, so Spring's own pool-size properties are intentionally not used there. That lane is constrained by the container CPU budget rather than an explicit server worker-count setting.

The `fixed-envelope` profile gives each receiver the same CPU and memory budget. With two workers and the default pool size of two, Java and Rust expose two producer lanes, Python and Node use one producer per process, and Go uses one writer. This profile includes Spring virtual threads.

For Java-focused `confirm` experiments, keep producer lanes explicit in the command you publish:

```bash
BENCHMARK_PRESET=custom \
BENCHMARK_SERVICES="quarkus-receiver spring-receiver spring-virtual-receiver" \
BENCHMARK_KAFKA_PRODUCER_POOL_SIZE=2 \
REPEATS=3 \
scripts/run-benchmark-matrix.sh
```

Keep Kafka producer tuning aligned too:

```bash
BENCHMARK_KAFKA_LINGER_MS=10 \
BENCHMARK_KAFKA_BATCH_BYTES=131072 \
BENCHMARK_KAFKA_REQUEST_TIMEOUT_MS=5000 \
BENCHMARK_KAFKA_RETRY_BACKOFF_MS=100 \
scripts/run-benchmark-matrix.sh
```

For clients that expose it, you can also make retry behavior explicit:

```bash
BENCHMARK_PRESET=custom \
BENCHMARK_FAIRNESS_PROFILE=fixed-envelope \
BENCHMARK_ENFORCE_PYTHON_RUST_CONFIRM_PARITY=0 \
BENCHMARK_KAFKA_RETRIES=5 \
BENCHMARK_KAFKA_RETRY_BACKOFF_MS=100 \
scripts/run-benchmark-matrix.sh
```

Not every client library exposes identical producer knobs. The Java, Go, Rust, and Spring lanes support explicit retry count and retry backoff; `aiokafka` exposes retry backoff but not a fixed retry-count knob, so its retry budget is still bounded by `BENCHMARK_KAFKA_REQUEST_TIMEOUT_MS`. KafkaJS can apply the shared request timeout and retry settings, but its batching model is not a one-to-one match.

See the [Fairness Profiles](docs/BENCHMARK_CONTRACT.md#fairness-profiles), [Kafka Publish Mechanics By Lane](docs/BENCHMARK_CONTRACT.md#kafka-publish-mechanics-by-lane), and [HTTP Execution Model By Lane](docs/BENCHMARK_CONTRACT.md#http-execution-model-by-lane) sections before drawing conclusions from `confirm` mode. No lane performs manual app-level multi-request Kafka batching, and the services do not share one common async/blocking execution model.

The local Kafka broker is now more explicit too:

- topic auto-creation is disabled
- topic partitions, retention, max message size, and min ISR are configurable
- broker network and I/O thread counts are explicit

This is still a single-broker local stack, so it is not true high availability. Real durability improvements require a multi-broker cluster with replication factor greater than `1`.

Standard matrix runs produce collated artifacts under `results/<timestamp>/`, including `runs.csv`, `summary.csv`, `summary.md`, `summary.json`, and `mode-comparison.csv` when a compatible opposite-mode run is available.

### Read the results

For [variable traffic](#variable-traffic-and-recovery), open `traffic.csv`. For a standard run, open `results/<timestamp>/summary.md` and review each repeat in `runs.csv`. Check failed and filtered requests, dropped iterations and p95/p99 latency before comparing throughput. Read accepted HTTP responses, local admissions and Kafka client completions separately, especially in `enqueue` mode.

The runner divides the HTTP request count by CPU seconds from cumulative Docker counters for the receiver and, in Kafka modes, the broker. The CPU measurement starts after warmup and includes the time spent finishing outstanding work after k6 stops. Compare runs with matching workloads and controls. See the [benchmark contract](docs/BENCHMARK_CONTRACT.md) for details.

To keep the README readable, only the latest verified baseline snapshot should live near the top of this file. Put monthly updates and historical snapshots in [docs/BENCHMARK_HISTORY.md](docs/BENCHMARK_HISTORY.md).

The repo also ships a static GitHub Pages dashboard under `site/`. Build the dashboard from the committed published data with:

```bash
python3 scripts/build_benchmark_site.py
python3 -m http.server -d site/dist 8000
```

To publish a trusted result, first add its exact result directory ID to `site/src/data/published-snapshots.json`, then refresh the committed data snapshot:

```bash
BENCHMARK_SITE_REFRESH_DATA=1 python3 scripts/build_benchmark_site.py
```

The generator intentionally ignores unlisted local result directories when refreshing published data. The generated Pages artifact lives in `site/dist/`, while the committed dashboard data snapshot is `site/src/data/site-data.json`.

## **9\. Docker Image Optimization**

All services use optimized, multi-stage Dockerfiles:

- **Build stage**: Compiles the application (Maven/Go/Rust)
- **Runtime stage**: Minimal Alpine-based images with only runtime dependencies
- **No pre-build required**: `docker compose --profile receivers --profile pipeline build` compiles the applications in Docker

### Image Size Comparison
- **Go receiver**: 51.6 MB (Alpine + compiled binary)
- **Rust receiver**: 132 MB (Debian Slim + compiled binary)
- **Quarkus Native**: 271 MB (UBI Minimal + native executable)
- **Quarkus JVM**: 387 MB (Alpine + Temurin JRE 25)
- **Quarkus Sinker**: 582 MB (Alpine + Temurin JRE 25 + larger dependencies)

## **10\. Development**

### Local Development (without Docker)

The Quarkus services require JDK 25. SDKMAN users can activate the repo-pinned Temurin build from the repository root:

```bash
sdk env
java -version
```

If you do not use SDKMAN, point `JAVA_HOME` at a JDK 25 install before running Maven. Both Quarkus Maven builds enforce JDK 25 during `validate`, so a wrong local JDK fails before compile or dev mode startup.

Set shared Quarkus, Guava and OpenTelemetry versions in the [Quarkus parent POM](services/quarkus-parent/pom.xml). Both Maven wrappers use that file directly from the checkout. Docker Compose also supplies the parent automatically. For a direct `docker build` from either service directory, add `--build-context quarkus-parent=../quarkus-parent`.

For Quarkus services:
```bash
cd services/quarkus-receiver
./mvnw quarkus:dev  # Hot reload enabled

cd ../quarkus-sinker
./mvnw quarkus:dev
```

For Go service:
```bash
cd services/go-receiver
go run cmd/receiver/main.go
```

For Rust service:
```bash
cd services/rust-receiver
cargo run
```

For Python service:
```bash
cd services/python-receiver
uv sync --frozen --python 3.13
HTTP_SERVER_WORKERS=2 uv run --frozen --python 3.13 -m app.server
```

The Python server binds to `127.0.0.1:8080` when run locally. Set
`HTTP_SERVER_HOST` to select another interface. The Docker image explicitly
sets `HTTP_SERVER_HOST=0.0.0.0` so its published port remains reachable.

For Spring Boot service:
```bash
cd services/spring-receiver
./mvnw spring-boot:run
```

For Node service:
```bash
cd services/node-receiver
npm install
HTTP_SERVER_WORKERS=2 npm start
```

### Rebuild Individual Services

```bash
docker compose build go-receiver
```

Substitute any service name for a manual Compose build. For the matrix, let the runner build the images so it can verify their source labels.

## **11\. Dependency Management**

This project uses automated dependency monitoring via GitHub Dependabot across all 8 services and 5 programming languages.

### Quick Start
```bash
# Check for updates across all services
./scripts/check-dependency-updates.sh

# Check specific service
./scripts/check-dependency-updates.sh quarkus-receiver
```

The checker uses each service's local package tools and stops on a nonzero exit. The Python check syncs the environment from the existing lockfile. `npm outdated` also returns a nonzero status when updates are available. See the [Dependabot configuration](.github/dependabot.yaml) for automated monitoring.

### Important Guidelines for This Project
- **Update one service at a time** - This is a benchmark harness where performance matters
- **Run benchmarks after framework updates** - Use `scripts/run-benchmark-matrix.sh`
- **Document performance changes** - Update `docs/BENCHMARK_HISTORY.md` when results change materially
- **Keep versions pinned** - Ensures reproducible benchmark results
- **Test in Docker** - Match the actual benchmark environment

---

## **12\. CI/CD**

GitHub Actions workflow automatically builds and pushes all service images to GitHub Container Registry on every push to `main`. No pre-build steps needed - the multi-stage Dockerfiles handle everything!

The Supply Chain Audit workflow checks Java dependencies in separate jobs for
`quarkus-receiver`, `quarkus-sinker`, `spring-receiver`, and `spring-virtual-receiver`.
Each job resolves dependencies with Maven, generates a CycloneDX SBOM including
transitive and test dependencies, and checks it with OSV-Scanner. Vulnerability
findings or invalid dependency exports fail the job; no scanner API token is needed.

Java POM, Maven wrapper, JDK version, and audit workflow changes trigger checks on
pull requests targeting `main` and pushes to `main`. The audit also runs weekly
and can be started manually. CodeQL separately checks the application source code.

---

*The published July 2026 snapshots used an M-series Mac with Docker Desktop.*
