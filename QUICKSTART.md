# Quick Start Guide - Kafka KRaft Edition

For surge, sustained or fixed-concurrency benchmarks, skip to [Performance Testing](#performance-testing). The manual stack below is optional.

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

For a separate load generator, choose the AWS guide for [traffic surge and recovery](docs/AWS_LEVEL4.md) or [sustained load at 8,000 requests/s](docs/AWS_SUSTAINED.md). For a local check, continue below.

Use a clean Git checkout on a quiet host. The commands below share one machine between Docker, Kafka, the receivers and k6. Keep the benchmark ports private. Allow outbound access for package downloads and image builds. The runner uses the local Kafka broker and leaves the sinker, PostgreSQL and monitoring off.

Install Docker Engine 28+, Docker Compose v2.17+ with BuildKit and Buildx, Bash, Git, Python 3.10+, curl, k6 and Node.js 24–26 with npm. Use the host's native CPU architecture. Keep loopback ports `9092`, `8070`–`8073` and `8075`–`8077` free. If you started the example stack above, [stop it](#clean-up) first.

The local traffic surge runner checks `/opt/homebrew/bin/k6`, `/usr/local/bin/k6`, `/usr/bin/k6` and `/bin/k6`, in that order. To choose among installed versions, set `BENCHMARK_K6_BIN` to one of those exact paths before validation and keep it set for the run. Other paths are rejected.

For CPU measurements, select a Docker context with a local Unix socket and use curl with Unix socket support.

### 1. Validate the setup

In the repository root, install the Node receiver's locked packages. The Kafka checker uses them even when measuring another receiver.

```bash
npm ci --prefix services/node-receiver --ignore-scripts --no-audit --no-fund
```

For steady traffic, continue with the [sustained benchmark](README.md#sustained-load-at-5-ms-p99). It covers the seven-receiver campaign and the separate C + H2O trial on port 8079.

For the traffic surge benchmark, validate the inputs and render Compose without starting services or generating traffic.

```bash
BENCHMARK_WORKLOAD=level4 BENCHMARK_VALIDATE_ONLY=1 scripts/run-benchmark-matrix.sh
```

### 2. Check one receiver

Use a fresh Compose project for each run to keep Kafka data separate. Run one matrix at a time because projects share local image tags and host ports. This short Go run exercises the pipeline at low traffic.

```bash
COMPOSE_PROJECT_NAME=rtbsmoke BENCHMARK_SERVICES=go-receiver \
  WARMUP_DURATION=2s DURATION=6s RATE=2 VUS=2 REPEATS=1 \
  scripts/run-benchmark-matrix.sh
```

Check that the run finishes and writes `results/<timestamp>/summary.md`. If you set `OUT_DIR`, choose a fresh directory for each run. Keep the full results directory private because it includes host details and container configurations.

### 3. Run the traffic surge benchmark

```bash
COMPOSE_PROJECT_NAME=rtblevel4 BENCHMARK_WORKLOAD=level4 scripts/run-benchmark-matrix.sh
```

Each of the seven receivers gets the same 90-second traffic schedule in strict-1 Kafka confirm mode. The target rate is **3,000 → 4,500 → 3,000 requests/s**. The runner requests zero Kafka linger. Leave the traffic and producer settings unset. For a functional check, add `REPEATS=1` before the script name. Use the default three measurements for comparisons.

If calibration fails, inspect `results/<timestamp>/calibration/` and check host load before retrying. Inspect `traffic.csv` for the [surge and recovery phases](README.md#variable-traffic-and-recovery) and `runs.csv` for measured totals. Check the command's exit status before using results. The local generator shares CPU with the workload, so compare results only with the same host arrangement.

### Alternative throughput tests

Choose one command per run. The runner builds local images and checks all three modes before timing the selected one. Even an `http-only` run needs Kafka for these checks.

```bash
# confirm (default) waits for the Kafka leader to acknowledge the record
COMPOSE_PROJECT_NAME=rtbconfirm scripts/run-benchmark-matrix.sh

# enqueue returns HTTP 200 on local admission without waiting for Kafka
COMPOSE_PROJECT_NAME=rtbenqueue BENCHMARK_DELIVERY_MODE=enqueue scripts/run-benchmark-matrix.sh

# http-only validates and filters requests without using Kafka during timing
COMPOSE_PROJECT_NAME=rtbhttp BENCHMARK_DELIVERY_MODE=http-only scripts/run-benchmark-matrix.sh
```

All three commands default to `BENCHMARK_PRESET=strict-1`. They run Quarkus JVM, Quarkus native, Go, Rust, Python, Spring WebFlux and Node.js in sequence with one HTTP lane and no filtered traffic. Each receiver gets a 10-second warmup followed by three 30-second runs with 100 virtual users.

Both Kafka modes use one producer lane, one partition and `acks=1`. For the older eight-receiver setup with `enqueue` at `acks=0`, see [custom settings](README.md#other-delivery-modes-and-resource-settings). That setup also needs port `8078` for Spring virtual threads.

The default load has no rate cap and can saturate a receiver. If k6 stops early, check the receiver logs before cleanup, for example with `docker compose -p rtbenqueue logs node-receiver`. A `record_capacity` rejection means the receiver filled its queue and refused the request before admission. Discard the incomplete comparison.

For a lighter check, prefix each command with `RATE=100` to schedule 100 requests per second. Use the same rate for every receiver and mode. Check the warmup JSON and measured runs for dropped iterations.

### 4. Check results and clean up

Check every measured run in `runs.csv`. Only the standard throughput tests produce `summary.md`. Review failed requests, filtered responses, dropped iterations, latency tails and whether k6 had headroom. In Kafka modes, compare accepted HTTP responses with local admissions and Kafka client completions. See [how to read the results](README.md#read-the-results) for CPU measurement details. Treat missing counters as unknown. If required evidence is missing, fix the cause and repeat in a fresh directory.

The runner stops its services. Remove the stopped containers and networks for the projects you ran. These commands preserve named volumes. Choose new project names for subsequent runs and use those names for cleanup.

```bash
docker compose -p rtbsmoke --profile '*' down
docker compose -p rtblevel4 --profile '*' down
docker compose -p rtbconfirm --profile '*' down
docker compose -p rtbenqueue --profile '*' down
docker compose -p rtbhttp --profile '*' down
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
