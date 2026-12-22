"""Compare Go Kafka confirmation with 0 and 1 ms requested linger. This CLI runs locally."""
import argparse
import json
import math
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile

from . import sustained
from .lib.go_kafka_metrics import summarize
from .lib.sustained_plan import Trial


TRIAL = Trial("go-receiver", "diagnostic", 10000, 3, 1)
ORDER = (0, 1, 1, 0)  # Repeat in reverse to expose order effects.
LINGER_VALUES = tuple(dict.fromkeys(ORDER))
FILES = ("scripts/go_kafka_diagnostic.py", "scripts/lib/go_kafka_metrics.py",
         "scripts/lib/go-kafka-diagnostic.yml")


def environment(base, directory, linger, **options):
    env = sustained.trial_env(base, TRIAL, directory, **options)
    env.update(BENCHMARK_WORKLOAD="go-kafka-trial", BENCHMARK_KAFKA_LINGER_MS=str(linger))
    return env


def evaluate(directory, linger, code):
    # Keep the same calibration, minute, delivery and resource decisions as sustained.
    result = sustained.evaluate(directory, TRIAL, code)
    if len(result["minutes"]) != TRIAL.minutes:
        return result

    def read(name):
        return json.loads((directory / f"go-receiver-{name}.json").read_text())

    try:
        runtime, = read("runtime")
        producer = runtime["producer"]
        expected = {"batch_timeout_ns": 1 if linger == 0 else 1_000_000,
                    "batch_max_records": 100, "batch_bytes": 131072, "acks": 1, "max_attempts": 1}
        if (producer["instances"] != 1 or runtime["runtime"]["http_parallelism"]["effective"] != 1
                or any(producer["controls"][key]["effective"] != value for key, value in expected.items())):
            raise ValueError("Unexpected Go producer or concurrency settings")
        before, = read("run-00-settled")
        after, = read("run-01-settled")
        accepted = sum(m["http_200"] for m in result["minutes"])
        result["producer"] = summarize(before, after, accepted)
        result["worst_minute_p99_ms"] = max(m["p99_ms"] for m in result["minutes"])
        # k6 includes time to finish late requests. Dividing by the planned
        # window would turn equal arrival counts into equal throughput.
        requests = read("run-01-summary")["metrics"]["http_reqs"]
        requests = requests.get("values", requests)
        count, rate = requests["count"], requests["rate"]
        if (type(count) not in (int, float) or count != accepted or type(rate) not in (int, float)
                or not math.isfinite(rate) or rate <= 0):
            raise ValueError("Missing rate or unconfirmed HTTP requests")
        result["http_200_per_second"] = rate
    except (OSError, KeyError, ValueError, TypeError, AttributeError) as error:
        result["status"] = "HOLD"
        result["reasons"].append(f"Incomplete Go evidence: {error}")
    return result


def compare(rows):
    """Compare within each pair. Never extrapolate fixed arrivals to capacity."""
    if tuple(r["linger_ms"] for r in rows) != ORDER or any(r["status"] not in ("PASS", "FAIL") for r in rows):
        return {"status": "HOLD"}
    deltas = []
    for baseline, candidate in ((rows[0], rows[1]), (rows[3], rows[2])):
        deltas.append({key: candidate[key] - baseline[key]
                       for key in ("http_200_per_second", "worst_minute_p99_ms")})
    return {"status": "PASS" if all(r["status"] == "PASS" for r in rows) else "FAIL",
            "one_ms_passed_both_trials": all(r["status"] == "PASS" for r in rows if r["linger_ms"] == 1),
            "one_ms_minus_baseline": deltas}


def inputs(external):
    files = FILES + external.files if external else FILES
    return sustained.inputs(files, services=(TRIAL.service,))


def header(external):
    return {"scope": external.scope if external else "Local Go producer diagnostic",
            **(external.identity if external else {}), "inputs": inputs(external),
            "rate": TRIAL.rate, "minutes": TRIAL.minutes, "vus": 400,
            "p99_limit_ms": sustained.P99_LIMIT_MS, "order_ms": list(ORDER)}


def schedule():
    for index, linger in enumerate(ORDER, 1):
        yield f"{index:02d}-linger-{linger}ms", linger


def run(base, output, *, external=None):
    rows = []
    report = dict(header(external), trials=rows, comparison={"status": "HOLD"})
    path = output / "comparison.json"
    gate = None
    for name, linger in schedule():
        directory = output / name
        directory.mkdir()
        env = environment(base, directory, linger, report=gate)
        row = {"directory": directory.name, "linger_ms": linger, "status": "RUNNING"}
        rows.append(row)
        sustained.save(path, report)
        print(directory.name, flush=True)
        try:
            if inputs(external) != report["inputs"]:
                raise ValueError("Inputs changed between trials")
            with (directory / "matrix.log").open("w") as log:
                code = sustained.execute(env, log, TRIAL.minutes)
            row.update(evaluate(directory, linger, code))
            if external and code == 0:
                external.verify_trial(directory, TRIAL, linger=linger)
            if inputs(external) != report["inputs"]:
                raise ValueError("Inputs changed during measurement")
        except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError, KeyboardInterrupt) as error:
            row.update(status="HOLD", reasons=[*row.get("reasons", []), str(error) or "Interrupted"])
        gate = gate or directory / "conformance" / "summary.json"
        report["comparison"] = compare(rows)
        sustained.save(path, report)
        print(row["status"], *row["reasons"], flush=True)
        if row["status"] == "HOLD":
            break
    # A qualified p99 miss is a complete hosted measurement. Transfer and
    # verify that comparison too. The local CLI still exits nonzero on FAIL.
    status = report["comparison"]["status"]
    return int(status == "HOLD" or (not external and status == "FAIL"))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--check", action="store_true", help="Validate both configurations without load")
    mode.add_argument("--run", action="store_true", help="Run four local trials with fresh brokers and receivers")
    args = parser.parse_args()
    base = sustained.environment()
    parent = Path(base.get("OUT_DIR") or Path.home() / ".local/state/rtb-ingress-benchmark").resolve()
    if parent.is_relative_to(sustained.ROOT):
        raise ValueError("Use an OUT_DIR outside the checkout")
    print(f"Go confirm at {TRIAL.rate}/s, 400 VUs, p99 <= {sustained.P99_LIMIT_MS:g} ms per minute, "
          f"{TRIAL.minutes} min per trial, requested linger {ORDER} ms", flush=True)
    for linger in LINGER_VALUES:
        subprocess.run(sustained.MATRIX, cwd=sustained.ROOT, check=True, timeout=60,
                       env=environment(base, parent, linger, check=True))
    if args.check:
        return 0
    sustained.pin_socket(base)
    os.umask(0o077)
    parent.mkdir(mode=0o700, exist_ok=True, parents=True)
    output = Path(tempfile.mkdtemp(prefix="go-kafka-", dir=parent))
    print(f"Private results in {output / 'comparison.json'}", flush=True)
    previous = signal.signal(signal.SIGTERM, signal.default_int_handler)
    try:
        return run(base, output)
    finally:
        signal.signal(signal.SIGTERM, previous)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        sys.exit(f"Go Kafka diagnostic stopped: {exc}")
