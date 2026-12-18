#!/usr/bin/env python3
"""Run the repository's Level 4 matrix on two disposable EC2 hosts."""
import argparse
import ipaddress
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
REGION = "us-east-1"
SIZE = "m7i.2xlarge"
DISKS = {"target": 100, "generator": 20}
PORTS = {"quarkus-receiver": 8070, "quarkus-receiver-native": 8071, "go-receiver": 8072,
         "rust-receiver": 8073, "python-receiver": 8075, "spring-receiver": 8076, "node-receiver": 8077}
PURPOSE = "RTBLevel4"


def aws(action, *args):
    service = "sts" if action == "get-caller-identity" else "ec2"
    command = ["aws", service, action, "--region", REGION, "--output", "json", "--no-cli-pager",
               "--cli-connect-timeout", "8", "--cli-read-timeout", "30", *args]
    result = subprocess.run(command, capture_output=True, text=True, timeout=100)
    if result.returncode:
        error = re.search(r"An error occurred \(([\w.-]+)\)", result.stderr)
        raise RuntimeError(f"{action} failed ({error[1] if error else 'check AWS CLI credentials and network'})")
    return json.loads(result.stdout or "null")


def preflight():
    for tool in ("git", "aws", "ssh", "ssh-keygen"):
        if not shutil.which(tool):
            raise RuntimeError(f"Install {tool} before running")
    if subprocess.check_output(["git", "status", "--porcelain"], cwd=ROOT):
        raise RuntimeError("Use a clean checkout of a published commit")
    revision = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip()
    if not re.fullmatch("[a-f0-9]{40}", revision):
        raise RuntimeError("Expected a full Git commit ID")
    url = f"https://raw.githubusercontent.com/dtkmn/rtb-ingress-benchmark/{revision}/scripts/run-aws-level4.py"
    with urlopen(url, timeout=15) as response:
        if response.read() != Path(__file__).read_bytes():
            raise RuntimeError("Launcher differs from the public revision")
    with urlopen("https://checkip.amazonaws.com", timeout=15) as response:
        operator = ipaddress.IPv4Address(response.read().decode().strip())
    if not operator.is_global:
        raise RuntimeError("Cannot determine a public IPv4 for SSH")
    image = aws("describe-images", "--owners", "099720109477", "--filters", "Name=state,Values=available",
                "Name=name,Values=ubuntu/images/hvm-ssd-gp3/ubuntu-noble-24.04-amd64-server-*",
                "--query", "sort_by(Images,&CreationDate)[-1].ImageId")
    subnet = aws("describe-subnets", "--filters", "Name=default-for-az,Values=true", "Name=state,Values=available",
                 "--query", "sort_by(Subnets[?AvailableIpAddressCount >= `2`],&AvailabilityZone)[0]")
    if not image or not subnet:
        raise RuntimeError("Need Ubuntu 24.04 amd64 and a default public subnet with two free IPs")
    return dict(revision=revision, operator=str(operator), image=image, subnet=subnet["SubnetId"],
                vpc=subnet["VpcId"], zone=subnet["AvailabilityZone"], region=REGION, instance_type=SIZE)


def user_data(role, revision, key):
    # Only public keys cross EC2's control plane. The generator's login key stays on the target.
    if not re.fullmatch(r"AAAAC3NzaC1lZDI1NTE5AAAAI[A-Za-z0-9+/]{43}", key):
        raise ValueError("Invalid SSH public key")
    return f"""#!/bin/bash
set -euo pipefail
report() {{ echo "RTB-{role} $*" >/dev/ttyS0; }}
trap 'report FAILED' ERR
shutdown -P +120
exec >/var/log/rtb-setup.log 2>&1
export RTB_ROLE={role} RTB_REVISION={revision}
ssh-keygen -A
report HOST "$(cut -d' ' -f2 /etc/ssh/ssh_host_ed25519_key.pub)"
cd /home/ubuntu
install -d -o ubuntu -g ubuntu -m 700 .ssh
install -o ubuntu -g ubuntu -m 600 /dev/null .ssh/authorized_keys
echo 'restrict ssh-ed25519 {key}' >.ssh/authorized_keys
if [[ $RTB_ROLE == target ]]; then
  runuser -u ubuntu -- ssh-keygen -q -t ed25519 -N '' -f .ssh/id_ed25519
  report CLIENT "$(cut -d' ' -f2 .ssh/id_ed25519.pub)"
fi
{(ROOT / 'scripts/lib/aws-level4-setup.sh').read_text()}
report READY
"""


def tags(run, role, *kinds):
    values = {"Purpose": PURPOSE, "RunId": run, "Role": role}
    return json.dumps([{"ResourceType": kind, "Tags": [{"Key": k, "Value": v} for k, v in values.items()]}
                       for kind in kinds])


def save(state, out):
    temp = out / "aws.tmp"
    temp.write_text(json.dumps(state, indent=2) + "\n")
    temp.replace(out / "aws.json")


def launch(state, role, key, tmp, out):
    run = state["run"]
    print(f"Preparing {role} in {state['zone']}…", flush=True)
    boot = tmp / f"{role}.sh"
    boot.write_text(user_data(role, state["revision"], key))
    state["creating"] = role
    save(state, out)
    group = aws("create-security-group", "--group-name", f"rtb-{run}-{role}", "--description", "Temporary Level 4",
                "--vpc-id", state["vpc"], "--tag-specifications", tags(run, role, "security-group"))["GroupId"]
    state[role] = {"GroupId": group}
    save(state, out)
    disk = {"VolumeType": "gp3", "VolumeSize": DISKS[role], "Encrypted": True, "DeleteOnTermination": True}
    instance = aws("run-instances", "--image-id", state["image"], "--instance-type", SIZE,
                   "--client-token", f"{run}-{role}", "--subnet-id", state["subnet"], "--security-group-ids", group,
                   "--associate-public-ip-address", "--instance-initiated-shutdown-behavior", "terminate",
                   "--metadata-options", "HttpTokens=required,HttpPutResponseHopLimit=1",
                   "--block-device-mappings", json.dumps([{"DeviceName": "/dev/sda1", "Ebs": disk}]),
                   "--tag-specifications", tags(run, role, "instance", "volume"), "--user-data", f"file://{boot}",
                   "--query", "Instances[0].InstanceId")
    state[role]["InstanceId"] = instance
    del state["creating"]
    save(state, out)
    deadline = time.monotonic() + 900
    while time.monotonic() < deadline:
        time.sleep(10)
        try:
            log = aws("get-console-output", "--latest", "--instance-id", instance, "--query", "Output") or ""
        except RuntimeError as error:
            if "InvalidInstanceID.NotFound" in str(error):
                continue
            raise
        if f"RTB-{role} FAILED" in log:
            raise RuntimeError(f"{role} setup failed")
        if f"RTB-{role} READY" in log:
            keys = dict(re.findall(rf"RTB-{role} (HOST|CLIENT) ([A-Za-z0-9+/]{{68}})", log))
            info = aws("describe-instances", "--instance-ids", instance, "--query", "Reservations[0].Instances[0]")
            if (info["ClientToken"] != f"{run}-{role}" or info["SubnetId"] != state["subnet"]
                    or [g["GroupId"] for g in info["SecurityGroups"]] != [group]):
                raise RuntimeError("Unexpected EC2 instance configuration")
            return dict(group=group, host=keys["HOST"], client=keys.get("CLIENT"),
                        private=str(ipaddress.IPv4Address(info["PrivateIpAddress"])),
                        public=str(ipaddress.IPv4Address(info["PublicIpAddress"])))
    raise RuntimeError(f"{role} did not finish setup in 15 minutes")


def allow(node, ports, ip):
    aws("authorize-security-group-ingress", "--group-id", node["group"], "--protocol", "tcp",
        "--port", ports, "--cidr", ip + "/32")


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


def resources(state, kind, query):
    run = state["run"]
    # Names and client tokens also find resources whose tag indexes are still catching up.
    filters = {
        "instances": [f"Name=client-token,Values={run}-target,{run}-generator"],
        "security-groups": [f"Name=vpc-id,Values={state['vpc']}",
                            f"Name=group-name,Values=rtb-{run}-target,rtb-{run}-generator"],
        "volumes": [f"Name=tag:RunId,Values={run}"],
    }
    rows = aws("describe-" + kind, "--filters", *filters[kind], "--query", query)
    for row in rows:
        labels = {item["Key"]: item["Value"] for item in row.get("Tags", [])}
        role = labels.get("Role")
        known = state.get(role, {})
        if (labels.get("Purpose") != PURPOSE or labels.get("RunId") != run or role not in DISKS
                or any(row.get(key) != known[key] for key in known if key in row)
                or (kind == "instances" and row["ClientToken"] != f"{run}-{role}")
                or (kind == "security-groups" and row["GroupName"] != f"rtb-{run}-{role}")):
            raise RuntimeError(f"Unexpected ownership of {kind}. Check the run tags manually")
    return rows


def cleanup(state):
    run = state["run"]
    try:
        print(f"Cleaning up {run}…", flush=True)
    except OSError:
        pass  # A closed terminal must not prevent termination.
    if aws("get-caller-identity")["Account"] != state["account"]:
        raise RuntimeError("AWS account differs from the launch account")
    # A lost create response can precede EC2 visibility. Allow time for discovery.
    earliest = time.monotonic() + 60
    unseen = {state[r]["InstanceId"] for r in DISKS if "InstanceId" in state.get(r, {})}
    deadline = time.monotonic() + 300
    empty = False
    while time.monotonic() < deadline:
        instances = resources(state, "instances", "Reservations[].Instances[]")
        unseen.difference_update(i["InstanceId"] for i in instances)
        active = [i for i in instances if i["State"]["Name"] != "terminated"]
        ids = [i["InstanceId"] for i in active if i["State"]["Name"] != "shutting-down"]
        if ids:
            aws("terminate-instances", "--instance-ids", *ids)
        clear = False
        if not active:
            groups = resources(state, "security-groups", "SecurityGroups")
            for group in groups:
                try:
                    aws("delete-security-group", "--group-id", group["GroupId"])
                except RuntimeError as error:
                    if "DependencyViolation" not in str(error):
                        raise
            if not groups and not resources(state, "volumes", "Volumes"):
                if empty and (not (unseen or state.get("creating")) or time.monotonic() >= earliest):
                    print("No active instances, volumes or security groups remaining for this run.")
                    return
                clear = True
        empty = clear
        time.sleep(6)
    raise RuntimeError("Cleanup not confirmed within five minutes")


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
