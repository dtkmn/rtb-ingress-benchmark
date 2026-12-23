"""Check campaign integration with synthetic k6 and Docker evidence only."""
from contextlib import redirect_stdout
import io
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from scripts import sustained
from scripts.lib.sustained_plan import SERVICES, Trial

if __package__:
    from .test_sustained_metrics import summary
else:
    from test_sustained_metrics import summary


class CampaignTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.directory = Path(tmp.name)
        self.trial = Trial("go-receiver")

    def test_preflight_rejects_remote_execution_or_changed_workload(self):
        for key, value in (("BENCHMARK_TARGET_IP", "10.0.0.2"), ("DOCKER_HOST", "tcp://example.invalid"),
                           ("BENCHMARK_SERVICES", "go-receiver"), ("BENCHMARK_DELIVERY_MODE", "enqueue"),
                           ("COMPOSE_FILE", "other.yml"), ("K6_DURATION", "1s"), ("REPEATS", "2")):
            with self.subTest(key=key), patch.dict(os.environ, {key: value}, clear=True):
                with self.assertRaises(ValueError):
                    sustained.environment()

    def test_fresh_project_per_receiver_and_isolated_evidence_retention(self):
        results = [{"status": "PASS", "reasons": []} for _ in SERVICES]
        results[2] = {"status": "RECEIVER_HOLD", "reasons": ["dropped start"]}
        with patch.object(sustained, "execute", return_value=0) as execute, redirect_stdout(io.StringIO()), \
                patch.object(sustained, "inputs", return_value={}), patch.object(sustained, "evaluate", side_effect=results):
            self.assertEqual(sustained.run_campaign({}, self.directory), 1)
        launched = [call.args[0] for call in execute.call_args_list]
        self.assertEqual(len({e["COMPOSE_PROJECT_NAME"] for e in launched}), len(SERVICES))
        self.assertEqual([e["BENCHMARK_SERVICES"] for e in launched], list(SERVICES))
        for env in launched:
            self.assertEqual((env["RATE"], env["DURATION"]), ("8000", "3m"))
            self.assertNotIn("BENCHMARK_CONFORMANCE_REPORT", env)
        report = json.loads((self.directory / "campaign.json").read_text())
        self.assertEqual(report["status"], "PARTIAL")
        self.assertEqual(report["observations"][2]["reasons"], ["dropped start"])
        self.assertEqual(json.loads((Path(launched[2]["OUT_DIR"]) / "trial.json").read_text()), results[2])

    def test_drift_during_measurement_invalidates_observation(self):
        with patch.object(sustained, "execute", return_value=0), redirect_stdout(io.StringIO()), \
                patch.object(sustained, "inputs", side_effect=["a", "a", "b"]), \
                patch.object(sustained, "evaluate", return_value={"status": "PASS", "reasons": []}):
            self.assertEqual(sustained.run_campaign({}, self.directory), 1)
        report = json.loads((self.directory / "campaign.json").read_text())
        observation, = report["observations"]
        self.assertIn("changed", observation["reasons"][0])

    def test_h2o_trial_is_local_and_scores_only_its_own_receiver(self):
        services = ("c-h2o-receiver",)
        with self.assertRaises(ValueError):
            sustained.run_campaign({}, self.directory, external=object(), services=services)
        with patch.object(sustained, "execute", return_value=0) as launch, redirect_stdout(io.StringIO()), \
                patch.object(sustained, "evaluate", return_value={"status": "PASS", "reasons": []}):
            self.assertEqual(sustained.run_campaign({}, self.directory, services=services), 0)
        launch.assert_called_once()
        self.assertEqual(launch.call_args.args[0]["BENCHMARK_SERVICES"], services[0])
        report = json.loads((self.directory / "campaign.json").read_text())
        self.assertEqual(list(report["inputs"]["sources"]), list(services))
        self.assertEqual(report["status"], "COMPLETE")
        self.assertEqual(sustained.campaign_status(report["results"]), "HOLD")

    def test_cancel_signals_group_and_cleans_only_its_projects(self):
        env = sustained.trial_env({}, self.trial, self.directory)
        gate = self.directory / "conformance"
        gate.mkdir()
        (gate / "compose.json").write_text('{"name":"rtb-f5-abcdef012345"}')
        with patch("subprocess.Popen") as popen, patch("os.killpg") as kill, patch("subprocess.run") as run:
            child = popen.return_value.__enter__.return_value
            child.pid = 100
            child.poll.return_value = None
            child.wait.side_effect = [KeyboardInterrupt(), 130]
            with self.assertRaises(KeyboardInterrupt):
                sustained.execute(env, None, 3)
            kill.assert_called_once_with(100, signal.SIGINT)
            self.assertEqual([c.args[0][3] for c in run.call_args_list],
                             [env["COMPOSE_PROJECT_NAME"], "rtb-f5-abcdef012345"])
            self.assertTrue(all(c.args[0][-2:] == ["down", "--volumes"] for c in run.call_args_list))

    def matrix_evidence(self, drops=0):
        # Use the real collator to exercise both warm-up counts, CPU accounting and drain.
        directory = self.directory
        (directory / "run-meta.txt").write_text(
            "services=go-receiver\nrepeats=1\nworkload=sustained\nbenchmark_preset=strict-1\n"
            "delivery_mode=confirm\nkafka_enabled=true\ncpu_method=counter-through-settlement\n")
        calibration = directory / "calibration"
        calibration.mkdir()
        (calibration / "calibration-run-01-summary.json").write_text(json.dumps(summary(10000, 1)))
        (calibration / "calibration-run-01-summary.count").write_text("600000")

        def write(name, value):
            (directory / (name + ".json")).write_text(json.dumps(value))

        write("go-receiver-runtime", [{"runtime": {"pid": 1}}])
        write("go-receiver-condition", {"metrics": {"accepted_responses": {"count": 28000}}})
        write("go-receiver-warmup", {"metrics": {
            "http_reqs": {"count": 30000, "rate": 3000}, "iterations": {"count": 30000},
            "accepted_responses": {"count": 30000}, "vus_max": {"value": 400},
            "http_req_failed": {"value": 0}, "checks": {"passes": 30000, "fails": 0},
            "valid_responses": {"passes": 30000, "fails": 0}}})
        measured = summary()
        measured["metrics"]["dropped_iterations"]["count"] = drops
        write("go-receiver-run-01-summary", measured)
        for name, count in (("condition", 28000), ("run-00", 58000), ("run-01", 1498000)):
            write(f"go-receiver-{name}-settled", [dict(
                admitted=count, admission_candidates=count, client_succeeded=count,
                client_failed=0, abandoned_unknown=0, outstanding=0, admission_rejected=0,
                admission_undecided=0, preparation_rejected=0, preparation_count=0, outstanding_bytes=0)])
        write("go-receiver-drain", {"passed": True, "aggregate_complete": True,
                                    "aggregate": {"client_succeeded": 1498000}})
        for role, name in (("receiver", "go-receiver"), ("kafka", "kafka")):
            write(name + "-container-inspect", [{"Id": name}])
            prefix = f"go-receiver-run-01-{role}"
            (directory / (prefix + "-stats.ndjson")).write_text(
                '{"CPUPerc":"25%","MemUsage":"20MiB / 768MiB","PIDs":"4"}\n' * 180)
            for edge, time, cpu in (("start", "00:00", 0), ("end", "03:01", 45 * 10**9)):
                write(prefix + "-" + edge, {"id": name, "read": f"2026-01-01T00:{time}Z",
                                           "cpu_stats": {"cpu_usage": {"total_usage": cpu}}})
        command = [sys.executable, str(sustained.ROOT / "scripts/collate-benchmark-results.py")]
        subprocess.run([*command, "--check-warmup", directory], check=True)
        subprocess.run([*command, directory], check=True)

    def test_complete_window_missed_minute_and_delivery_hold(self):
        self.matrix_evidence()
        self.assertFalse((self.directory / "summary.json").exists())
        result = sustained.evaluate(self.directory, self.trial, 0)
        self.assertEqual(result["status"], "PASS", result["reasons"])
        self.assertEqual(result["resources"]["requests_per_cpu_second"], 16000)
        self.assertEqual(result["resources"]["receiver_mem_max_bytes"], 20 * 2**20)
        self.assertIsNone(result["resources"]["kafka_throttled_seconds"])
        measured = summary()
        measured["metrics"]["http_req_duration{minute:2_8000}"]["p(99)"] = 5.001
        (self.directory / "go-receiver-run-01-summary.json").write_text(json.dumps(measured))
        self.assertEqual(sustained.evaluate(self.directory, self.trial, 0)["status"], "FAIL")
        self.assertEqual(sustained.evaluate(self.directory, self.trial, 1)["status"], "HOLD")
        (self.directory / "calibration/calibration-run-01-summary.count").write_text("599999")
        self.assertEqual(sustained.evaluate(self.directory, self.trial, 0)["status"], "HOLD")

    def test_shared_pressure_or_missing_telemetry_stops_scoring(self):
        self.matrix_evidence()
        data = sustained.resources(self.directory, self.trial)
        for field, value in (("kafka_cpu_avg_cores", 1.8), ("kafka_mem_max_bytes", 2**30),
                             ("kafka_throttled_seconds", 2)):
            with self.subTest(field=field), patch.object(sustained, "resources", return_value=data | {field: value}):
                self.assertEqual(sustained.evaluate(self.directory, self.trial, 0)["status"], "HOLD")
        (self.directory / "runs.csv").unlink()
        self.assertEqual(sustained.evaluate(self.directory, self.trial, 0)["status"], "HOLD")

    def test_drops_require_complete_evidence_before_retiring_one_receiver(self):
        self.matrix_evidence(drops=1)
        directory, trial = self.directory, self.trial
        self.assertEqual(sustained.evaluate(directory, trial, 99)["status"], "HOLD")
        (directory / "go-receiver-run-01-matrix.exit").write_text("99\n")
        result = sustained.evaluate(directory, trial, 99)
        self.assertEqual(result["status"], "RECEIVER_HOLD", result["reasons"])
        self.assertEqual(result["load_status"], "HOLD")
        self.assertEqual(result["dropped_iterations"], 1)
        self.assertEqual(sustained.evaluate(directory, trial, 0)["status"], "HOLD")
        with patch.object(sustained, "resources", return_value=result["resources"] | {"kafka_cpu_avg_cores": 1.8}):
            self.assertEqual(sustained.evaluate(directory, trial, 99)["status"], "HOLD")
        path = directory / "go-receiver-run-01-summary.json"
        window = json.loads(path.read_text())
        for field, key, value in (("dropped_iterations", "count", 2), ("vus_max", "min", 399),
                                  ("traffic_start_ms{minute:2_8000}", "max", 119000)):
            with self.subTest(field=field):
                metrics = window["metrics"] | {field: window["metrics"][field] | {key: value}}
                path.write_text(json.dumps({"metrics": metrics}))
                self.assertEqual(sustained.evaluate(directory, trial, 99)["status"], "HOLD")
        path.write_text(json.dumps(window))
        (directory / "calibration/calibration-run-01-summary.count").write_text("599999")
        self.assertEqual(sustained.evaluate(directory, trial, 99)["status"], "HOLD")
