import base64
import copy
import json
import unittest

from scripts.lib import validate_receiver_faults as faults


def counts(**values):
    result = {k: 0 for k in faults.COUNTS + ('outstanding_bytes', 'preparation_count')}
    result.update(values)
    return result


class FaultEvidenceGuards(unittest.TestCase):
    def test_terminal_byte_and_preparation_leaks_cannot_hide_in_balanced_counts(self):
        baseline = counts(admission_candidates=1024, admitted=1024, outstanding=1024, outstanding_bytes=2048)
        state = {**baseline, 'admission_candidates': 1025, 'admission_rejected': 1}
        faults.assert_final_credits({'baseline': baseline, 'state': state})
        for key in ('outstanding_bytes', 'preparation_count'):
            leaked = {**state, key: state[key] + 1}
            # Both accounting identities and fixture counts still balance.
            faults.accounting(leaked)
            with self.assertRaises(AssertionError):
                faults.assert_final_credits({'baseline': baseline, 'state': leaked})

    def test_counts_reject_lost_outstanding_credit_and_double_settlement(self):
        for state in (counts(admission_candidates=1, admitted=1),
                      counts(admission_candidates=1, admitted=1, client_succeeded=2),
                      counts(admission_candidates=1, admission_rejected=True),
                      counts(admission_candidates=-1)):
            with self.assertRaises(AssertionError):
                faults.accounting(state)
        held = counts(admission_candidates=1, admitted=1, outstanding=1, outstanding_bytes=151)
        self.assertEqual(faults.accounting(held)['outstanding'], 1)

    def test_setup_deltas_do_not_hide_unsettled_work_or_setup_completion(self):
        baseline = counts(admission_candidates=1024, admitted=1024, outstanding=1024, outstanding_bytes=2048)
        state = {**baseline, 'admission_candidates': 1025, 'admission_rejected': 1}
        expected = {k: 1 if k in ('admission_candidates', 'admission_rejected') else 0 for k in faults.COUNTS}
        faults.assert_counts({'baseline': baseline, 'state': state}, expected)
        # Settling a setup blocker during the fixture invalidates its delta.
        state.update(client_succeeded=1, outstanding=1023)
        with self.assertRaises(AssertionError):
            faults.assert_counts({'baseline': baseline, 'state': state}, expected)

    def test_lossless_captured_record_count_topic_and_fields_are_required(self):
        expected = {'key': 'a\0b', 'value': {'id': 'a\0b', 'site': {'id': 'site'}, 'device': {'lmt': 0}}}
        record = {'topic': 'fresh', 'key_base64': base64.b64encode(expected['key'].encode()).decode(),
                  'value_base64': base64.b64encode(json.dumps(expected['value']).encode()).decode()}
        faults.require_record({'records': [record]}, expected, 'fresh')
        for wrong in ([{**record, 'topic': 'wrong'}], [record, record], [],
                      [{**record, 'value_base64': base64.b64encode(b'{"id":"a"}').decode()}]):
            with self.assertRaises(AssertionError):
                faults.require_record({'records': wrong}, expected, 'fresh')

    def test_milestones_need_real_monotonic_order(self):
        proof = {'events': [{'sequence': 1, 'name': 'receipt_committed'}, {'sequence': 2, 'name': 'delivery_held'}]}
        faults.require_event(proof, 'delivery_held')
        for wrong in ({'events': []}, {'events': [{'sequence': 1, 'name': 'delivery_held'}, {'sequence': 1, 'name': 'receipt_committed'}]}):
            with self.assertRaises(AssertionError):
                faults.require_event(wrong, 'delivery_held')

    def test_unsupported_acknowledgements_require_actual_matching_failed_startup(self):
        good = {'status': 'unsupported', 'service': 'go-receiver', 'image_id': 'sha256:exact', 'mode': 'confirm',
                'acks': '0', 'running': False, 'exit_code': 1, 'failure_boundary': 'startup', 'diagnostic': 'confirm requires acks1',
                'container_id': 'actual-container', 'runtime_log': 'confirm requires acks1',
                'inspection': {'Id': 'actual-container', 'Image': 'sha256:exact', 'State': {'Running': False, 'ExitCode': 1},
                               'Config': {'Env': ['BENCHMARK_DELIVERY_MODE=confirm', 'BENCHMARK_KAFKA_ACKS=0', 'BENCHMARK_CONFORMANCE=0']}}}
        faults.validate_ack_zero(good, 'go-receiver', 'sha256:exact')
        for key, value in [('running', True), ('exit_code', 0), ('image_id', 'sha256:old'), ('mode', 'enqueue'),
                           ('diagnostic', ''), ('status', 'pass'), ('acks', '1')]:
            with self.assertRaises(AssertionError):
                faults.validate_ack_zero({**good, key: value}, 'go-receiver', 'sha256:exact')
        for field in ('Image', 'Id'):
            bad = copy.deepcopy(good); bad['inspection'][field] = 'different'
            with self.assertRaises(AssertionError):
                faults.validate_ack_zero(bad, 'go-receiver', 'sha256:exact')


if __name__ == '__main__':
    unittest.main()
