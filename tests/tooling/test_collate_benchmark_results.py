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
    def variable_matrix(self, root, scale=1, shortfall=1, timing=None, drops=0):
        directory = self.matrix(root / "variable", "http-only")
        rates = ",".join(str(r * scale) for r in (20, 50, 100, 150, 50, 20))
        with (directory / "run-meta.txt").open("a") as meta:
            meta.write(f"traffic_rates={rates}\nwarmup_rate={20 * scale}\n"
                       "duration=90s\nrate=0\nvus=\npreallocated_vus=8\nmax_vus=8\n")
        targets = [20, 50, 50, 100, 100, 150, 150, 50, 50, 20, 20]
        starts = [300, 175, 500, 375, 1000, 625, 1500, 500, 500, 175, 200]
        metrics = self.traffic_metrics(targets, starts, scale, shortfall, timing, drops)
        for path in directory.glob("*-summary.json"):
            path.write_text(json.dumps({"metrics": metrics}))
        return directory, metrics

    def traffic_metrics(self, targets, starts, scale, shortfall, timing, drops):
        total = sum(starts) * scale - shortfall - drops
        metrics = {"http_reqs": {"count": total, "rate": total / 90}, "iterations": {"count": total},
                   "accepted_responses": {"count": total}, "traffic_starts": {"count": total},
                   "dropped_iterations": {"count": drops}}
        if timing is not None:
            metrics["traffic_start_ms"] = timing
        for index, (target, count) in enumerate(zip(targets, starts), 1):
            tag = f"{{phase:{index}_{target * scale}}}"
            count = count * scale - (shortfall + drops if index == 1 else 0)
            metrics["traffic_starts" + tag] = {"count": count}
            metrics["accepted_responses" + tag] = {"count": count}
            metrics["valid_responses" + tag] = {"passes": count, "fails": 0}
            metrics["http_503" + tag] = {"count": 0}
            metrics["http_req_duration" + tag] = {"p(95)": index, "p(99)": index + 1}
        return metrics

    def level4(self, directory, service, shift_phase=1, shift=0):
        calibration = service == "calibration"
        (directory / "run-meta.txt").write_text(
            f"services={service}\nrepeats=1\nworkload=level4\nwarmup_count={1 if calibration else 2}\n"
            "traffic_rates=3000,3000,3000,4500,3000,3000\nwarmup_rate=3000\nwarmup_duration=10s\n"
            "duration=90s\nrate=0\nvus=\npreallocated_vus=400\nmax_vus=400\n" +
            ("delivery_mode=http-only\nkafka_enabled=false\n" if calibration else
             "delivery_mode=confirm\nkafka_enabled=true\ncpu_method=counter-through-settlement\n"))
        # Redistribute starts without changing the total volume or HTTP success rate.
        starts = [45000, 15000, 30000, 15000, 30000, 18750, 45000, 18750, 30000, 15000, 30000]
        starts[shift_phase - 1] -= shift
        starts[0] += shift
        measured = self.traffic_metrics([3000] * 5 + [4500] * 2 + [3000] * 4, starts, 1, 0,
                                        {"min": 5, "max": 90000}, 0)
        warm = {"http_reqs": {"count": 30000, "rate": 3000}, "accepted_responses": {"count": 30000},
                "iterations": {"count": 30000}}
        for name, m in (("warmup", warm), ("run-01-summary", measured)):
            n = m["http_reqs"]["count"]
            m.update(vus_max={"value": 400}, http_req_failed={"value": 0},
                     checks={"passes": n, "fails": 0}, valid_responses={"passes": n, "fails": 0})
            (directory / f"{service}-{name}.json").write_text(json.dumps({"metrics": m}))
        return warm, measured

    def test_level4_calibration_checks_ramps_and_warmup_without_docker(self):
        with tempfile.TemporaryDirectory() as tmp, patch("sys.argv", ["collate", "--calibration", tmp]):
            directory = Path(tmp)
            warm, _ = self.level4(directory, "calibration", 6, 187)
            self.assertEqual(collator.main(), 0)
            self.assertFalse((directory / "runs.csv").exists())
            for field, value in (("http_reqs", {"count": 30000, "rate": 3030.1}),
                                 ("http_reqs", {"count": 30000, "rate": 2970}),
                                 ("dropped_iterations", {"count": 1}),
                                 ("checks", {"passes": 29999, "fails": 1})):
                with self.subTest(field=field, value=value), self.assertRaisesRegex(ValueError, "warm-up"):
                    (directory / "calibration-warmup.json").write_text(json.dumps({"metrics": warm | {field: value}}))
                    collator.validate_calibration(directory)
            self.level4(directory, "calibration", 6, 188)
            with self.assertRaisesRegex(ValueError, "phase 6"):
                collator.validate_calibration(directory)

    def test_level4_rejects_missed_peak_or_final_hold_and_filtering_with_phase_report(self):
        for phase, shift in ((7, 451), (11, -301)):
            with self.subTest(phase=phase), tempfile.TemporaryDirectory() as tmp:
                directory = Path(tmp)
                self.level4(directory, "go", phase, shift)
                self.collate(directory, f"phase {phase}")
                with (directory / "traffic.csv").open() as stream:
                    self.assertEqual(len(list(csv.DictReader(stream))), 11)
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            _, measured = self.level4(directory, "go")
            measured["accepted_responses{phase:7_4500}"]["count"] -= 1
            measured["accepted_responses"]["count"] -= 1
            (directory / "go-run-01-summary.json").write_text(json.dumps({"metrics": measured}))
            self.collate(directory, "filtering")

    def test_level4_counts_both_settled_warmups_but_only_qualifies_the_second(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            warm, _ = self.level4(directory, "go", 6, 188)

            def save(name, value):
                (directory / f"{name}.json").write_text(json.dumps(value))

            save("go-runtime", [{"runtime": {"pid": 1}}])
            save("go-condition", {"metrics": {"accepted_responses": {"count": 29000},
                                               "dropped_iterations": {"count": 1000}}})
            for window, total in (("condition", 29000), ("run-00", 59000), ("run-01", 351500)):
                save(f"go-{window}-settled", [dict(admission_candidates=total, admitted=total, client_succeeded=total,
                                                   outstanding=0, outstanding_bytes=0, admission_undecided=0,
                                                   preparation_count=0, admission_rejected=0, client_failed=0,
                                                   abandoned_unknown=0, preparation_rejected=0)])
            save("go-drain", {"passed": True, "aggregate_complete": True, "aggregate": {"client_succeeded": 351500}})
            for component, target in (("receiver", "go"), ("kafka", "kafka")):
                save(target + "-container-inspect", [{"Id": target}])
                prefix = f"go-run-01-{component}"
                (directory / f"{prefix}-stats.ndjson").write_text('{"CPUPerc":"50%","MemUsage":"1MiB / 2MiB","PIDs":"1"}')
                for edge, time, cpu in (("start", "00:00", 0), ("end", "01:31", 10**9)):
                    save(f"{prefix}-{edge}", {"id": target, "read": f"2026-01-01T00:{time}Z",
                                              "cpu_stats": {"cpu_usage": {"total_usage": cpu}}})
            with patch("sys.argv", ["collate", tmp]):
                self.assertEqual(collator.main(), 0)
            with (directory / "runs.csv").open() as stream:
                self.assertEqual(next(csv.DictReader(stream))["admitted"], "292500")
            self.assertFalse((directory / "summary.json").exists())
            save("go-warmup", {"metrics": warm | {"dropped_iterations": {"count": 1}}})
            self.collate(directory, "qualifying warm-up")
            save("go-warmup", {"metrics": warm})
            save("go-condition", {"metrics": {"accepted_responses": {"count": 28999}}})
            self.collate(directory, "conditioning")

    def test_variable_traffic_uses_observed_startup_only_for_bounded_shortfalls(self):
        # At 2,000/s the first slot is 0.5 ms after scheduling starts. The 15k peak
        # cannot be used to justify a larger deficit at the end of the window.
        timing = {"min": 6, "max": 89999}
        with tempfile.TemporaryDirectory() as tmp:
            directory, _ = self.variable_matrix(Path(tmp), 100, 12, timing)
            with patch("sys.argv", ["collate", str(directory)]):
                self.assertEqual(collator.main(), 0)
            with (directory / "traffic.csv").open() as stream:
                row = next(csv.DictReader(stream))
            self.assertEqual(float(row["run_schedule_delta"]), -12)
            self.assertEqual(float(row["run_shortfall_limit"]), 14)
            self.assertEqual(int(row["run_first_start_ms"]), 6)
            self.assertEqual(int(row["run_last_start_ms"]), 89999)

        for gap, clock, drops, error in (
            (15, timing, 0, "volume disagrees"),
            (12, None, 0, "volume disagrees"),
            (-1, timing, 0, "volume disagrees"),
            (42, {"min": 1000, "max": 89999}, 0, "volume disagrees"),
            (12, timing, 1, "dropped"),
            (12, {"min": 6, "max": 89900}, 0, "window"),
            (12, {"min": -6, "max": 89999}, 0, "traffic_start_ms"),
            (12, {"min": 6}, 0, "traffic_start_ms"),
        ):
            with self.subTest(gap=gap, timing=clock, drops=drops), tempfile.TemporaryDirectory() as tmp:
                directory, _ = self.variable_matrix(Path(tmp), 100, gap, clock, drops)
                self.collate(directory, error)
                self.assertFalse((directory / "runs.csv").exists())

    def test_variable_traffic_requires_the_declared_timing_and_completed_iterations(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory, metrics = self.variable_matrix(Path(tmp))
            with (directory / "run-meta.txt").open("a") as meta:
                meta.write("traffic_timing=traffic_start_ms\n")
            self.collate(directory, "traffic_start_ms")
            path = directory / "go-run-01-summary.json"
            metrics["traffic_start_ms"] = {"min": 55, "max": 89950}
            metrics["iterations"]["count"] -= 1
            path.write_text(json.dumps({"metrics": metrics}))
            self.collate(directory, "phase totals")
            metrics["iterations"]["count"] += 1
            metrics["traffic_start_ms"]["max"] = 60000
            metrics["http_reqs"]["rate"] = metrics["http_reqs"]["count"] / 60
            path.write_text(json.dumps({"metrics": metrics}))
            self.collate(directory, "incomplete traffic window")

    def test_variable_traffic_response_drain_cannot_extend_the_arrival_window(self):
        for first, last, duration, error in (
            (3, 91000, 91.5, "window"),
            (89999, 89999, 90, "window"),
            (3, 89999, 0, "http_reqs.rate"),
            (3, 90001, 91.5, None),
        ):
            with self.subTest(first=first, last=last), tempfile.TemporaryDirectory() as tmp:
                directory, metrics = self.variable_matrix(Path(tmp), 100, 5, {"min": 3, "max": 89999})
                metrics["traffic_start_ms"] = {"min": first, "max": last}
                metrics["http_reqs"]["rate"] = metrics["http_reqs"]["count"] / duration if duration else 0
                (directory / "go-run-01-summary.json").write_text(json.dumps({"metrics": metrics}))
                if error:
                    self.collate(directory, error)
                else:
                    with patch("sys.argv", ["collate", str(directory)]):
                        self.assertEqual(collator.main(), 0)

    def test_slow_first_tick_does_not_grant_credit_at_the_peak_rate(self):
        # The first 1/s tick is due after 1000 ms. Only 1 ms of clock error is
        # available at the 2k/s final rate, plus the exclusive endpoint.
        self.assertEqual(collator.schedule_shortfall_limit(100000, 1, 2000, 1000), 3)
        self.assertEqual(collator.schedule_shortfall_limit(100000, 1, 2000, 2000), 41)
        self.assertEqual(collator.schedule_shortfall_limit(100000.5, 1, 2000, 1000), 2.5)

    def test_variable_traffic_reports_each_phase_without_ranking_or_hiding_drops(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory, metrics = self.variable_matrix(Path(tmp))
            with patch("sys.argv", ["collate-benchmark-results.py", str(directory)]):
                self.assertEqual(collator.main(), 0)
            self.assertFalse((directory / "summary.json").exists())
            self.assertTrue((directory / "runs.csv").exists())
            with (directory / "traffic.csv").open() as stream:
                rows = list(csv.DictReader(stream))
            self.assertEqual(len(rows), 44)
            self.assertEqual([rows[10][k] for k in ("start_s", "end_s", "to_rps", "p95_ms")],
                             ["80", "90", "20", "11.0"])
            path = directory / "go-run-01-summary.json"
            metrics["dropped_iterations"]["count"] = 1
            path.write_text(json.dumps({"metrics": metrics}))
            self.collate(directory, "dropped")
            with (directory / "traffic.csv").open() as stream:
                self.assertEqual(next(csv.DictReader(stream))["run_dropped_iterations"], "1")
            metrics["dropped_iterations"]["count"] = 0
            for name in ("http_reqs", "iterations", "traffic_starts", "accepted_responses"):
                metrics[name]["count"] -= 1000
            for name in ("traffic_starts", "accepted_responses"):
                metrics[name + "{phase:7_150}"]["count"] -= 1000
            metrics["valid_responses{phase:7_150}"]["passes"] -= 1000
            metrics["http_reqs"]["rate"] = metrics["http_reqs"]["count"] / 90
            path.write_text(json.dumps({"metrics": metrics}))
            self.collate(directory, "volume disagrees")
            with (directory / "traffic.csv").open() as stream:
                self.assertEqual(float(next(csv.DictReader(stream))["run_schedule_delta"]), -1001)
            del metrics["dropped_iterations"]
            path.write_text(json.dumps({"metrics": metrics}))
            self.collate(directory, "dropped_iterations")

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
