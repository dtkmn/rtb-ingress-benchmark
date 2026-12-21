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

from scripts import sustained
from scripts.aws_sustained import Profile, check_calibration_transport
from scripts.lib import aws_hosts
from scripts.lib.sustained_plan import SERVICES, SCOUT_RATES, campaign

HOSTS = aws_hosts.Hosts("RTBSustained", "sustained-")
OUTPUT = Path.home() / ".local/state/rtb-ingress-benchmark/aws-sustained"
# Leave time for sequential guest setup, evidence transfer and cleanup.
LIMIT_MINUTES = {"calibration": 10, "campaign": 900}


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
    if data["services"] != list(SERVICES) or data["scout_rates"] != list(SCOUT_RATES):
        raise ValueError("Unexpected receiver set or schedule")
    # A truncated report cannot establish bounds, even if its last trial passed.
    rows = enumerate(data["observations"], 1)

    def replay(trial):
        index, row = next(rows, (None, None))
        if not row or any(row[key] != value for key, value in vars(trial).items()):
            raise ValueError("Missing or out-of-order sustained trial")
        if row["status"] not in ("PASS", "FAIL"):
            raise ValueError("Unqualified sustained trial")
        name = f"{index:03d}-{trial.stage}-{trial.service}-{trial.rate}"
        if row["directory"] != name:
            raise ValueError("Incorrect trial evidence directory")
        directory = root / name
        profile.verify_trial(directory, trial)
        recorded = json.loads((directory / "trial.json").read_text())
        if recorded["status"] != row["status"] or sustained.evaluate(directory, trial, 0) != recorded:
            raise ValueError(f"Inconsistent trial evidence for {name}")
        return row["status"]

    expected = campaign(replay)
    if (next(rows, None) is not None or data["results"] != expected
            or any(r["status"] not in ("BRACKETED", "LOWER_BOUND", "UPPER_BOUND") for r in expected.values())):
        raise ValueError("Incomplete or inconsistent campaign")


def copy_reports(archive, root):
    # Copy only bounded, regular inputs to the evaluator. Never extract links or
    # accept a directory supplied by campaign.json as a filesystem path.
    calibration = {"calibration/calibration-" + suffix for suffix in (
        "warmup.exit", "run-01-summary.exit", "run-01-summary.count", "run-01-summary.json")}
    reports = {"trial.json", "run-meta.txt", "runs.csv"} | calibration
    for service in SERVICES:
        reports.update(f"{service}-{suffix}" for suffix in (
            "warmup.exit", "run-01-summary.exit", "run-01-summary.json",
            "run-01-receiver-start.json", "run-01-receiver-end.json",
            "run-01-kafka-start.json", "run-01-kafka-end.json"))
    top = {"result.json", "campaign.json"} | calibration
    budget = 128 * 1024 * 1024
    for item in archive:
        if not item.name.startswith("aws-sustained/"):
            continue
        name = item.name.removeprefix("aws-sustained/")
        trial, _, report = name.partition("/")
        if name not in top and not (re.fullmatch(r"[0-9]{3}-[a-z0-9-]{1,70}", trial) and report in reports):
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
            copy_reports(archive, root)
        result = json.loads((root / "result.json").read_text())
        expected = "PASS" if profile.mode == "calibration" else "COMPLETE"
        if result["status"] != expected or any(result[k] != v for k, v in profile.identity.items()):
            raise ValueError("Mismatched AWS sustained result")
        check_calibration_transport(root / "calibration")
        if sustained.calibration(root / "calibration", (5 * SCOUT_RATES[0] + 3) // 4) != result["calibration"]:
            raise ValueError("Initial calibration did not qualify")
        report = root / "campaign.json"
        if profile.mode == "campaign":
            data = json.loads(report.read_text())
            if any(data[k] != v for k, v in profile.identity.items()):
                raise ValueError("Campaign belongs to a different run")
            verify_campaign(data, profile, root)
            report.rename(out / report.name)
        elif report.exists():
            raise ValueError("Unexpected campaign in calibration-only evidence")
        (root / "result.json").rename(out / "result.json")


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
    aws_hosts.allow(target, "8074" if profile.mode == "calibration" else "8070-8074", generator["private"])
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
    print("Initial calibration passed. No receivers were run." if profile.mode == "calibration"
          else "Experimental campaign complete. Review campaign.json and the per-trial evidence.")


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--run-calibration", dest="mode", action="store_const", const="calibration",
                      help="launch paid hosts for the initial counting responder check only")
    mode.add_argument("--run-campaign", dest="mode", action="store_const", const="campaign",
                      help="launch paid hosts for the full four-receiver sustained campaign")
    mode.add_argument("--cleanup", metavar="RUN_ID", help="retry cleanup for this sustained run only")
    args = parser.parse_args()
    if args.mode is None and args.cleanup is None:
        print("Offline preview · experimental AWS sustained · two m7i.2xlarge hosts in us-east-1\n"
              "400 fixed VUs, p99 <= 5 ms per minute, zero drops. Both execution options incur charges.\n"
              "--run-calibration   Counting responder only, 10s at 3,000/s then 60s at 3,750/s.\n"
              "--run-campaign      Quarkus JVM, Quarkus Native, Go and Rust. Up to 15 hours plus setup.\n"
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
