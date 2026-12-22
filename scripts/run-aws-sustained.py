#!/usr/bin/env python3
"""Preview or explicitly launch the experimental two-host AWS sustained benchmark."""
import argparse
import ipaddress
import json
import os
from pathlib import Path
import re
import secrets
import signal
import subprocess
import sys
import tarfile
import tempfile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from scripts import go_kafka_diagnostic as diagnostic, sustained
from scripts.aws_sustained import Profile, check_calibration_transport
from scripts.lib import aws_hosts
from scripts.lib.sustained_plan import MINUTES, RATE, campaign, campaign_status

HOSTS = aws_hosts.Hosts("RTBSustained", "sustained-")
OUTPUT = Path.home() / ".local/state/rtb-ingress-benchmark/aws-sustained"
# Leave time for sequential guest setup, evidence transfer and cleanup.
LIMIT_MINUTES = {"calibration": 10, "campaign": 120, "go-diagnostic": 90, "h2o-only": 45}
TARGET_PORTS = {"calibration": ("8074",), "campaign": ("8070-8077",),
                "go-diagnostic": ("8072", "8074"), "h2o-only": ("8074", "8079")}


def target_script(profile, target, generator):
    ip = ipaddress.IPv4Address(target["private"])
    peer = ipaddress.IPv4Address(generator["private"])
    if ip == peer or not re.fullmatch("[A-Za-z0-9+/]{68}", generator["host"]):
        raise ValueError("Invalid generator identity")
    return f"""set -euo pipefail
cd /home/ubuntu/rtb
echo '{peer} ssh-ed25519 {generator["host"]}' > ~/.ssh/known_hosts
ssh -nT -F /dev/null -oBatchMode=yes -oStrictHostKeyChecking=yes -oConnectTimeout=10 ubuntu@{peer} \
  'cd /home/ubuntu/rtb && test "$(git rev-parse HEAD)" = {profile.revision} && test -z "$(git status --porcelain)" && /usr/local/bin/k6 version'
timeout -k 180s {LIMIT_MINUTES[profile.mode]}m python3 -m scripts.aws_sustained {profile.mode} {profile.run} {profile.revision} {ip} {peer}
"""


def verify_campaign(data, profile, root):
    if data["services"] != list(profile.services) or data.get("rate") != RATE or data.get("minutes") != MINUTES:
        raise ValueError("Unexpected receiver set or schedule")
    rows = enumerate(data["observations"], 1)

    def replay(trial):
        index, row = next(rows, (None, None))
        if not row or any(row[key] != value for key, value in vars(trial).items()):
            raise ValueError("Missing or out-of-order sustained trial")
        if row["status"] not in ("PASS", "FAIL", "RECEIVER_HOLD"):
            raise ValueError("Unqualified sustained trial")
        name = f"{index:03d}-{trial.stage}-{trial.service}-{trial.rate}"
        if row["directory"] != name:
            raise ValueError("Incorrect trial evidence directory")
        directory = root / name
        code = 99 if row["status"] == "RECEIVER_HOLD" else 0
        profile.verify_trial(directory, trial, measured_exit=code)
        recorded = json.loads((directory / "trial.json").read_text())
        if (recorded["status"] != row["status"] or sustained.evaluate(directory, trial, code) != recorded
                or recorded["reasons"] != row["reasons"]):
            raise ValueError(f"Inconsistent trial evidence for {name}")
        return row["status"]

    expected = campaign(replay, services=profile.services)
    status = campaign_status(expected, services=profile.services)
    if (next(rows, None) is not None or data["results"] != expected
            or status == "HOLD" or data["status"] != status):
        raise ValueError("Incomplete or inconsistent campaign")
    return status


def verify_diagnostic(data, profile, root):
    """Reconstruct the paired report from the four independent sets of observations."""
    rows = []
    containers = set()
    image = None
    for name, linger in diagnostic.schedule():
        directory = root / name
        profile.verify_trial(directory, diagnostic.TRIAL, linger=linger)
        binding = json.loads((directory / "go-receiver-conformance-image-binding.json").read_text())
        image = image or binding["expected_image_id"]
        if (binding["passed"] is not True or not re.fullmatch("sha256:[a-f0-9]{64}", image)
                or binding["actual_image_id"] != image or binding["expected_image_id"] != image):
            raise ValueError("Go diagnostic image changed or failed conformance binding")
        for role in ("receiver", "kafka"):
            start, end = (json.loads((directory / f"go-receiver-run-01-{role}-{edge}.json").read_text())["id"]
                          for edge in ("start", "end"))
            if (not re.fullmatch("[a-f0-9]{64}", start) or start != end or start in containers
                    or role == "receiver" and start != binding["container_id"]):
                raise ValueError("Expected fresh, stable diagnostic containers")
            containers.add(start)
        measured = diagnostic.evaluate(directory, linger, 0)
        if measured["status"] not in ("PASS", "FAIL"):
            raise ValueError(f"Unqualified Go diagnostic trial {name}")
        rows.append(dict(measured, directory=name, linger_ms=linger))
    expected = dict(diagnostic.header(profile), trials=rows, comparison=diagnostic.compare(rows))
    if data != expected:
        raise ValueError("Go diagnostic evidence differs from the reconstructed comparison")


def copy_reports(archive, root, services):
    # Copy only bounded, regular inputs to the evaluator. Never extract links or
    # accept a directory supplied by campaign.json as a filesystem path.
    calibration = {"calibration/calibration-" + suffix for suffix in (
        "warmup.exit", "run-01-summary.exit", "run-01-summary.count", "run-01-summary.json")}
    reports = {"trial.json", "run-meta.txt", "runs.csv"} | calibration
    for service in services:
        reports.update(f"{service}-{suffix}" for suffix in (
            "warmup.exit", "run-01-summary.exit", "run-01-summary.json", "run-01-matrix.exit",
            "run-01-receiver-start.json", "run-01-receiver-end.json",
            "run-01-kafka-start.json", "run-01-kafka-end.json"))
    go_reports = reports | {"go-receiver-runtime.json", "go-receiver-runtime-validation.json",
                            "go-receiver-run-00-settled.json", "go-receiver-run-01-settled.json",
                            "go-receiver-conformance-image-binding.json", "go-receiver-drain.json",
                            "kafka-offsets-before.json", "kafka-offsets-after.json"}
    go_directories = dict(diagnostic.schedule())
    top = {"result.json", "campaign.json", "comparison.json"} | calibration
    budget = 128 * 1024 * 1024
    for item in archive:
        if not item.name.startswith("aws-sustained/"):
            continue
        name = item.name.removeprefix("aws-sustained/")
        trial, _, report = name.partition("/")
        if (name not in top and not (trial in go_directories and report in go_reports)
                and not (re.fullmatch(r"[0-9]{3}-[a-z0-9-]{1,70}", trial) and report in reports)):
            continue
        budget -= item.size
        if not item.isfile() or not 0 < item.size <= 4 * 1024 * 1024 or budget < 0:
            raise ValueError("Invalid report type or size")
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("xb") as stream:
            stream.write(archive.extractfile(item).read())


def read_evidence(out, profile, status):
    if status:
        raise RuntimeError(f"AWS sustained HOLD (exit {status}). Check {out}/runner.log and archived evidence")
    with tempfile.TemporaryDirectory(dir=out) as temp:
        root = Path(temp)
        with tarfile.open(out / "evidence.tar.gz", "r|gz") as archive:
            copy_reports(archive, root, profile.services)
        result = json.loads((root / "result.json").read_text())
        expected = {"calibration": ("PASS",), "campaign": ("COMPLETE", "PARTIAL"),
                    "h2o-only": ("COMPLETE", "PARTIAL"), "go-diagnostic": ("COMPLETE",)}
        if result["status"] not in expected[profile.mode] or any(result[k] != v for k, v in profile.identity.items()):
            raise ValueError("Mismatched AWS sustained result")
        check_calibration_transport(root / "calibration")
        if sustained.calibration(root / "calibration", profile.calibration_rate) != result["calibration"]:
            raise ValueError("Initial calibration did not qualify")
        report = root / "campaign.json"
        comparison = root / "comparison.json"
        if (report.exists() and not profile.is_campaign
                or comparison.exists() and profile.mode != "go-diagnostic"):
            raise ValueError("Unexpected report for selected AWS mode")
        if profile.mode == "go-diagnostic":
            data = json.loads(comparison.read_text())
            verify_diagnostic(data, profile, root)
            comparison.rename(out / comparison.name)
            print(f"Go diagnostic complete. Comparison {data['comparison']['status']}. Review comparison.json.")
        elif profile.is_campaign:
            data = json.loads(report.read_text())
            if any(data[k] != v for k, v in profile.identity.items()):
                raise ValueError("Campaign belongs to a different run")
            if verify_campaign(data, profile, root) != result["status"]:
                raise ValueError("Campaign status differs from the verified outcomes")
            report.rename(out / report.name)
            for service, row in data["results"].items():
                print(service, row["status"])
        (root / "result.json").rename(out / "result.json")
        if result["status"] == "PARTIAL":
            raise RuntimeError("Campaign PARTIAL. Review per-receiver results in campaign.json.")


def benchmark(state, out, tmp):
    profile = Profile(state["run"], state["revision"], state["mode"])
    key = tmp / "identity"
    subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", key], check=True, timeout=15)
    shutdown = LIMIT_MINUTES[profile.mode] + 60
    target = HOSTS.launch(state, "target", key.with_suffix(".pub").read_text().split()[1],
                          tmp, out, shutdown_minutes=shutdown)
    generator = HOSTS.launch(state, "generator", target["client"], tmp, out, shutdown_minutes=shutdown)
    script = target_script(profile, target, generator)
    aws_hosts.allow(generator, "22", target["private"])
    for port in TARGET_PORTS[profile.mode]:
        aws_hosts.allow(target, port, generator["private"])
    aws_hosts.allow(target, "22", state["operator"])
    hosts = tmp / "known_hosts"
    hosts.write_text(f'{target["public"]} ssh-ed25519 {target["host"]}\n')
    ssh = ["ssh", "-F", "/dev/null", "-T", "-a", "-x", "-i", key, "-oIdentitiesOnly=yes",
           "-oBatchMode=yes", "-oStrictHostKeyChecking=yes", "-oGlobalKnownHostsFile=/dev/null",
           f"-oUserKnownHostsFile={hosts}", "-oConnectTimeout=15", "-oServerAliveInterval=15",
           "-oServerAliveCountMax=3", "ubuntu@" + target["public"]]
    print(f"Running sustained {profile.mode}. Follow {out}/runner.log", flush=True)
    with (out / "runner.log").open("xb") as log:
        try:
            status = subprocess.run([*ssh, "bash", "-s"], input=script.encode(), stdout=log,
                                    stderr=subprocess.STDOUT, timeout=LIMIT_MINUTES[profile.mode] * 60 + 240).returncode
        except subprocess.TimeoutExpired:
            status = 124
    with (out / "evidence.tar.gz").open("xb") as archive:
        subprocess.run([*ssh, "tar -C /home/ubuntu -czf - aws-sustained"], stdout=archive, check=True, timeout=600)
    read_evidence(out, profile, status)
    if profile.mode == "calibration":
        print("Initial calibration passed. No receivers were run.")
    elif profile.is_campaign:
        print("Campaign complete. Check individual PASS and FAIL outcomes in campaign.json.")


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--run-calibration", dest="mode", action="store_const", const="calibration",
                      help="launch paid hosts for the initial counting responder check only")
    mode.add_argument("--run-campaign", dest="mode", action="store_const", const="campaign",
                      help="launch paid hosts for the seven-receiver sustained campaign")
    mode.add_argument("--run-h2o-only", dest="mode", action="store_const", const="h2o-only",
                      help="launch paid hosts for one C + H2O sustained trial")
    mode.add_argument("--run-go-diagnostic", dest="mode", action="store_const", const="go-diagnostic",
                      help="launch paid hosts for the Go-only Kafka linger comparison")
    mode.add_argument("--cleanup", metavar="RUN_ID", help="retry cleanup for this sustained run only")
    args = parser.parse_args()
    if args.mode is None and args.cleanup is None:
        print("Offline preview · experimental AWS sustained · two m7i.2xlarge hosts in us-east-1\n"
              "400 fixed VUs, p99 <= 5 ms per minute, zero drops. All run options incur charges.\n"
              "--run-calibration   Counting responder only, 10s at 3,000/s then 60s at 3,750/s.\n"
              f"--run-h2o-only      C + H2O only, {RATE:,}/s for {MINUTES} min. 3,750/s then 10,000/s calibration. "
              f"Up to {LIMIT_MINUTES['h2o-only']} min plus setup.\n"
              "--run-go-diagnostic Go only, 12,500/s calibration, 4 x 3 min at 10,000/s. "
              "Linger 0/1/1/0 ms. Up to 90 min plus setup.\n"
              "--run-campaign      Quarkus JVM, Quarkus Native, Go, Rust, Python, Spring WebFlux and Node.js.\n"
              f"                    {RATE:,}/s for {MINUTES} min each. 10,000/s calibration before each receiver. "
              f"Up to {LIMIT_MINUTES['campaign']} min plus setup.\n"
              "Separate cleanup and private evidence. Read docs/AWS_SUSTAINED.md before launching.")
        return
    os.umask(0o077)
    run = secrets.token_hex(12) if args.mode else args.cleanup
    if not re.fullmatch("[a-f0-9]{24}", run):
        raise ValueError("Expected a 24-character hexadecimal run ID")
    out = OUTPUT / run
    record = out / "aws.json"
    if out.resolve().is_relative_to(ROOT) or any(p.is_symlink() for p in (OUTPUT.parent, OUTPUT, out, record)):
        raise ValueError("Expected a private sustained directory outside the checkout")
    if args.mode:
        state = dict(aws_hosts.preflight(Path(__file__)), run=run, purpose=HOSTS.purpose,
                     mode=args.mode, account=aws_hosts.aws("get-caller-identity")["Account"])
        out.mkdir(parents=True)
        aws_hosts.save(state, out)
    else:
        state = json.loads(record.read_text())
        if (state["run"] != run or state["purpose"] != HOSTS.purpose or state["region"] != aws_hosts.REGION
                or state["mode"] not in LIMIT_MINUTES):
            raise ValueError("Invalid AWS sustained run record")
    print(f"Sustained run {run}. Results in {out}", flush=True)
    for sig in (signal.SIGTERM, signal.SIGHUP):
        signal.signal(sig, signal.default_int_handler)
    try:
        if args.mode:
            with tempfile.TemporaryDirectory() as tmp:
                benchmark(state, out, Path(tmp))
    finally:
        for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
            signal.signal(sig, signal.SIG_IGN)
        try:
            HOSTS.cleanup(state)
        except Exception:
            print(f"Cleanup unconfirmed. Retry with python3 scripts/run-aws-sustained.py --cleanup {run}", file=sys.stderr)
            raise


if __name__ == "__main__":
    try:
        main()
    except (OSError, RuntimeError, ValueError, KeyError, TypeError, subprocess.SubprocessError, tarfile.TarError,
            KeyboardInterrupt) as error:
        sys.exit(str(error) or "Interrupted")
