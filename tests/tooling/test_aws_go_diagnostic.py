"""Exercise the Go-only scheduler and downloaded evidence without hosts, load or a broker."""
import json
import os
from pathlib import Path
import tarfile
import tempfile
import unittest
from unittest.mock import patch

from scripts import aws_sustained as target, go_kafka_diagnostic as diagnostic, sustained

if __package__:
    from .test_aws_sustained import launcher, RUN, REVISION, TARGET, GENERATOR
    from .test_go_kafka_diagnostic import write_diagnostic_trial
    from .test_sustained_metrics import summary
else:
    from test_aws_sustained import launcher, RUN, REVISION, TARGET, GENERATOR
    from test_go_kafka_diagnostic import write_diagnostic_trial
    from test_sustained_metrics import summary


class AwsGoDiagnosticTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.host = self.root / "host"
        self.profile = target.Profile(RUN, REVISION, "go-diagnostic")
        self.windows = []
        self.checks = []

    def command(self, args, *, env, **kwargs):
        self.assertEqual(env["BENCHMARK_AWS_SUSTAINED"], "1")
        self.assertEqual(env["BENCHMARK_AWS_GO_DIAGNOSTIC"], "1")
        self.assertEqual(env["BENCHMARK_WORKLOAD"], "go-kafka-trial")
        if args[0] == "node":
            self.assertEqual((env["RATE"], env["DURATION"]), ("12500", "1m"))
            directory = Path(args[-1])
            for stage in ("warmup", "run-01-summary"):
                (directory / f"calibration-{stage}.exit").write_text("0")
            sustained.save(directory / "calibration-run-01-summary.json", summary(12500, 1))
            (directory / "calibration-run-01-summary.count").write_text("750000")
        elif args == sustained.MATRIX:
            self.assertEqual((env["BENCHMARK_SERVICES"], env["BENCHMARK_VALIDATE_ONLY"]), ("go-receiver", "1"))
            self.checks.append(env["BENCHMARK_KAFKA_LINGER_MS"])
        else:
            self.assertEqual(args[1:], ["k6/remote_sustained.py", "--check"])

    def trial(self, env, log, minutes):
        directory = Path(env["OUT_DIR"])
        linger = env["BENCHMARK_KAFKA_LINGER_MS"]
        self.windows.append(linger)
        self.assertEqual((env["BENCHMARK_SERVICES"], env["RATE"], minutes), ("go-receiver", "10000", 3))
        self.assertEqual((env["PREALLOCATED_VUS"], env["MAX_VUS"]), ("400", "400"))
        write_diagnostic_trial(env)
        (directory / "run-meta.txt").write_text(
            f"workload=go-kafka\nprofile=aws-go-diagnostic\ngenerator=external\ngit_sha={REVISION}\ngit_dirty=false\n"
            "services=go-receiver\nrepeats=1\nrate=10000\nduration=3m\nbenchmark_preset=strict-1\n"
            "delivery_mode=confirm\npreallocated_vus=400\nmax_vus=400\np99_ms=5\ngo_max_procs=1\n"
            f"kafka_linger_ms={linger}\nkafka_batch_bytes=131072\nkafka_acks=1\nkafka_retries=0\n"
            "kafka_topic_partitions=1\nkafka_producer_pool_size=1\nkafka_topic=bids-strict-1\n")
        for prefix in ("calibration/calibration", "go-receiver"):
            for stage in ("warmup", "run-01-summary"):
                (directory / f"{prefix}-{stage}.exit").write_text("0")
        sustained.save(directory / "go-receiver-runtime-validation.json", {"passed": True})
        sustained.save(directory / "go-receiver-drain.json", dict(
            passed=True, aggregate_complete=True, aggregate={"client_succeeded": 1860000}))
        for phase, count in (("before", 0), ("after", 1860000)):
            sustained.save(directory / f"kafka-offsets-{phase}.json", dict(
                topic="bids-strict-1", expected_records=count,
                broker_offsets=[dict(partition=0, high=str(count), offset=str(count))]))
        image = "sha256:" + "f" * 64
        index = len(self.windows) * 2
        sustained.save(directory / "go-receiver-conformance-image-binding.json", dict(
            passed=True, container_id=f"{index:064x}", actual_image_id=image, expected_image_id=image))
        row = dict(service="go-receiver", run=1, http_reqs_count=1800000)
        for offset, role in enumerate(("receiver", "kafka")):
            for field in ("cpu_seconds", "cpu_avg_cores", "mem_avg_bytes", "mem_max_bytes",
                          "mem_first_bytes", "mem_last_bytes", "mem_samples"):
                row[f"{role}_{field}"] = 180 if field == "mem_samples" else 1
            for edge in ("start", "end"):
                sustained.save(directory / f"go-receiver-run-01-{role}-{edge}.json",
                               dict(id=f"{index + offset:064x}", cpu_stats={}))
        (directory / "runs.csv").write_text(",".join(row) + "\n" + ",".join(map(str, row.values())) + "\n")
        return 0

    def simulate(self, execute):
        inputs = diagnostic.inputs(self.profile)
        self.assertEqual(list(inputs["sources"]), ["go-receiver"])
        with patch.dict(os.environ, {}, clear=True), patch.object(target, "verify_checkout"), \
                patch.object(sustained, "pin_socket"), patch.object(sustained, "inputs", return_value=inputs), \
                patch.object(sustained, "run_campaign", side_effect=AssertionError("wrong campaign")), \
                patch.object(sustained, "execute", execute), patch("subprocess.run", self.command):
            return target.run(self.profile, TARGET["private"], GENERATOR["private"], self.host)

    def download(self, name):
        out = self.root / name
        out.mkdir()
        with tarfile.open(out / "evidence.tar.gz", "w:gz") as archive:
            archive.add(self.host, arcname="aws-sustained")
        launcher.read_evidence(out, self.profile, 0)
        return json.loads((out / "comparison.json").read_text())

    def test_replay_preserves_qualified_misses_and_rejects_changed_evidence(self):
        self.assertEqual(self.simulate(self.trial), 0)
        self.assertEqual(self.checks, ["0", "1"])
        self.assertEqual(self.windows, ["0", "1", "1", "0"])
        data = self.download("complete")
        self.assertEqual(data["comparison"]["status"], "FAIL")
        self.assertTrue(data["comparison"]["one_ms_passed_both_trials"])
        self.assertFalse((self.root / "complete/campaign.json").exists())
        for index, (path, old, new) in enumerate((
            ("comparison.json", '"linger_ms": 0', '"linger_ms": 1'),
            ("comparison.json", '"run": "' + RUN, '"run": "b' + RUN[1:]),
            ("comparison.json", '"http_200_per_second": 1000', '"http_200_per_second": 999'),
            ("01-linger-0ms/run-meta.txt", "external", "local"),
            ("02-linger-1ms/go-receiver-run-01-summary.exit", "0", "99"),
            ("02-linger-1ms/go-receiver-runtime.json", '"kafka_diagnostics": true', '"kafka_diagnostics": false'),
            ("03-linger-1ms/kafka-offsets-after.json", '"high": "1860000"', '"high": "10"'),
            ("04-linger-0ms/go-receiver-run-01-settled.json", '"invalid": 0', '"invalid": 1'),
        )):
            with self.subTest(path=path):
                file = self.host / path
                original = file.read_text()
                self.assertIn(old, original)
                file.write_text(original.replace(old, new, 1))
                with self.assertRaises(ValueError):
                    self.download(str(index))
                self.assertFalse((self.root / str(index) / "result.json").exists())
                file.write_text(original)

    def test_dropped_start_stops_after_one_trial_and_keeps_measurements(self):
        def drop(env, log, minutes):
            self.trial(env, log, minutes)
            path = Path(env["OUT_DIR"]) / "go-receiver-run-01-summary.json"
            measured = json.loads(path.read_text())
            measured["metrics"]["dropped_iterations"]["count"] = 1
            sustained.save(path, measured)
            return 99
        self.assertEqual(self.simulate(drop), 1)
        self.assertEqual(self.windows, ["0"])
        data = json.loads((self.host / "comparison.json").read_text())
        self.assertEqual(data["comparison"], {"status": "HOLD"})
        trial, = data["trials"]
        self.assertEqual(trial["load_status"], "HOLD")  # Before the matrix exit code is considered.
        self.assertEqual(trial["dropped_iterations"], 1)
        self.assertIn("producer", trial)
