"""Offline checks for EC2 ownership boundaries shared by separate launchers."""
import io
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import Mock, patch

from scripts.lib import aws_hosts


RUN = "b" * 24
KEY = "AAAAC3NzaC1lZDI1NTE5AAAAI" + "a" * 43
LEVEL4 = aws_hosts.Hosts("RTBLevel4", "")
SUSTAINED = aws_hosts.Hosts("RTBSustained", "sustained-")
STATE = dict(run=RUN, account="test", region="us-east-1", revision="a" * 40, subnet="subnet-test",
             image="ami-test", vpc="vpc-test", zone="us-east-1a", purpose=SUSTAINED.purpose)


class HostTests(unittest.TestCase):
    def setUp(self):
        self.clock = Mock()
        self.clock.monotonic.side_effect = range(500)
        aws = patch.object(aws_hosts, "aws")
        self.api = aws.start()
        self.addCleanup(aws.stop)

    def test_preflight_compares_the_selected_launcher_before_aws(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(aws_hosts, "ROOT", Path(tmp).resolve()), \
                patch("shutil.which", return_value="ok"), patch("subprocess.check_output", side_effect=[b"", "a" * 40]), \
                patch.object(aws_hosts, "urlopen", return_value=io.BytesIO(b"other script")) as request:
            launcher = Path(tmp) / "scripts" / "run-aws-sustained.py"
            launcher.parent.mkdir()
            launcher.write_bytes(b"chosen script")
            with self.assertRaisesRegex(RuntimeError, "Launcher differs"):
                aws_hosts.preflight(launcher)
            self.assertTrue(request.call_args.args[0].endswith("/scripts/run-aws-sustained.py"))
        self.api.assert_not_called()

    def test_sustained_namespace_applies_to_both_launch_and_discovery(self):
        token = f"sustained-{RUN}-target"
        self.api.side_effect = [
            {"GroupId": "sg-owned"}, "i-owned", f"RTB-target HOST {KEY}\nRTB-target CLIENT {KEY}\nRTB-target READY",
            dict(ClientToken=token, SubnetId=STATE["subnet"], PrivateIpAddress="172.31.0.1",
                 PublicIpAddress="192.0.2.3", SecurityGroups=[{"GroupId": "sg-owned"}])]
        with tempfile.TemporaryDirectory() as temp:
            out = Path(temp)
            SUSTAINED.launch(STATE.copy(), "target", KEY, out, out, shutdown_minutes=960, clock=self.clock)
            script = (out / "target.sh").read_text()
            self.assertIn("shutdown -P +960", script)
            self.assertLess(len(script.encode()), 16384)
            subprocess.run(["bash", "-n"], input=script, text=True, check=True)
            record = json.loads((out / "aws.json").read_text())
        group, instance = [call.args for call in self.api.call_args_list[:2]]
        self.assertEqual(group[group.index("--group-name")+1], "rtb-" + token)
        self.assertEqual(instance[instance.index("--client-token")+1], token)
        for call in group, instance:
            for resource in json.loads(call[call.index("--tag-specifications")+1]):
                self.assertEqual({item["Key"]: item["Value"] for item in resource["Tags"]},
                                 {"Purpose": SUSTAINED.purpose, "RunId": RUN, "Role": "target"})

        row = dict(Tags=json.loads(SUSTAINED.tags(RUN, "target", "instance"))[0]["Tags"], InstanceId="i-owned",
                   ClientToken=token, State={"Name": "terminated"})
        self.api.reset_mock()
        self.api.side_effect = [{"Account": "test"}, [row], [], [], [row], [], []]
        SUSTAINED.cleanup(record, clock=self.clock)
        instances, groups, volumes = [call.args for call in self.api.call_args_list[1:4]]
        self.assertIn(f"Name=client-token,Values={token},sustained-{RUN}-generator", instances)
        self.assertIn(f"Name=group-name,Values=rtb-{token},rtb-sustained-{RUN}-generator", groups)
        self.assertIn("Name=tag:RunId,Values=" + RUN, volumes)
        self.assertIn("Name=tag:Purpose,Values=" + SUSTAINED.purpose, volumes)

    def test_cleanup_rejects_foreign_local_records_before_request(self):
        old = STATE.copy()
        del old["purpose"]
        for hosts, state in ((LEVEL4, STATE), (SUSTAINED, old), (SUSTAINED, old | {"purpose": LEVEL4.purpose})):
            with self.subTest(hosts=hosts.purpose, state=state), self.assertRaises(ValueError):
                hosts.cleanup(state, clock=self.clock)
        self.api.assert_not_called()

    def test_same_run_id_cannot_authorize_another_launchers_resources(self):
        token = f"sustained-{RUN}-target"
        tags = json.loads(SUSTAINED.tags(RUN, "target", "instance"))[0]["Tags"]
        foreign_tags = json.loads(LEVEL4.tags(RUN, "target", "instance"))[0]["Tags"]
        for label, client_token in ((foreign_tags, token), (tags, RUN + "-target")):
            row = dict(Tags=label, InstanceId="i-other", ClientToken=client_token, State={"Name": "running"})
            self.api.side_effect = [{"Account": "test"}, [row]]
            with self.assertRaisesRegex(RuntimeError, "Unexpected ownership"):
                SUSTAINED.cleanup(STATE, clock=self.clock)
        self.assertTrue(all(c.args[0] in ("get-caller-identity", "describe-instances")
                            for c in self.api.call_args_list))
