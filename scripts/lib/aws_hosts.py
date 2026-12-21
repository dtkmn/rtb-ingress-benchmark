"""EC2 host provisioning and ownership-checked cleanup for benchmark launchers."""
import ipaddress
import json
from pathlib import Path
import re
import shutil
import subprocess
import time
from urllib.request import urlopen

ROOT = Path(__file__).resolve().parents[2]
REGION = "us-east-1"
SIZE = "m7i.2xlarge"
DISKS = {"target": 100, "generator": 20}


def aws(action, *args):
    service = "sts" if action == "get-caller-identity" else "ec2"
    command = ["aws", service, action, "--region", REGION, "--output", "json", "--no-cli-pager",
               "--cli-connect-timeout", "8", "--cli-read-timeout", "30", *args]
    result = subprocess.run(command, capture_output=True, text=True, timeout=100)
    if result.returncode:
        error = re.search(r"An error occurred \(([\w.-]+)\)", result.stderr)
        raise RuntimeError(f"{action} failed ({error[1] if error else 'check AWS CLI credentials and network'})")
    return json.loads(result.stdout or "null")


def preflight(launcher, *, api=None, opener=None):
    call = aws if api is None else api
    request = urlopen if opener is None else opener
    launcher = launcher.resolve()
    for tool in ("git", "aws", "ssh", "ssh-keygen"):
        if not shutil.which(tool):
            raise RuntimeError(f"Install {tool} before running")
    if subprocess.check_output(["git", "status", "--porcelain"], cwd=ROOT):
        raise RuntimeError("Use a clean checkout of a published commit")
    revision = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip()
    if not re.fullmatch("[a-f0-9]{40}", revision):
        raise RuntimeError("Expected a full Git commit ID")
    url = f"https://raw.githubusercontent.com/dtkmn/rtb-ingress-benchmark/{revision}/{launcher.relative_to(ROOT).as_posix()}"
    with request(url, timeout=15) as response:
        if response.read() != launcher.read_bytes():
            raise RuntimeError("Launcher differs from the public revision")
    with request("https://checkip.amazonaws.com", timeout=15) as response:
        operator = ipaddress.IPv4Address(response.read().decode().strip())
    if not operator.is_global:
        raise RuntimeError("Cannot determine a public IPv4 for SSH")
    image = call("describe-images", "--owners", "099720109477", "--filters", "Name=state,Values=available",
                 "Name=name,Values=ubuntu/images/hvm-ssd-gp3/ubuntu-noble-24.04-amd64-server-*",
                 "--query", "sort_by(Images,&CreationDate)[-1].ImageId")
    subnet = call("describe-subnets", "--filters", "Name=default-for-az,Values=true", "Name=state,Values=available",
                  "--query", "sort_by(Subnets[?AvailableIpAddressCount >= `2`],&AvailabilityZone)[0]")
    if not image or not subnet:
        raise RuntimeError("Need Ubuntu 24.04 amd64 and a default public subnet with two free IPs")
    return dict(revision=revision, operator=str(operator), image=image, subnet=subnet["SubnetId"],
                vpc=subnet["VpcId"], zone=subnet["AvailabilityZone"], region=REGION, instance_type=SIZE)


def user_data(role, revision, key, shutdown_minutes):
    if role not in DISKS or not re.fullmatch("[a-f0-9]{40}", revision):
        raise ValueError("Invalid role or revision")
    if type(shutdown_minutes) is not int or not 1 <= shutdown_minutes <= 960:
        raise ValueError("Invalid automatic shutdown time")
    # Only public keys cross EC2's control plane. The generator's login key stays on the target.
    if not re.fullmatch(r"AAAAC3NzaC1lZDI1NTE5AAAAI[A-Za-z0-9+/]{43}", key):
        raise ValueError("Invalid SSH public key")
    return f"""#!/bin/bash
set -euo pipefail
report() {{ echo "RTB-{role} $*" >/dev/ttyS0; }}
trap 'report FAILED' ERR
shutdown -P +{shutdown_minutes}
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


def save(state, out):
    temp = out / "aws.tmp"
    temp.write_text(json.dumps(state, indent=2) + "\n")
    temp.replace(out / "aws.json")


def allow(node, ports, ip, *, api=None):
    call = aws if api is None else api
    call("authorize-security-group-ingress", "--group-id", node["group"], "--protocol", "tcp",
         "--port", ports, "--cidr", ip + "/32")


class Hosts:
    """Use a stable namespace for tags, idempotency tokens and group names."""

    def __init__(self, purpose, prefix):
        self.purpose = purpose
        self.prefix = prefix

    def _run(self, state):
        # Original Level 4 records predate the local purpose field.
        purpose = state.get("purpose", None if self.prefix else self.purpose)
        if purpose != self.purpose or state["region"] != REGION or not re.fullmatch("[a-f0-9]{24}", state["run"]):
            raise ValueError("Unexpected run ownership or region")
        return self.prefix + state["run"]

    def tags(self, run, role, *kinds):
        values = {"Purpose": self.purpose, "RunId": run, "Role": role}
        return json.dumps([{"ResourceType": kind, "Tags": [{"Key": k, "Value": v} for k, v in values.items()]}
                           for kind in kinds])

    def launch(self, state, role, key, tmp, out, *, shutdown_minutes, api=None, clock=None):
        call = aws if api is None else api
        clock = time if clock is None else clock
        run = self._run(state)
        print(f"Preparing {role} in {state['zone']}…", flush=True)
        script = user_data(role, state["revision"], key, shutdown_minutes)
        boot = tmp / f"{role}.sh"
        boot.write_text(script)
        state["creating"] = role
        save(state, out)
        group = call("create-security-group", "--group-name", f"rtb-{run}-{role}",
                     "--description", f"Temporary {self.purpose}", "--vpc-id", state["vpc"],
                     "--tag-specifications", self.tags(state["run"], role, "security-group"))["GroupId"]
        state[role] = {"GroupId": group}
        save(state, out)
        disk = {"VolumeType": "gp3", "VolumeSize": DISKS[role], "Encrypted": True, "DeleteOnTermination": True}
        instance = call("run-instances", "--image-id", state["image"], "--instance-type", SIZE,
                        "--client-token", f"{run}-{role}", "--subnet-id", state["subnet"], "--security-group-ids", group,
                        "--associate-public-ip-address", "--instance-initiated-shutdown-behavior", "terminate",
                        "--metadata-options", "HttpTokens=required,HttpPutResponseHopLimit=1",
                        "--block-device-mappings", json.dumps([{"DeviceName": "/dev/sda1", "Ebs": disk}]),
                        "--tag-specifications", self.tags(state["run"], role, "instance", "volume"),
                        "--user-data", f"file://{boot}",
                        "--query", "Instances[0].InstanceId")
        state[role]["InstanceId"] = instance
        del state["creating"]
        save(state, out)
        deadline = clock.monotonic() + 900
        while clock.monotonic() < deadline:
            clock.sleep(10)
            try:
                log = call("get-console-output", "--latest", "--instance-id", instance, "--query", "Output") or ""
            except RuntimeError as error:
                if "InvalidInstanceID.NotFound" in str(error):
                    continue
                raise
            if f"RTB-{role} FAILED" in log:
                raise RuntimeError(f"{role} setup failed")
            if f"RTB-{role} READY" in log:
                keys = dict(re.findall(rf"RTB-{role} (HOST|CLIENT) ([A-Za-z0-9+/]{{68}})", log))
                info = call("describe-instances", "--instance-ids", instance, "--query", "Reservations[0].Instances[0]")
                if (info["ClientToken"] != f"{run}-{role}" or info["SubnetId"] != state["subnet"]
                        or [g["GroupId"] for g in info["SecurityGroups"]] != [group]):
                    raise RuntimeError("Unexpected EC2 instance configuration")
                return dict(group=group, host=keys["HOST"], client=keys.get("CLIENT"),
                            private=str(ipaddress.IPv4Address(info["PrivateIpAddress"])),
                            public=str(ipaddress.IPv4Address(info["PublicIpAddress"])))
        raise RuntimeError(f"{role} did not finish setup in 15 minutes")

    def resources(self, state, kind, query, call):
        run = self._run(state)
        # Names and client tokens also find resources whose tag indexes are still catching up.
        filters = {
            "instances": [f"Name=client-token,Values={run}-target,{run}-generator"],
            "security-groups": [f"Name=vpc-id,Values={state['vpc']}",
                                f"Name=group-name,Values=rtb-{run}-target,rtb-{run}-generator"],
            "volumes": [f"Name=tag:RunId,Values={state['run']}", f"Name=tag:Purpose,Values={self.purpose}"],
        }
        rows = call("describe-" + kind, "--filters", *filters[kind], "--query", query)
        for row in rows:
            labels = {item["Key"]: item["Value"] for item in row.get("Tags", [])}
            role = labels.get("Role")
            known = state.get(role, {})
            if (labels.get("Purpose") != self.purpose or labels.get("RunId") != state["run"] or role not in DISKS
                    or any(row.get(key) != known[key] for key in known if key in row)
                    or (kind == "instances" and row["ClientToken"] != f"{run}-{role}")
                    or (kind == "security-groups" and row["GroupName"] != f"rtb-{run}-{role}")):
                raise RuntimeError(f"Unexpected ownership of {kind}. Check the run tags manually")
        return rows

    def cleanup(self, state, *, api=None, clock=None):
        call = aws if api is None else api
        clock = time if clock is None else clock
        run = self._run(state)
        try:
            print(f"Cleaning up {run}…", flush=True)
        except OSError:
            pass  # A closed terminal must not prevent termination.
        if call("get-caller-identity")["Account"] != state["account"]:
            raise RuntimeError("AWS account differs from the launch account")
        # A lost create response can precede EC2 visibility. Allow time for discovery.
        earliest = clock.monotonic() + 60
        unseen = {state[r]["InstanceId"] for r in DISKS if "InstanceId" in state.get(r, {})}
        deadline = clock.monotonic() + 300
        empty = False
        while clock.monotonic() < deadline:
            instances = self.resources(state, "instances", "Reservations[].Instances[]", call)
            unseen.difference_update(i["InstanceId"] for i in instances)
            active = [i for i in instances if i["State"]["Name"] != "terminated"]
            ids = [i["InstanceId"] for i in active if i["State"]["Name"] != "shutting-down"]
            if ids:
                call("terminate-instances", "--instance-ids", *ids)
            clear = False
            if not active:
                groups = self.resources(state, "security-groups", "SecurityGroups", call)
                for group in groups:
                    try:
                        call("delete-security-group", "--group-id", group["GroupId"])
                    except RuntimeError as error:
                        if "DependencyViolation" not in str(error):
                            raise
                if not groups and not self.resources(state, "volumes", "Volumes", call):
                    if empty and (not (unseen or state.get("creating")) or clock.monotonic() >= earliest):
                        print("No active instances, volumes or security groups remaining for this run.")
                        return
                    clear = True
            empty = clear
            clock.sleep(6)
        raise RuntimeError("Cleanup not confirmed within five minutes")
