"""Required coverage and pre-timing workflow rejection; no real Docker or k6."""
import base64
import copy
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import test_validate_receiver_runtime as runtime_fixture
from scripts.lib import conformance_auth as auth
from scripts.lib import run_conformance_gate as gate
from scripts.lib import validate_receiver_faults as faults
from scripts.lib import validate_receiver_parity as parity


def state(**changes):
    result = {key: 0 for key in faults.COUNTS + ('outstanding_bytes', 'preparation_count')}
    result.update(changes)
    return result


def authorization(enabled):
    baseline = state()
    checks = []
    for identity, method, token_case in auth.cases(enabled):
        count = {'missing': 0, 'wrong': 1, 'duplicate': 2, 'configured': 1}[token_case]
        checks.append({'id': identity, 'method': method, 'path': '/benchmark/conformance',
                       'token_case': token_case, 'token_header_count': count,
                       'token_header_names': ['X-Conformance-Token'] * count,
                       'content_type': 'application/json' if method == 'POST' else None,
                       'request_body_base64': 'ew==' if method == 'POST' else None, 'status': 404,
                       'before_state': copy.deepcopy(baseline), 'after_state': copy.deepcopy(baseline)})
    return {'schema_version': 1, 'enabled': enabled, 'passed': True, 'status': 'pass', 'errors': [],
            'initial_state': baseline, 'final_state': copy.deepcopy(baseline), 'checks': checks}


def encoded_record(record, topic):
    if record is None:
        return []
    return [{'topic': topic, 'key_base64': base64.b64encode(record['key'].encode()).decode(),
             'value_base64': base64.b64encode(parity.canonical(record['value']).encode()).decode()}]


def fault_case(fixture, mode, topic, service, image_id):
    """Synthetic retained observations, checked by the actual replay validators."""
    fault = fixture['scenario']['fault']
    expected = fixture['expectations'][mode]
    result = {'id': fixture['id'], 'fault': fault, 'mode': mode, 'topic': topic, 'outcome': 'pass',
              'http': {'status': expected['status'], 'body': '{"status":"accepted"}'}}
    if fault == 'confirm_ack_zero' and mode == 'confirm':
        diagnostic = 'confirm requires acknowledged Kafka acks1/all'
        container_id = 'd' * 64
        result.update(outcome='unsupported', expected_unsupported=True, startup_evidence={
            'status': 'unsupported', 'service': service, 'image_id': image_id, 'mode': mode,
            'acks': '0', 'running': False, 'exit_code': 1, 'failure_boundary': 'startup',
            'diagnostic': diagnostic, 'runtime_log': 'receiver startup: ' + diagnostic,
            'container_id': container_id, 'inspection': {'Id': container_id, 'Image': image_id,
                'State': {'Running': False, 'ExitCode': 1}, 'Config': {'Env': [
                    'BENCHMARK_DELIVERY_MODE=confirm', 'BENCHMARK_KAFKA_ACKS=0', 'BENCHMARK_CONFORMANCE=0']}}})
        return result
    baseline = state()
    if fault == 'preparation_limit':
        baseline['preparation_count'] = 128
    if mode != 'http-only':
        records = {'backlog_record_limit': 1024, 'backlog_byte_limit': 256, 'final_slot_race': 1023}.get(fault, 0)
        baseline.update(admission_candidates=records, admitted=records, outstanding=records,
                        outstanding_bytes=16777215 if fault == 'backlog_byte_limit' else records * 100)

    def observation(delta=None, *, names=(), record=None, **changes):
        now = copy.deepcopy(baseline)
        for key, value in (delta or {}).items():
            now[key] += value
        observed = {'enabled': True, 'case_id': fixture['id'], 'fault': fault, 'state': now,
                    'baseline': copy.deepcopy(baseline), 'held_admission': 0, 'held_delivery': 0,
                    'events': [{'sequence': i + 1, 'name': name} for i, name in enumerate(names)],
                    'records': encoded_record(record, topic)}
        observed.update(changes)
        return observed

    result['configured'] = observation()
    result['final'] = observation(expected['accounting'], record=expected.get('record'))
    if mode == 'http-only':
        return result
    if fault == 'final_slot_race':
        result['held'] = observation({'admission_candidates': 2, 'admission_undecided': 2, 'preparation_count': 2},
                                     names=('admission_held', 'admission_held'), held_admission=2)
        result['race_pending_observed'] = True
        winner, loser = 'f5-race-a', 'f5-race-b'
        value = json.loads(fixture['request']['body']['data'])
        value.update(id=winner); value['device']['lmt'] = value['device'].get('lmt', 0)
        record = {'key': winner, 'value': value}
        result['raced'] = observation({'admission_candidates': 2, 'admitted': 1, 'admission_rejected': 1,
                                      'outstanding': 1, 'outstanding_bytes': 100},
                                     names=('receipt_committed', 'admission_rejected'), record=record)
        result['final'] = observation({'admission_candidates': 2, 'admitted': 1, 'admission_rejected': 1,
                                      'client_succeeded': 1}, record=record)
        result['responses'] = [{'status': 200, 'key': winner}, {'status': 503, 'key': loser}]
        result['losing_attempt'] = copy.deepcopy(result['responses'][1])
        result['losing_attempt_accounting'] = copy.deepcopy(expected['accounting'])
        return result
    if fault in ('held_admission_then_success', 'held_admission_then_rejection', 'admission_deadline_then_late_receipt'):
        result['held_admission'] = observation({'admission_candidates': 1, 'admission_undecided': 1, 'preparation_count': 1},
                                               names=('admission_held',), held_admission=1)
        result['admission_pending_observed'] = True
    if fault == 'admission_deadline_then_late_receipt':
        result['admission_deadline'] = observation({**expected['accounting'], 'preparation_count': 1},
                                                   names=('deadline_observed',), deadline_elapsed=True)
        result['final'] = observation(expected['accounting'], names=('late_receipt_fenced',))
    delivery = ('held_admission_then_success', 'held_delivery_then_success', 'delivery_failure_after_receipt',
                'response_deadline_then_late_success', 'drain_deadline_unsettled',
                'duplicate_completion_callback', 'source_mutation_after_receipt')
    if fault in delivery:
        result['held_delivery'] = observation({**expected['intermediate_accounting'], 'outstanding_bytes': 100},
                                              names=('receipt_committed', 'delivery_held'),
                                              record=expected.get('record'), held_delivery=1, caller_released=True)
        result['delivery_response_boundary'] = 'pending' if mode == 'confirm' else 'accepted'
    if fault == 'held_delivery_then_success':
        result['caller_ownership_boundary'] = {'preparation_returned': True, 'owned_original_captured_while_client_held': True}
    if fault == 'source_mutation_after_receipt':
        result['mutation'] = {'performed': True, 'evidence': 'Synthetic actual caller-storage before/after observation',
                              'before_value_base64': base64.b64encode(b'original caller bytes').decode(),
                              'after_value_base64': base64.b64encode(b'changed caller bytes').decode()}
        result['mutated'] = copy.deepcopy(result['held_delivery'])
        result['mutated']['events'].append({'sequence': 3, 'name': 'source_mutated'})
    if fault == 'response_deadline_then_late_success':
        result['deadline'] = copy.deepcopy(result['held_delivery'])
        result['deadline']['deadline_elapsed'] = True
    if fault == 'duplicate_completion_callback':
        result['before_duplicate'] = copy.deepcopy(result['final'])
        result['final']['events'].append({'sequence': 1, 'name': 'duplicate_completion'})
    if fault == 'drain_deadline_unsettled':
        result['final']['state'].update(teardown_confirmed=True, intake_closed=True, drain_complete=False, drain_result='incomplete')
        result['final']['events'] = [{'sequence': 1, 'name': 'drain_started'}, {'sequence': 2, 'name': 'teardown_confirmed'}]
        result['drain'] = {'before': copy.deepcopy(result['held_delivery']['state']),
                           'after': copy.deepcopy(result['final']['state'])}
    return result


def complete():
    service, source, image_id = 'go-receiver', 'sha256-source', 'sha256:' + 'a' * 64
    images = {service: {'Id': image_id, 'Config': {'Labels': {gate.SOURCE_LABEL: source}}}}
    sources = {service: source}
    envelope = {service: {'cpus': 2, 'memory_bytes': 805306368, 'native_command': None}}
    report = {'schema_version': 1, 'status': 'pass', 'passed': True, 'gate_fingerprint': 'gate', 'envelope': envelope,
              'cleanup': {'passed': True}, 'images': {service: {'id': image_id, 'source_sha256': source}}, 'profiles': []}
    corpus = json.loads((gate.ROOT / 'tests/conformance/corpus.json').read_text())['cases']
    for mode in gate.MODES:
        fixtures = [c for c in corpus if c['category'] != 'fault'] + parity.boundary_cases(mode)
        healthy = [{'id': c['id'], 'outcome': 'pass', 'status': c['expectations'][mode]['status'],
                    'expected_status': c['expectations'][mode]['status']} for c in fixtures]
        healthy += [{'id': key, 'outcome': 'pass', 'status': status, 'expected_status': status}
                    for key, status in [('valid_body_65536_bytes_chunked', 200), ('invalid_body_65537_bytes_chunked', 413)]]
        for case in healthy:
            raw = b'{"status":"accepted"}' if case['status'] == 200 else b'' if case['status'] == 204 else b'rejected'
            case['response_body_base64'] = base64.b64encode(raw).decode()
        records = [c['expectations'][mode]['record'] for c in fixtures if c['expectations'][mode].get('record')]
        records += [c['expectations'][mode]['record'] for c in fixtures if c['id'] == 'valid_body_65536_bytes' and c['expectations'][mode].get('record')]
        for controlled, kind in ((False, 'healthy'), (True, 'faults')):
            topic = 'synthetic-' + mode + '-' + kind
            snapshots, inspected = (runtime_fixture.fault_proof if controlled else runtime_fixture.proof)(service, mode)
            info = inspected[0]; info.update(Image=image_id, Id=f'{gate.MODES.index(mode) * 2 + int(controlled) + 1:064x}')
            info['Config']['Env'].append('BENCHMARK_KAFKA_TOPIC=' + topic)
            snapshots[0]['runtime'].update(kind='go', version='synthetic-go-runtime')
            snapshots[0]['runtime']['heap'] = {'max_bytes': None, 'gc': 'Go GC', 'evidence': 'Synthetic running runtime API observation'}
            ordered_faults = sorted((c for c in corpus if c['category'] == 'fault'),
                                    key=lambda c: c['scenario']['fault'] == 'drain_deadline_unsettled')
            cases = [fault_case(c, mode, topic, service, image_id) for c in ordered_faults] if controlled else copy.deepcopy(healthy)
            terminal = state(pid=100, intake_closed=True, teardown_confirmed=True, drain_result='settled')
            if controlled:
                terminal.update(copy.deepcopy(cases[-1]['final']['state']))
            elif not controlled:
                count = len(records)
                terminal.update(admission_candidates=count, admitted=count, client_succeeded=count)
            ended = copy.deepcopy(info); ended['State'] = {'Running': False, 'ExitCode': 0}
            item = {'service': service, 'mode': mode, 'kind': kind, 'status': 'pass', 'image_id': image_id,
                    'topic': topic, 'container_id': info['Id'], 'cases': cases, 'runtime_inspection': info,
                    'runtime_snapshots': snapshots, 'authorization': authorization(controlled),
                    'terminal_inspection': ended, 'terminal_log': 'benchmark drain after: ' + json.dumps(terminal)}
            if controlled:
                item['broker_zero'] = {'topic': topic, 'expected_records': 0, 'records': [],
                                       'broker_offsets': [{'partition': 0, 'offset': '0', 'high': '0', 'low': '0'}]}
            else:
                item.update(runtime_passed=True, drain_passed=True, observed_receiver_records=len(records))
                completed = state(admission_candidates=len(records), admitted=len(records), client_succeeded=len(records))
                item['parity_evidence'] = {'service': service, 'mode': mode, 'topic': None if mode == 'http-only' else topic, 'passed': True, 'cases': item['cases'],
                                           'initial_state': state(), 'final_state': completed,
                                           'initial_broker_offsets': [{'partition': 0, 'offset': '0', 'high': '0', 'low': '0'}],
                                           'broker_offsets': [{'partition': 0, 'offset': str(len(records)), 'high': str(len(records)), 'low': '0'}],
                                           'broker_records': [{'topic': topic, 'key': r['key'], 'value': r['value']} for r in records]}
            report['profiles'].append(item)
    return report, [service], images, sources, 'gate', envelope


@patch.dict(os.environ, BENCHMARK_DELIVERY_MODE='confirm', BENCHMARK_KAFKA_ACKS='1')
class GateGuards(unittest.TestCase):
    def test_compose_accepts_only_distinct_receiver_names(self):
        with patch.object(gate, 'json_command') as command:
            for services in ([], ['--help'], ['go-receiver', 'go-receiver'], ['go-receiver', 'kafka']):
                with self.subTest(services=services), self.assertRaises(ValueError):
                    gate.receiver_config(services)
            command.assert_not_called()
            gate.receiver_config(['go-receiver'])
            command.assert_called_once_with(['docker', 'compose', 'config', '--format', 'json', 'kafka', 'go-receiver'])

    def test_complete_retained_observations_replay_without_validator_mocks(self):
        values = complete()
        self.assertEqual(gate.verify_summary(*values), [])
        self.assertEqual(len(values[0]['profiles']), 6)
        self.assertEqual([len(p['cases']) for p in values[0]['profiles']], [64, 18] * 3)

    def test_enqueue_ack_selection_only_applies_to_enqueue_profiles(self):
        runner = gate.Gate.__new__(gate.Gate)
        runner.base = {'services': {'go-receiver': {'environment': {}}}}
        runner.out, runner.project, runner.token = Path('.'), 'test', 'fixture-token'

        def acks(mode, **options):
            _, _, config, _ = runner.profile_config('go-receiver', mode, **options)
            return config['services']['go-receiver']['environment']['BENCHMARK_KAFKA_ACKS']

        for mode, setting, expected in (('', '', '1'), ('http-only', '0', '1'), ('confirm', 'all', '1'),
                                        ('enqueue', '', '1'), ('enqueue', '1', '1'), ('enqueue', '0', '0'),
                                        ('enqueue', 'all', 'all'), ('enqueue', 'none', '0'), ('enqueue', '-1', 'all')):
            with self.subTest(mode=mode, setting=setting), patch.object(Path, 'write_text'), \
                    patch.dict(os.environ, BENCHMARK_DELIVERY_MODE=mode, BENCHMARK_KAFKA_ACKS=setting):
                self.assertEqual(acks('enqueue'), expected)
                self.assertEqual(acks('enqueue', faults=True), expected)
                self.assertEqual(acks('http-only'), '0')
                self.assertEqual(acks('confirm'), '1')
                self.assertEqual(acks('confirm', ack_zero=True), '0')

    def test_cached_enqueue_requires_matching_explicit_acks_in_both_profiles(self):
        values = complete()
        enqueue = [p for p in values[0]['profiles'] if p['mode'] == 'enqueue']
        for item in enqueue:
            env = item['runtime_inspection']['Config']['Env']
            env.remove('BENCHMARK_KAFKA_ACKS=1')
            self.assertTrue(gate.verify_summary(*values), 'Missing container acks defaulted to 1')
            env.extend(['BENCHMARK_KAFKA_ACKS=0', 'BENCHMARK_KAFKA_ACKS=1'])
            self.assertTrue(gate.verify_summary(*values), 'Conflicting container acks ignored')
            env.remove('BENCHMARK_KAFKA_ACKS=0')
        with patch.dict(os.environ, BENCHMARK_DELIVERY_MODE='enqueue', BENCHMARK_KAFKA_ACKS='0'):
            self.assertTrue(gate.verify_summary(*values), 'Leader-ack evidence reused for acks=0')
            for item in enqueue:
                env = item['runtime_inspection']['Config']['Env']
                env[env.index('BENCHMARK_KAFKA_ACKS=1')] = 'BENCHMARK_KAFKA_ACKS=0'
            self.assertTrue(gate.verify_summary(*values), 'SDK controls still show leader acknowledgements')
            enqueue[0]['runtime_snapshots'][0]['producer']['controls']['acks'].update(requested=0, applied=0, effective=0)
            self.assertEqual(gate.verify_summary(*values), [])
        self.assertTrue(gate.verify_summary(*values), 'Legacy evidence reused for the default gate')

    def test_cached_go_profile_cannot_claim_actix_header_rejection(self):
        values = complete()
        profile = values[0]['profiles'][0]
        case = next(c for c in profile['cases'] if c['id'] == 'invalid_duplicate_content_type')
        case.update(status=400, expected_status=400)
        self.assertTrue(any('raw case status' in error for error in gate.verify_summary(*values)))
        case.update(status=415, expected_status=415)
        profile['parity_evidence']['service'] = 'rust-receiver'
        self.assertTrue(any('profile identity' in error for error in gate.verify_summary(*values)))

    def test_only_contract_defined_unsupported_variant_is_allowed(self):
        self.assertEqual(gate.verify_summary(*complete()), [])
        values = complete(); values[0]['profiles'][1]['cases'][0]['outcome'] = 'unsupported'
        self.assertTrue(gate.verify_summary(*values))
        values = complete(); values[0]['profiles'][3]['cases'][-5]['outcome'] = 'fail'
        self.assertTrue(gate.verify_summary(*values))

    def test_missing_or_duplicate_profile_and_case_block(self):
        for fault in ('missing_profile', 'duplicate_profile', 'missing_case', 'duplicate_case', 'invented_case'):
            values = complete(); report = values[0]
            if fault == 'missing_profile': report['profiles'].pop()
            if fault == 'duplicate_profile': report['profiles'].append(copy.deepcopy(report['profiles'][0]))
            if fault == 'missing_case': report['profiles'][0]['cases'].pop()
            if fault == 'duplicate_case': report['profiles'][0]['cases'][0] = report['profiles'][0]['cases'][1]
            if fault == 'invented_case': report['profiles'][0]['cases'][0]['id'] = 'fictional'
            self.assertTrue(gate.verify_summary(*values), fault)

    def test_stale_image_source_gate_budget_or_cleanup_block(self):
        for fault in ('image', 'source', 'label', 'gate', 'budget', 'cleanup'):
            values = complete(); report, _, images, sources, _, _ = values
            if fault == 'image': images['go-receiver']['Id'] = 'sha256:new'
            if fault == 'source': sources['go-receiver'] = 'new-source'
            if fault == 'label': images['go-receiver']['Config']['Labels'] = {}
            if fault == 'gate': report['gate_fingerprint'] = 'old-gate'
            if fault == 'budget': report['envelope'] = {}
            if fault == 'cleanup': report['cleanup']['passed'] = False
            self.assertTrue(gate.verify_summary(*values), fault)

    def test_false_success_status_or_accounting_broker_runtime_drain_block(self):
        for fault in ('http', 'fault_http', 'accounting', 'records', 'runtime', 'drain', 'unsupported_startup'):
            values = complete(); report = values[0]
            if fault == 'http': report['profiles'][0]['cases'][0]['status'] = 500
            if fault == 'fault_http': report['profiles'][1]['cases'][0]['http']['status'] = 500
            if fault == 'accounting': report['profiles'][1]['cases'][0]['final']['state']['admitted'] = 1
            if fault == 'records': report['profiles'][2]['observed_receiver_records'] = 16
            if fault == 'runtime': report['profiles'][0]['runtime_passed'] = False
            if fault == 'drain': report['profiles'][0]['drain_passed'] = False
            if fault == 'unsupported_startup':
                next(c for c in report['profiles'][3]['cases'] if c['id']=='fault_confirm_ack_zero')['startup_evidence']['exit_code'] = 0
            self.assertTrue(gate.verify_summary(*values), fault)

    def test_cached_fault_proof_cannot_omit_required_intermediate_observations(self):
        missing = [('held_admission_then_success', 'held_admission'),
                   ('held_delivery_then_success', 'held_delivery'),
                   ('held_delivery_then_success', 'caller_ownership_boundary'),
                   ('admission_deadline_then_late_receipt', 'admission_deadline'),
                   ('response_deadline_then_late_success', 'deadline'),
                   ('source_mutation_after_receipt', 'mutated'),
                   ('source_mutation_after_receipt', 'mutation'),
                   ('duplicate_completion_callback', 'before_duplicate'),
                   ('drain_deadline_unsettled', 'drain'),
                   ('final_slot_race', 'raced')]
        for fault, field in missing:
            values = complete()
            case = next(c for c in values[0]['profiles'][3]['cases'] if c['fault'] == fault)
            del case[field]
            with self.subTest(fault=fault, field=field):
                self.assertTrue(gate.verify_summary(*values), 'Truncated fault proof was accepted')

    def test_cached_fault_proof_replays_deadline_ownership_and_terminal_boundaries(self):
        for tamper in ('deadline_not_elapsed', 'late_preparation_freed', 'held_bytes_freed',
                       'caller_not_returned', 'mutation_unchanged', 'duplicate_double_settlement',
                       'teardown_unconfirmed', 'race_not_pending', 'captured_record_missing'):
            values = complete()
            cases = {c['fault']: c for c in values[0]['profiles'][3]['cases']}
            if tamper == 'deadline_not_elapsed':
                cases['response_deadline_then_late_success']['deadline']['deadline_elapsed'] = False
            if tamper == 'late_preparation_freed':
                cases['admission_deadline_then_late_receipt']['admission_deadline']['state']['preparation_count'] = 0
            if tamper == 'held_bytes_freed':
                cases['held_delivery_then_success']['held_delivery']['state']['outstanding_bytes'] = 0
            if tamper == 'caller_not_returned':
                cases['held_delivery_then_success']['caller_ownership_boundary']['preparation_returned'] = False
            if tamper == 'mutation_unchanged':
                mutation = cases['source_mutation_after_receipt']['mutation']
                mutation['after_value_base64'] = mutation['before_value_base64']
            if tamper == 'duplicate_double_settlement':
                cases['duplicate_completion_callback']['before_duplicate']['state'].update(
                    admission_candidates=2, admitted=2, client_succeeded=2)
            if tamper == 'teardown_unconfirmed':
                cases['drain_deadline_unsettled']['drain']['after']['teardown_confirmed'] = False
            if tamper == 'race_not_pending':
                cases['final_slot_race']['race_pending_observed'] = False
            if tamper == 'captured_record_missing':
                cases['source_mutation_after_receipt']['final']['records'] = []
            with self.subTest(tamper=tamper):
                self.assertTrue(gate.verify_summary(*values), 'Changed boundary was accepted')

    def test_cached_profile_requires_actual_runtime_authorization_and_terminal_evidence(self):
        for tamper in ('runtime_missing', 'image_changed', 'mode_changed', 'topic_changed', 'optional_work_on', 'sdk_constructed_in_faults',
                       'reduced_reference_deadline', 'authorization_missing', 'authorization_http_200',
                       'authorization_changed_state', 'terminal_missing', 'terminal_still_running',
                       'terminal_open_intake', 'terminal_reserved_credit'):
            values = complete()
            item = values[0]['profiles'][3]
            if tamper == 'runtime_missing': item.pop('runtime_snapshots')
            if tamper == 'image_changed': item['runtime_inspection']['Image'] = 'sha256:' + 'd' * 64
            if tamper == 'mode_changed':
                item['runtime_inspection']['Config']['Env'].append('BENCHMARK_DELIVERY_MODE=enqueue')
                item['runtime_snapshots'][0]['delivery_mode'] = 'enqueue'
            if tamper == 'topic_changed': item['runtime_inspection']['Config']['Env'].append('BENCHMARK_KAFKA_TOPIC=other-topic')
            if tamper == 'optional_work_on': item['runtime_snapshots'][0]['telemetry']['tracing'] = True
            if tamper == 'sdk_constructed_in_faults': item['runtime_snapshots'][0]['producer']['instances'] = 1
            if tamper == 'reduced_reference_deadline':
                item['runtime_inspection']['Config']['Env'].append('BENCHMARK_HTTP_OUTCOME_TIMEOUT_MS=150')
                item['runtime_snapshots'][0]['pipeline']['http_outcome_timeout_ms'] = 150
            if tamper == 'authorization_missing': item.pop('authorization')
            if tamper == 'authorization_http_200': item['authorization']['checks'][0]['status'] = 200
            if tamper == 'authorization_changed_state':
                item['authorization']['checks'][0]['after_state'].update(admission_candidates=1, admission_rejected=1)
            if tamper == 'terminal_missing': item['terminal_log'] = 'Receiver shutdown requested'
            if tamper == 'terminal_still_running': item['terminal_inspection']['State']['Running'] = True
            if tamper in ('terminal_open_intake', 'terminal_reserved_credit'):
                terminal = json.loads(item['terminal_log'].split(': ', 1)[1])
                terminal['intake_closed' if tamper == 'terminal_open_intake' else 'reserved_records'] = False if tamper == 'terminal_open_intake' else 1
                item['terminal_log'] = 'benchmark drain after: ' + json.dumps(terminal)
            with self.subTest(tamper=tamper):
                self.assertTrue(gate.verify_summary(*values), 'Missing/changed actual profile evidence was accepted')

    def test_cached_healthy_proof_requires_exact_broker_records_and_accepted_body(self):
        for tamper in ('missing', 'extra', 'wrong_key', 'wrong_topic', 'wrong_value', 'wrong_accepted_body'):
            values = complete()
            item = values[0]['profiles'][2]
            records = item['parity_evidence']['broker_records']
            if tamper == 'missing': records.pop()
            if tamper == 'extra': records.append(copy.deepcopy(records[0]))
            if tamper == 'wrong_key': records[0]['key'] = 'other-owned-key'
            if tamper == 'wrong_topic': records[0]['topic'] = 'unrelated-topic'
            if tamper == 'wrong_value': records[0]['value'] = {'status': 'lost-selected-fields'}
            if tamper == 'wrong_accepted_body':
                accepted = next(c for c in item['cases'] if c['status'] == 200)
                accepted['response_body_base64'] = base64.b64encode(b'{"status":"queued"}').decode()
            with self.subTest(tamper=tamper):
                self.assertTrue(gate.verify_summary(*values), 'Green counts hid changed broker/HTTP evidence')

    def test_http_only_parity_has_no_kafka_topic_and_rejects_an_invented_topic(self):
        values = complete()
        item = values[0]['profiles'][0]
        self.assertIsNone(item['parity_evidence']['topic'])
        self.assertEqual(gate.verify_summary(*values), [])
        item['parity_evidence']['topic'] = item['topic']
        self.assertTrue(gate.verify_summary(*values), 'HTTP-only parity accepted an invented Kafka topic')

    def test_cached_fault_transport_requires_actual_empty_matching_broker_observation(self):
        for tamper in ('topic', 'offset', 'duplicate_partition', 'missing_offsets', 'reader_error'):
            values = complete()
            broker = values[0]['profiles'][3]['broker_zero']
            if tamper == 'topic': broker['topic'] = 'other-topic'
            if tamper == 'offset': broker['broker_offsets'][0]['offset'] = '1'
            if tamper == 'duplicate_partition': broker['broker_offsets'].append(copy.deepcopy(broker['broker_offsets'][0]))
            if tamper == 'missing_offsets': broker['broker_offsets'] = []
            if tamper == 'reader_error': broker['error'] = {'message': 'Reader coordinator failed'}
            with self.subTest(tamper=tamper):
                self.assertTrue(gate.verify_summary(*values), 'Empty records hid missing/failed broker observation')

    def test_cached_unsupported_variant_requires_matching_actual_startup_inspection_and_log(self):
        for tamper in ('missing_inspection', 'wrong_image', 'healthy_exit', 'hooks_enabled', 'wrong_mode', 'missing_diagnostic'):
            values = complete()
            startup = next(c for c in values[0]['profiles'][3]['cases'] if c['fault'] == 'confirm_ack_zero')['startup_evidence']
            if tamper == 'missing_inspection': startup.pop('inspection')
            if tamper == 'wrong_image': startup['inspection']['Image'] = 'sha256:' + 'e' * 64
            if tamper == 'healthy_exit': startup['inspection']['State']['ExitCode'] = 0
            if tamper == 'hooks_enabled': startup['inspection']['Config']['Env'].append('BENCHMARK_CONFORMANCE=1')
            if tamper == 'wrong_mode': startup['inspection']['Config']['Env'].append('BENCHMARK_DELIVERY_MODE=enqueue')
            if tamper == 'missing_diagnostic': startup['runtime_log'] = 'receiver startup: failed to bind port'
            with self.subTest(tamper=tamper):
                self.assertTrue(gate.verify_summary(*values), 'Unsupported status hid changed startup failure boundary')

    def test_failed_gate_stops_real_matrix_before_normal_docker_or_timing(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp); bin_dir = p / 'bin'; bin_dir.mkdir(); marker = p / 'forbidden'
            wrapper = bin_dir / 'python3'
            wrapper.write_text('#!/bin/sh\nif [ "$1" = "-m" ] && [ "$2" = "scripts.lib.run_conformance_gate" ]; then exit 1; fi\nexec "' + sys.executable + '" "$@"\n')
            wrapper.chmod(0o755)
            for name in ('docker', 'k6'):
                path = bin_dir / name
                version = 'if [ "$1" = "version" ] || { [ "$1" = "compose" ] && [ "$2" = "version" ]; }; then printf "fixture-version\\n"; exit 0; fi\n' if name == 'docker' else ''
                if name == 'docker':
                    version += 'if [ "$1 $2" = "context inspect" ]; then echo unix:///fixture.sock; exit 0; fi\n'
                path.write_text('#!/bin/sh\n' + version + 'printf "%s\\n" "' + name + '" >> "$F5_FORBIDDEN_MARKER"\nexit 77\n')
                path.chmod(0o755)
            env = dict(os.environ, PATH=str(bin_dir) + os.pathsep + os.environ['PATH'],
                       F5_FORBIDDEN_MARKER=str(marker), BENCHMARK_VALIDATE_ONLY='0',
                       BENCHMARK_SERVICES='go-receiver', BUILD_IMAGES='0', BENCHMARK_CONFORMANCE='0', BENCHMARK_CONFORMANCE_REPORT='')
            for index, shell in enumerate(('bash', '/bin/bash')):
                env['OUT_DIR'] = str(p / f'output-{index}')
                result = subprocess.run([shell, str(gate.ROOT/'scripts/run-benchmark-matrix.sh')], cwd=gate.ROOT,
                                        env=env, capture_output=True, text=True, timeout=20)
                self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertIn('required built-image conformance failed', result.stderr)
                self.assertFalse(marker.exists(), 'Normal Docker/k6 operation happened before rejected gate')


if __name__ == '__main__':
    unittest.main()
