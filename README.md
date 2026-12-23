<p>
  <img src="site/src/assets/brand/rtb-ingress-icon.svg" alt="RTB Ingress Benchmark waveform logo" width="72" height="72" />
</p>

# **RTB Ingress Benchmark Harness**

A living benchmark harness for RTB-style ingress services across popular backend runtimes and frameworks.

The **traffic surge benchmark** compares latency and recovery across seven receivers. Over 90 seconds, k6 raises the target from 3,000 to 4,500 requests/s, then returns to 3,000 requests/s. Each receiver waits for the Kafka leader's acknowledgement before returning HTTP success.

The [**sustained benchmark**](#sustained-load-at-5-ms-p99) holds traffic at 8,000 requests/s for three minutes. It checks whether HTTP p99 stays at or below 5 ms in **each minute**, including Kafka confirmation. The [AWS sustained guide](docs/AWS_SUSTAINED.md) covers the seven-receiver campaign and the separate C + H2O trial.

For the **traffic surge** comparison, [set up two AWS instances](docs/AWS_LEVEL4.md) so k6 has its own CPU and memory. From a clean, published checkout, the following command starts both hosts, collects results and cleans up. Budget about **US$0.83 per hour** in Northern Virginia before extras.

```bash
python3 scripts/run-aws-level4.py --run
```

Use the [local quickstart](QUICKSTART.md#performance-testing) to check your setup without AWS charges. The [standard commands](#run-the-benchmark-from-a-fresh-checkout) measure throughput at fixed concurrency.

## AWS traffic surge results

[Explore the dashboard](https://danieltse.org/rtb-ingress-benchmark/#rankings) · [View historical rankings](https://danieltse.org/rtb-ingress-benchmark/history/) · [Benchmark contract](docs/BENCHMARK_CONTRACT.md#traffic-surge-benchmark)

On **18 December 2026**, all seven receivers handled the 50% surge. Peak traffic ranged from 4,499.6 to 4,500.3 starts/s. All 6,142,227 measured requests returned HTTP 200. k6 reported zero dropped iterations during measurement. The generator started 273 fewer requests than scheduled across the 21 windows. Each window stayed within its timing allowance.

**Latency in milliseconds.** Each value is the median of three measurements per receiver. The range spans the three peak p99 values. Lower latency and higher requests per CPU second are better.

| Receiver | Before p99 | Peak p95 | Peak p99 | Peak p99 range | Recovery p99 | Final p99 | Req/CPU s |
|---|---:|---:|---:|---:|---:|---:|---:|
| Quarkus JVM | 1.868 | 1.134 | **1.524** | 1.470–1.543 | 1.848 | 1.843 | 5,500 |
| Rust | 1.820 | 1.180 | **1.600** | 1.533–1.617 | 1.902 | 1.841 | 6,810 |
| Spring WebFlux | 2.042 | 1.233 | **1.774** | 1.692–1.846 | 2.040 | 2.028 | 4,573 |
| Go | 3.281 | 1.647 | **2.719** | 2.393–3.044 | 3.222 | 3.413 | 4,997 |
| Quarkus Native | 3.436 | 1.583 | **4.166** | 4.150–4.383 | 3.441 | 3.494 | 3,744 |
| Node.js / Fastify | 3.897 | 3.174 | **7.932** | 6.875–8.332 | 4.146 | 3.940 | 3,701 |
| Python / FastAPI | 3.513 | 7.320 | **19.567** | 19.124–41.894 | 3.495 | 3.519 | 3,131 |

Quarkus JVM had the lowest median peak p99, with a range that overlapped Rust’s. Rust processed the most requests per CPU second. Python showed the widest variation at peak and returned close to its baseline during recovery.

- **Timing** uses request start times. Before covers 35–45 s, peak 50–60 s, recovery 65–75 s and final 80–90 s. Each percentile is calculated separately for each run, then summarised by its median.
- **CPU efficiency** divides requests by combined receiver and Kafka CPU seconds through settlement for each 90-second run. The calculation excludes the load generator.
- **Environment** used two AWS EC2 `m7i.2xlarge` hosts in `us-east-1a` running Ubuntu 24.04 x86-64, Docker 29.10.2 and Compose 5.8.1. On its own host, k6 2.4.0 preallocated 400 virtual users and varied the active count to meet the target rate. The receiver had 2 vCPUs and 768 MiB. Kafka had 2 vCPUs and 1 GiB.
- **Configuration** used clean revision [`818f8fc`](https://github.com/dtkmn/rtb-ingress-benchmark/commit/818f8fc1eec5d0856aeb338ff359c4ffe3b99d5c), Quarkus 4.0.1 and `strict-1` Kafka confirm with `acks=1`, one partition and 0 ms requested linger. The [snapshot data](site/src/data/site-data.json) records the comparison as `20261218-044907`.

The three runs shared one host pair. They describe latency under this load. For throughput at fixed concurrency, see the [July rankings](https://danieltse.org/rtb-ingress-benchmark/history/?snapshot=20260703-225123#rankings). Those tests used a different workload and sampled CPU usage.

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
| **c-h2o-receiver** | 8079 | C + H2O | Optional local sustained trial |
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

# Build the default receiver and pipeline images without starting them
docker compose --profile receivers --profile pipeline build
```

For grouped startup, `receivers` selects the eight default receiver images, `h2o` selects C + H2O, `pipeline` selects the sinker and PostgreSQL, `monitoring` selects Prometheus and Grafana, and `tools` selects Kafdrop. See the [quick start](QUICKSTART.md) for credentials and cleanup. When upgrading, remove the old project's containers with `docker compose --profile '*' down` before starting the selected services. This preserves named volumes.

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

### Sustained load at 5 ms p99

The [local sustained benchmark](docs/BENCHMARK_CONTRACT.md#sustained-load) runs each receiver once at **8,000 requests/s for three minutes** with 400 fixed k6 virtual users. HTTP p99 must stay at or below 5 ms in each minute while waiting for Kafka confirmation. The run covers Quarkus JVM, Quarkus Native, Go, Rust, Python FastAPI, Spring WebFlux and Node.js Fastify in that order.

Follow the [performance setup](QUICKSTART.md#performance-testing), leave ports 8070–8073, 8075–8077 and 9092 free and use a quiet machine. Check the configuration without starting containers or traffic first.

```bash
BENCHMARK_WORKLOAD=sustained BENCHMARK_VALIDATE_ONLY=1 scripts/run-benchmark-matrix.sh
```

The seven measurements take 21 minutes. Calibration and warm-ups bring scheduled traffic to 31 minutes 30 seconds. Allow extra time for builds, conformance, startup, drain and cleanup. The campaign creates and removes a separate Compose project and Kafka volume per trial. Leave `COMPOSE_PROJECT_NAME`, `BENCHMARK_SERVICES` and rate or duration overrides unset. To start the campaign, run

```bash
BENCHMARK_WORKLOAD=sustained scripts/run-benchmark-matrix.sh
```

Open `campaign.json` in the printed directory for each receiver's outcome at 8,000 requests/s. A `COMPLETE` run can include both `PASS` and `FAIL`. A `RECEIVER_HOLD` leaves that receiver unscored and lets the others continue. A shared `HOLD` stops the campaign. Inspect each `trial.json` for minute p99, reasons for misses and separate receiver and Kafka CPU and memory figures. Keep the raw output private. One pass cannot establish maximum capacity or a repeatable ranking.

To test **C + H2O** separately on the same local workload, leave loopback port 8079 free. The first command checks configuration without starting traffic. The second builds and qualifies the receiver and runs its trial.

```bash
python3 -m scripts.sustained --h2o-only --check
python3 -m scripts.sustained --h2o-only --run
```

This trial schedules 4 minutes 30 seconds of traffic including calibration and warm-ups. Its report covers C + H2O alone. `COMPLETE` means C earned a `PASS` or `FAIL`. A `RECEIVER_HOLD` produces `PARTIAL` and a nonzero exit. The default seven-receiver run and AWS schedules stay unchanged.

### Experimental sustained load on AWS

The [two-host sustained benchmark](docs/AWS_SUSTAINED.md) has its own launcher, private results and cleanup command. Preview it offline with `python3 scripts/run-aws-sustained.py`. The [C + H2O only trial](docs/AWS_SUSTAINED.md#run-c--h2o-only) runs separately from the seven-receiver campaign. All launch options incur charges. The [AWS traffic surge benchmark](docs/AWS_LEVEL4.md) retains its own command and schedule.

### Variable traffic and recovery

After [setup](QUICKSTART.md#performance-testing), run the traffic surge benchmark. k6 schedules new requests independently of response times. The runner calibrates k6, checks conformance and gives each receiver two 10-second warm-ups followed by three 90-second measurements.

```bash
COMPOSE_PROJECT_NAME=rtblevel4 BENCHMARK_WORKLOAD=level4 scripts/run-benchmark-matrix.sh
```

Read `traffic.csv` by request start time. Compare the 10-second holds before the surge (35–45 s), at peak (50–60 s), during recovery (65–75 s) and at the end (80–90 s). Check actual starts/s, p95 and p99 latency, HTTP 503s and other errors. See the [benchmark contract](docs/BENCHMARK_CONTRACT.md#traffic-surge-benchmark) for the acceptance checks and Kafka client differences.

For a custom curve, omit `BENCHMARK_WORKLOAD` and supply six positive integer rates in `TRAFFIC_RATES`. k6 holds the first rate for 15 seconds, then ramps for 5 seconds and holds for 10 seconds per subsequent rate. Try `TRAFFIC_RATES=20,50,100,150,50,20 PREALLOCATED_VUS=64` for a small local exercise. The same custom settings work with `k6 run k6/load-test.js` against a running receiver. Leave `VUS`, `RATE`, `DURATION` and k6 executor overrides unset. The pool defaults to 400 virtual users. `MAX_VUS` defaults to `PREALLOCATED_VUS`.

Read the `run_` columns **once per window**. Each phase repeats them.

- `run_dropped_iterations` counts attempts k6 could not start. Any drop fails the run. Check generator headroom and response times before attributing drops to the receiver.
- `run_schedule_delta` is starts plus drops minus the volume planned across all holds and ramps. A positive delta fails. A negative delta must fit within `run_shortfall_limit`.
- `run_first_start_ms` and `run_last_start_ms` measure elapsed time from scenario start. k6 can spend time activating virtual users before it schedules arrivals. The limit subtracts the first arrival interval from the first start time, allows 1 ms for clock precision and caps the delay at 20 ms. It uses the **final** rate and accounts for rounding at the deadline. Older summaries without timing data retain a one-start shortfall limit.

The timing allowance never excuses a dropped, unfinished or failed request. Check that traffic reached the end of the final hold. The phase report remains available when the matrix reaches collation. Successful runs also write `runs.csv`. Variable traffic measures responses to a specified load. It cannot establish maximum capacity. A surge result appears on the dashboard only after review and explicit inclusion in the snapshot list. Omit both `BENCHMARK_WORKLOAD` and `TRAFFIC_RATES` to return to the standard benchmark.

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

See [Benchmark History](docs/BENCHMARK_HISTORY.md) for earlier workloads and revisions.

To view the site offline, build it from the reviewed snapshots. Open `site/dist/index.html` for the surge dashboard or `site/dist/sustained/index.html` for the sustained results and setup. Rebuild after changing the source or snapshot data.

```bash
python3 scripts/build_benchmark_site.py
```

For a local web preview, run `python3 -m http.server --bind 127.0.0.1 -d site/dist 8000` and visit [the dashboard](http://127.0.0.1:8000/).

For sustained load, group the reviewed receiver rows by run in [sustained.json](site/src/data/sustained.json). Use the first included trial’s UTC timestamp as the snapshot ID (`YYYYMMDD-HHMMSS`) and list it under `sustained_snapshot_ids` in [the manifest](site/src/data/published-snapshots.json). The normal build checks these IDs and clean revisions separately from the dashboard.

For a fixed-concurrency snapshot, add the reviewed result directory ID to `site/src/data/published-snapshots.json` and refresh the committed data. For a surge comparison, include the reviewed phase medians and ranges in `site/src/data/site-data.json` under the same allowlisted ID. The refresh preserves these aggregates because a whole-run summary cannot recover phase percentiles.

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

Dependabot monitors the default services. Review the [C + H2O build pins](services/c-h2o-receiver/Dockerfile) manually, including upstream advisories, checksums and bundled license notices. Rebuild and rerun conformance after updates.

### Quick Start
```bash
# Check for updates across the default services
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
