import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


from scripts.lib import validate_receiver_drain as validator


def snapshot(pid=None, admitted=3, **changes):
    result = {
        "admission_candidates": admitted, "admitted": admitted, "admission_rejected": 0,
        "admission_undecided": 0, "client_succeeded": admitted, "client_failed": 0,
        "abandoned_unknown": 0, "outstanding": 0, "outstanding_bytes": 0,
        "preparation_count": 0, "drain_result": "settled", "teardown_confirmed": True,
        "accepting": False, "closing": True, "intake_closed": True,
    }
    if pid is not None:
        result["pid"] = pid
    result.update(changes)
    return result


def node(state, msg="Receiver drain finished", outer_pid=None):
    result = {"msg": msg, "benchmark_state": state}
    if outer_pid is not None:
        result["pid"] = outer_pid
    return json.dumps(result)


def java(state=None):
    state = snapshot() if state is None else state.copy()
    state.update({"reserved_records": 0, "reserved_bytes": 0, "producer_teardown_confirmed": True,
                  "drain_complete": True, "drain_timed_out": False})
    # A nonterminal before snapshot must never be counted as an extra worker.
    return "BENCHMARK_DRAIN " + json.dumps({"before": snapshot(admitted=999), "after": state})


def check(*lines, expected_workers=1):
    return validator.validate_lines(lines, expected_workers)


class ReceiverDrainTests(unittest.TestCase):
    def assert_failure(self, report, fragment):
        self.assertFalse(report["passed"], report)
        self.assertTrue(any(fragment in error for error in report["errors"]), report["errors"])

    def test_all_native_and_docker_prefixed_formats(self):
        samples = [
            java(),
            "INFO:app.pipeline:benchmark_drain_end " + json.dumps(snapshot(pid=7)),
            "benchmark_drain_end " + json.dumps(snapshot()),
            "2026/10/05 20:00:00 benchmark drain after: " + json.dumps(snapshot()),
            node(snapshot(pid=9, teardown_confirmed=True)),
        ]
        for line in samples:
            for prefix in ("", "receiver-1 | ", "\x1b[32mreceiver-1 | \x1b[0m2026-10-05T09:00:00Z "):
                with self.subTest(line=line[:45], prefix=prefix):
                    report = check(prefix + line)
                    self.assertTrue(report["passed"], report)
                    self.assertEqual(report["aggregate"]["admitted"], 3)

    def test_two_workers_use_last_snapshot_per_pid_and_aggregate_once(self):
        pending = snapshot(pid=11, admitted=2, client_succeeded=1, outstanding=1, outstanding_bytes=20)
        report = check(node(pending), node(snapshot(pid=22, admitted=4)),
                       node(snapshot(pid=11, admitted=2)), expected_workers=2)
        self.assertTrue(report["passed"], report)
        self.assertEqual(report["snapshots_seen"], 3)
        self.assertEqual(report["observed_workers"], 2)
        self.assertEqual(report["aggregate"]["admitted"], 6)
        self.assertEqual(report["workers"][0]["snapshots_seen"], 2)

    def test_duplicate_java_final_is_one_process_not_double_counted(self):
        report = check("spring-1 | INFO 12 --- : " + java(snapshot(admitted=5)),
                       "spring-1 | INFO 12 --- : " + java(snapshot(admitted=5)))
        self.assertTrue(report["passed"], report)
        self.assertEqual(report["observed_workers"], 1)
        self.assertEqual(report["snapshots_seen"], 2)
        self.assertEqual(report["aggregate"]["admitted"], 5)

    def test_missing_workers_and_pid_free_multiworker_evidence_fail(self):
        self.assert_failure(check(node(snapshot(pid=11)), expected_workers=2), "expected 2 workers")
        self.assert_failure(check(java(), expected_workers=2), "PID-free evidence")
        self.assert_failure(check("receiver started"), "no final receiver drain")

    def test_unconfirmed_or_timed_out_drain_fails_even_with_zero_backlog(self):
        for changes, fragment in (({"teardown_confirmed": False}, "teardown_confirmed"),
                                  ({"drain_result": "timed_out"}, "drain_result")):
            with self.subTest(changes=changes):
                self.assert_failure(check("benchmark_drain_end " + json.dumps(snapshot(**changes))), fragment)
        record = json.loads(java().split("BENCHMARK_DRAIN ", 1)[1])
        for field, bad in (("producer_teardown_confirmed", False), ("drain_complete", False), ("drain_timed_out", True)):
            with self.subTest(field=field):
                broken = json.loads(json.dumps(record))
                broken["after"][field] = bad
                self.assert_failure(check("BENCHMARK_DRAIN " + json.dumps(broken)), field)

    def test_node_settled_is_accepted_without_invented_teardown_field(self):
        state = snapshot(pid=9)
        del state["teardown_confirmed"]
        self.assertTrue(check(node(state))["passed"])
        state["teardown_confirmed"] = False
        self.assert_failure(check(node(state)), "teardown_confirmed")

    def test_settled_counts_do_not_pass_with_open_or_unreported_intake(self):
        formats = (
            (lambda state: java(state), "accepting", True),
            (lambda state: node(state), "accepting", True),
            (lambda state: "benchmark_drain_end " + json.dumps(state), "closing", False),
            (lambda state: "benchmark drain after: " + json.dumps(state), "intake_closed", False),
        )
        for render, flag, open_value in formats:
            for bad in (open_value, 0 if open_value is False else 1, None):
                with self.subTest(flag=flag, bad=bad):
                    self.assert_failure(check(render(snapshot(**{flag: bad}))), flag + " must be")
            state = snapshot()
            del state[flag]
            self.assert_failure(check(render(state)), flag + " must be")

    def test_failed_or_unknown_delivery_fails_even_if_drain_says_settled(self):
        for field in ("client_failed", "abandoned_unknown"):
            with self.subTest(field=field):
                state = snapshot(client_succeeded=2, **{field: 1})
                report = check("benchmark_drain_end " + json.dumps(state))
                self.assert_failure(report, field + " must be zero")
                self.assertEqual(report["aggregate"][field], 1)

    def test_nonzero_outstanding_preparation_undecided_and_reservations_fail(self):
        for field in validator.ZERO_FIELDS:
            with self.subTest(field=field):
                record = json.loads(java().split("BENCHMARK_DRAIN ", 1)[1])
                record["after"][field] = 1
                self.assert_failure(check("BENCHMARK_DRAIN " + json.dumps(record)), field + " must be zero")

    def test_identity_and_count_types_fail_closed(self):
        for changes, fragment in (({"admission_candidates": 4}, "admission identity"),
                                  ({"client_succeeded": 2}, "terminal identity"),
                                  ({"outstanding": True}, "nonnegative integer"),
                                  ({"client_succeeded": 3.0}, "nonnegative integer"),
                                  ({"admission_rejected": -1}, "nonnegative integer")):
            with self.subTest(changes=changes):
                report = check("benchmark_drain_end " + json.dumps(snapshot(**changes)))
                self.assert_failure(report, fragment)
        state = snapshot()
        del state["outstanding_bytes"]
        self.assert_failure(check("benchmark_drain_end " + json.dumps(state)), "missing required count outstanding_bytes")

    def test_malformed_terminal_evidence_cannot_hide_behind_valid_snapshot(self):
        bad_lines = ["BENCHMARK_DRAIN {", "BENCHMARK_DRAIN {}", "benchmark_drain_end []",
                     "benchmark_drain_end {\"admitted\":0,\"admitted\":1}",
                     "benchmark_drain_end {\"admitted\":NaN}",
                     json.dumps({"msg": "Receiver drain finished", "benchmark_state": []})]
        for line in bad_lines:
            with self.subTest(line=line):
                report = check(line, java())
                self.assert_failure(report, "malformed terminal lifecycle")

    def test_node_failure_and_watchdog_override_a_previous_healthy_snapshot(self):
        state = snapshot(pid=11)
        for message in ("Receiver shutdown failed", "Receiver shutdown exceeded grace; outstanding work is unconfirmed"):
            with self.subTest(message=message):
                report = check(node(state), "node-1 | " + node(state, message))
                self.assert_failure(report, "lifecycle event")
                self.assertEqual(report["observed_workers"], 1)

    def test_invalid_or_conflicting_pid_fails(self):
        self.assert_failure(check(node(snapshot(pid="9"))), "PID must be")
        self.assert_failure(check(node(snapshot(pid=9), outer_pid=10)), "PID differs")

    def test_cli_accepts_caller_selected_relative_run_directory(self):
        with tempfile.TemporaryDirectory() as temp:
            run = Path(temp) / "run"
            work = Path(temp) / "work"
            run.mkdir()
            work.mkdir()
            (run / "receiver.log").write_text(java())
            result = subprocess.run([sys.executable, validator.__file__, "../run/receiver.log",
                                     "--output", "../run/drain.json"], cwd=work, capture_output=True,
                                    text=True, env=dict(os.environ, OUT_DIR="../run"))
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertTrue(json.loads((run / "drain.json").read_text())["passed"])

    def test_cli_rejects_files_outside_the_run_before_reading_or_writing(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "run"
            root.mkdir()
            log = root / "receiver.log"
            log.write_text(java())
            outside = Path(temp) / "other.json"
            outside.write_text("preserve")
            (root / "alias.json").symlink_to(outside)
            (root / "nested").symlink_to(temp, target_is_directory=True)
            env = dict(os.environ, OUT_DIR=str(root))
            for path in (outside, root / ".." / outside.name, root / "alias.json", root / "nested" / outside.name):
                for source, target in ((log, path), (path, root / "drain.json")):
                    with self.subTest(source=source, target=target):
                        run = subprocess.run([sys.executable, validator.__file__, str(source), "--output", str(target)],
                                             capture_output=True, text=True, env=env)
                        self.assertEqual(run.returncode, 2, run.stderr)
                        self.assertFalse((root / "drain.json").exists())
                        self.assertEqual(outside.read_text(), "preserve")

    def test_cli_exports_json_on_pass_fail_and_missing_log(self):
        with tempfile.TemporaryDirectory() as temp:
            log = Path(temp) / "receiver.log"
            output = Path(temp) / "drain.json"
            env = dict(os.environ, OUT_DIR=temp)
            for line, expected_exit in ((java(), 0), ("BENCHMARK_DRAIN {", 1)):
                with self.subTest(expected_exit=expected_exit):
                    log.write_text(line + "\n")
                    run = subprocess.run([sys.executable, validator.__file__, str(log), "--expected-workers", "1", "--output", str(output)], capture_output=True, text=True, env=env)
                    self.assertEqual(run.returncode, expected_exit, run.stderr)
                    report = json.loads(output.read_text())
                    self.assertEqual(report, json.loads(run.stdout))
                    self.assertEqual(report["passed"], expected_exit == 0)
            run = subprocess.run([sys.executable, validator.__file__, str(Path(temp) / "missing"), "--output", str(output)], capture_output=True, text=True, env=env)
            self.assertEqual(run.returncode, 1)
            self.assert_failure(json.loads(output.read_text()), "cannot read lifecycle log")


if __name__ == "__main__":
    unittest.main()
