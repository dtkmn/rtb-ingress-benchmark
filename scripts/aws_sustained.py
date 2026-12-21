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

from . import sustained
from .lib.sustained_plan import SERVICES, SCOUT_RATES, Trial


@dataclass(frozen=True)
class Profile:
    run: str
    revision: str
    mode: str

    scope = "AWS sustained. k6 runs separately. The receiver and Kafka share the target host."
    files = ("scripts/aws_sustained.py", "scripts/run-aws-sustained.py", "scripts/lib/aws_hosts.py",
             "scripts/lib/aws-level4-setup.sh", "k6/remote.py", "k6/remote_sustained.py")

    def __post_init__(self):
        if (not re.fullmatch("[0-9a-f]{24}", self.run) or not re.fullmatch("[0-9a-f]{40}", self.revision)
                or self.mode not in ("calibration", "campaign")):
            raise ValueError("Unexpected AWS sustained run identity")

    @property
    def identity(self):
        return dict(profile="aws-sustained", generator="external", mode=self.mode, run=self.run,
                    revision=self.revision, vus=400, p99_ms=sustained.P99_LIMIT_MS)

    def verify_trial(self, directory, trial):
        meta = dict(line.split("=", 1) for line in (directory / "run-meta.txt").read_text().splitlines())
        expected = dict(workload="sustained", profile="aws-sustained", generator="external",
                        git_dirty="false", git_sha=self.revision, services=trial.service, repeats="1",
                        rate=str(trial.rate), duration=f"{trial.minutes}m", benchmark_preset="strict-1",
                        delivery_mode="confirm", preallocated_vus="400", max_vus="400", p99_ms="5")
        if any(meta.get(k) != v for k, v in expected.items()):
            raise ValueError("Incorrect AWS sustained run metadata")
        check_calibration_transport(directory / "calibration")
        for suffix in ("warmup", "run-01-summary"):
            if (directory / f"{trial.service}-{suffix}.exit").read_text().strip() != "0":
                raise ValueError("Remote receiver window did not qualify")


def check_calibration_transport(directory):
    for step in ("warmup", "run-01-summary"):
        if (directory / f"calibration-{step}.exit").read_text().strip() != "0":
            raise ValueError("Remote calibration did not qualify")


def check_bindings(inspect, port):
    if port not in ("8070", "8071", "8072", "8073"):
        raise ValueError("Unexpected receiver port")
    container, = json.loads(Path(inspect).read_text())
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
    rate = (5 * SCOUT_RATES[0] + 3) // 4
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
    for service in SERVICES:
        trial = Trial(service, "scout", SCOUT_RATES[0], 3, 1)
        subprocess.run(sustained.MATRIX, env=sustained.trial_env(base, trial, output, check=True),
                       check=True, timeout=60)
    sustained.pin_socket(base)
    code = sustained.run_campaign(base, output, external=profile)
    verify_checkout(profile)
    if code == 0:
        result["status"] = "COMPLETE"
        sustained.save(path, result)
    return code


def main():
    if sys.argv[1:2] == ["--check-bindings"]:
        check_bindings(*sys.argv[2:])
        return 0
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("calibration", "campaign"))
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
