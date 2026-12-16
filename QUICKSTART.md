# Quick Start Guide - Kafka KRaft Edition

## Prerequisites
- Docker Engine 28+ with Docker Compose v2.17+ or a compatible Docker Desktop
- 8GB+ RAM available
- Free loopback ports for the example below are 9092, 8070, 8074 and 5432
- JDK 25 for local Quarkus development outside Docker (`sdk env` from the repo root if you use SDKMAN)

## Testing with Docker Compose

### 1. Check the local project

Use a trusted machine and synthetic data. Services publish TCP ports only on `127.0.0.1`. Other local processes and containers on the same Docker network can still access them.

```bash
docker compose --profile '*' ps
```

When upgrading an existing stack, run `docker compose --profile '*' down` in this project first. Changing a port mapping or selecting fewer services does not restrict containers already running. Leave the named volumes in place.

### 2. Start Infrastructure First (Test KRaft)
```bash
# Start just Kafka to verify KRaft works
docker compose up -d kafka

# Wait for Kafka to be ready (30-40 seconds)
sleep 40

# Verify Kafka is running in KRaft mode
docker compose logs kafka | grep "KRaft"
# Should see: "Running in KRaft mode..."

# Check topic was created
docker compose exec kafka kafka-topics --bootstrap-server localhost:9092 --list
# Should see: bids
```

### 3. Start one receiver and the persistence pipeline

Plain `docker compose up` starts Kafka alone. To follow the request through to PostgreSQL, select the JVM receiver and sinker. The sinker starts PostgreSQL automatically.

```bash
docker compose up -d --wait --wait-timeout 180 quarkus-receiver quarkus-sinker
docker compose ps
```

### 4. Quick Test
```bash
# Test Quarkus Receiver
curl --noproxy '*' -X POST http://127.0.0.1:8070/bid-request \
  -H "Content-Type: application/json" \
  -d '{
    "id":"test-1",
    "site":{"id":"site123","domain":"example.org"},
    "device":{"ip":"192.0.2.1","lmt":0}
  }'

# Should return: {"status":"accepted"}
```

### 5. Verify Data Flow
```bash
# Check messages in Kafka
docker compose exec kafka kafka-console-consumer \
  --bootstrap-server localhost:9092 \
  --topic bids \
  --from-beginning \
  --max-messages 1 \
  --timeout-ms 5000

# Check database (after ~5 seconds)
docker compose exec postgres psql -U user -d postgres \
  -c "SELECT COUNT(*) FROM bid_records;"
```

## Automated Test

For a broader smoke test, run the script from the repository root.

```bash
./scripts/test-kraft-stack.sh
```

It starts the two Quarkus receivers, Go, Rust, Python, Spring WebFlux and Node, plus Kafka, the sinker and PostgreSQL. It checks the HTTP responses and displays sample Kafka messages and the database row count.

## Access Monitoring

Start only the tools you need. Prometheus connects to services on the Compose network. Targets that are offline or have metrics disabled can appear down.

- Run `docker compose up -d kafdrop` for [Kafdrop](http://127.0.0.1:9000).
- Run `docker compose up -d prometheus` for [Prometheus](http://127.0.0.1:9090).

For [Grafana](http://127.0.0.1:3000), choose a strong, unique password and save it in your password manager. In Bash or Zsh, enter it at the hidden prompt. Compose supplies the secret to Grafana and starts Prometheus as a dependency.

```bash
printf 'Grafana admin password: '
read -rs GRAFANA_ADMIN_PASSWORD
printf '\n'
GRAFANA_ADMIN_PASSWORD="$GRAFANA_ADMIN_PASSWORD" docker compose up -d grafana
unset GRAFANA_ADMIN_PASSWORD
```

Sign in as `admin`. Supply the secret when creating or recreating Grafana, including when enabling the `monitoring` profile. The secret sets the password only on first initialization. Existing volumes retain their account credentials. Change any default password in Grafana itself. Use `http://prometheus:9090` as the data source URL inside Grafana.

## Performance Testing

For the matrix, start in the repository root with Git, Bash, Python 3.10+, curl, k6, Docker Compose and Node.js 24–26 with npm. Install the locked packages on the host for the Kafka checker. A fresh conformance check covers all delivery modes, including when timing HTTP only.

```bash
npm ci --prefix services/node-receiver --ignore-scripts --no-audit --no-fund
BENCHMARK_VALIDATE_ONLY=1 scripts/run-benchmark-matrix.sh
```

Validation runs without starting containers or generating load.

To try k6 manually, leave the Quarkus receiver from step 3 running on port 8070.

```bash
BASE_URL=http://127.0.0.1:8070 VUS=100 DURATION=30s k6 run k6/load-test.js
```

For the benchmark matrix, stop the example stack first with `docker compose --profile '*' down`. Use a dedicated Compose project. The matrix starts and stops the selected services.

Leave these loopback ports free for the default run. The matrix starts Kafka on `9092`, then runs Quarkus JVM (`8070`), Quarkus native (`8071`), Go (`8072`), Rust (`8073`), Python (`8075`), Spring WebFlux (`8076`) and Node.js (`8077`) in sequence. To try one receiver, run `BENCHMARK_SERVICES=go-receiver scripts/run-benchmark-matrix.sh`.

Choose one of the following commands for a full run. The `custom` examples also run Spring virtual threads on port `8078`.

```bash
# Run the strict-compatible confirm matrix
scripts/run-benchmark-matrix.sh

# Fire-and-forget mode must be explicit
BENCHMARK_PRESET=custom BENCHMARK_DELIVERY_MODE=enqueue BENCHMARK_KAFKA_ACKS=0 scripts/run-benchmark-matrix.sh

# HTTP-only mode isolates framework and JSON cost from Kafka
BENCHMARK_PRESET=custom BENCHMARK_DELIVERY_MODE=http-only scripts/run-benchmark-matrix.sh

# Tighten the local benchmark budget explicitly
BENCHMARK_RECEIVER_CPUS=1.5 BENCHMARK_RECEIVER_MEMORY=512m scripts/run-benchmark-matrix.sh
```

`results/<timestamp>/summary.md` now includes normalized metrics in addition to raw throughput so you can compare both winner-by-throughput and winner-by-efficiency. When a compatible opposite-mode run exists, the collator also adds a matched mode-delta section and writes `mode-comparison.csv`.

The matrix defaults to `BENCHMARK_PRESET=strict-1`: one HTTP lane where the runtime exposes it, one logical producer lane, one Kafka partition on the isolated `bids-strict-1` topic, no filtered traffic, and `BENCHMARK_KAFKA_RETRIES=0` so Python/Rust `confirm` results do not compare different retry semantics. The strict default service set excludes `spring-virtual-receiver`; explicitly adding that lane under the strict preset fails fast.

For a resource-envelope experiment, opt in explicitly:

```bash
BENCHMARK_PRESET=custom \
BENCHMARK_FAIRNESS_PROFILE=fixed-envelope \
BENCHMARK_ENFORCE_PYTHON_RUST_CONFIRM_PARITY=0 \
scripts/run-benchmark-matrix.sh
```

`HTTP_SERVER_WORKERS` is a runtime concurrency knob, not a universal CPU-thread setting. Python and Node use worker processes, Rust uses worker threads, and the actual CPU cap still comes from `BENCHMARK_RECEIVER_CPUS`.

For Kafka-in-the-path runs, keep the producer knobs explicit too:

```bash
BENCHMARK_KAFKA_LINGER_MS=10 \
BENCHMARK_KAFKA_BATCH_BYTES=131072 \
BENCHMARK_KAFKA_REQUEST_TIMEOUT_MS=5000 \
scripts/run-benchmark-matrix.sh
```

## Troubleshooting

### Port Already Allocated
```bash
# Identify the listener before deciding whether to stop your own service
lsof -nP -iTCP:9090 -sTCP:LISTEN
```

### Kafka Not Starting
```bash
# Check logs
docker compose logs kafka

# Look for "Running in KRaft mode..."
# If you see ZooKeeper errors, you're using old config
```

### Services Not Healthy
```bash
# Check individual service logs
docker compose logs quarkus-receiver
docker compose logs kafka

# Restart specific service
docker compose restart quarkus-receiver
```

### No Messages in Database
```bash
# Check if sinker is running
docker compose logs quarkus-sinker

# Check if topic exists
docker compose exec kafka kafka-topics --bootstrap-server localhost:9092 --list
```

## Clean Up

```bash
# Stop and remove this project's containers across all profiles, preserving data
docker compose --profile '*' down
```

## Next Steps

Once docker-compose works:
1. Deploy to Kubernetes: See [KUBERNETES.md](helm/KUBERNETES.md)
2. Set up GitOps: See [argocd/README.md](argocd/README.md)
3. Performance tuning: Adjust replicas in Helm values.yaml

## KRaft Benefits

Compared to the old ZooKeeper setup:
- ✅ One less container (Kafka only, no ZooKeeper)
- ✅ 50% less memory (512MB-1GB vs 2-4GB)
- ✅ 30% faster startup
- ✅ Simpler architecture
- ✅ Future-proof (ZooKeeper deprecated in Kafka 3.5+)
