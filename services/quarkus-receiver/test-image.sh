#!/usr/bin/env bash
set -euo pipefail

image=${1:?Pass a local receiver image}
case ${2:-} in
  quarkus-receiver) lane=quarkus-jvm ;;
  quarkus-receiver-native) lane=quarkus-native ;;
  *) echo "Expected quarkus-receiver or quarkus-receiver-native" >&2; exit 2 ;;
esac

container=
cleanup() {
  if [[ -n "$container" ]]; then
    docker rm -f "$container" >/dev/null
    container=
  fi
}
trap cleanup EXIT

check_receiver() {
  local requested=$1 effective=$2 pool=$3 address port status
  shift 3
  container=$(docker run --pull=never -d -p 127.0.0.1::8080 \
    -e BENCHMARK_DELIVERY_MODE=http-only "$@" "$image")
  address=$(docker port "$container" 8080/tcp)
  if [[ ! $address =~ ^127[.]0[.]0[.]1:([1-9][0-9]{0,4})$ ]] || (( BASH_REMATCH[1] > 65535 )); then
    echo "Expected a single Docker port mapping on 127.0.0.1" >&2
    return 1
  fi
  port=${BASH_REMATCH[1]}
  if ! status=$(curl -q --noproxy '*' -fsS --retry 15 --retry-delay 1 --retry-connrefused --retry-all-errors \
      --max-time 3 --output /dev/null --write-out '%{http_code}' "http://127.0.0.1:$port/q/health/ready") \
      || [[ $status != 200 ]]; then
    echo "Receiver readiness failed (HTTP $status)" >&2
    docker logs --tail 30 "$container" >&2
    return 1
  fi

  python3 - "$port" "$lane" "$requested" "$effective" "$pool" <<'PY'
import json
import sys
from contextlib import closing
from http.client import HTTPConnection

port, lane, requested, effective, pool = sys.argv[1:]

def request_json(method, path, body=None):
    headers = {"Content-Type": "application/json"} if body is not None else {}
    with closing(HTTPConnection("127.0.0.1", int(port), timeout=5)) as connection:
        connection.request(method, path, body, headers)
        with connection.getresponse() as response:
            if response.status != 200:
                raise SystemExit(f"{path} returned HTTP {response.status}")
            return json.load(response)

bid = request_json("POST", "/bid-request", b'{"id":"smoke","site":{},"device":{}}')
if bid != {"status": "accepted"}:
    raise SystemExit("Valid bid was not accepted")
state = request_json("GET", "/benchmark/runtime")
group = state["runtime"]["http_parallelism"]
if state["lane"] != lane or state["telemetry"]["profile"] != "controlled":
    raise SystemExit("Unexpected receiver or telemetry profile")
if (group["requested"], group["effective"]) != (int(requested), int(effective)):
    raise SystemExit(f"Expected requested={requested}, effective={effective}, got {group}")
if group["event_loop_pool_size"] != int(pool):
    raise SystemExit(f"Expected Vert.x pool size {pool}, got {group}")
print(f"{lane} requested={requested} effective={effective} pool={pool}")
PY
  cleanup
}

check_receiver 2 2 2
check_receiver 1 1 1 -e QUARKUS_HTTP_IO_THREADS=1
# Exercise both the HTTP limit and a smaller shared pool.
check_receiver 1 1 3 -e QUARKUS_HTTP_IO_THREADS=1 -e QUARKUS_VERTX_EVENT_LOOPS_POOL_SIZE=3
check_receiver 3 1 1 -e QUARKUS_HTTP_IO_THREADS=3 -e QUARKUS_VERTX_EVENT_LOOPS_POOL_SIZE=1
