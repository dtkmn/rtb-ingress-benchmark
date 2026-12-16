#!/usr/bin/env python3
"""Bounded built-image F5 authorization probes and reusable cached-proof checks.

Run against one quiet serving worker before business fixtures. The evidence
records header categories and counts, never the supplied secret token.
"""
import argparse
import base64
import hashlib
import http.client
import json
import os
from pathlib import Path
import queue
import threading
import time
from urllib.parse import urlsplit

COUNTS = ('admission_candidates', 'admitted', 'admission_rejected', 'admission_undecided',
          'client_succeeded', 'client_failed', 'abandoned_unknown', 'outstanding',
          'outstanding_bytes', 'preparation_count', 'preparation_rejected')
OPTIONAL_COUNTS = ('reserved_records', 'reserved_bytes', 'deadline_observations',
                   'http_deadlines', 'http_disconnects')
COUNTER_MAPS = ('http_status_counts', 'http_statuses', 'admission_rejection_reasons')
LIFECYCLE = ('accepting', 'closing', 'closed', 'ready', 'intake_closed',
             'producer_teardown_confirmed', 'teardown_confirmed', 'drain_complete',
             'drain_timed_out', 'drain_result', 'pid', 'scope')
MALFORMED_BODY = b'{'
MAX_RESPONSE_BYTES = 1024 * 1024


def cases(enabled):
    token_cases = ('missing', 'wrong', 'duplicate') if enabled else ('missing', 'wrong', 'duplicate', 'configured')
    return [(method.lower() + '_' + token_case, method, token_case)
            for method in ('GET', 'POST') for token_case in token_cases]


def _business(state):
    if not isinstance(state, dict):
        raise ValueError('Actual benchmark state must be an object')
    selected = {}
    for key in COUNTS + tuple(k for k in OPTIONAL_COUNTS if k in state):
        value = state.get(key)
        if type(value) is not int or value < 0:
            raise ValueError('Missing/noninteger/negative actual business count ' + key)
        selected[key] = value
    if selected['admission_candidates'] != sum(selected[k] for k in ('admitted', 'admission_rejected', 'admission_undecided')):
        raise ValueError('Actual admission accounting does not balance')
    if selected['admitted'] != sum(selected[k] for k in ('client_succeeded', 'client_failed', 'abandoned_unknown', 'outstanding')):
        raise ValueError('Actual terminal accounting does not balance')
    for key in COUNTER_MAPS:
        if key in state:
            value = state[key]
            if not isinstance(value, dict) or any(type(v) is not int or v < 0 for v in value.values()):
                raise ValueError('Invalid actual business counter map ' + key)
            selected[key] = value
    for key in LIFECYCLE:
        if key in state:
            value = state[key]
            if key == 'pid':
                valid = type(value) is int and value > 0
            elif key in ('scope', 'drain_result'):
                valid = isinstance(value, str) and bool(value)
            else:
                valid = type(value) is bool
            if not valid:
                raise ValueError('Invalid actual lifecycle identity ' + key)
            selected[key] = value
    workers = state.get('bounds', {}).get('worker_count', state.get('effective_bounds', {}).get('workers'))
    if workers is not None and (type(workers) is not int or workers != 1):
        raise ValueError('Authorization probes require one quiet serving worker')
    return selected


def validate_evidence(evidence, enabled=None):
    """Return errors after replaying coverage/status/unchanged-state evidence."""
    errors = []
    try:
        if (not isinstance(evidence, dict) or type(evidence.get('schema_version')) is not int
                or evidence['schema_version'] != 1):
            raise ValueError('Missing v1 authorization evidence')
        profile = evidence.get('enabled')
        if type(profile) is not bool or enabled is not None and profile is not enabled:
            raise ValueError('Authorization profile identity differs')
        if evidence.get('passed') is not True or evidence.get('status') != 'pass' or evidence.get('errors') != []:
            errors.append('Authorization probe did not complete successfully')
        expected = {identity: (method, token_case) for identity, method, token_case in cases(profile)}
        observations = evidence.get('checks')
        if not isinstance(observations, list) or len(observations) != len(expected):
            raise ValueError('Missing or extra authorization observations')
        ids = [check.get('id') for check in observations if isinstance(check, dict)]
        if len(ids) != len(observations) or len(set(ids)) != len(ids) or set(ids) != set(expected):
            raise ValueError('Missing, duplicate or invented authorization case identity')
        original = _business(evidence.get('initial_state'))
        for check in observations:
            identity = check['id']
            method, token_case = expected[identity]
            count = {'missing': 0, 'wrong': 1, 'duplicate': 2, 'configured': 1}[token_case]
            if (check.get('method') != method or check.get('path') != '/benchmark/conformance'
                    or check.get('token_case') != token_case or type(check.get('token_header_count')) is not int
                    or check['token_header_count'] != count
                    or check.get('token_header_names') != ['X-Conformance-Token'] * count):
                errors.append(identity + ': exact raw authorization request evidence differs')
            expected_body = base64.b64encode(MALFORMED_BODY).decode() if method == 'POST' else None
            if (check.get('request_body_base64') != expected_body
                    or check.get('content_type') != ('application/json' if method == 'POST' else None)):
                errors.append(identity + ': malformed command was not the declared raw POST body')
            if type(check.get('status')) is not int or check['status'] != 404:
                errors.append(identity + ': disabled/unauthorized request did not return 404')
            before, after = _business(check.get('before_state')), _business(check.get('after_state'))
            if before != original or after != original:
                errors.append(identity + ': actual business counters or lifecycle changed')
        if _business(evidence.get('final_state')) != original:
            errors.append('Final actual business state differs from the authorization baseline')
    except (ValueError, KeyError, TypeError, AttributeError) as failure:
        errors.append('Incomplete or invalid authorization proof: ' + str(failure))
    return errors


def _exchange(base_url, method, path, headers, body, timeout):
    """Bound response size and overall wait even if the receiver trickles bytes."""
    target = urlsplit(base_url)
    if target.scheme != 'http' or not target.hostname or target.path not in ('', '/') or target.query or target.fragment:
        raise ValueError('Use an HTTP receiver origin without a path/query/fragment')
    completed = queue.Queue(maxsize=1)

    def send():
        client = http.client.HTTPConnection(target.hostname, target.port or 80, timeout=min(3, timeout))
        try:
            client.putrequest(method, path, skip_accept_encoding=True)
            # Repeated putheader calls retain separate duplicate wire headers.
            for name, value in headers:
                client.putheader(name, value)
            client.putheader('Connection', 'close')
            if body is not None:
                client.putheader('Content-Length', str(len(body)))
            client.endheaders(body)
            response = client.getresponse()
            raw = response.read(MAX_RESPONSE_BYTES + 1)
            if len(raw) > MAX_RESPONSE_BYTES:
                raise ValueError('Authorization/state response exceeds the one MiB evidence bound')
            completed.put(((response.status, raw), None))
        except Exception as failure:
            completed.put((None, failure))
        finally:
            client.close()

    threading.Thread(target=send, daemon=True).start()
    try:
        result, failure = completed.get(timeout=timeout)
    except queue.Empty:
        raise TimeoutError('Authorization request exceeded the overall probe deadline') from None
    if failure:
        raise failure
    return result


def probe(base_url, enabled, token, timeout=15):
    """Collect all actual probes, retaining partial evidence on failure."""
    if type(enabled) is not bool or not isinstance(token, str) or not token or timeout <= 0:
        raise ValueError('Require boolean profile, nonempty validation token and positive timeout')
    evidence = {'schema_version': 1, 'scope': 'actual built-image raw authorization and unchanged business state; no business load',
                'enabled': enabled, 'checks': [], 'errors': [], 'passed': False, 'status': 'fail'}
    deadline = time.monotonic() + timeout

    def exchange(method, path, headers=(), body=None):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError('Authorization probe exceeded its overall deadline')
        return _exchange(base_url, method, path, headers, body, remaining)

    def state():
        status, raw = exchange('GET', '/benchmark/state')
        if status != 200:
            raise ValueError('Actual benchmark state returned ' + str(status))
        value = json.loads(raw)
        _business(value)
        return value

    wrong = 'invalid-conformance-token' if token != 'invalid-conformance-token' else 'invalid-conformance-token-other'
    try:
        evidence['initial_state'] = state()
        for identity, method, token_case in cases(enabled):
            values = [] if token_case == 'missing' else [wrong] if token_case == 'wrong' else [token, token] if token_case == 'duplicate' else [token]
            body = MALFORMED_BODY if method == 'POST' else None
            check = {'id': identity, 'method': method, 'path': '/benchmark/conformance', 'token_case': token_case,
                     'token_header_count': len(values), 'token_header_names': ['X-Conformance-Token'] * len(values),
                     'content_type': 'application/json' if body is not None else None,
                     'request_body_base64': base64.b64encode(body).decode() if body is not None else None}
            evidence['checks'].append(check)
            check['before_state'] = state()
            headers = [('X-Conformance-Token', value) for value in values]
            if body is not None:
                headers.append(('Content-Type', 'application/json'))
            status, raw = exchange(method, '/benchmark/conformance', headers, body)
            check.update(status=status, response_body_bytes=len(raw), response_body_sha256=hashlib.sha256(raw).hexdigest())
            check['after_state'] = state()
        evidence['final_state'] = state()
        evidence.update(passed=True, status='pass')
        evidence['errors'] = validate_evidence(evidence, enabled)
        if evidence['errors']:
            evidence.update(passed=False, status='fail')
    except Exception as failure:
        evidence['errors'].append(str(failure))
    return evidence


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--base-url', required=True)
    parser.add_argument('--enabled', choices=('0', '1'), required=True)
    parser.add_argument('--timeout', type=float, default=15)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    result = probe(args.base_url, args.enabled == '1', os.environ.get('BENCHMARK_CONFORMANCE_TOKEN', ''), args.timeout)
    args.output.write_text(json.dumps(result, indent=2) + '\n')
    raise SystemExit(0 if result['passed'] else 1)
