"""Local sustained trials, using the matrix for image, delivery and resource checks."""
import argparse
import csv
from dataclasses import asdict
import json
import math
import os
from pathlib import Path
import re
import secrets
import signal
import subprocess
import sys
import tempfile

from .lib.run_conformance_gate import GATE_FILES, fingerprint, service_fingerprint
from .lib.sustained_metrics import P99_LIMIT_MS, assess
from .lib.sustained_plan import H2O_ONLY, MINUTES, RATE, SERVICES, Trial, campaign, campaign_status


ROOT = Path(__file__).resolve().parents[1]
MATRIX = ["bash", "scripts/run-benchmark-matrix.sh"]
# These are protocol inputs, not knobs for an individual receiver.
CONTROLLED = {
    "BENCHMARK_PRESET": "strict-1", "BENCHMARK_FAIRNESS_PROFILE": "strict-1",
    "BENCHMARK_DELIVERY_MODE": "confirm", "BENCHMARK_KAFKA_ACKS": "1",
    "BENCHMARK_KAFKA_LINGER_MS": "0", "BENCHMARK_KAFKA_BATCH_BYTES": "131072",
    "BENCHMARK_TELEMETRY_PROFILE": "controlled", "BENCHMARK_CONFORMANCE": "0",
    "PREALLOCATED_VUS": "400", "MAX_VUS": "400", "WARMUP_DURATION": "10s",
    "LMT_PERCENT": "0", "BLOCKED_IP_PERCENT": "0", "K6_NO_USAGE_REPORT": "true",
}
MANAGED = {"RATE", "DURATION", "TRAFFIC_RATES", "VUS", "REPEATS", "SUSTAINED_MINUTES",
           "HTTP_SERVER_WORKERS", "GOMAXPROCS", "QUARKUS_HTTP_IO_THREADS",
           "COMPOSE_FILE", "COMPOSE_PATH_SEPARATOR", "COMPOSE_ENV_FILES", "COMPOSE_PROFILES",
           "COMPOSE_PROJECT_NAME", "KAFKA_DLQ_TOPIC"}


def inputs(extra_files=(), *, services=SERVICES):
    files = (*GATE_FILES, "scripts/collate-benchmark-results.py", "k6/load-test.js", "k6/calibrate.mjs",
             "scripts/sustained.py", "scripts/lib/sustained_plan.py", "scripts/lib/sustained_metrics.py")
    return {"protocol": fingerprint([ROOT / path for path in (*files, *extra_files)]),
            "sources": {service: service_fingerprint(service) for service in services}}


def environment():
    """Reject conflicting ambient options before running even a local calibration."""
    env = os.environ.copy()
    for key, value in env.items():
        if key in CONTROLLED and value == CONTROLLED[key]:
            continue
        if key in ("BENCHMARK_VALIDATE_ONLY", "BENCHMARK_WORKLOAD", "BENCHMARK_K6_BIN"):
            continue
        if key in MANAGED or key in CONTROLLED or key.startswith(("BENCHMARK_", "K6_")):
            raise ValueError(f"Unset {key} for the fixed sustained profile")
    if env.get("BUILD_IMAGES", "1") not in ("0", "1"):
        raise ValueError("BUILD_IMAGES must be 0 or 1")
    if env.get("DOCKER_HOST") and not env["DOCKER_HOST"].startswith("unix:///"):
        raise ValueError("Sustained trials require a local Docker socket")
    env.update(CONTROLLED, BENCHMARK_WORKLOAD="sustained-trial", REPEATS="1",
               COMPOSE_FILE="docker-compose.yml", COMPOSE_DISABLE_ENV_FILE="1",
               NO_PROXY="localhost,127.0.0.1,::1", no_proxy="localhost,127.0.0.1,::1")
    return env


def trial_env(base, trial, directory, *, check=False, report=None):
    # A new Compose project gives each observation a fresh broker, volume and process.
    env = dict(base, BENCHMARK_SERVICES=trial.service, RATE=str(trial.rate),
               DURATION=f"{trial.minutes}m", OUT_DIR=str(directory),
               COMPOSE_PROJECT_NAME="rtb-sustained-" + secrets.token_hex(12),
               BENCHMARK_VALIDATE_ONLY="1" if check else "0")
    if report:
        env.update(BENCHMARK_CONFORMANCE_REPORT=str(report), BUILD_IMAGES="0")
    return env


def save(path, data):
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(data, indent=2, allow_nan=False) + "\n")
    temporary.replace(path)


def calibration(directory, rate):
    summary = json.loads((directory / "calibration-run-01-summary.json").read_text())
    result = assess(summary, rate, 1)
    count = int((directory / "calibration-run-01-summary.count").read_text())
    if result["status"] != "PASS" or count != result["minutes"][0]["started"]:
        raise ValueError("Generator calibration failed: " + (", ".join(result["reasons"]) or "count mismatch"))
    return result


def resources(directory, trial, *, dropped_window=None):
    # The matrix writes this row only after validating both warm-ups, the final
    # drain, measured HTTP/admission/completion counts and both CPU windows.
    with (directory / "runs.csv").open(newline="") as stream:
        row, = csv.DictReader(stream)
    if row["service"] != trial.service or row["run"] != "1":
        raise ValueError("Unexpected trial identity")
    if dropped_window is not None:
        started = sum(m["started"] for m in dropped_window["minutes"])
        if (any(float(row[k]) != started for k in
                ("http_reqs_count", "accepted_responses", "admitted", "client_succeeded"))
                or float(row["dropped_iterations"]) != dropped_window["dropped_iterations"]):
            raise ValueError("Dropped window disagrees with collated HTTP or Kafka deliveries")
    data = {}
    for component in ("receiver", "kafka"):
        for key in ("cpu_seconds", "cpu_avg_cores", "mem_avg_bytes", "mem_max_bytes",
                    "mem_first_bytes", "mem_last_bytes", "mem_samples"):
            field = f"{component}_{key}"
            value = float(row[field])
            if not math.isfinite(value) or value <= 0:
                raise ValueError(f"Missing {field} measurement")
            data[field] = value
        if data[f"{component}_mem_samples"] < trial.minutes * 30:
            raise ValueError(f"Sparse {component} telemetry")
        # Docker may omit cgroup throttle accounting. Keep absence explicit.
        prefix = f"{trial.service}-run-01-{component}"
        counters = [json.loads((directory / f"{prefix}-{edge}.json").read_text())
                    ["cpu_stats"].get("throttling_data", {}).get("throttled_time") for edge in ("start", "end")]
        delta = None
        if None not in counters:
            if any(type(v) is not int or v < 0 for v in counters) or counters[1] < counters[0]:
                raise ValueError(f"Invalid {component} throttle counters")
            delta = (counters[1] - counters[0]) / 1e9
        data[component + "_throttled_seconds"] = delta
    data["requests_per_cpu_second"] = float(row["http_reqs_count"]) / (
        data["receiver_cpu_seconds"] + data["kafka_cpu_seconds"])
    return data


def evaluate(directory, trial, exit_code):
    result = {"status": "HOLD", "reasons": [], "minutes": []}
    try:
        measured = directory / f"{trial.service}-run-01-summary.json"
        if measured.exists():
            result = assess(json.loads(measured.read_text()), trial.rate, trial.minutes)
            result["load_status"] = result["status"]
        check = directory / "calibration"
        if (check / "calibration-run-01-summary.json").exists():
            result["calibration"] = calibration(check, (5 * trial.rate + 3) // 4)
        # A threshold exit alone cannot distinguish measured drops from
        # failed prerequisites or warnings. Require completed matrix checks.
        isolated = (trial.stage != "diagnostic" and exit_code == 99 and result.get("drops_only")
                    and (directory / f"{trial.service}-run-01-matrix.exit").read_text().strip() == "99")
        if exit_code != 0 and not isolated:
            raise ValueError(f"Matrix exit {exit_code}. Check matrix.log for failed prerequisites or delivery")
        if not measured.exists() or "calibration" not in result:
            raise ValueError("Missing k6 or calibration summary")
        resource = resources(directory, trial, dropped_window=result if isolated else None)
        result["resources"] = resource
        if (resource["kafka_cpu_avg_cores"] >= 1.8 or resource["kafka_mem_max_bytes"] >= 0.95 * 2**30
                or (resource["kafka_throttled_seconds"] or 0) >= 0.01 * trial.minutes * 60):
            raise ValueError("Kafka reached the CPU or memory guard. Attribution is uncertain")
        if isolated:
            result["status"] = "RECEIVER_HOLD"
    except (OSError, ValueError, TypeError, KeyError, AttributeError, IndexError, OverflowError) as error:
        result["status"] = "HOLD"
        result["reasons"].append(str(error))
    return result


def cleanup(env, log):
    """Clean only the generated project names from this private trial directory."""
    projects = [env["COMPOSE_PROJECT_NAME"]]
    gate = Path(env["OUT_DIR"]) / "conformance"
    if (gate / "compose.json").exists() and not (gate / "cleanup-proof.json").exists():
        # An interrupted gate has a separate project. Use the repository's
        # Compose file for cleanup, never execute an archived Compose file.
        project = json.loads((gate / "compose.json").read_text())["name"]
        if not re.fullmatch("rtb-f5-[a-f0-9]{12}", project):
            raise ValueError("Unexpected conformance project")
        projects.append(project)
    profile = "h2o" if env["BENCHMARK_SERVICES"] in H2O_ONLY else "receivers"
    for project in projects:
        subprocess.run(["docker", "compose", "-p", project, "--profile", profile, "down", "--volumes"],
                       env=env, cwd=ROOT, stdout=log, stderr=subprocess.STDOUT, timeout=120, check=True)


def execute(env, log, minutes):
    """Bound child lifetime and remove only this trial's disposable Compose project."""
    with subprocess.Popen(MATRIX, env=env, cwd=ROOT, start_new_session=True,
                          stdout=log, stderr=subprocess.STDOUT) as child:
        try:
            return child.wait(timeout=minutes * 60 + 3600)
        finally:
            try:
                if child.poll() is None:
                    # Let the conformance gate unwind its own finally block first.
                    os.killpg(child.pid, signal.SIGINT)
                    try:
                        child.wait(timeout=120)
                    except subprocess.TimeoutExpired:
                        os.killpg(child.pid, signal.SIGKILL)
                        child.wait()
            finally:
                cleanup(env, log)


def run_campaign(base, output, *, external=None, services=None):
    if external is not None and services is not None:
        raise ValueError("The AWS mode owns its receiver schedule")
    if services is None:
        services = external.services if external else SERVICES
    if services not in (SERVICES, H2O_ONLY):
        raise ValueError("Unexpected sustained receiver schedule")
    sequence = []

    def snapshot():
        return inputs(external.files if external else (), services=services)

    protocol = {"scope": external.scope if external else "Local receiver plus Kafka. Receiver-only attribution withheld",
                "p99_ms": P99_LIMIT_MS, "vus": 400, "rate": RATE, "minutes": MINUTES, "services": services,
                "inputs": snapshot(), "observations": sequence}
    if external:
        protocol.update(external.identity)
    path = output / "campaign.json"

    def run(trial):
        name = f"{len(sequence)+1:03d}-{trial.stage}-{trial.service}-{trial.rate}"
        directory = output / name
        directory.mkdir()
        env = trial_env(base, trial, directory)
        item = dict(asdict(trial), directory=name, project=env["COMPOSE_PROJECT_NAME"], status="RUNNING")
        sequence.append(item)
        save(path, protocol)
        print(name, flush=True)
        try:
            if snapshot() != protocol["inputs"]:
                raise ValueError("Benchmark inputs changed between trials")
            with (directory / "matrix.log").open("w") as log:
                code = execute(env, log, trial.minutes)
            result = evaluate(directory, trial, code)
            if external and (code == 0 or result["status"] == "RECEIVER_HOLD"):
                external.verify_trial(directory, trial, measured_exit=code)
            if snapshot() != protocol["inputs"]:
                result["status"] = "HOLD"
                result["reasons"].append("Benchmark inputs changed during measurement")
        except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError, KeyboardInterrupt) as error:
            result = dict(status="HOLD", reasons=[str(error) or "Interrupted"], minutes=[])
        save(directory / "trial.json", result)
        item.update(status=result["status"], reasons=result["reasons"])
        save(path, protocol)
        print(item["status"], *item["reasons"], flush=True)
        return item["status"]

    outcomes = campaign(run, services=services)
    protocol["results"] = outcomes
    status = protocol["status"] = campaign_status(outcomes, services=services)
    save(path, protocol)
    for service, row in outcomes.items():
        print(service, row["status"])
    print("Campaign", status, flush=True)
    # A partial schedule must reach the controller for independent replay.
    return int(status == "HOLD" or (not external and status == "PARTIAL"))


def pin_socket(base):
    # Resolve and pin the local socket before launching or cleaning any project.
    host = subprocess.check_output(["docker", "context", "inspect", "--format", "{{.Endpoints.docker.Host}}"],
                                   env=base, text=True, timeout=15).strip()
    if not host.startswith("unix:///"):
        raise ValueError("Local Docker context required")
    base.pop("DOCKER_CONTEXT", None)
    base["DOCKER_HOST"] = host


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--check", action="store_true", help="Validate inputs without starting services or load")
    mode.add_argument("--run", action="store_true", help="Run the local sustained campaign")
    mode.add_argument("--calibration", nargs=2, metavar=("DIRECTORY", "RATE"))
    parser.add_argument("--h2o-only", action="store_true", help="Select just the local C + H2O receiver")
    args = parser.parse_args()
    if args.calibration:
        if args.h2o_only:
            parser.error("--h2o-only requires --check or --run")
        calibration(Path(args.calibration[0]), int(args.calibration[1]))
        return 0
    base = environment()
    services = H2O_ONLY if args.h2o_only else SERVICES
    selection = "C + H2O" if args.h2o_only else f"{len(services)} receivers"
    print(f"Sustained Kafka confirm · {selection} · {RATE:,}/s for {MINUTES} min each · "
          f"400 fixed VUs · p99 <= {P99_LIMIT_MS:g} ms per minute", flush=True)
    parent = Path(base.get("OUT_DIR") or Path.home() / ".local/state/rtb-ingress-benchmark").resolve()
    if parent.is_relative_to(ROOT):
        raise ValueError("Select an OUT_DIR outside the checkout for private campaign evidence")
    for service in services:
        trial = Trial(service)
        subprocess.run(MATRIX, env=trial_env(base, trial, parent, check=True),
                       cwd=ROOT, check=True, timeout=60)
    if args.check:
        return 0
    pin_socket(base)
    os.umask(0o077)
    parent.mkdir(mode=0o700, exist_ok=True, parents=True)
    output = Path(tempfile.mkdtemp(prefix="sustained-", dir=parent))
    print(f"Private campaign evidence: {output}", flush=True)
    previous = signal.signal(signal.SIGTERM, signal.default_int_handler)
    try:
        return run_campaign(base, output, services=services)
    finally:
        signal.signal(signal.SIGTERM, previous)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        sys.exit(f"Sustained benchmark stopped: {exc}")
