"""Target-side controls for the experimental two-host sustained benchmark."""
import argparse
from dataclasses import dataclass
import json
import os
from pathlib import Path
import re
import signal
import subprocess
import sys

from . import go_kafka_diagnostic as diagnostic, sustained
from .lib.sustained_plan import H2O_ONLY, SERVICES, Trial


MODE_SERVICES = {"calibration": (), "campaign": SERVICES, "h2o-only": H2O_ONLY,
                 "go-diagnostic": (diagnostic.TRIAL.service,)}


@dataclass(frozen=True)
class Profile:
    run: str
    revision: str
    mode: str

    files = ("scripts/aws_sustained.py", "scripts/run-aws-sustained.py", "scripts/lib/aws_hosts.py",
             "scripts/lib/aws-level4-setup.sh", "k6/remote.py", "k6/remote_sustained.py")

    def __post_init__(self):
        if (not re.fullmatch("[0-9a-f]{24}", self.run) or not re.fullmatch("[0-9a-f]{40}", self.revision)
                or self.mode not in MODE_SERVICES):
            raise ValueError("Unexpected AWS sustained run identity")

    @property
    def services(self):
        return MODE_SERVICES[self.mode]

    @property
    def is_campaign(self):
        return self.mode in ("campaign", "h2o-only")

    @property
    def scope(self):
        if self.mode == "go-diagnostic":
            return "AWS Go producer diagnostic. k6 runs separately. Go and Kafka share the target host."
        return "AWS sustained. k6 runs separately. The receiver and Kafka share the target host."

    @property
    def calibration_rate(self):
        # The initial route check is separate from the calibration before each trial.
        return 12500 if self.mode == "go-diagnostic" else 3750

    @property
    def identity(self):
        name = "aws-go-diagnostic" if self.mode == "go-diagnostic" else "aws-sustained"
        return dict(profile=name, generator="external", mode=self.mode, run=self.run,
                    revision=self.revision, vus=400, p99_ms=sustained.P99_LIMIT_MS)

    def verify_trial(self, directory, trial, *, linger=None, measured_exit=0):
        if trial.service not in self.services:
            raise ValueError("Receiver outside the selected AWS mode")
        meta = dict(line.split("=", 1) for line in (directory / "run-meta.txt").read_text().splitlines())
        expected = dict(workload="sustained", profile=self.identity["profile"], generator="external",
                        git_dirty="false", git_sha=self.revision, services=trial.service, repeats="1",
                        rate=str(trial.rate), duration=f"{trial.minutes}m", benchmark_preset="strict-1",
                        delivery_mode="confirm", preallocated_vus="400", max_vus="400", p99_ms="5")
        if self.mode == "go-diagnostic":
            if trial != diagnostic.TRIAL or linger not in diagnostic.ORDER:
                raise ValueError("Incorrect Go diagnostic trial")
            expected.update(workload="go-kafka", kafka_linger_ms=str(linger), kafka_batch_bytes="131072",
                            kafka_acks="1", kafka_retries="0", kafka_topic_partitions="1",
                            go_max_procs="1", kafka_producer_pool_size="1", kafka_topic="bids-strict-1")
        if any(meta.get(k) != v for k, v in expected.items()):
            raise ValueError("Incorrect AWS sustained run metadata")
        check_calibration_transport(directory / "calibration")
        if measured_exit != 0 and not (self.is_campaign and measured_exit == 99):
            raise ValueError("Unexpected remote trial exit")
        for suffix, code in (("warmup", 0), ("run-01-summary", measured_exit)):
            if (directory / f"{trial.service}-{suffix}.exit").read_text().strip() != str(code):
                raise ValueError("Remote receiver window did not qualify")
        if self.mode == "go-diagnostic":
            verify_go_delivery(directory)


def verify_go_delivery(directory):
    """Cross-check diagnostic observations against the actual producer and broker totals."""
    def read(name):
        return json.loads((directory / f"{name}.json").read_text())

    runtime, = read("go-receiver-runtime")
    if (runtime["telemetry"]["kafka_diagnostics"] is not True
            or read("go-receiver-runtime-validation")["passed"] is not True):
        raise ValueError("Missing Go diagnostic runtime proof")
    final, = read("go-receiver-run-01-settled")
    delivered = final["client_succeeded"]
    drain = read("go-receiver-drain")
    if (drain["passed"] is not True or drain["aggregate_complete"] is not True
            or drain["aggregate"]["client_succeeded"] != delivered):
        raise ValueError("Go diagnostic delivery did not reconcile at drain")
    for phase, count in (("before", 0), ("after", delivered)):
        evidence = read(f"kafka-offsets-{phase}")
        partition, = evidence["broker_offsets"]
        if (evidence["topic"] != "bids-strict-1" or "error" in evidence
                or evidence["expected_records"] != count or partition["partition"] != 0
                or partition["high"] != str(count) or partition["offset"] != str(count)):
            raise ValueError("Go diagnostic Kafka offset mismatch")


def check_calibration_transport(directory):
    for step in ("warmup", "run-01-summary"):
        if (directory / f"calibration-{step}.exit").read_text().strip() != "0":
            raise ValueError("Remote calibration did not qualify")


def check_bindings(stream, port):
    ports = ("8079",) if os.environ.get("BENCHMARK_AWS_H2O_ONLY") == "1" else (
        "8070", "8071", "8072", "8073", "8075", "8076", "8077")
    if port not in ports:
        raise ValueError("Unexpected receiver port")
    container, = json.load(stream)
    bindings = container["NetworkSettings"]["Ports"]["8080/tcp"]
    expected = {("127.0.0.1", port), (os.environ["BENCHMARK_TARGET_IP"], port)}
    if len(bindings) != 2 or {(b["HostIp"], b["HostPort"]) for b in bindings} != expected:
        raise ValueError("Expected both loopback and private receiver bindings")


def verify_checkout(profile):
    if (subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip() != profile.revision
            or subprocess.check_output(["git", "status", "--porcelain"])):
        raise ValueError("Remote checkout differs from the selected revision")


def run(profile, target, generator, output):
    # Only the AWS-only entry point supplies remote settings, after local override checks.
    base = sustained.environment()
    base.update(BENCHMARK_AWS_SUSTAINED="1", BENCHMARK_TARGET_IP=target, BENCHMARK_K6_HOST=generator)
    if profile.mode == "go-diagnostic":
        base.update(BENCHMARK_AWS_GO_DIAGNOSTIC="1", BENCHMARK_WORKLOAD="go-kafka-trial")
    elif profile.mode == "h2o-only":
        base["BENCHMARK_AWS_H2O_ONLY"] = "1"
    subprocess.run([sys.executable, "k6/remote_sustained.py", "--check"], env=base, timeout=10, check=True)
    verify_checkout(profile)
    output.mkdir(mode=0o700)
    result = dict(profile.identity, status="HOLD")
    path = output / "result.json"
    sustained.save(path, result)
    # Qualify the initial private path before building any receiver. The campaign
    # also repeats calibration after conformance at 125% of each trial rate.
    directory = output / "calibration"
    directory.mkdir()
    rate = profile.calibration_rate
    with (directory / "counter.log").open("w") as log:
        subprocess.run(["node", "k6/calibrate.mjs", str(directory)],
                       env=dict(base, DURATION="1m", RATE=str(rate), SUSTAINED_MINUTES="1", TRAFFIC_RATES=""),
                       timeout=360, check=True, stdout=log, stderr=subprocess.STDOUT)
    check_calibration_transport(directory)
    result["calibration"] = sustained.calibration(directory, rate)
    verify_checkout(profile)
    if profile.mode == "calibration":
        result["status"] = "PASS"
        sustained.save(path, result)
        return 0

    sustained.save(path, result)
    if profile.mode == "go-diagnostic":
        checks = [diagnostic.environment(base, output, linger, check=True) for linger in diagnostic.LINGER_VALUES]
        runner = diagnostic.run
    else:
        checks = [sustained.trial_env(base, Trial(service), output, check=True) for service in profile.services]
        runner = sustained.run_campaign
    for env in checks:
        subprocess.run(sustained.MATRIX, env=env, check=True, timeout=60)
    sustained.pin_socket(base)
    code = runner(base, output, external=profile)
    verify_checkout(profile)
    if code == 0:
        result["status"] = (json.loads((output / "campaign.json").read_text())["status"]
                            if profile.is_campaign else "COMPLETE")
        sustained.save(path, result)
    return code


def main():
    if sys.argv[1:2] == ["--check-bindings"]:
        port, = sys.argv[2:]
        check_bindings(sys.stdin, port)
        return 0
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=MODE_SERVICES)
    parser.add_argument("run")
    parser.add_argument("revision")
    parser.add_argument("target")
    parser.add_argument("generator")
    args = parser.parse_args()
    profile = Profile(args.run, args.revision, args.mode)
    os.umask(0o077)
    signal.signal(signal.SIGTERM, signal.default_int_handler)
    signal.signal(signal.SIGHUP, signal.default_int_handler)
    return run(profile, args.target, args.generator, Path.home() / "aws-sustained")


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError, KeyboardInterrupt) as exc:
        sys.exit(f"AWS sustained HOLD — {exc or 'interrupted'}")
