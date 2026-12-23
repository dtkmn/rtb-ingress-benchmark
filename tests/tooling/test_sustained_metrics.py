"""Verify minute decisions and generator options without issuing HTTP requests."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import unittest

from scripts.lib.sustained_metrics import assess


ROOT = Path(__file__).resolve().parents[2]


def summary(rate=8000, minutes=3, *, starts=None):
    if starts is None:
        starts = [rate * 60] * minutes
    total = sum(starts)
    metrics = {
        "traffic_starts": {"count": total}, "iterations": {"count": total},
        "http_reqs": {"count": total, "rate": total / (minutes * 60)}, "dropped_iterations": {"count": 0},
        "vus_max": {"value": 400, "min": 400, "max": 400}, "accepted_responses": {"count": total},
        "filtered_responses": {"count": 0}, "http_503": {"count": 0},
        "traffic_start_ms": {"min": 4, "max": minutes * 60000 - 1},
        "valid_responses": {"passes": total, "fails": 0, "value": 1},
        "checks": {"passes": total, "fails": 0, "value": 1},
        "http_req_failed": {"passes": 0, "fails": total, "value": 0},
    }
    for minute, count in enumerate(starts, 1):
        tag = f"{{minute:{minute}_{rate}}}"
        metrics["traffic_starts" + tag] = {"count": count}
        metrics["traffic_start_ms" + tag] = {"min": (minute - 1) * 60000 + 4, "max": minute * 60000 - 1}
        metrics["accepted_responses" + tag] = {"count": count}
        metrics["valid_responses" + tag] = {"passes": count, "fails": 0, "value": 1}
        metrics["http_503" + tag] = {"count": 0}
        metrics["http_req_duration" + tag] = {"p(95)": 2, "p(99)": 5}
    return {"metrics": metrics}


class SustainedMetricTests(unittest.TestCase):
    def test_inclusive_limit_and_one_slow_minute(self):
        for rate, minutes in ((10000, 1), (8000, 3)):
            data = summary(rate, minutes)
            self.assertEqual(assess(data, rate, minutes)["status"], "PASS")
            data["metrics"][f"http_req_duration{{minute:{minutes}_{rate}}}"]["p(99)"] = 5.00001
            result = assess(data, rate, minutes)
            self.assertEqual(result["status"], "FAIL")
            self.assertIn(f"minute {minutes} p99", result["reasons"][0])

    def test_missing_or_malformed_evidence_never_defaults_to_success(self):
        for name, field, value in (
                ("dropped_iterations", "count", 1), ("dropped_iterations", "count", False),
                ("traffic_start_ms{minute:2_8000}", "max", 119000),
                ("traffic_start_ms", "min", 0), ("http_req_failed", "passes", 1),
                ("http_req_failed", "value", 0.25), ("checks", "fails", 1),
                ("http_req_duration{minute:1_8000}", "p(99)", float("nan")),
                ("http_req_duration{minute:1_8000}", "p(99)", 0),
                ("http_req_duration{minute:3_8000}", "p(95)", 6),
                ("http_reqs", "rate", 8001), ("vus_max", "value", 401),
                ("iterations", "count", 1439999), ("accepted_responses", "count", 1440000.5),
                ("valid_responses{minute:1_8000}", "passes", 480001)):
            with self.subTest(metric=name, field=field):
                data = summary()
                data["metrics"][name][field] = value
                result = assess(data, 8000, 3)
                self.assertEqual(result["status"], "HOLD")
                json.dumps(result, allow_nan=False)
        for missing in ("traffic_starts{minute:2_8000}", "dropped_iterations", "http_503{minute:3_8000}"):
            data = summary()
            del data["metrics"][missing]
            self.assertEqual(assess(data, 8000, 3)["status"], "HOLD")
        self.assertEqual(assess(summary(4500, 3), 4500, 3)["status"], "HOLD")

    def test_minute_volume_cannot_be_compensated_in_a_later_minute(self):
        for delta, expected in ((4800, "PASS"), (4801, "HOLD")):
            data = summary(starts=(480000 - delta, 480000 + delta, 480000))
            self.assertEqual(assess(data, 8000, 3)["status"], expected)

    def test_drops_can_cover_each_missing_start_only_once(self):
        # Each 470,000-start minute needs 5,200 drops to reach the 475,200 floor.
        for starts, drops, isolated in (
                ((470000, 480000, 480000), 0, False),
                ((470000, 470000, 480000), 10400, True),
                ((470000, 470000, 480000), 10399, False),
                ((470000, 470000, 480000), 34401, False),  # Above 101% of the full schedule.
                ((470000, 484801, 480000), 10000, False),
                ((1, 480000, 480000), 479999, False)):
            with self.subTest(starts=starts, drops=drops):
                data = summary(starts=starts)
                data["metrics"]["dropped_iterations"]["count"] = drops
                result = assess(data, 8000, 3)
                self.assertEqual(result["status"], "HOLD")
                self.assertEqual(result["drops_only"], isolated, result["reasons"])

    def test_unfiltered_200_only_and_unfinished_request(self):
        for status, field in [(204, "http_204"), (503, "http_503"), (500, "other_errors"), (None, "unfinished")]:
            with self.subTest(status=status):
                data = summary()
                metrics = data["metrics"]
                for tag in ("", "{minute:2_8000}"):
                    metrics["accepted_responses" + tag]["count"] -= 1
                    if status != 204:
                        metrics["valid_responses" + tag]["passes"] -= 1
                        if status:
                            metrics["valid_responses" + tag]["fails"] += 1
                            metrics["valid_responses" + tag]["value"] -= 1 / (480000 if tag else 1440000)
                if status in (503, 500):
                    metrics["http_req_failed"] = {"passes": 1, "fails": 1439999, "value": 1 / 1440000}
                    metrics["checks"] = dict(metrics["valid_responses"])
                if status == 204:
                    metrics["filtered_responses"]["count"] += 1
                if status == 503:
                    metrics["http_503"]["count"] += 1
                    metrics["http_503{minute:2_8000}"]["count"] += 1
                result = assess(data, 8000, 3)
                self.assertEqual(result["status"], "FAIL" if status else "HOLD")
                row = result["minutes"][1]
                self.assertEqual(row[field], 1)


class SustainedGeneratorTests(unittest.TestCase):
    def inspect(self, **overrides):
        settings = dict(SUSTAINED_MINUTES="3", RATE="8000", DURATION="3m", PREALLOCATED_VUS="400", MAX_VUS="400")
        settings.update(overrides)
        args = [item for key, value in settings.items() for item in ("-e", f"{key}={value}")]
        return subprocess.run(["k6", "inspect", "--execution-requirements", *args, "k6/load-test.js"],
                              cwd=ROOT, env={"PATH": os.environ["PATH"], "K6_NO_USAGE_REPORT": "true"},
                              capture_output=True, text=True, timeout=15)

    @unittest.skipUnless(shutil.which("k6"), "requires k6 inspect")
    def test_fixed_generator_and_minute_series(self):
        result = self.inspect()
        self.assertEqual(result.returncode, 0, result.stderr)
        options = json.loads(result.stdout)
        receiver = options["scenarios"]["receiver"]
        self.assertEqual(receiver["executor"], "constant-arrival-rate")
        self.assertEqual((receiver["rate"], receiver["preAllocatedVUs"], receiver["maxVUs"]), (8000, 400, 400))
        self.assertEqual(options["maxRedirects"], 0)
        for i in (1, 2, 3):
            for metric in ("traffic_starts", "traffic_start_ms", "valid_responses", "accepted_responses",
                           "http_503", "http_req_duration"):
                self.assertIn(f"{metric}{{minute:{i}_8000}}", options["thresholds"])
        self.assertEqual(options["thresholds"]["dropped_iterations"], ["count==0"])

    @unittest.skipUnless(shutil.which("k6"), "requires k6 inspect")
    def test_conflicting_load_or_target_fails_before_execution(self):
        for settings in (dict(DURATION="1m"), dict(MAX_VUS="401"), dict(LMT_PERCENT="1"),
                         dict(RATE="4500"), dict(SUSTAINED_MINUTES="10", DURATION="10m"),
                         dict(BASE_URL="http://example.invalid:8070")):
            with self.subTest(settings=settings):
                result = self.inspect(**settings)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("Sustained traffic", result.stderr)

    @unittest.skipUnless(shutil.which("node"), "requires Node.js")
    def test_sustained_calibration_never_selects_a_remote_generator(self):
        result = subprocess.run(["node", "k6/calibrate.mjs", "--print-generator"], cwd=ROOT,
                                env=dict(PATH=os.environ["PATH"], SUSTAINED_MINUTES="1", RATE="3750",
                                         DURATION="1m", PREALLOCATED_VUS="400", MAX_VUS="400",
                                         BENCHMARK_K6_HOST="10.0.0.2", BENCHMARK_TARGET_IP="10.0.0.3"),
                                capture_output=True, text=True, timeout=5)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Sustained calibration", result.stderr)
