"""Exercise the campaign decisions with synthetic outcomes and no load generator."""
import json
import unittest

from scripts.lib.sustained_plan import SCOUT_RATES, SERVICES, Trial, campaign, campaign_status


JVM, NATIVE, GO, RUST = SERVICES


def verdict(trial, last_pass=4500):
    return "PASS" if trial.rate <= last_pass else "FAIL"


class SustainedPlanTests(unittest.TestCase):
    def test_rotate_and_refine_each_receiver_independently(self):
        calls = []
        limits = {JVM: 4900, NATIVE: 2999, GO: 19999, RUST: 20000}

        def run(trial):
            calls.append(trial)
            return verdict(trial, limits[trial.service])

        report = campaign(run)
        self.assertEqual(report, json.loads(json.dumps(report)))
        self.assertEqual(calls[:4], [Trial(s, "scout", 3000, 3, 1) for s in SERVICES])
        self.assertEqual(calls[4:7], [Trial(s, "scout", 4500, 3, 1) for s in (GO, RUST, JVM)])
        self.assertEqual(len(calls), len(set(calls)))
        for service, status, low, high in ((JVM, "BRACKETED", 4875, 5062),
                                           (GO, "BRACKETED", 19375, 20000),
                                           (NATIVE, "UPPER_BOUND", None, 3000),
                                           (RUST, "LOWER_BOUND", 20000, None)):
            with self.subTest(service=service):
                row = report[service]
                self.assertEqual((row["status"], row["lower_rps"], row["upper_rps"]), (status, low, high))
                trials = [t for t in calls if t.service == service]
                self.assertEqual(len(row["trials"]), len(trials))
                scout = [t.rate for t in trials if t.stage == "scout"]
                self.assertEqual(scout, list(SCOUT_RATES[:len(scout)]))
                self.assertLessEqual(len([rate for rate in scout if rate > limits[service]]), 1)
                if low and high:
                    self.assertLessEqual((high - low) / low, 0.05)
                else:
                    self.assertFalse(any(t.stage == "refine" for t in trials))
                self.assertEqual([t for t in trials if t.stage == "confirm"],
                                 [Trial(service, "confirm", rate, 10, repeat)
                                  for repeat in (1, 2, 3) for rate in (low, high) if rate])
                self.assertEqual([t for t in trials if t.stage == "endurance"],
                                 [Trial(service, "endurance", low, 30, 1)] if low else [])
        self.assertEqual([t.rate for t in calls if t.service == JVM and t.stage == "refine"],
                         [5250, 4875, 5062])

    def test_disagreement_or_endurance_failure_cannot_become_a_bracket(self):
        def run(trial):
            if trial.stage == "confirm":
                if trial.service == JVM and trial.rate == 4500 and trial.repeat == 2:
                    return "FAIL"
                if trial.service == NATIVE and trial.rate > 4500 and trial.repeat == 1:
                    return "PASS"
                if trial.service == RUST:
                    return "PASS"
            if trial.service == GO and trial.stage == "endurance":
                return "FAIL"
            return verdict(trial)

        report = campaign(run)
        self.assertEqual(report[JVM]["status"], "INCONCLUSIVE")
        self.assertIsNone(report[JVM]["lower_rps"])
        self.assertEqual(report[JVM]["upper_rps"], 4687)
        self.assertFalse(any(t["stage"] == "endurance" for t in report[JVM]["trials"]))
        for service in (NATIVE, RUST):
            self.assertEqual(report[service]["status"], "INCONCLUSIVE")
            self.assertEqual(report[service]["lower_rps"], 4500)
            self.assertIsNone(report[service]["upper_rps"])
        self.assertEqual(report[GO]["status"], "ENDURANCE_FAILED")
        self.assertIsNone(report[GO]["lower_rps"])
        for row in report.values():
            self.assertEqual(sum(t["stage"] == "confirm" for t in row["trials"]), 6)

    def test_missing_or_unqualified_measurement_stops_every_receiver(self):
        for stage, outcome in (("scout", None), ("refine", "HOLD"), ("confirm", "unknown")):
            with self.subTest(stage=stage):
                calls = []

                def run(trial):
                    calls.append(trial)
                    return outcome if trial.stage == stage else verdict(trial)

                report = campaign(run)
                self.assertEqual(sum(t.stage == stage for t in calls), 1)
                self.assertEqual(calls[-1].stage, stage)
                self.assertEqual(report[calls[-1].service]["trials"][-1]["result"], "HOLD")
                for row in report.values():
                    self.assertEqual(row["status"], "HOLD")
                    self.assertIsNone(row["lower_rps"])
                    self.assertIsNone(row["upper_rps"])

    def test_receiver_hold_retires_only_that_receiver_at_any_stage(self):
        for stage, service in zip(("scout", "refine", "confirm", "endurance"), (GO, JVM, NATIVE, RUST)):
            with self.subTest(stage=stage):
                calls = []

                def run(trial):
                    calls.append(trial)
                    if trial.service == service and trial.stage == stage and (stage != "scout" or trial.rate == 10000):
                        return "RECEIVER_HOLD"
                    return verdict(trial, 10000)

                report = campaign(run)
                self.assertEqual(campaign_status(report), "PARTIAL")
                row = report[service]
                self.assertEqual(row["status"], "RECEIVER_HOLD")
                self.assertEqual([t["stage"] for t in row["trials"] if t["result"] == "RECEIVER_HOLD"], [stage])
                self.assertEqual(row["trials"][-1]["result"], "RECEIVER_HOLD")
                self.assertIsNone(row["lower_rps"])
                # An upper bound already confirmed before endurance stays visible.
                self.assertEqual(row["upper_rps"], 10312 if stage == "endurance" else None)
                for other in set(SERVICES) - {service}:
                    self.assertEqual(report[other]["status"], "BRACKETED")
                if stage == "scout":
                    self.assertEqual(calls[18:20], [Trial(s, "scout", 10000, 3, 1) for s in (GO, RUST)])

    def test_late_hold_preserves_completed_results_without_assuming_missing_passes(self):
        endurance = []

        def run(trial):
            if trial.stage == "endurance":
                endurance.append(trial.service)
                if len(endurance) == 2:
                    return "HOLD"
            return verdict(trial)

        report = campaign(run)
        self.assertEqual(len(endurance), 2)
        for service, row in report.items():
            self.assertEqual(row["upper_rps"], 4687)
            if service == endurance[0]:
                self.assertEqual(row["status"], "BRACKETED")
                self.assertEqual(row["lower_rps"], 4500)
            else:
                self.assertEqual(row["status"], "HOLD")
                self.assertIsNone(row["lower_rps"])
