#!/bin/bash
set -euo pipefail

# Select only the receivers exercised here. The sinker brings in PostgreSQL
# and Kafka. Monitoring and management consoles remain opt-in.
receivers=(quarkus-receiver quarkus-receiver-native go-receiver rust-receiver
           python-receiver spring-receiver node-receiver)
ports=(8070 8071 8072 8073 8075 8076 8077)
topic=${BENCHMARK_KAFKA_TOPIC:-bids}

echo "Starting the KRaft test services..."
docker compose up -d --wait --wait-timeout 180 "${receivers[@]}" quarkus-sinker
docker compose ps

# The Kafka health check can pass before topic bootstrap finishes.
deadline=$((SECONDS + 120))
until docker compose exec -T kafka kafka-topics --bootstrap-server localhost:9092 --list |
    grep -Fxq -- "$topic"; do
  if (( SECONDS >= deadline )); then
    echo "Timed out waiting for Kafka topic $topic" >&2
    exit 1
  fi
  sleep 2
done

for i in "${!receivers[@]}"; do
  url="http://127.0.0.1:${ports[i]}/bid-request"
  echo "Testing ${receivers[i]} at $url"
  status=$(curl --disable --noproxy '*' --silent --show-error --max-time 35 \
    --output /dev/null --write-out '%{http_code}' \
    -H 'Content-Type: application/json' \
    -d "{\"id\":\"test-kraft-$((i + 1))\",\"site\":{\"id\":\"site123\"},\"device\":{\"ip\":\"192.0.2.1\",\"lmt\":0}}" \
    "$url")
  if [[ "$status" != 200 ]]; then
    echo "${receivers[i]} returned HTTP $status" >&2
    exit 1
  fi
done

echo "Sample Kafka messages"
docker compose exec -T kafka kafka-console-consumer \
  --bootstrap-server localhost:9092 \
  --topic "$topic" --from-beginning --max-messages "${#receivers[@]}" --timeout-ms 5000

echo "Current database record count"
sleep 5
docker compose exec -T postgres psql -U user -d postgres -c "SELECT COUNT(*) AS total_bids FROM bid_records;"
