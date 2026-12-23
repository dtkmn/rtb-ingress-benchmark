"""Validate the Go Kafka diagnostic accounting without a broker or generator."""
import unittest

from scripts.lib.go_kafka_metrics import summarize


def snapshot(sizes, queue, ack):
    records = sum(sizes)
    return {
        "delivery_mode": "confirm", "sdk_batch_max_records": 100,
        "client_succeeded": records, "admission_candidates": records, "admitted": records,
        "http_statuses": {"200": records}, "http_deadlines": 0, "http_disconnects": 0,
        "admission_rejected": 0, "admission_undecided": 0, "client_failed": 0, "abandoned_unknown": 0,
        "outstanding": 0, "outstanding_bytes": 0, "preparation_rejected": 0, "preparation_count": 0,
        "kafka_diagnostics": {
            "invalid": 0, "batch_records": [sizes.count(i) for i in range(101)],
            "queue_us": {"bounds_us": [100, 5000], "counts": queue[0], "sum_ns": queue[1]},
            "ack_us": {"bounds_us": [100, 5000], "counts": ack[0], "sum_ns": ack[1]},
        },
    }


class KafkaMetricsTests(unittest.TestCase):
    def setUp(self):
        self.before = snapshot([100], ([0, 100, 0], 400_000_000), ([0, 0, 1], 8_000_000))
        self.after = snapshot([100, 1, 2, 100], ([101, 101, 1], 421_100_000), ([1, 1, 2], 19_100_000))

    def test_warmup_excluded_and_denominators_separate(self):
        result = summarize(self.before, self.after, 103)
        batches = result["batch_records"]
        self.assertEqual(batches["count"], 3)
        self.assertEqual(batches["histogram"], [0, 1, 1] + [0] * 97 + [1])
        self.assertEqual(batches["p99"], 100)
        self.assertAlmostEqual(batches["mean"], 103 / 3)
        self.assertAlmostEqual(batches["full_fraction"], 1 / 3)
        self.assertEqual(result["queue_us"], {"count": 103, "mean": 21100 / 103,
                                              "p99_upper_us": 5000, "overflow": 1})
        self.assertEqual(result["ack_us"], {"count": 3, "mean": 3700,
                                            "p99_upper_us": None, "overflow": 1})

    def test_nearest_rank_at_exact_boundary(self):
        after = snapshot([100] + [1] * 99 + [2], ([101, 100, 0], 410_100_000), ([99, 1, 1], 22_900_000))
        result = summarize(self.before, after, 101)
        self.assertEqual(result["batch_records"]["p99"], 1)
        self.assertEqual(result["ack_us"]["p99_upper_us"], 100)

    def test_missing_or_unsettled_evidence(self):
        for key, value in (("delivery_mode", "enqueue"), ("sdk_batch_max_records", 101),
                           ("client_succeeded", 102), ("http_statuses", {"200": 202, "503": 1}),
                           ("admitted", 204), ("outstanding", 1), ("client_failed", False),
                           ("kafka_diagnostics", None)):
            with self.subTest(key=key), self.assertRaises(ValueError):
                summarize(self.before, {**self.after, key: value}, 103)
        del self.before["kafka_diagnostics"]
        with self.assertRaises(ValueError):
            summarize(self.before, self.after, 103)

    def test_counts_must_reconcile_at_both_edges(self):
        for expected in (0, 102, 103.0, True):
            with self.subTest(expected=expected), self.assertRaises(ValueError):
                summarize(self.before, self.after, expected)
        for edge in (self.before, self.after):
            diag = edge["kafka_diagnostics"]
            for metric, key in ((diag, "invalid"), (diag["batch_records"], 1),
                                (diag["queue_us"]["counts"], 0), (diag["ack_us"]["counts"], 0)):
                metric[key] += 1
                with self.subTest(key=key), self.assertRaises(ValueError):
                    summarize(self.before, self.after, 103)
                metric[key] -= 1

    def test_malformed_latency_and_counter_resets(self):
        queue = self.after["kafka_diagnostics"]["queue_us"]
        for key, value in (("bounds_us", [100, 100]), ("bounds_us", [101, 5000]),
                           ("counts", [102, 101]), ("counts", [True, 201, 1]),
                           ("counts", [103, 99, 1]), ("sum_ns", -1),
                           ("sum_ns", 399_999_999), ("sum_ns", 405_000_000)):
            original = queue[key]
            queue[key] = value
            with self.subTest(key=key, value=value), self.assertRaises(ValueError):
                summarize(self.before, self.after, 103)
            queue[key] = original
        self.before["kafka_diagnostics"]["queue_us"]["sum_ns"] = 500_000_001
        with self.assertRaises(ValueError):
            summarize(self.before, self.after, 103)


if __name__ == "__main__":
    unittest.main()
