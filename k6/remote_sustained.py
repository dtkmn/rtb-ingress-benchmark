"""Run one bounded sustained window on the separately provisioned k6 host."""
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys

if __package__:
    from .remote import private_ip
else:
    from remote import private_ip


def endpoints():
    if os.environ.get("BENCHMARK_AWS_SUSTAINED") != "1" or "BENCHMARK_K6_BIN" in os.environ:
        raise ValueError("Set BENCHMARK_AWS_SUSTAINED=1 and leave BENCHMARK_K6_BIN unset")
    mode = (os.environ.get("BENCHMARK_WORKLOAD"), os.environ.get("BENCHMARK_AWS_GO_DIAGNOSTIC"),
            os.environ.get("BENCHMARK_AWS_H2O_ONLY"))
    if mode not in (("sustained-trial", None, None), ("sustained-trial", None, "1"), ("go-kafka-trial", "1", None)):
        raise ValueError("Expected a sustained campaign, C + H2O only, or the Go diagnostic")
    host = private_ip("BENCHMARK_K6_HOST")
    target = private_ip("BENCHMARK_TARGET_IP")
    if host == target:
        raise ValueError("The generator and target must have distinct private addresses")
    return host, target


def window(port):
    fixed = {"PREALLOCATED_VUS": "400", "MAX_VUS": "400", "LMT_PERCENT": "0",
             "BLOCKED_IP_PERCENT": "0", "TRAFFIC_RATES": ""}
    ports = "807[49]" if os.environ.get("BENCHMARK_AWS_H2O_ONLY") == "1" else "807[0-7]"
    if (not re.fullmatch(ports, port) or os.environ.get("VUS")
            or any(os.environ.get(key) != value for key, value in fixed.items())):
        raise ValueError("Expected a sustained receiver or calibration port and fixed traffic controls")
    duration, rate = os.environ["DURATION"], os.environ["RATE"]
    minutes = os.environ.get("SUSTAINED_MINUTES")
    diagnostic = os.environ.get("BENCHMARK_WORKLOAD") == "go-kafka-trial"
    if diagnostic and port not in ("8072", "8074"):
        raise ValueError("The Go diagnostic can target only Go or the counting responder")
    if minutes is None and (duration, rate) == ("10s", "3000"):
        return duration, rate, "", 10
    if port == "8074":
        expected_minutes = "1"
        rates = ("12500",) if diagnostic else ("3750", "10000")
    else:
        expected_minutes = "3"
        rates = ("10000",) if diagnostic else ("8000",)
    if minutes != expected_minutes or duration != f"{minutes}m" or rate not in rates:
        raise ValueError("Unexpected sustained rate, duration or minute count for this port")
    return duration, rate, f"SUSTAINED_MINUTES={minutes}", 60 * int(minutes)


def main():
    host, target = endpoints()
    if sys.argv[1:] == ["--check"]:
        return 0
    port, output = sys.argv[1:]
    duration, rate, minute_setting, seconds = window(port)
    # The target creates ~/aws-sustained before calibration or any trial.
    root = os.path.join(os.path.realpath(Path.home()), "aws-sustained")
    resolved = os.path.realpath(output)
    if not resolved.startswith(root + os.sep):
        raise ValueError("Expected a summary inside ~/aws-sustained")
    summary = Path(resolved)
    status_file = summary.with_suffix(".exit")
    if (summary.suffix != ".json" or Path(output).is_symlink()
            or os.path.lexists(summary) or os.path.lexists(status_file)):
        raise ValueError(f"Expected a fresh JSON output path, got {summary}")

    # Only validated private addresses, numeric controls and the local script
    # digest cross SSH. Keep progress on stderr and the summary alone on stdout.
    digest = hashlib.sha256(Path(__file__).with_name("load-test.js").read_bytes()).hexdigest()
    h2o = "BENCHMARK_AWS_H2O_ONLY=1" if os.environ.get("BENCHMARK_AWS_H2O_ONLY") == "1" else ""
    script = f"""set -eu
cd /home/ubuntu/rtb
echo '{digest}  k6/load-test.js' | sha256sum --check --status
work=$(mktemp -d)
trap 'rm -rf -- "$work"' EXIT
status=0
timeout -k 5s {seconds + 60}s env -i HOME="$work" PATH=/usr/local/bin:/usr/bin:/bin K6_NO_USAGE_REPORT=true \
  BASE_URL=http://{target}:{port} DURATION={duration} RATE={rate} TRAFFIC_RATES= {minute_setting} \
  BENCHMARK_AWS_SUSTAINED=1 BENCHMARK_TARGET_IP={target} {h2o} \
  PREALLOCATED_VUS=400 MAX_VUS=400 LMT_PERCENT=0 BLOCKED_IP_PERCENT=0 \
  /usr/local/bin/k6 run --address '' --summary-export "$work/summary.json" k6/load-test.js </dev/null >&2 || status=$?
if [ -s "$work/summary.json" ]; then cat "$work/summary.json"; fi
exit "$status"
"""
    command = ["ssh", "-F", "/dev/null", "-T", "-a", "-x", "-oBatchMode=yes",
               "-oStrictHostKeyChecking=yes", "-oGlobalKnownHostsFile=/dev/null", "-oIdentitiesOnly=yes",
               "-oClearAllForwardings=yes", "-oConnectTimeout=10", f"ubuntu@{host}", "/bin/bash", "-s"]
    # Claim the output before starting a window. A timeout leaves no success marker.
    with status_file.open("x") as stream:
        result = subprocess.run(command, input=script.encode(), stdout=subprocess.PIPE,
                                timeout=seconds + 90, env={"PATH": os.environ["PATH"]})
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
        sys.exit(f"Sustained k6 failed: {error}")
