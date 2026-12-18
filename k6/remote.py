"""Run one Level 4 window on the separate generator. SSH stderr carries the k6 log."""
import hashlib
import ipaddress
import json
import os
from pathlib import Path
import re
import subprocess
import sys


def private_ip(name):
    address = ipaddress.IPv4Address(os.environ.get(name, ""))
    if not any(address in ipaddress.IPv4Network(cidr) for cidr in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")):
        raise ValueError(f"{name} must be a private IPv4 address")
    return address


def main():
    host = private_ip("BENCHMARK_K6_HOST")
    target = private_ip("BENCHMARK_TARGET_IP")
    if host == target:
        raise ValueError("The generator and target must have distinct private addresses")
    if sys.argv[1:] == ["--check"]:
        return 0

    port, output = sys.argv[1:]
    duration, rate, traffic = (os.environ[key] for key in ("DURATION", "RATE", "TRAFFIC_RATES"))
    if not re.fullmatch("807[0-7]", port) or (duration, rate, traffic) not in (
            ("10s", "3000", ""), ("90s", "0", "3000,3000,3000,4500,3000,3000")):
        raise ValueError("Unexpected Level 4 target port or workload")
    summary = Path(output)
    status_file = summary.with_suffix(".exit")
    if summary.exists() or status_file.exists():
        raise ValueError(f"Refusing to reuse {summary}")

    # Only validated addresses, numeric settings and the script digest cross SSH.
    # Keep stdout exclusively for this invocation's summary, including on threshold failure.
    digest = hashlib.sha256(Path("k6/load-test.js").read_bytes()).hexdigest()
    script = f"""set -eu
cd /home/ubuntu/rtb
echo '{digest}  k6/load-test.js' | sha256sum --check --status
work=$(mktemp -d)
trap 'rm -rf -- "$work"' EXIT
status=0
timeout -k 5s 140s env -i HOME="$work" PATH=/usr/local/bin:/usr/bin:/bin K6_NO_USAGE_REPORT=true \
  BASE_URL=http://{target}:{port} DURATION={duration} RATE={rate} TRAFFIC_RATES={traffic} \
  PREALLOCATED_VUS=400 MAX_VUS=400 LMT_PERCENT=0 BLOCKED_IP_PERCENT=0 \
  /usr/local/bin/k6 run --address '' --summary-export "$work/summary.json" k6/load-test.js </dev/null >&2 || status=$?
if [ -s "$work/summary.json" ]; then cat "$work/summary.json"; fi
exit "$status"
"""
    result = subprocess.run(
        ["ssh", "-T", "-a", "-x", "-oBatchMode=yes", "-oStrictHostKeyChecking=yes",
         "-oClearAllForwardings=yes", "-oConnectTimeout=10", f"ubuntu@{host}", "/bin/bash", "-s"],
        input=script.encode(), stdout=subprocess.PIPE, timeout=160, env={"PATH": os.environ["PATH"]})
    with status_file.open("x") as stream:
        print(result.returncode, file=stream)
    if result.stdout or result.returncode in (0, 99):
        data = json.loads(result.stdout)
        if not isinstance(data, dict) or not isinstance(data.get("metrics"), dict) or not data["metrics"]:
            raise ValueError("Missing k6 metrics from generator")
        with summary.open("xb") as stream:
            stream.write(result.stdout)
    return result.returncode


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (OSError, ValueError, KeyError, subprocess.TimeoutExpired) as error:
        sys.exit(f"Remote k6 failed: {error}")
