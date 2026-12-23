"""Check the one-pass schedule and how failures affect later receivers."""
import unittest

from scripts.lib.sustained_plan import SERVICES, Trial, campaign, campaign_status


class SustainedPlanTests(unittest.TestCase):
    def test_one_measurement_each_even_after_a_miss(self):
        calls = []

        def run(trial):
            calls.append(trial)
            return "FAIL" if trial.service == "go-receiver" else "PASS"

        report = campaign(run)
        expected = ("quarkus-receiver", "quarkus-receiver-native", "go-receiver", "rust-receiver",
                    "python-receiver", "spring-receiver", "node-receiver")
        self.assertEqual(calls, [Trial(s, "sustained", 8000, 3, 1) for s in expected])
        self.assertEqual(report["go-receiver"]["status"], "FAIL")
        self.assertEqual(campaign_status(report), "COMPLETE")
        del report["node-receiver"]
        self.assertEqual(campaign_status(report), "HOLD")

    def test_shared_hold_precedes_receiver_hold_and_preserves_prior_results(self):
        for outcome in ("HOLD", None, "unknown"):
            with self.subTest(outcome=outcome):
                answers = iter(["RECEIVER_HOLD", "PASS", outcome])
                report = campaign(lambda trial: next(answers))
                self.assertEqual([report[s]["status"] for s in SERVICES],
                                 ["RECEIVER_HOLD", "PASS", "HOLD", "NOT_RUN", "NOT_RUN", "NOT_RUN", "NOT_RUN"])
                self.assertEqual(campaign_status(report), "HOLD")
