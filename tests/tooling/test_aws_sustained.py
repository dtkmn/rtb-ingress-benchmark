"""Exercise sustained commands without networking, cloud accounts or workloads."""
from contextlib import ExitStack, redirect_stderr, redirect_stdout
import importlib.util
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tarfile
import tempfile
import unittest
from unittest.mock import patch

from scripts import aws_sustained as target, sustained
from scripts.lib.sustained_metrics import assess
from scripts.lib.sustained_plan import campaign, SERVICES, Trial

try:
    from .test_sustained_metrics import summary
except ImportError:
    from test_sustained_metrics import summary

SPEC = importlib.util.spec_from_file_location("launcher", sustained.ROOT / "scripts/run-aws-sustained.py")
launcher = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(launcher)
RUN = "a" * 24
REVISION = "b" * 40
KEY = "AAAAC3NzaC1lZDI1NTE5AAAAI" + "c" * 43
TARGET = dict(group="target", private="10.0.0.2", public="192.0.2.4", client=KEY, host=KEY)
GENERATOR = dict(group="generator", private="10.0.0.3", host=KEY)


class AwsSustainedTests(unittest.TestCase):
    def setUp(self):
        stack = self.stack = ExitStack()
        self.addCleanup(stack.close)
        self.root = Path(stack.enter_context(tempfile.TemporaryDirectory())).resolve()
        stack.enter_context(patch.object(launcher, "OUTPUT", self.root))
        stack.enter_context(patch("signal.signal"))
        stack.enter_context(patch("os.umask"))
        self.cloud = stack.enter_context(patch.object(launcher.aws_hosts, "aws"))
        self.preflight = stack.enter_context(patch.object(launcher.aws_hosts, "preflight"))
        self.stdout = stack.enter_context(redirect_stdout(io.StringIO()))
        stack.enter_context(redirect_stderr(io.StringIO()))

    def invoke(self, *args):
        with patch.object(sys, "argv", ["launcher", *args]):
            launcher.main()

    def test_offline_preview_and_rejected_commands_never_provision(self):
        self.invoke()
        self.assertIn("Offline preview", self.stdout.getvalue())
        self.assertIn("--run-go-diagnostic", self.stdout.getvalue())
        self.assertIn("--run-h2o-only", self.stdout.getvalue())
        for args in (("--run",), ("--run-campaign", "--run-calibration"), ("--cleanup", "../other"),
                     ("--run-h2o",), ("--run-h2o-only", "--run-campaign"),
                     ("--run-go",), ("--run-go-diagnostic", "--run-campaign"),
                     ("--run-go-diagnostic", "--cleanup", RUN)):
            with self.subTest(args=args), self.assertRaises((SystemExit, ValueError)):
                self.invoke(*args)
        self.assertFalse(list(self.root.iterdir()))
        self.cloud.assert_not_called()
        self.preflight.assert_not_called()

    def test_interruption_preserves_record_and_cleanup_is_isolated(self):
        self.preflight.return_value = dict(revision=REVISION, region="us-east-1")
        self.cloud.return_value = {"Account": "test"}
        with patch.object(launcher, "benchmark", side_effect=KeyboardInterrupt), \
                patch.object(launcher.HOSTS, "cleanup") as cleanup:
            for mode in ("calibration", "go-diagnostic", "h2o-only"):
                with self.assertRaises(KeyboardInterrupt):
                    self.invoke("--run-" + mode)
                state, = cleanup.call_args.args
                self.assertEqual(state["mode"], mode)
                self.assertEqual(state["purpose"], "RTBSustained")
                record = self.root / state["run"] / "aws.json"
                self.assertEqual(json.loads(record.read_text()), state)
                self.invoke("--cleanup", state["run"])
                record.write_text(json.dumps(state | {"purpose": "RTBLevel4"}))
                with self.assertRaises(ValueError):
                    self.invoke("--cleanup", state["run"])
                self.assertEqual(cleanup.call_count, 2)
                cleanup.reset_mock()

    def test_only_the_requested_mode_and_ports_are_launched(self):
        for mode, ports, budget in (("calibration", ["8074"], 70), ("campaign", ["8070-8077"], 180),
                                    ("go-diagnostic", ["8072", "8074"], 150), ("h2o-only", ["8074", "8079"], 105)):
            with self.subTest(mode=mode):
                state = dict(run=RUN, revision=REVISION, mode=mode, operator="192.0.2.8")
                out = self.root / mode
                out.mkdir()
                script = launcher.target_script(target.Profile(RUN, REVISION, mode), TARGET, GENERATOR)
                subprocess.run(["bash", "-n"], input=script, text=True, check=True)
                self.assertIn(f"scripts.aws_sustained {mode} {RUN} {REVISION} 10.0.0.2 10.0.0.3", script)
                self.assertNotIn("level4", script)
                (out / "identity.pub").write_text("ssh-ed25519 " + KEY)
                with patch.object(launcher.HOSTS, "launch", side_effect=[TARGET, GENERATOR]) as create, \
                        patch("subprocess.run") as run, patch.object(launcher, "read_evidence") as read:
                    run.return_value.returncode = 99
                    launcher.benchmark(state, out, out)
                    self.assertEqual([c.kwargs["shutdown_minutes"] for c in create.call_args_list], [budget, budget])
                    self.assertEqual(run.call_args_list[1].kwargs["input"], script.encode())
                    self.assertIn("tar -C /home/ubuntu -czf - aws-sustained", run.call_args.args[0])
                    self.assertEqual(read.call_args.args[-1], 99)
                    self.assertEqual([(c.args[2], c.args[6], c.args[8]) for c in self.cloud.call_args_list],
                                     [("generator", "22", "10.0.0.2/32"),
                                      *(("target", port, "10.0.0.3/32") for port in ports),
                                      ("target", "22", "192.0.2.8/32")])
                self.cloud.reset_mock()

    def test_calibration_stops_without_docker_and_misses_block_campaign(self):
        def command(args, **kwargs):
            if args[0] == "node":
                env = kwargs["env"]
                rate = 12500 if mode == "go-diagnostic" else 3750
                self.assertEqual((env["RATE"], env["MAX_VUS"], env["PREALLOCATED_VUS"]), (str(rate), "400", "400"))
                self.assertEqual(env["BENCHMARK_AWS_SUSTAINED"], "1")
                directory = Path(args[-1])
                for step in ("warmup", "run-01-summary"):
                    (directory / f"calibration-{step}.exit").write_text("0")
                data = summary(rate, 1)
                data["metrics"]["dropped_iterations"]["count"] = drops
                (directory / "calibration-run-01-summary.json").write_text(json.dumps(data))
                (directory / "calibration-run-01-summary.count").write_text(str(rate * 60))
            else:
                self.assertEqual(args[1:], ["k6/remote_sustained.py", "--check"])

        with patch.dict(os.environ, {}, clear=True), patch.object(target, "verify_checkout"), \
                patch("subprocess.run", command), patch.object(sustained, "pin_socket") as pin, \
                patch.object(sustained, "run_campaign") as measure:
            for mode, drops in (("calibration", 0), ("campaign", 1), ("go-diagnostic", 1), ("h2o-only", 1)):
                out = self.root / mode
                args = target.Profile(RUN, REVISION, mode), TARGET["private"], GENERATOR["private"], out
                if drops:
                    with self.assertRaisesRegex(ValueError, "dropped"):
                        target.run(*args)
                else:
                    self.assertEqual(target.run(*args), 0)
                self.assertEqual(json.loads((out / "result.json").read_text())["status"], "HOLD" if drops else "PASS")
            pin.assert_not_called()
            measure.assert_not_called()

    def test_h2o_only_target_checks_and_runs_the_same_single_receiver(self):
        profile = target.Profile(RUN, REVISION, "h2o-only")
        out = self.root / "host"
        with (
            patch.dict(os.environ, {}, clear=True), patch.object(target, "verify_checkout"),
            patch("subprocess.run") as command, patch.object(sustained, "pin_socket"),
            patch.object(target, "check_calibration_transport"), patch.object(sustained, "calibration", return_value={}),
            patch.object(sustained, "inputs", return_value={}) as inputs,
            patch.object(sustained, "execute", return_value=99) as execute,
            patch.object(sustained, "evaluate", return_value={"status": "RECEIVER_HOLD", "reasons": []}),
            patch.object(target.Profile, "verify_trial"),
        ):
            self.assertEqual(target.run(profile, TARGET["private"], GENERATOR["private"], out), 0)
        check, = [call.kwargs["env"] for call in command.call_args_list if call.args[0] == sustained.MATRIX]
        execute.assert_called_once()
        for env, validate in ((check, "1"), (execute.call_args.args[0], "0")):
            self.assertEqual((env["BENCHMARK_AWS_H2O_ONLY"], env["BENCHMARK_VALIDATE_ONLY"]), ("1", validate))
            self.assertEqual((env["BENCHMARK_SERVICES"], env["RATE"], env["DURATION"]), ("c-h2o-receiver", "8000", "3m"))
        inputs.assert_called_with(profile.files, services=("c-h2o-receiver",))
        self.assertEqual(json.loads((out / "result.json").read_text())["status"], "PARTIAL")

    def add_campaign(self, reports, profile, variant):
        observations = []

        def classify(trial):
            service = trial.service
            name = f"{len(observations)+1:03d}-{trial.stage}-{service}-{trial.rate}"
            dropped = service in ("go-receiver", "c-h2o-receiver") and variant.startswith("isolated")
            status = "RECEIVER_HOLD" if dropped else "FAIL" if service == SERVICES[0] else "PASS"
            directory = self.root / variant / name
            directory.mkdir()
            # Exercise a large shortfall and a latency miss together through archive replay.
            measured = summary(trial.rate, trial.minutes, starts=[300000] * trial.minutes if dropped else None)
            if status == "FAIL" or dropped:
                measured["metrics"]["http_req_duration{minute:1_8000}"]["p(99)"] = 6
            meta = (f"workload=sustained\nprofile=aws-sustained\ngenerator=external\ngit_dirty=false\n"
                    f"git_sha={REVISION}\nservices={service}\nrepeats=1\nrate=8000\nduration={trial.minutes}m\n"
                    "benchmark_preset=strict-1\ndelivery_mode=confirm\npreallocated_vus=400\nmax_vus=400\np99_ms=5\n")
            started = measured["metrics"]["traffic_starts"]["count"]
            row = dict(service=service, run=1, http_reqs_count=started)
            files = {"calibration/calibration-run-01-summary.json": summary(10000, 1),
                     "calibration/calibration-run-01-summary.count": 600000,
                     "calibration/calibration-warmup.exit": 0, "calibration/calibration-run-01-summary.exit": 0}
            files.update({"run-meta.txt": meta, f"{service}-run-01-summary.json": measured,
                          f"{service}-warmup.exit": 0, f"{service}-run-01-summary.exit": 0})
            if dropped:
                drops = trial.rate * trial.minutes * 60 - started
                measured["metrics"]["dropped_iterations"]["count"] = drops
                row.update(accepted_responses=started, admitted=started, client_succeeded=started, dropped_iterations=drops)
                files[f"{service}-run-01-summary.exit"] = 99
                files[f"{service}-run-01-matrix.exit"] = 99
            for component in ("kafka", "receiver"):
                for field in ("cpu_seconds", "cpu_avg_cores", "mem_avg_bytes", "mem_max_bytes",
                              "mem_first_bytes", "mem_last_bytes", "mem_samples"):
                    row[f"{component}_{field}"] = 600 if field == "mem_samples" else 1
                for edge in ("start", "end"):
                    files[f"{service}-run-01-{component}-{edge}.json"] = {"cpu_stats": {}}
            files["runs.csv"] = ",".join(row) + "\n" + ",".join(map(str, row.values())) + "\n"
            for key, value in files.items():
                path = directory / key
                path.parent.mkdir(exist_ok=True)
                path.write_text(value if isinstance(value, str) else json.dumps(value))
            files["trial.json"] = sustained.evaluate(directory, trial, 99 if dropped else 0)
            self.assertEqual(files["trial.json"]["status"], status)
            observations.append(dict(vars(trial), status=status, directory=name, reasons=files["trial.json"]["reasons"]))
            if dropped and variant == "isolated-wrong-exit":
                files[f"{service}-run-01-summary.exit"] = 0
            if dropped and variant == "isolated-no-marker":
                del files[f"{service}-run-01-matrix.exit"]
            if len(observations) == 1:
                if variant == "missing-trial":
                    del files["trial.json"]
                elif variant == "changed-minute":
                    measured["metrics"]["http_req_duration{minute:1_8000}"]["p(99)"] = 4
            reports.update({f"{name}/{key}": value for key, value in files.items()})
            return status

        outcomes = campaign(classify, services=profile.services)
        if variant in ("truncated", "isolated-truncated"):
            observations.pop()
        elif variant == "old-schedule":
            observations[0]["stage"] = "scout"
        status = "PARTIAL" if variant.startswith("isolated") else "COMPLETE"
        reports["result.json"]["status"] = "COMPLETE" if variant == "isolated-overclaim" else status
        reports["campaign.json"] = dict(profile.identity, observations=observations, results=outcomes, status=status,
                                        services=profile.services, rate=8000, minutes=3)

    def test_evidence_bound_to_run_calibration_and_complete_schedule(self):
        campaigns = ("campaign", "truncated", "old-schedule", "missing-trial", "changed-minute", "isolated", "isolated-wrong-exit",
                     "isolated-no-marker", "isolated-truncated", "isolated-overclaim")
        h2o = ("h2o-only", "isolated-h2o", "h2o-wrong-list")
        for variant in (*campaigns, *h2o, "calibration", "wrong-id", "count", "failed"):
            with self.subTest(variant=variant):
                out = self.root / variant
                out.mkdir()
                mode = "h2o-only" if variant in h2o else "campaign" if variant in campaigns else "calibration"
                profile = target.Profile(RUN, REVISION, mode)
                data = summary(3750, 1)
                result = dict(profile.identity, status="PASS", calibration=assess(data, 3750, 1))
                reports = {"result.json": result, "calibration/calibration-run-01-summary.json": data,
                           "calibration/calibration-run-01-summary.count": 225001 if variant == "count" else 225000,
                           "calibration/calibration-warmup.exit": 0, "calibration/calibration-run-01-summary.exit": 0,
                           "../outside": "unused"}
                if variant == "wrong-id":
                    result["run"] = "c" * 24
                if profile.mode != "calibration":
                    self.add_campaign(reports, profile, variant)
                if variant == "h2o-wrong-list":
                    reports["campaign.json"]["services"] = SERVICES
                with tarfile.open(out / "evidence.tar.gz", "w:gz") as archive:
                    for name, body in reports.items():
                        raw = (body if isinstance(body, str) else json.dumps(body)).encode()
                        item = tarfile.TarInfo("aws-sustained/" + name)
                        item.size = len(raw)
                        archive.addfile(item, io.BytesIO(raw))
                if variant in ("campaign", "calibration", "h2o-only"):
                    launcher.read_evidence(out, profile, 0)
                    self.assertTrue((out / "result.json").is_file())
                elif variant == "h2o-wrong-list":
                    with self.assertRaisesRegex(ValueError, "receiver set"):
                        launcher.read_evidence(out, profile, 0)
                elif variant in ("isolated", "isolated-h2o"):
                    with self.assertRaisesRegex(RuntimeError, "PARTIAL"):
                        launcher.read_evidence(out, profile, 0)
                    self.assertEqual(json.loads((out / "result.json").read_text())["status"], "PARTIAL")
                    rows = json.loads((out / "campaign.json").read_text())["results"]
                    if variant == "isolated-h2o":
                        self.assertEqual(rows, {"c-h2o-receiver": {"status": "RECEIVER_HOLD"}})
                    else:
                        self.assertEqual(rows["go-receiver"]["status"], "RECEIVER_HOLD")
                        self.assertEqual(rows["rust-receiver"]["status"], "PASS")
                else:
                    with self.assertRaises((OSError, ValueError, RuntimeError)):
                        launcher.read_evidence(out, profile, 99 if variant == "failed" else 0)
                    self.assertFalse((out / "result.json").exists())
                self.assertTrue((out / "evidence.tar.gz").exists())
                self.assertFalse((self.root / "outside").exists())

    def test_bindings_and_trial_identity_must_match(self):
        with patch.dict(os.environ, BENCHMARK_TARGET_IP=TARGET["private"]):
            for port in ("8072", "8075", "8076", "8077", "8079"):
                bindings = [{"HostIp": ip, "HostPort": port} for ip in ("127.0.0.1", TARGET["private"])]
                inspection = json.dumps([{"NetworkSettings": {"Ports": {"8080/tcp": bindings}}}])
                mode = {"BENCHMARK_AWS_H2O_ONLY": "1"} if port == "8079" else {}
                with patch.dict(os.environ, BENCHMARK_AWS_SUSTAINED="1", **mode):
                    target.check_bindings(io.StringIO(inspection), port)
            for port in ("8074", "8078", "8079"):
                with self.assertRaisesRegex(ValueError, "Unexpected receiver port"):
                    target.check_bindings(io.StringIO(inspection), port)
            with self.assertRaisesRegex(ValueError, "receiver bindings"):
                target.check_bindings(io.StringIO(inspection), "8073")
            with patch.dict(os.environ, BENCHMARK_AWS_SUSTAINED="1", BENCHMARK_AWS_H2O_ONLY="1"):
                with self.assertRaisesRegex(ValueError, "Unexpected receiver port"):
                    target.check_bindings(io.StringIO(inspection), "8077")
        profile = target.Profile(RUN, REVISION, "campaign")
        trial = Trial("go-receiver")
        (self.root / "calibration").mkdir()
        for prefix in ("calibration/calibration", trial.service):
            for stage in ("warmup", "run-01-summary"):
                (self.root / f"{prefix}-{stage}.exit").write_text("0")
        meta = self.root / "run-meta.txt"
        meta.write_text("workload=sustained\nprofile=aws-sustained\ngenerator=external\ngit_dirty=false\n"
                        f"git_sha={REVISION}\nservices=go-receiver\nrepeats=1\nrate=8000\nduration=3m\n"
                        "benchmark_preset=strict-1\ndelivery_mode=confirm\npreallocated_vus=400\nmax_vus=400\np99_ms=5\n")
        profile.verify_trial(self.root, trial)
        meta.write_text(meta.read_text().replace("external", "local"))
        with self.assertRaisesRegex(ValueError, "metadata"):
            profile.verify_trial(self.root, trial)
