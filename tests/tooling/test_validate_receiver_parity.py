"""Regression tests for parity evidence guards; receiver/Kafka I/O is mocked."""
import base64
import copy
from contextlib import redirect_stdout
import io
import json
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch


from scripts.lib import validate_receiver_parity as validator


def encoded(value):
    return base64.b64encode(value).decode("ascii")


class ProofFixture:
    """A healthy receiver transcript, with independently corruptible evidence."""
    def __init__(self, mode="confirm", initial_reader_error=None,
                 final_reader_error=None, corrupt_records=None,
                 wrong_chunked_response=False, service=None, duplicate_type_status=415):
        self.mode = mode
        self.service = service
        self.initial_reader_error = initial_reader_error
        self.final_reader_error = final_reader_error
        self.corrupt_records = corrupt_records
        self.wrong_chunked_response = wrong_chunked_response
        self.post_count = 0
        self.reader_counts = []
        self.records = []
        self.topic = "fresh-proof-topic"
        corpus = json.loads((validator.ROOT / "tests/conformance/corpus.json").read_text())
        fixtures = [case for case in corpus["cases"] if not case.get("scenario")]
        self.requests = {}
        for case in fixtures + validator.boundary_cases(mode):
            raw = case["request"]["body"]
            body = (base64.b64decode(raw["data"]) if raw["encoding"] == "base64"
                    else raw["data"].encode("utf-8"))
            headers = tuple((header["name"], header["value"])
                            for header in case["request"]["headers"])
            expectation = case["expectations"][mode]
            if case["id"] == "invalid_duplicate_content_type":
                expectation = dict(expectation, status=duplicate_type_status)
            self.requests[(headers, body)] = expectation

    def exchange(self, _base_url, method, path, headers=(), body=None, chunked=False):
        if method == "GET":
            assert path == "/benchmark/state"
            count = len(self.records)
            state = {
                "admission_candidates": count, "admitted": count,
                "admission_rejected": 0, "admission_undecided": 0,
                "client_succeeded": count, "client_failed": 0,
                "abandoned_unknown": 0, "outstanding": 0,
                "preparation_count": 0, "outstanding_bytes": 0,
            }
            return 200, json.dumps(state).encode()
        assert method == "POST" and path == "/bid-request"
        self.post_count += 1
        header_pairs = tuple((header["name"], header["value"]) for header in headers)
        expected = self.requests[(header_pairs, body)]
        if expected.get("record"):
            intent = expected["record"]
            self.records.append({
                "topic": self.topic, "partition": 0, "offset": str(len(self.records)),
                "key_base64": encoded(intent["key"].encode("utf-8")),
                "value_base64": encoded(json.dumps(intent["value"], ensure_ascii=False).encode("utf-8")),
            })
        code = expected["status"]
        if code == 200:
            response = (b'{"status":"wrong"}' if chunked and self.wrong_chunked_response
                        else b'{"status":"accepted"}')
        else:
            response = b"" if code == 204 else b'{"diagnostic":"rejected"}'
        return code, response

    def reader(self, command, **_options):
        count = int(command[command.index("--count") + 1])
        self.reader_counts.append(count)
        output = Path(command[command.index("--output") + 1])
        error = self.initial_reader_error if count == 0 else self.final_reader_error
        if error:
            return SimpleNamespace(returncode=1, stdout="", stderr=error)
        records = copy.deepcopy(self.records) if count else []
        if count and self.corrupt_records:
            self.corrupt_records(records)
        output.write_text(json.dumps({
            "topic": self.topic, "expected_records": count,
            "broker_offsets": [{"partition": 0, "offset": str(count)}],
            "records": records,
        }))
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    def run(self, bootstrap="localhost:9392"):
        with tempfile.TemporaryDirectory() as directory:
            args = SimpleNamespace(mode=self.mode, service=self.service, base_url="http://mock-receiver",
                                   topic=self.topic, bootstrap=bootstrap,
                                   output=Path(directory) / "parity.json")
            with patch.dict(os.environ, OUT_DIR=directory), \
                    patch.object(validator, "exchange", self.exchange), \
                    patch.object(validator.subprocess, "run", self.reader), \
                    redirect_stdout(io.StringIO()):
                code = validator.validate(args)
            return code, json.loads(args.output.read_text())


class ReceiverParityTests(unittest.TestCase):
    def test_receiver_origin_cannot_select_an_external_host_or_redirect_credentials(self):
        with patch.object(validator.http.client, "HTTPConnection") as connection:
            for origin in ("http://example.org:8070", "http://localhost:8070@other:80",
                           "http://127.0.0.1:8070/other", "http://localhost:65536", "https://localhost:8070"):
                with self.subTest(origin=origin), self.assertRaises(ValueError):
                    validator.exchange(origin, "GET", "/benchmark/state")
            connection.assert_not_called()

    def test_invalid_kafka_destinations_block_probes_and_reader(self):
        for topic, bootstrap in (("--help", "localhost:9392"), ("two topics", "localhost:9392"),
                                 ("bids", "localhost:9092,other:9092"), ("bids", "other:9092")):
            with self.subTest(topic=topic, bootstrap=bootstrap):
                proof = ProofFixture()
                proof.topic = topic
                code, report = proof.run(bootstrap)
                self.assertEqual(code, 1)
                self.assertNotIn("initial_state", report)
                self.assertEqual(proof.post_count, 0)
                self.assertEqual(proof.reader_counts, [])

    def assert_rejected(self, proof, error_fragment):
        code, report = proof.run()
        self.assertEqual(code, 1, report)
        self.assertFalse(report["passed"], report)
        self.assertEqual(report["status"], "fail")
        self.assertTrue(any(error_fragment in error for error in report["errors"]), report["errors"])
        return report

    def test_only_actix_wire_parser_rejects_duplicate_content_type_as_bad_request(self):
        for mode in ("http-only", "confirm", "enqueue"):
            with self.subTest(mode=mode):
                code, report = ProofFixture(mode, service="rust-receiver", duplicate_type_status=400).run()
                self.assertEqual(code, 0, report["errors"])
                statuses = {case["id"]: case["expected_status"] for case in report["cases"]}
                self.assertEqual(statuses["invalid_duplicate_content_type"], 400)
                self.assertEqual(statuses["invalid_duplicate_content_encoding"], 415)
                self.assert_rejected(ProofFixture(mode, service="rust-receiver"), "Expected 400, received 415")
                self.assert_rejected(ProofFixture(mode, service="go-receiver", duplicate_type_status=400),
                                     "Expected 415, received 400")

    def test_complete_healthy_proof_passes_all_modes_and_retains_binary_keys(self):
        for mode in ("http-only", "confirm", "enqueue"):
            with self.subTest(mode=mode):
                proof = ProofFixture(mode)
                code, report = proof.run()
                self.assertEqual(code, 0, report)
                self.assertTrue(report["passed"])
                self.assertEqual(report["errors"], [])
                self.assertTrue(all(case["outcome"] == "pass" for case in report["cases"]))
                self.assertTrue(any(case["id"].endswith("_chunked") for case in report["cases"]))
                if mode == "http-only":
                    self.assertEqual(proof.reader_counts, [])
                    self.assertEqual(report["accounting_delta"]["admitted"], 0)
                else:
                    self.assertEqual(proof.reader_counts, [0, len(proof.records)])
                    self.assertEqual(report["accounting_delta"]["client_succeeded"], len(proof.records))
                    self.assertEqual(len(report["broker_records"]), len(proof.records))
                    self.assertTrue(any(record["key"] == "a\0b\tc\nd" for record in report["broker_records"]))
                    self.assertEqual(len(report["fixture_record_sizes"]), len(proof.records))

    def test_chunked_accepted_status_with_wrong_success_body_fails(self):
        report = self.assert_rejected(ProofFixture("http-only", wrong_chunked_response=True), "valid_body_65536_bytes_chunked")
        chunked = next(case for case in report["cases"] if case["id"] == "valid_body_65536_bytes_chunked")
        self.assertEqual(chunked["status"], 200)
        self.assertEqual(chunked["outcome"], "fail")
        self.assertIn("Incorrect accepted response", chunked["error"])

    def test_stale_topic_is_rejected_before_any_fixture_request(self):
        proof = ProofFixture(initial_reader_error="Broker log-end record count differs: offset 7")
        report = self.assert_rejected(proof, "Fresh empty topic not established")
        self.assertEqual(proof.post_count, 0)
        self.assertEqual(proof.reader_counts, [0])
        self.assertEqual(report["cases"], [])

    def test_initial_reader_failure_cannot_be_treated_as_empty_topic(self):
        proof = ProofFixture(initial_reader_error="Kafka connection refused")
        self.assert_rejected(proof, "Kafka connection refused")
        self.assertEqual(proof.post_count, 0)
        self.assertEqual(proof.reader_counts, [0])

    def test_final_reader_failure_blocks_claim_after_healthy_http_and_accounting(self):
        proof = ProofFixture(final_reader_error="Timed out reading expected Kafka records")
        report = self.assert_rejected(proof, "Broker reader failed")
        self.assertGreater(proof.post_count, 0)
        self.assertEqual(report["accounting_delta"]["client_succeeded"], len(proof.records))
        self.assertTrue(all(case["outcome"] == "pass" for case in report["cases"]))

    def test_missing_or_extra_broker_record_fails_even_with_healthy_accounting(self):
        for name, corrupt in (("missing", lambda records: records.pop()),
                              ("extra", lambda records: records.append(copy.deepcopy(records[0])))):
            with self.subTest(name=name):
                proof = ProofFixture(corrupt_records=corrupt)
                report = self.assert_rejected(proof, "multiset differs")
                self.assertEqual(report["accounting_delta"]["admitted"], len(proof.records))

    def test_wrong_broker_key_topic_or_selected_value_fails(self):
        def wrong_value(records):
            value = json.loads(base64.b64decode(records[0]["value_base64"]))
            del value["site"]["id"]  # Lost selected field despite a successful SDK outcome.
            records[0]["value_base64"] = encoded(json.dumps(value).encode())

        corruptions = (
            ("key", lambda records: records[0].update(key_base64=encoded(b"different-key")), "multiset differs"),
            ("topic", lambda records: records[0].update(topic="wrong-topic"), "Kafka topic mismatch"),
            ("value", wrong_value, "multiset differs"),
        )
        for name, corrupt, error in corruptions:
            with self.subTest(name=name):
                self.assert_rejected(ProofFixture(corrupt_records=corrupt), error)


if __name__ == "__main__":
    unittest.main()
