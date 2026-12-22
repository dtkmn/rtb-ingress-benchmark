"""Local comparison scheduling and evidence checks without a running cluster."""
from contextlib import redirect_stdout
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from scripts import go_kafka_diagnostic as diagnostic, sustained

if __package__:
    from .test_go_kafka_metrics import snapshot
    from .test_sustained_metrics import summary
else:
    from test_go_kafka_metrics import snapshot
    from test_sustained_metrics import summary


def write_diagnostic_trial(env):
    directory = Path(env['OUT_DIR'])
    calibration = directory / 'calibration'
    calibration.mkdir()
    sustained.save(calibration / 'calibration-run-01-summary.json', summary(12500, 1))
    (calibration / 'calibration-run-01-summary.count').write_text('750000')
    baseline = env['BENCHMARK_KAFKA_LINGER_MS'] == '0'
    controls = dict(batch_timeout_ns=1 if baseline else 1_000_000, batch_max_records=100,
                    batch_bytes=131072, acks=1, max_attempts=1)
    runtime = dict(telemetry={'kafka_diagnostics': True}, runtime={'http_parallelism': {'effective': 1}},
                   producer=dict(instances=1, controls={k: dict(effective=v) for k, v in controls.items()}))
    sustained.save(directory / 'go-receiver-runtime.json', [runtime])
    measured = summary(10000)
    if baseline:
        measured['metrics']['http_req_duration{minute:2_10000}']['p(99)'] = 5.001
        # Same scheduled starts but the last requests take longer to finish.
        measured['metrics']['http_reqs']['rate'] = 9000
    sustained.save(directory / 'go-receiver-run-01-summary.json', measured)
    for index, records in enumerate((60000, 1860000)):
        batches = records // 10
        state = snapshot([], ([records, 0, 0], records * 50_000), ([batches, 0, 0], batches * 80_000))
        state.update(client_succeeded=records, admission_candidates=records, admitted=records,
                     http_statuses={'200': records})
        state['kafka_diagnostics']['batch_records'][10] = batches
        sustained.save(directory / f'go-receiver-run-0{index}-settled.json', [state])


class GoDiagnosticTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.launched = []

    def fixture(self, env, log, minutes):
        self.launched.append(env)
        self.assertEqual(minutes, 3)
        write_diagnostic_trial(env)
        return 0

    def exercise(self, launch):
        with patch.dict(os.environ, {}, clear=True), patch.object(sustained, 'inputs', return_value={}), \
                patch.object(sustained, 'execute', launch), redirect_stdout(io.StringIO()), \
                patch.object(sustained, 'resources', return_value=dict(
                    kafka_cpu_avg_cores=.5, kafka_mem_max_bytes=400 * 2**20, kafka_throttled_seconds=0)):
            code = diagnostic.run(sustained.environment(), self.root)
        return code, json.loads((self.root / 'comparison.json').read_text())

    def test_paired_results_keep_every_minute_and_exclude_warmups(self):
        code, result = self.exercise(self.fixture)
        self.assertEqual(code, 1)  # Both baseline trials missed one minute.
        self.assertEqual([r['status'] for r in result['trials']], ['FAIL', 'PASS', 'PASS', 'FAIL'])
        self.assertEqual([r['linger_ms'] for r in result['trials']], [0, 1, 1, 0])
        self.assertTrue(result['comparison']['one_ms_passed_both_trials'])
        for change in result['comparison']['one_ms_minus_baseline']:
            self.assertAlmostEqual(change['worst_minute_p99_ms'], -0.001)
            self.assertEqual(change['http_200_per_second'], 1000)
        self.assertEqual(len({e['COMPOSE_PROJECT_NAME'] for e in self.launched}), 4)
        for env, trial in zip(self.launched, result['trials']):
            self.assertEqual(env['BENCHMARK_WORKLOAD'], 'go-kafka-trial')
            self.assertEqual((env['PREALLOCATED_VUS'], env['MAX_VUS']), ('400', '400'))
            self.assertEqual(trial['producer']['ack_us']['count'], 180000)
            self.assertEqual(trial['producer']['queue_us']['count'], 1800000)
            self.assertEqual(trial['http_200_per_second'], 10000 if trial['linger_ms'] else 9000)

    def test_missing_or_wrong_evidence_stops_comparison(self):
        def launch(env, log, minutes):
            self.fixture(env, log, minutes)
            directory = Path(env['OUT_DIR'])
            if len(self.launched) == 2:
                # Replaying the baseline under the 1 ms label is invalid.
                (directory / 'go-receiver-runtime.json').write_bytes(
                    (self.root / '01-linger-0ms/go-receiver-runtime.json').read_bytes())
            return 0

        code, report = self.exercise(launch)
        self.assertEqual(code, 1)
        self.assertEqual(report['comparison'], {'status': 'HOLD'})
        self.assertEqual(len(report['trials']), 2)
        self.assertIn('Unexpected Go producer', report['trials'][1]['reasons'][0])

    def test_failed_calibration_and_partial_data_dont_advance(self):
        def failed(env, log, minutes):
            self.fixture(env, log, minutes)
            (Path(env['OUT_DIR']) / 'calibration/calibration-run-01-summary.count').write_text('749999')
            return 1

        code, report = self.exercise(failed)
        self.assertEqual(code, 1)
        self.assertEqual(report['comparison'], {'status': 'HOLD'})
        row, = report['trials']
        self.assertTrue(any('calibration' in reason for reason in row['reasons']))


if __name__ == '__main__':
    unittest.main()
