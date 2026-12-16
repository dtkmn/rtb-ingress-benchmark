#!/usr/bin/env python3
"""F5 raw HTTP and real owned-pipeline fault schedules in an opt-in built image.

Controlled transports prove handler/pipeline integration. SDK and broker proof
comes from the separate healthy gate; these records are captured dispatch intent.
"""
import argparse
import base64
from collections import Counter
import http.client
import json
import os
from pathlib import Path
import queue
import re
import threading
import time
from urllib.parse import urlsplit

from . import validate_receiver_parity as parity

ROOT = Path(__file__).resolve().parents[2]
COUNTS = parity.COUNT_KEYS + ('preparation_rejected',)
LIMITS = (1024, 16777216, 128)


def accounting(state):
    if not isinstance(state, dict):
        raise AssertionError('Actual pipeline state must be an object')
    result = {}
    for key in COUNTS + ('outstanding_bytes', 'preparation_count'):
        value = state.get(key)
        if type(value) is not int or value < 0:
            raise AssertionError('Missing/noninteger/negative pipeline count ' + key)
        result[key] = value
    if result['admission_candidates'] != sum(result[k] for k in ('admitted', 'admission_rejected', 'admission_undecided')):
        raise AssertionError('Actual admission identity does not balance')
    if result['admitted'] != sum(result[k] for k in ('client_succeeded', 'client_failed', 'abandoned_unknown', 'outstanding')):
        raise AssertionError('Actual terminal identity does not balance')
    return result


def delta(snapshot):
    now, before = accounting(snapshot['state']), accounting(snapshot['baseline'])
    return {key: now[key] - before[key] for key in COUNTS}


def assert_counts(snapshot, expected):
    observed = delta(snapshot)
    if set(expected) != set(COUNTS) or observed != expected:
        raise AssertionError(f'Fixture accounting differs: expected {expected}, observed {observed}')
    return observed


def assert_final_credits(snapshot):
    now, before = accounting(snapshot['state']), accounting(snapshot['baseline'])
    for key in ('outstanding_bytes', 'preparation_count'):
        if now[key] != before[key]:
            raise AssertionError('Fixture leaked terminal ' + key + ' credit')


def validate_events(snapshot):
    previous = 0
    if not isinstance(snapshot.get('events'), list):
        raise AssertionError('Fault events missing')
    for event in snapshot['events']:
        if type(event.get('sequence')) is not int or event['sequence'] <= previous or not event.get('name'):
            raise AssertionError('Invalid/nonmonotonic fault event evidence')
        previous = event['sequence']


def require_event(snapshot, name):
    validate_events(snapshot)
    if not any(event['name'] == name for event in snapshot['events']):
        raise AssertionError('Missing actual milestone ' + name)


def captured_records(snapshot, topic):
    records = snapshot.get('records')
    if not isinstance(records, list):
        raise AssertionError('Captured dispatch records missing')
    result = Counter()
    for record in records:
        if record.get('topic') != topic:
            raise AssertionError('Captured owned topic differs')
        key = base64.b64decode(record['key_base64'], validate=True).decode('utf-8')
        value = json.loads(base64.b64decode(record['value_base64'], validate=True).decode('utf-8'))
        result[(key, parity.canonical(value))] += 1
    return result


def require_record(snapshot, expected, topic):
    observed = captured_records(snapshot, topic)
    wanted = Counter() if expected is None else Counter({(expected['key'], parity.canonical(expected['value'])): 1})
    if observed != wanted:
        raise AssertionError('Owned dispatch topic/key/value/count differs from canonical intent')


def teardown_confirmed(state):
    return state.get('producer_teardown_confirmed', state.get('teardown_confirmed')) is True


class Control:
    def __init__(self, base_url, token):
        target = urlsplit(base_url)
        if target.scheme != 'http' or target.path not in ('', '/') or not token:
            raise ValueError('Require HTTP receiver origin and conformance token')
        self.host, self.port, self.token = target.hostname, target.port or 80, token

    def request(self, command=None, token=None):
        client = http.client.HTTPConnection(self.host, self.port, timeout=45)
        try:
            body = None if command is None else json.dumps(command).encode()
            headers = {'X-Conformance-Token': self.token if token is None else token}
            if body is not None:
                headers['Content-Type'] = 'application/json'
            client.request('GET' if command is None else 'POST', '/benchmark/conformance', body, headers)
            response = client.getresponse()
            raw = response.read(1048577)
            if len(raw) > 1048576:
                raise AssertionError('Adapter evidence exceeds one MiB')
            return response.status, raw
        finally:
            client.close()

    def get(self, command=None):
        status, raw = self.request(command)
        if status != 200:
            raise AssertionError(f'Conformance control returned {status}: {raw[:300]!r}')
        value = json.loads(raw)
        if value.get('enabled') is not True:
            raise AssertionError('Built adapter does not report enabled')
        accounting(value['state'])
        validate_events(value)
        return value

    def action(self, action):
        return self.get({'action': action})

    def until(self, predicate, timeout=40):
        deadline = time.monotonic() + timeout
        while True:
            value = self.get()
            if predicate(value):
                return value
            if time.monotonic() >= deadline:
                raise AssertionError('Required actual adapter milestone not observed before deadline')
            time.sleep(.02)


class Request:
    """Real raw HTTP in a daemon waiter; completion is independently observable."""
    def __init__(self, base_url, fixture, identity=None):
        self.result = queue.Queue(maxsize=1)
        request = fixture['request']
        raw = request['body']
        body = base64.b64decode(raw['data'], validate=True) if raw['encoding'] == 'base64' else raw['data'].encode()
        if identity is not None:
            # Only the valid final-slot contenders are assigned distinct IDs.
            value = json.loads(body)
            value['id'] = identity
            body = parity.canonical(value).encode()
        self.identity = identity

        def send():
            try:
                self.result.put((parity.exchange(base_url, request['method'], request['path'], request['headers'], body), None))
            except Exception as error:
                self.result.put((None, error))
        self.thread = threading.Thread(target=send, daemon=True)
        self.thread.start()

    def pending(self):
        if not self.result.empty():
            raise AssertionError('HTTP response completed before the required receipt/client boundary')

    def finish(self, expected, timeout=40):
        try:
            result, error = self.result.get(timeout=timeout)
        except queue.Empty:
            raise AssertionError('HTTP request did not complete within its bounded observation') from None
        if error:
            raise error
        status, body = result
        if status != expected or status == 200 and json.loads(body) != {'status': 'accepted'}:
            raise AssertionError(f'Expected HTTP {expected}, got {status}: {body[:200]!r}')
        return {'status': status, 'body': body.decode('utf-8', errors='replace')}


def validate_ack_zero(report, service, image_id):
    if (report.get('status') != 'unsupported' or report.get('service') != service
            or report.get('image_id') != image_id or report.get('mode') != 'confirm'
            or str(report.get('acks')) != '0' or report.get('running') is not False
            or type(report.get('exit_code')) is not int or report['exit_code'] == 0
            or report.get('failure_boundary') != 'startup' or not report.get('diagnostic')):
        raise AssertionError('Unsupported confirm acks=0 needs matching actual failed startup evidence')
    if not (re.search(r'confirm.*ack|ack.*confirm', report['diagnostic'], re.I)
            and re.search(r'requir|unsupported|invalid|must|reject|cannot|not support', report['diagnostic'], re.I)):
        raise AssertionError('Startup diagnostic does not explain the unsupported acknowledgement setting')
    info = report['inspection']
    env = dict(entry.split('=', 1) for entry in info['Config'].get('Env', []) if '=' in entry)
    if (info.get('Image') != image_id or info.get('Id') != report.get('container_id')
            or info['State']['Running'] is not False or info['State']['ExitCode'] != report['exit_code']
            or env.get('BENCHMARK_DELIVERY_MODE') != 'confirm' or env.get('BENCHMARK_KAFKA_ACKS') != '0'
            or env.get('BENCHMARK_CONFORMANCE', '0') != '0' or report['diagnostic'] not in report['runtime_log']):
        raise AssertionError('Actual unsupported startup inspection/log differs')


def verify_case_evidence(result, fixture, mode, topic, service, image_id):
    """Replay the required live observations; a final status alone is insufficient."""
    fault, expected = fixture['scenario']['fault'], fixture['expectations'][mode]
    if result.get('id') != fixture['id'] or result.get('fault') != fault or result.get('mode') != mode:
        raise AssertionError('Fault identity/mode differs')
    if mode == 'confirm' and fault == 'confirm_ack_zero':
        if result.get('outcome') != 'unsupported' or result.get('expected_unsupported') is not True:
            raise AssertionError('Missing declared unsupported variant')
        validate_ack_zero(result['startup_evidence'], service, image_id)
        return
    if result.get('outcome') != 'pass' or result.get('topic') != topic:
        raise AssertionError('Fault outcome/topic differs')
    configured, final = result['configured'], result['final']
    baseline = accounting(configured['baseline'])
    if (configured.get('enabled') is not True or configured.get('case_id') != fixture['id']
            or configured.get('fault') != fault or accounting(configured['state']) != baseline):
        raise AssertionError('Missing actual configured baseline')
    for value in result.values():
        if isinstance(value, dict) and 'state' in value and 'baseline' in value:
            if accounting(value['baseline']) != baseline or value.get('case_id') != fixture['id']:
                raise AssertionError('Observation baseline/fixture identity changed')
            validate_events(value)
    assert_final_credits(final)
    if mode != 'http-only' and fault == 'final_slot_race':
        if baseline['outstanding'] != LIMITS[0] - 1 or result['held'].get('held_admission') != 2:
            raise AssertionError('Missing real final-slot setup and two held contenders')
        if result.get('race_pending_observed') is not True:
            raise AssertionError('Both race responses were not observed pending')
        raced = result['raced']; require_event(raced, 'receipt_committed'); require_event(raced, 'admission_rejected')
        raced_delta = delta(raced)
        if (raced_delta['admission_candidates'], raced_delta['admitted'], raced_delta['admission_rejected']) != (2, 1, 1):
            raise AssertionError('Missing real two-candidate race accounting')
        responses = result['responses']
        if len(responses) != 2 or sorted(r['status'] for r in responses) != [200, 503] or {r['key'] for r in responses} != {'f5-race-a', 'f5-race-b'}:
            raise AssertionError('Missing distinct actual race winner/loser responses')
        loser = next(r for r in responses if r['status'] == 503)
        if result['losing_attempt'] != loser or result['losing_attempt_accounting'] != expected['accounting']:
            raise AssertionError('Losing attempt identity/accounting differs')
        aggregate = {k: 2 if k == 'admission_candidates' else 1 if k in ('admitted', 'admission_rejected', 'client_succeeded') else 0 for k in COUNTS}
        assert_counts(final, aggregate)
        winner = next(r['key'] for r in responses if r['status'] == 200)
        value = json.loads(fixture['request']['body']['data']); value['id'] = winner
        value['device']['lmt'] = value['device'].get('lmt', 0)
        require_record(final, {'key': winner, 'value': value}, topic)
        return
    if result['http']['status'] != expected['status'] or expected['status'] == 200 and json.loads(result['http']['body']) != {'status': 'accepted'}:
        raise AssertionError('Fault HTTP response differs')
    assert_counts(final, expected['accounting'])
    require_record(final, expected.get('record'), topic)
    if fault == 'preparation_limit' and baseline['preparation_count'] != LIMITS[2]:
        raise AssertionError('Preparation setup does not own 128 real leases')
    if mode == 'http-only':
        if any(baseline[k] for k in parity.COUNT_KEYS) or configured.get('records'):
            raise AssertionError('HTTP-only initialized producer work')
        if fault != 'preparation_limit' and (final.get('held_admission') or final.get('held_delivery')):
            raise AssertionError('HTTP-only entered a Kafka hold')
        return
    if fault == 'backlog_record_limit' and baseline['outstanding'] != LIMITS[0]:
        raise AssertionError('Count setup does not own 1024 receipts')
    if fault == 'backlog_byte_limit':
        remaining = LIMITS[1] - baseline['outstanding_bytes']
        if not 0 <= remaining < len(fixture['request']['body']['data'].encode()) or not 0 < baseline['outstanding'] < LIMITS[0]:
            raise AssertionError('Byte setup does not independently exhaust 16 MiB')
    admission = fault in ('held_admission_then_success', 'held_admission_then_rejection', 'admission_deadline_then_late_receipt')
    if admission:
        held = result['held_admission']; require_event(held, 'admission_held')
        assert_counts(held, {k: 1 if k in ('admission_candidates', 'admission_undecided') else 0 for k in COUNTS})
        if held.get('held_admission') != 1 or result.get('admission_pending_observed') is not True:
            raise AssertionError('Missing pending HTTP before real receipt')
    if fault == 'admission_deadline_then_late_receipt':
        timed_out = result['admission_deadline']; assert_counts(timed_out, expected['accounting'])
        if timed_out.get('deadline_elapsed') is not True or timed_out['state']['preparation_count'] != baseline['preparation_count'] + 1:
            raise AssertionError('Actual HTTP deadline lost the held preparation lease')
        require_event(final, 'late_receipt_fenced')
        if final.get('held_admission') != 0:
            raise AssertionError('Late admission remains undecided')
    delivery = fault in ('held_admission_then_success', 'held_delivery_then_success', 'delivery_failure_after_receipt',
                        'response_deadline_then_late_success', 'drain_deadline_unsettled', 'duplicate_completion_callback', 'source_mutation_after_receipt')
    if delivery:
        held = result['held_delivery']; assert_counts(held, expected['intermediate_accounting'])
        require_event(held, 'receipt_committed'); require_event(held, 'delivery_held')
        if (held.get('held_delivery') != 1 or held['state']['preparation_count'] != baseline['preparation_count']
                or held['state']['outstanding_bytes'] <= baseline['outstanding_bytes']):
            raise AssertionError('Missing actual held receipt, bytes or returned preparation')
        if 'caller_released' in held and held['caller_released'] is not True:
            raise AssertionError('Handler caller bindings remain retained')
        if result.get('delivery_response_boundary') != ('pending' if mode == 'confirm' else 'accepted'):
            raise AssertionError('HTTP/client completion boundary missing')
    if fault == 'held_delivery_then_success':
        require_record(result['held_delivery'], expected['record'], topic)
        boundary = result['caller_ownership_boundary']
        if boundary.get('preparation_returned') is not True or boundary.get('owned_original_captured_while_client_held') is not True:
            raise AssertionError('Owned caller-release boundary missing')
    if fault == 'source_mutation_after_receipt':
        mutation = result['mutation']; require_event(result['mutated'], 'source_mutated')
        before = base64.b64decode(mutation['before_value_base64'], validate=True)
        after = base64.b64decode(mutation['after_value_base64'], validate=True)
        if mutation.get('performed') is not True or not mutation.get('evidence') or before == after:
            raise AssertionError('Caller storage mutation was not proved')
        assert_counts(result['mutated'], expected['intermediate_accounting'])
    if fault == 'response_deadline_then_late_success':
        deadline = result['deadline']; assert_counts(deadline, expected['intermediate_accounting'])
        if deadline.get('deadline_elapsed') is not True:
            raise AssertionError('Actual monotonic deadline not observed')
    if fault == 'duplicate_completion_callback':
        require_event(final, 'duplicate_completion')
        if accounting(result['before_duplicate']['state']) != accounting(final['state']):
            raise AssertionError('Duplicate completion changed terminal counters/credits')
    if fault == 'drain_deadline_unsettled':
        drain = result['drain']; before, after = accounting(drain['before']), accounting(drain['after'])
        require_event(final, 'drain_started'); require_event(final, 'teardown_confirmed')
        if (before['outstanding'] != baseline['outstanding'] + 1 or before['outstanding_bytes'] <= baseline['outstanding_bytes']
                or not teardown_confirmed(drain['after']) or after != accounting(final['state'])
                or final['state'].get('drain_complete') is True):
            raise AssertionError('Expired drain/teardown terminal proof differs')


def check_case(args, control, fixture):
    fault, expected = fixture['scenario']['fault'], fixture['expectations'][args.mode]
    result = {'id': fixture['id'], 'fault': fault, 'mode': args.mode, 'topic': args.topic, 'outcome': 'fail',
              'scope': 'actual handler/owned pipeline with controlled transport; not SDK durability'}
    if args.mode == 'confirm' and fault == 'confirm_ack_zero':
        if args.ack_zero_report is None:
            raise AssertionError('Missing actual unsupported-startup evidence')
        unsupported = json.loads(args.ack_zero_report.read_text())
        validate_ack_zero(unsupported, args.service, args.image_id)
        return {**result, 'outcome': 'unsupported', 'expected_unsupported': True,
                'configuration': {'mode': 'confirm', 'acks': '0'}, 'startup_evidence': unsupported}
    initial = control.get({'action': 'configure', 'case_id': fixture['id'], 'fault': fault})
    if initial.get('case_id') != fixture['id'] or initial.get('fault') != fault:
        raise AssertionError('Adapter fixture identity differs')
    result['configured'] = initial
    baseline = accounting(initial['baseline'])
    if accounting(initial['state']) != baseline:
        raise AssertionError('Setup baseline does not match actual configured state')
    if args.mode == 'http-only':
        if any(baseline[key] for key in parity.COUNT_KEYS) or initial.get('records'):
            raise AssertionError('HTTP-only initialized producer/admission work')
        if fault == 'preparation_limit' and baseline['preparation_count'] != LIMITS[2]:
            raise AssertionError('Preparation fixture did not occupy 128 real permits')
        request = Request(args.base_url, fixture)
        result['http'] = request.finish(expected['status'])
        final = control.get()
        assert_counts(final, expected['accounting'])
        assert_final_credits(final)
        require_record(final, None, args.topic)
        if fault != 'preparation_limit' and (final.get('held_admission') or final.get('held_delivery')):
            raise AssertionError('HTTP-only invoked Kafka fault holds')
        result.update(final=final, outcome='pass')
        control.action('cleanup')
        return result
    if fault == 'backlog_record_limit' and baseline['outstanding'] != LIMITS[0]:
        raise AssertionError('Count fixture did not own 1024 real records')
    if fault == 'backlog_byte_limit':
        remaining = LIMITS[1] - baseline['outstanding_bytes']
        canonical_size = len(expected.get('record', {}).get('key', 'req-1-0').encode()) + len(fixture['request']['body']['data'].encode())
        if not 0 <= remaining < canonical_size or not 0 < baseline['outstanding'] < LIMITS[0]:
            raise AssertionError('Byte fixture setup does not independently exhaust 16 MiB encoded capacity')
    if fault == 'preparation_limit' and baseline['preparation_count'] != LIMITS[2]:
        raise AssertionError('Preparation fixture did not occupy 128 real permits')
    if fault == 'final_slot_race':
        if baseline['outstanding'] != LIMITS[0] - 1:
            raise AssertionError('Final-slot setup did not own 1023 real records')
        requests = [Request(args.base_url, fixture, 'f5-race-a'), Request(args.base_url, fixture, 'f5-race-b')]
        held = control.until(lambda s: s.get('held_admission') == 2)
        for request in requests:
            request.pending()
        result['race_pending_observed'] = True
        control.action('release_admission')
        raced = control.until(lambda s: delta(s)['admitted'] == 1 and delta(s)['admission_rejected'] == 1)
        require_event(raced, 'receipt_committed')
        require_event(raced, 'admission_rejected')
        if delta(raced)['admission_candidates'] != 2:
            raise AssertionError('Race did not observe two independent real candidates')
        control.action('release_delivery')
        responses = []
        for request in requests:
            result_pair, error = request.result.get(timeout=40)
            if error:
                raise error
            code, body = result_pair
            if code not in (200, 503) or code == 200 and json.loads(body) != {'status': 'accepted'}:
                raise AssertionError('Unexpected final-slot contender response')
            responses.append({'key': request.identity, 'status': code})
        if sorted(r['status'] for r in responses) != [200, 503]:
            raise AssertionError('Final-slot race does not have exactly one winner and loser')
        final = control.until(lambda s: delta(s)['client_succeeded'] == 1)
        aggregate = {key: (2 if key == 'admission_candidates' else 1 if key in ('admitted', 'admission_rejected', 'client_succeeded') else 0) for key in COUNTS}
        assert_counts(final, aggregate)
        assert_final_credits(final)
        winner = next(r['key'] for r in responses if r['status'] == 200)
        record = fixture['expectations']['confirm'].get('record')
        # The normative loser has no owned record; verify the observed winner.
        value = json.loads(fixture['request']['body']['data']); value['id'] = winner
        value = {**value, 'device': {**value['device'], 'lmt': value['device'].get('lmt', 0)}}
        require_record(final, {'key': winner, 'value': value}, args.topic)
        result.update(outcome='pass', held=held, raced=raced, final=final, responses=responses,
                      losing_attempt=next(r for r in responses if r['status'] == 503),
                      losing_attempt_accounting=expected['accounting'])
        control.action('cleanup')
        return result
    request = Request(args.base_url, fixture)
    held_admission = fault in ('held_admission_then_success', 'held_admission_then_rejection', 'admission_deadline_then_late_receipt')
    if held_admission:
        held = control.until(lambda s: s.get('held_admission', 0) == 1)
        request.pending()
        result['admission_pending_observed'] = True
        require_event(held, 'admission_held')
        undecided = {key: (1 if key in ('admission_candidates', 'admission_undecided') else 0) for key in COUNTS}
        assert_counts(held, undecided)
        result['held_admission'] = held
        if fault == 'held_admission_then_rejection':
            control.action('reject_admission')
        elif fault == 'admission_deadline_then_late_receipt':
            result['http'] = request.finish(503)
            timed_out = control.get()
            result['admission_deadline'] = timed_out
            assert_counts(timed_out, expected['accounting'])
            if timed_out['state']['preparation_count'] != baseline['preparation_count'] + 1:
                raise AssertionError('Held pending admission released its preparation credit at the HTTP deadline')
            control.action('release_admission')
            final = control.until(lambda s: s.get('held_admission') == 0 and s['state']['preparation_count'] == baseline['preparation_count'])
            require_event(final, 'late_receipt_fenced')
            require_record(final, None, args.topic)
            assert_counts(final, expected['accounting'])
            assert_final_credits(final)
            result.update(final=final, outcome='pass')
            control.action('cleanup')
            return result
        else:
            control.action('release_admission')
    held_delivery = fault in ('held_admission_then_success', 'held_delivery_then_success', 'delivery_failure_after_receipt',
                             'response_deadline_then_late_success', 'drain_deadline_unsettled',
                             'duplicate_completion_callback', 'source_mutation_after_receipt')
    if held_delivery:
        held = control.until(lambda s: s.get('held_delivery', 0) == 1 and delta(s)['outstanding'] == 1
                             and s['state']['preparation_count'] == baseline['preparation_count']
                             and ('caller_released' not in s or s['caller_released'] is True))
        assert_counts(held, expected['intermediate_accounting'])
        require_event(held, 'receipt_committed')
        require_event(held, 'delivery_held')
        if held['state']['outstanding_bytes'] <= baseline['outstanding_bytes']:
            raise AssertionError('Receipt does not retain its actual encoded-byte reservation')
        result['held_delivery'] = held
        if args.mode == 'confirm':
            request.pending()
            result['delivery_response_boundary'] = 'pending'
        else:
            result['http'] = request.finish(200)
            result['delivery_response_boundary'] = 'accepted'
        if fault == 'held_delivery_then_success':
            require_record(held, expected['record'], args.topic)
            result['caller_ownership_boundary'] = {
                'preparation_returned': True, 'owned_original_captured_while_client_held': True,
                'scope': 'handler preparation completed; dispatch uses the owned copy/moved immutable value. Framework input residency is not claimed; explicit original-storage mutation is tested separately.'}
        if fault == 'source_mutation_after_receipt':
            mutated = control.action('mutate_source')
            mutation = mutated.get('mutation')
            if not isinstance(mutation, dict) or mutation.get('performed') is not True or not mutation.get('evidence'):
                raise AssertionError('Original caller mutation/ownership evidence missing')
            before = base64.b64decode(mutation['before_value_base64'], validate=True)
            after = base64.b64decode(mutation['after_value_base64'], validate=True)
            if before == after:
                raise AssertionError('Caller storage did not actually change')
            require_event(mutated, 'source_mutated')
            result['mutation'] = mutation
            result['mutated'] = mutated
        if fault == 'response_deadline_then_late_success':
            if args.mode == 'confirm':
                result['http'] = request.finish(503)
            deadline = control.until(lambda s: s.get('deadline_elapsed') is True)
            assert_counts(deadline, expected['intermediate_accounting'])
            result['deadline'] = deadline
        if fault == 'drain_deadline_unsettled':
            drained = control.action('drain')
            if not teardown_confirmed(drained['state']) or drained['state'].get('drain_complete') is True:
                raise AssertionError('Expected expired drain/confirmed teardown not proved')
            require_event(drained, 'drain_started')
            require_event(drained, 'teardown_confirmed')
            drain = drained.get('drain')
            if not isinstance(drain, dict):
                raise AssertionError('Actual before/after drain evidence missing')
            before, after = accounting(drain['before']), accounting(drain['after'])
            if before['outstanding'] != baseline['outstanding'] + 1 or before['outstanding_bytes'] <= baseline['outstanding_bytes']:
                raise AssertionError('Drain started without the held owned record and byte credits')
            if not teardown_confirmed(drain['after']) or after != accounting(drained['state']):
                raise AssertionError('Drain terminal ledger or confirmed teardown differs from observed state')
            result['drain'] = drain
        else:
            control.action('fail_delivery' if fault == 'delivery_failure_after_receipt' else 'release_delivery')
    if 'http' not in result:
        result['http'] = request.finish(expected['status'])
    final = control.until(lambda s: delta(s) == expected['accounting'])
    if fault == 'duplicate_completion_callback':
        result['before_duplicate'] = final
        before = accounting(final['state'])
        duplicate = control.action('duplicate_completion')
        require_event(duplicate, 'duplicate_completion')
        if accounting(duplicate['state']) != before:
            raise AssertionError('Duplicate callback changed terminal accounting or credits')
        final = duplicate
    if expected.get('record'):
        require_record(final, expected['record'], args.topic)
    else:
        require_record(final, None, args.topic)
    assert_counts(final, expected['accounting'])
    assert_final_credits(final)
    result.update(final=final, outcome='pass')
    if fault != 'drain_deadline_unsettled':
        control.action('cleanup')
    return result


def validate(args):
    fixtures = [c for c in json.loads((ROOT / 'tests/conformance/corpus.json').read_text())['cases'] if c['category'] == 'fault']
    fixtures.sort(key=lambda c: c['scenario']['fault'] == 'drain_deadline_unsettled')
    if args.cases:
        fixtures = [c for c in fixtures if c['id'] in args.cases]
        if set(args.cases) != {c['id'] for c in fixtures}:
            raise ValueError('Unknown selected fault case')
    report = {'schema_version': 1, 'service': args.service, 'image_id': args.image_id, 'mode': args.mode,
              'scope': 'F5 built handler/pipeline fault schedules; controlled transport, separate healthy SDK gate',
              'cases': [], 'errors': [], 'passed': False}
    control = Control(args.base_url, os.environ.get('BENCHMARK_CONFORMANCE_TOKEN', ''))
    try:
        if control.request(token='invalid-token')[0] != 404:
            raise AssertionError('Unauthorized fault control is reachable')
        for fixture in fixtures:
            try:
                result = check_case(args, control, fixture)
                verify_case_evidence(result, fixture, args.mode, args.topic, args.service, args.image_id)
                report['cases'].append(result)
            except Exception as error:
                report['cases'].append({'id': fixture['id'], 'mode': args.mode, 'outcome': 'fail', 'error': str(error)})
                report['errors'].append(f'{fixture["id"]}: {error}')
                try:
                    control.action('cleanup')
                except Exception as cleanup_error:
                    report['errors'].append('Fault cleanup failed: ' + str(cleanup_error))
        report['passed'] = not report['errors'] and len(report['cases']) == len(fixtures)
    except Exception as error:
        report['errors'].append(str(error))
    report['status'] = 'pass' if report['passed'] else 'fail'
    args.output.write_text(json.dumps(report, ensure_ascii=False, indent=2) + '\n')
    print(f'{args.service} {args.mode}: {report["status"]}; {len(report["cases"])} fault outcomes')
    return 0 if report['passed'] else 1


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--base-url', required=True)
    parser.add_argument('--service', required=True)
    parser.add_argument('--image-id', required=True)
    parser.add_argument('--mode', choices=['http-only', 'confirm', 'enqueue'], required=True)
    parser.add_argument('--topic', required=True)
    parser.add_argument('--ack-zero-report', type=Path)
    parser.add_argument('--cases', nargs='+')
    parser.add_argument('--output', type=Path, required=True)
    raise SystemExit(validate(parser.parse_args()))
