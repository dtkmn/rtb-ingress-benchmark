"""Exercise the EC2 lifecycle without AWS credentials, SSH connections or workloads."""
from contextlib import ExitStack
import importlib.util
import io
import json
from pathlib import Path
import subprocess
import sys
import tarfile
import tempfile
import unittest
from unittest.mock import patch


SPEC = importlib.util.spec_from_file_location("level4", Path(__file__).resolve().parents[2] / "scripts/run-aws-level4.py")
runner = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(runner)
RUN = "c" * 24
KEY = "AAAAC3NzaC1lZDI1NTE5AAAAI" + "a" * 43
STATE = dict(run=RUN, account="test", region="us-east-1", revision="a" * 40, subnet="subnet-test",
             image="ami-test", vpc="vpc-test", zone="us-east-1a", operator="192.0.2.1")


class Level4Tests(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.out = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        self.state = STATE.copy()
        self.clock = stack.enter_context(patch.object(runner, "time"))
        self.clock.monotonic.side_effect = range(500)
        self.aws = stack.enter_context(patch.object(runner, "aws"))

    def test_preview_and_dirty_checkout_are_free(self):
        with patch.object(sys, "argv", ["launcher"]), patch.object(runner, "urlopen") as http:
            runner.main()
            with patch("shutil.which", return_value="ok"), patch("subprocess.check_output", return_value=b" M README"):
                with self.assertRaisesRegex(RuntimeError, "clean checkout"):
                    runner.preflight()
            http.assert_not_called()
        self.aws.assert_not_called()

    def test_launch_pins_revision_and_disposable_storage(self):
        for role, gib in (("target", 100), ("generator", 20)):
            self.aws.reset_mock()
            self.aws.side_effect = [
                {"GroupId": "sg-test"}, "i-test", RuntimeError("InvalidInstanceID.NotFound"),
                f"RTB-{role} HOST {KEY}\nRTB-{role} CLIENT {KEY}\nRTB-{role} READY",
                dict(ClientToken=f"{RUN}-{role}", SubnetId="subnet-test", PrivateIpAddress="172.31.0.1",
                     PublicIpAddress="192.0.2.3", SecurityGroups=[{"GroupId": "sg-test"}])]
            runner.launch(self.state, role, KEY, self.out, self.out)
            args = self.aws.call_args_list[1].args
            self.assertEqual(args[0], "run-instances")
            self.assertEqual(args[args.index("--instance-initiated-shutdown-behavior")+1], "terminate")
            disk = json.loads(args[args.index("--block-device-mappings")+1])[0]["Ebs"]
            self.assertEqual(disk, dict(VolumeType="gp3", VolumeSize=gib, Encrypted=True, DeleteOnTermination=True))
            boot = (self.out / f"{role}.sh").read_text()
            subprocess.run(["bash", "-n"], input=boot, text=True, check=True)
            self.assertLess(len(boot.encode()), 16384)
            self.assertLess(boot.index("shutdown -P +120"), boot.index("apt_step update"))
            self.assertIn(f"RTB_ROLE={role} RTB_REVISION={STATE['revision']}", boot)
            self.assertNotIn("PRIVATE KEY", boot)
            self.assertEqual(json.loads((self.out / "aws.json").read_text())[role]["InstanceId"], "i-test")

    def test_matrix_and_failed_evidence_transfer(self):
        target = dict(group="sg-t", private="172.31.1.1", public="192.0.2.2", client=KEY, host=KEY)
        generator = dict(group="sg-g", private="172.31.1.2", host=KEY)
        script = runner.matrix_script(target, generator)
        subprocess.run(["bash", "-n"], input=script, text=True, check=True)
        self.assertIn("ssh -n", script)
        self.assertIn("BENCHMARK_WORKLOAD=level4", script)
        self.assertIn("REPEATS=3", script)
        self.assertEqual(script.count("172.31.1.1:807"), 7)
        self.assertNotIn(":8074:", script)
        status = 0

        def command(args, **kwargs):
            if args[0] == "ssh-keygen":
                args[-1].with_suffix(".pub").write_text("ssh-ed25519 " + KEY)
            else:
                self.assertIn("-oStrictHostKeyChecking=yes", args)
                if "input" in kwargs:
                    self.assertEqual(kwargs["input"], script.encode())
                    return subprocess.CompletedProcess(args, status)
                with tarfile.open(fileobj=kwargs["stdout"], mode="w:gz") as data:
                    meta = (f"git_sha={STATE['revision']}\ngit_dirty=false\nworkload=level4\ngenerator=external\n"
                            f"repeats=3\nservices={' '.join(runner.PORTS)}\n").encode()
                    for name in ["run-meta.txt", "traffic.csv", "runs.csv", "../outside"]:
                        row = tarfile.TarInfo("level4/" + name)
                        row.size = len(meta)
                        data.addfile(row, io.BytesIO(meta))

        for status in (0, 99):
            path = self.out / str(status)
            path.mkdir()
            with patch.object(runner, "launch", side_effect=[target, generator]), patch("subprocess.run", command):
                if status:
                    with self.assertRaisesRegex(RuntimeError, "exit 99"):
                        runner.benchmark(self.state, path, path)
                else:
                    runner.benchmark(self.state, path, path)
            self.assertTrue((path / "traffic.csv").exists())
            self.assertFalse((path / "outside").exists())
        self.assertEqual([(c.args[2], c.args[6], c.args[8]) for c in self.aws.call_args_list[:3]], [
            ("sg-g", "22", "172.31.1.1/32"), ("sg-t", "8070-8077", "172.31.1.2/32"), ("sg-t", "22", "192.0.2.1/32")])

    def test_interruption_still_cleans_up(self):
        with patch.object(sys, "argv", ["launcher", "--run"]), patch.object(runner, "ROOT", self.out), \
                patch("signal.signal"), patch("os.umask"), patch.object(runner, "preflight", return_value={"vpc": "v"}), \
                patch.object(runner, "benchmark", side_effect=KeyboardInterrupt), patch.object(runner, "cleanup") as clean:
            self.aws.return_value = {"Account": "test"}
            with self.assertRaises(KeyboardInterrupt):
                runner.main()
            clean.assert_called_once()
            self.assertEqual(clean.call_args.args[0]["account"], "test")

    def test_lost_response_late_visibility_and_dependency_retry(self):
        self.state["creating"] = "target"
        tags = json.loads(runner.tags(RUN, "target", "instance"))[0]["Tags"]
        instance = dict(Tags=tags, InstanceId="i-owned", ClientToken=RUN+"-target", State={"Name": "running"})
        group = dict(Tags=tags, GroupName=f"rtb-{RUN}-target", GroupId="sg-owned")
        self.clock.monotonic.side_effect = [0, 0, 1, 7, 8, 13, 20, 30, 45, 60, 61, 70]
        self.aws.side_effect = [{"Account": "test"}, [], [], [], [], [], [], [instance], None,
                                [], [group], RuntimeError("DependencyViolation"), [], [group], None,
                                [], [], [], [], [], []]
        runner.cleanup(self.state)
        changes = [c.args for c in self.aws.call_args_list if c.args[0].startswith(("terminate-", "delete-"))]
        self.assertEqual(changes, [("terminate-instances", "--instance-ids", "i-owned")] +
                         [("delete-security-group", "--group-id", "sg-owned")] * 2)

    def test_wrong_account_tags_or_id_cannot_trigger_deletion(self):
        tags = json.loads(runner.tags(RUN, "target", "instance"))[0]["Tags"]
        self.state["target"] = {"InstanceId": "i-owned"}
        for responses in ([{"Account": "elsewhere"}], [{"Account": "test"}, [{"Tags": []}]],
                          [{"Account": "test"}, [dict(Tags=tags, InstanceId="i-other", ClientToken=RUN+"-target")]]):
            self.aws.side_effect = responses
            with self.assertRaises(RuntimeError):
                runner.cleanup(self.state)
        self.assertTrue(all(c.args[0] in ("get-caller-identity", "describe-instances") for c in self.aws.call_args_list))
