#!/usr/bin/env python3
"""Run the repository's Level 4 matrix on two disposable EC2 hosts."""
import argparse
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import signal
import subprocess
import sys
import tarfile
import tempfile
import time
from urllib.request import urlopen

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.lib import aws_hosts
from scripts.lib.aws_hosts import REGION, aws, save


PORTS = {"quarkus-receiver": 8070, "quarkus-receiver-native": 8071, "go-receiver": 8072,
         "rust-receiver": 8073, "python-receiver": 8075, "spring-receiver": 8076, "node-receiver": 8077}
PURPOSE = "RTBLevel4"
HOSTS = aws_hosts.Hosts(PURPOSE, "")
tags = HOSTS.tags


def preflight():
    return aws_hosts.preflight(Path(__file__), api=aws, opener=urlopen)


def launch(state, role, key, tmp, out):
    return HOSTS.launch(state, role, key, tmp, out, shutdown_minutes=120, api=aws, clock=time)


def allow(node, ports, ip):
    aws_hosts.allow(node, ports, ip, api=aws)


def cleanup(state):
    HOSTS.cleanup(state, api=aws, clock=time)


def matrix_script(target, generator):
    # Compose merges these private bindings with the original loopback control endpoints.
    ip, peer = target["private"], generator["private"]
    ports = "".join(f'  {name}:\n    ports: ["{ip}:{port}:8080"]\n' for name, port in PORTS.items())
    return f"""set -euo pipefail
cd /home/ubuntu/rtb
echo '{peer} ssh-ed25519 {generator["host"]}' > ~/.ssh/known_hosts
ssh -nT -oBatchMode=yes -oStrictHostKeyChecking=yes -oConnectTimeout=10 ubuntu@{peer} /usr/local/bin/k6 version
cat > /home/ubuntu/level4.yml <<'COMPOSE'
services:
{ports}COMPOSE
export COMPOSE_PROJECT_NAME=rtblevel4 COMPOSE_FILE=docker-compose.yml:/home/ubuntu/level4.yml
export BENCHMARK_WORKLOAD=level4 BENCHMARK_TARGET_IP={ip} BENCHMARK_K6_HOST={peer}
export OUT_DIR=$PWD/results/level4 REPEATS=3
mkdir -p "$OUT_DIR"
timeout -k 30s 80m scripts/run-benchmark-matrix.sh
"""


def benchmark(state, out, tmp):
    key = tmp / "identity"
    subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", key], check=True)
    target = launch(state, "target", key.with_suffix(".pub").read_text().split()[1], tmp, out)
    generator = launch(state, "generator", target["client"], tmp, out)
    allow(generator, "22", target["private"])
    allow(target, "8070-8077", generator["private"])
    allow(target, "22", state["operator"])
    hosts = tmp / "known_hosts"
    hosts.write_text(f'{target["public"]} ssh-ed25519 {target["host"]}\n')
    ssh = ["ssh", "-F", "/dev/null", "-T", "-a", "-x", "-i", key, "-oIdentitiesOnly=yes",
           "-oBatchMode=yes", "-oStrictHostKeyChecking=yes", "-oGlobalKnownHostsFile=/dev/null",
           f"-oUserKnownHostsFile={hosts}", "-oConnectTimeout=15", "-oServerAliveInterval=15",
           "-oServerAliveCountMax=3", "ubuntu@" + target["public"]]
    print(f"Running Level 4. Follow {out}/matrix.log for progress.", flush=True)
    with (out / "matrix.log").open("wb") as log:
        status = subprocess.run([*ssh, "bash", "-s"], input=matrix_script(target, generator).encode(),
                                stdout=log, stderr=subprocess.STDOUT, timeout=4900).returncode
    archive = out / "evidence.tar.gz"
    with archive.open("wb") as stream:
        subprocess.run([*ssh, "tar -C /home/ubuntu/rtb/results -czf - level4"], stdout=stream, check=True, timeout=240)
    # Leave arbitrary paths in the archive. Expose only known regular reports locally.
    with tarfile.open(archive) as data:
        for item in data:
            if item.name in ("level4/traffic.csv", "level4/runs.csv", "level4/run-meta.txt") and item.isfile():
                with (out / Path(item.name).name).open("xb") as report:
                    shutil.copyfileobj(data.extractfile(item), report)
    if status or not all((out / name).is_file() for name in ("traffic.csv", "runs.csv", "run-meta.txt")):
        raise RuntimeError(f"Matrix did not qualify (exit {status}). See {out}/matrix.log")
    meta = dict(line.split("=", 1) for line in (out / "run-meta.txt").read_text().splitlines())
    if (meta["git_sha"] != state["revision"] or meta["git_dirty"] != "false" or meta["workload"] != "level4"
            or meta["generator"] != "external" or meta["repeats"] != "3" or set(meta["services"].split()) != PORTS.keys()):
        raise RuntimeError("Unexpected checkout or benchmark settings in run-meta.txt")
    print("Level 4 passed. Compare the phase latencies in traffic.csv.")


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--run", action="store_true", help="launch paid instances and run all seven receivers")
    mode.add_argument("--cleanup", metavar="RUN_ID", help="retry cleanup using this checkout's local run record")
    args = parser.parse_args()
    if not args.run and args.cleanup is None:
        print("Offline preview. Add --run to spend about US$0.83/hour in us-east-1 for two m7i.2xlarge hosts,\n"
              "two IPv4 addresses and 120 GiB gp3. Level 4 calibrates k6 and runs seven receivers three times.\n"
              "Automatic cleanup on exit. Read docs/AWS_LEVEL4.md before launching.")
        return
    os.umask(0o077)
    run = secrets.token_hex(12) if args.run else args.cleanup
    if not re.fullmatch("[a-f0-9]{24}", run):
        raise ValueError("Expected a 24-character hexadecimal run ID")
    out = ROOT / "results" / f"aws-level4-{run}"
    record = out / "aws.json"
    if any(path.is_symlink() for path in (out.parent, out, record)):
        raise ValueError("Use a local results directory without symlinks")
    if args.run:
        state = dict(preflight(), run=run, account=aws("get-caller-identity")["Account"])
        out.mkdir(parents=True)
        save(state, out)
    else:
        state = json.loads(record.read_text())
        if state["run"] != run or state["region"] != REGION:
            raise ValueError("Invalid local run record")
    print(f"Run ID {run}. Results in {out}", flush=True)
    for sig in (signal.SIGTERM, signal.SIGHUP):
        signal.signal(sig, signal.default_int_handler)
    try:
        if args.run:
            with tempfile.TemporaryDirectory() as directory:
                benchmark(state, out, Path(directory))
    finally:
        for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
            signal.signal(sig, signal.SIG_IGN)
        try:
            cleanup(state)
        except Exception:
            print(f"Cleanup unconfirmed. Retry with python3 scripts/run-aws-level4.py --cleanup {run}", file=sys.stderr)
            raise


if __name__ == "__main__":
    try:
        main()
    except (OSError, RuntimeError, ValueError, KeyError, subprocess.SubprocessError, tarfile.TarError,
            KeyboardInterrupt) as error:
        sys.exit(str(error) or "Interrupted")
