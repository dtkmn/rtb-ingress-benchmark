from contextlib import redirect_stderr
import csv
import importlib.util
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch


SPEC = importlib.util.spec_from_file_location(
    "collate_benchmark_results", Path(__file__).resolve().parents[2] / "scripts/collate-benchmark-results.py"
)
collator = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(collator)


class MatrixEvidenceTests(unittest.TestCase):
    def matrix(self, directory, mode="confirm"):
        directory.mkdir()
        (directory / "run-meta.txt").write_text(
            f"git_dirty=false\ndelivery_mode={mode}\nservices=go node\nrepeats=2\n"
        )
        for service in ("go", "node"):
            for run in ("01", "02"):
                prefix = f"{service}-run-{run}"
                metrics = {"http_reqs": {"count": 30000, "rate": 1000}, "http_req_duration": {"med": 5}}
                (directory / f"{prefix}-summary.json").write_text(json.dumps({"metrics": metrics}))
                for component in ("receiver", "kafka"):
                    if component == "kafka" and mode == "http-only":
                        continue
                    (directory / f"{prefix}-{component}-stats.ndjson").write_text(
                        '\x1b[2J{"CPUPerc":"100%","MemUsage":"1GiB / 2GiB","PIDs":"1"}\n'
                    )
        return directory

    def collate(self, directory, bad_file=None):
        with patch("sys.argv", ["collate-benchmark-results.py", str(directory)]), redirect_stderr(io.StringIO()) as err:
            status = collator.main()
        if bad_file:
            self.assertNotEqual(status, 0)
            self.assertIn(bad_file, err.getvalue())
            self.assertFalse((directory / "summary.md").exists())
            self.assertFalse((directory / "summary.json").exists())
        else:
            self.assertEqual(status, 0, err.getvalue())
            return json.loads((directory / "summary.json").read_text())

    def test_every_declared_run_needs_k6_and_its_own_docker_samples(self):
        for mode, file, data in (
            ("confirm", "node-run-02-kafka-stats.ndjson", None),
            ("enqueue", "go-run-01-kafka-stats.ndjson", ""),
            ("http-only", "node-run-01-receiver-stats.ndjson", "broken"),
            ("confirm", "go-run-02-receiver-stats.ndjson", '{"CPUPerc":"100%"}'),
            ("http-only", "go-run-02-receiver-stats.ndjson", '{"CPUPerc":"0%","MemUsage":"1GiB / 2GiB","PIDs":"1"}'),
            ("enqueue", "node-run-02-summary.json", None),
            ("http-only", "go-run-01-summary.json", "{"),
            ("confirm", "go-run-02-summary.json", '{"metrics":{}}'),
            ("confirm", "run-meta.txt", "delivery_mode=confirm\nkafka_enabled=false\nservices=go node\nrepeats=2\n"),
        ):
            with self.subTest(mode=mode, file=file), tempfile.TemporaryDirectory() as temp:
                directory = self.matrix(Path(temp) / "current", mode)
                path = directory / file
                if data is None:
                    path.unlink()
                else:
                    path.write_text(data)
                self.collate(directory, file)

    def test_stack_cost_uses_only_required_components_and_accepts_measured_zero(self):
        for mode in ("confirm", "enqueue", "http-only"):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as temp:
                directory = self.matrix(Path(temp) / "current", mode)
                (directory / "go-run-02-kafka-stats.ndjson").write_text(
                    '{"CPUPerc":"0%","MemUsage":"1GiB / 2GiB","PIDs":"1"}'
                )
                rows = self.collate(directory)["runs"]
                self.assertEqual(len(rows), 4)
                expected = 1000 if mode == "http-only" else 500
                self.assertEqual(rows[0]["http_reqs_per_stack_cpu_avg_core"], expected)
                self.assertEqual(rows[1]["http_reqs_per_stack_cpu_avg_core"], 1000)
                self.assertEqual(rows[1]["http_reqs_per_stack_mem_avg_gib"], expected)

    def test_settled_window_charges_cpu_through_completion_and_excludes_warmup(self):
        with tempfile.TemporaryDirectory() as temp:
            directory = self.matrix(Path(temp) / "current", "enqueue")
            def save(name, data):
                (directory / (name + ".json")).write_text(json.dumps(data))

            (directory / "run-meta.txt").write_text(
                "cpu_method=counter-through-settlement\ndelivery_mode=enqueue\nbenchmark_preset=strict-1\n"
                "services=go node\nrepeats=2\nwarmup_duration=1s\n")
            for service in ("go", "node"):
                save(service + "-runtime", [{"runtime": {"pid": 1}}])
                save(service + "-warmup", {"metrics": {"accepted_responses": {"count": 10}}})
                save(service + "-drain", {"passed": True, "aggregate_complete": True,
                                          "aggregate": {"client_succeeded": 60010}})
                for run in range(3):
                    prefix = f"{service}-run-{run:02d}"
                    total = 10 + 30000 * run
                    state = dict(admission_candidates=total, admitted=total, client_succeeded=total,
                                 outstanding=0, outstanding_bytes=0, admission_undecided=0, preparation_count=0,
                                 admission_rejected=0, client_failed=0, abandoned_unknown=0, preparation_rejected=0)
                    save(prefix + "-settled", [state])
                    if not run:
                        continue
                    save(prefix + "-summary", {"metrics": {"accepted_responses": {"count": 30000},
                                                            "http_reqs": {"count": 30000, "rate": 1000}}})
                    for component, target, seconds in (("receiver", service, 8), ("kafka", "kafka", 4)):
                        save(target + "-container-inspect", [{"Id": target}])
                        for edge, t, cpu in (("start", 0, 1), ("end", 32, 1 + seconds)):
                            save(f"{prefix}-{component}-{edge}", {
                                "id": target, "read": f"2026-01-01T00:00:{t:02d}.123456789Z",
                                "cpu_stats": {"cpu_usage": {"total_usage": cpu * 10**9}}})
            rows = self.collate(directory)["runs"]
            for row in rows:
                self.assertEqual(row["admitted"], 30000)
                self.assertEqual(row["client_succeeded"], 30000)
                self.assertEqual(row["receiver_cpu_avg_pct"], 25)
                self.assertEqual(row["http_reqs_per_stack_cpu_avg_core"], 30000 / 12)
            save("node-run-02-settled", [state | {"outstanding": 1}])
            with self.assertRaisesRegex(ValueError, "unsettled"):
                collator.service_run_rows(directory)
            save("node-run-02-settled", [state | {"client_succeeded": 60009}])
            with self.assertRaisesRegex(ValueError, "unsettled"):
                collator.service_run_rows(directory)
            save("node-run-02-settled", [state])
            meta = collator.load_meta(directory / "run-meta.txt")
            with self.assertRaisesRegex(ValueError, "warm-up"):
                collator.service_run_rows(directory, meta | {"delivery_mode": "http-only"})
            save("go-run-01-summary", {"metrics": {"filtered_responses": {"count": 30000},
                                                    "http_reqs": {"count": 30000, "rate": 1000}}})
            with self.assertRaisesRegex(ValueError, "filtered requests"):
                collator.service_run_rows(directory)
            save("go-run-01-summary", {"metrics": {"accepted_responses": {"count": 30000},
                                                    "http_reqs": {"count": 30000, "rate": 500}}})
            with self.assertRaisesRegex(ValueError, "CPU counters do not cover"):
                collator.service_run_rows(directory)
            save("go-warmup", {"metrics": {"accepted_responses": {"count": 11}}})
            with self.assertRaisesRegex(ValueError, "warm-up"):
                collator.service_run_rows(directory)

    def test_counter_reset_stale_time_or_wrong_identity_cannot_supply_efficiency(self):
        with tempfile.TemporaryDirectory() as temp:
            prefix = Path(temp) / "run"
            def sample(edge, name, time, cpu):
                Path(f"{prefix}-{edge}.json").write_text(json.dumps({
                    "id": name, "read": f"2026-01-01T00:00:0{time}Z",
                    "cpu_stats": {"cpu_usage": {"total_usage": cpu}}}))
            sample("start", "one", 1, 10)
            for args in (("two", 2, 20), ("one", 1, 20), ("one", 2, 9), ("one", 2, None)):
                sample("end", *args)
                with self.assertRaises(ValueError):
                    collator.cpu_window(prefix, "one")

    def test_incomplete_or_unreadable_siblings_cannot_supply_comparison(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            broken = self.matrix(root / "a", "http-only")
            self.collate(broken)
            (broken / "go-run-01-receiver-stats.ndjson").unlink()
            (self.matrix(root / "b", "http-only") / "summary.json").write_text("{")
            self.matrix(root / "c", "http-only")  # Timed files alone do not prove successful completion.
            current = self.matrix(root / "current")
            self.assertIsNone(self.collate(current)["mode_comparison"])
            legacy = self.collate(self.matrix(root / "d", "http-only"))
            for row in legacy["summary"]:
                del row["http_req_duration_p50_ms_avg"]
            (root / "d" / "summary.json").write_text(json.dumps(legacy))
            self.assertEqual(self.collate(current)["mode_comparison"]["matched_results_name"], "d")


class SummaryMetricsTests(unittest.TestCase):
    def write_run(self, directory, metrics):
        (directory / "example-run-01-summary.json").write_text(
            json.dumps({"metrics": metrics})
        )

    def test_nonzero_rate_metrics_survive_both_k6_summary_formats(self):
        for modern in (False, True):
            with self.subTest(modern=modern), tempfile.TemporaryDirectory() as temp:
                directory = Path(temp)
                rates = {
                    "http_req_failed": 0.125,
                    "checks": 0.875,
                    "valid_responses": 0.75,
                }
                metrics = {
                    name: {"values": {"rate": value}} if modern else {"value": value}
                    for name, value in rates.items()
                }
                self.write_run(directory, metrics)

                rows = collator.service_run_rows(directory)
                summary = collator.aggregate_rows(rows)
                for name, value in rates.items():
                    self.assertEqual(rows[0][f"{name}_rate"], value)
                    self.assertEqual(summary[0][f"{name}_rate_avg"], value)

                markdown = directory / "summary.md"
                collator.write_summary_markdown(markdown, {}, summary)
                self.assertIn("12.50%", markdown.read_text())

    def test_latency_percentiles_survive_both_k6_summary_formats(self):
        for modern in (False, True):
            with self.subTest(modern=modern), tempfile.TemporaryDirectory() as temp:
                directory = Path(temp)
                values = {"med": 1.5, "p(95)": 5.0, "p(99)": 12.5}
                duration = {"values": values} if modern else values
                self.write_run(directory, {"http_req_duration": duration})

                rows = collator.service_run_rows(directory)
                summary = collator.aggregate_rows(rows)
                self.assertEqual(rows[0]["http_req_duration_p50_ms"], 1.5)
                self.assertEqual(rows[0]["http_req_duration_p99_ms"], 12.5)
                self.assertEqual(summary[0]["http_req_duration_p99_ms_avg"], 12.5)

    def test_historical_missing_percentiles_remain_unavailable(self):
        with tempfile.TemporaryDirectory() as temp:
            directory = Path(temp)
            self.write_run(directory, {"http_req_duration": {"p(95)": 5.0}})
            rows = collator.service_run_rows(directory)
            summary = collator.aggregate_rows(rows)
            self.assertNotIn("http_req_duration_p50_ms", rows[0])
            self.assertNotIn("http_req_duration_p99_ms", rows[0])
            self.assertNotIn("http_req_duration_p99_ms_avg", summary[0])
            markdown = directory / "summary.md"
            collator.write_summary_markdown(markdown, {}, summary)
            self.assertIn("| n/a | 5.00 | n/a |", markdown.read_text())

    def test_dropped_iterations_survive_collation_and_warn_even_without_http_errors(self):
        with tempfile.TemporaryDirectory() as temp:
            directory = Path(temp)
            self.write_run(directory, {"dropped_iterations": {"count": 1}})
            (directory / "example-run-02-summary.json").write_text(
                json.dumps({"metrics": {"dropped_iterations": {"values": {"count": 0}}}})
            )
            with patch("sys.argv", ["collate-benchmark-results.py", temp]):
                self.assertEqual(collator.main(), 0)

            report = json.loads((directory / "summary.json").read_text())
            self.assertEqual([row["dropped_iterations"] for row in report["runs"]], [1, 0])
            self.assertEqual(report["summary"][0]["dropped_iterations_avg"], 0.5)
            with (directory / "runs.csv").open(newline="") as handle:
                self.assertEqual([row["dropped_iterations"] for row in csv.DictReader(handle)], ["1", "0"])
            self.assertIn("dropped iterations for `example` (max per run = 1)", (directory / "summary.md").read_text())

    def test_comparison_recovers_matched_drops_missing_from_older_summary(self):
        with tempfile.TemporaryDirectory() as temp:
            current, matched = Path(temp) / "confirm", Path(temp) / "http-only"
            for directory in (current, matched):
                directory.mkdir()
                (directory / "run-meta.txt").write_text(f"git_dirty=false\ndelivery_mode={directory.name}\n")
            self.write_run(current, {})
            self.write_run(matched, {"dropped_iterations": {"count": 1}})
            (matched / "summary.json").write_text(json.dumps({"summary": [{"service": "example", "http_reqs_rate_avg": 42}]}))
            with patch("sys.argv", ["collate-benchmark-results.py", str(current)]):
                self.assertEqual(collator.main(), 0)

            comparison = json.loads((current / "summary.json").read_text())["mode_comparison"]["rows"][0]
            self.assertEqual(comparison["http_only_req_s_avg"], 42)
            self.assertEqual(comparison["http_only_dropped_iterations_max"], 1)
            self.assertIsNone(comparison["kafka_dropped_iterations_max"])
            with (current / "mode-comparison.csv").open(newline="") as handle:
                self.assertEqual(float(next(csv.DictReader(handle))["http_only_dropped_iterations_max"]), 1)
            self.assertIn("matched `http-only` run", (current / "summary.md").read_text())


if __name__ == "__main__":
    unittest.main()
