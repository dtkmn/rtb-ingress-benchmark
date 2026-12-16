"""Raw loopback requests and adversarial replay for the F5 authorization proof."""
import base64
import copy
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import threading
import time
import unittest

from scripts.lib import conformance_auth as auth
TOKEN = 'actual-test-token'


def initial_state():
    return {**{key: 0 for key in auth.COUNTS}, 'reserved_records': 0, 'reserved_bytes': 0,
            'http_status_counts': {}, 'admission_rejection_reasons': {},
            'accepting': True, 'closing': False, 'pid': 321, 'scope': 'worker_process',
            'bounds': {'worker_count': 1}}


class Fixture:
    def __init__(self, enabled=True, defect=None):
        self.enabled = enabled
        self.defect = defect
        self.state = initial_state()
        if defect == 'multiworker':
            self.state['bounds']['worker_count'] = 2
        self.requests = []
        self.parsed = 0
        self.stop = threading.Event()
        fixture = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def respond(self, code, body=b''):
                try:
                    self.send_response(code)
                    self.send_header('Content-Length', str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                except (BrokenPipeError, ConnectionResetError):
                    pass

            def do_GET(self):
                self.handle_request()

            def do_POST(self):
                self.handle_request()

            def handle_request(self):
                if self.path == '/benchmark/state':
                    self.respond(200, json.dumps(fixture.state).encode())
                    return
                if self.path != '/benchmark/conformance':
                    self.respond(404)
                    return
                values = self.headers.get_all('X-Conformance-Token') or []
                body = self.rfile.read(int(self.headers.get('Content-Length', '0')))
                fixture.requests.append({'method': self.command, 'tokens': values, 'body': body})
                if fixture.defect == 'slow':
                    fixture.stop.wait(2)
                if fixture.defect == 'oversized':
                    self.respond(404, b'x' * (auth.MAX_RESPONSE_BYTES + 1))
                    return
                if fixture.defect == 'parse_before_auth' and self.command == 'POST':
                    fixture.parsed += 1
                    try:
                        json.loads(body)
                    except ValueError:
                        self.respond(400)
                        return
                if fixture.defect == 'counter_drift':
                    fixture.state['preparation_rejected'] += 1
                authorized = fixture.enabled and values == [TOKEN]
                if not authorized:
                    self.respond(404)
                    return
                if self.command == 'POST':
                    fixture.parsed += 1
                self.respond(200, b'{}')

        self.server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        self.server.daemon_threads = True
        self.thread = threading.Thread(target=lambda: self.server.serve_forever(poll_interval=.01), daemon=True)
        self.url = f'http://127.0.0.1:{self.server.server_port}'

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *args):
        self.stop.set()
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=1)


class ConformanceAuthTests(unittest.TestCase):
    def evidence(self, enabled=True):
        with Fixture(enabled) as fixture:
            evidence = auth.probe(fixture.url, enabled, TOKEN, timeout=2)
        self.assertTrue(evidence['passed'], evidence['errors'])
        return evidence

    def test_enabled_six_actual_probes_preserve_duplicate_wire_headers_and_do_not_parse(self):
        with Fixture() as fixture:
            evidence = auth.probe(fixture.url, True, TOKEN, timeout=2)
            self.assertTrue(evidence['passed'], evidence['errors'])
            self.assertEqual(len(fixture.requests), 6)
            for method in ('GET', 'POST'):
                observations = [request for request in fixture.requests if request['method'] == method]
                self.assertEqual([len(request['tokens']) for request in observations], [0, 1, 2])
                self.assertEqual(observations[2]['tokens'], [TOKEN, TOKEN])
                self.assertTrue(all(request['body'] == (b'{' if method == 'POST' else b'') for request in observations))
            self.assertEqual(fixture.parsed, 0)
        self.assertEqual(auth.validate_evidence(evidence, True), [])
        self.assertNotIn(TOKEN, json.dumps(evidence))

    def test_disabled_also_rejects_actual_configured_token_get_and_malformed_post(self):
        with Fixture(False) as fixture:
            evidence = auth.probe(fixture.url, False, TOKEN, timeout=2)
            self.assertTrue(evidence['passed'], evidence['errors'])
            self.assertEqual(len(fixture.requests), 8)
            self.assertEqual(fixture.parsed, 0)
            configured = [request for request in fixture.requests if request['tokens'] == [TOKEN]]
            self.assertEqual([request['method'] for request in configured], ['GET', 'POST'])
        self.assertEqual(auth.validate_evidence(evidence, False), [])
        self.assertTrue(auth.validate_evidence(evidence, True))

    def test_actual_parser_before_auth_or_business_counter_drift_never_passes(self):
        for defect in ('parse_before_auth', 'counter_drift'):
            with self.subTest(defect=defect), Fixture(defect=defect) as fixture:
                evidence = auth.probe(fixture.url, True, TOKEN, timeout=2)
                self.assertFalse(evidence['passed'])
                self.assertTrue(auth.validate_evidence(evidence, True))
                self.assertEqual(len(evidence['checks']), 6)
                if defect == 'parse_before_auth':
                    self.assertTrue(any(check['status'] == 400 for check in evidence['checks']))
                else:
                    self.assertTrue(any('actual business counters' in error for error in evidence['errors']))

    def test_cached_missing_duplicate_invented_request_and_changed_status_are_rejected(self):
        good = self.evidence()
        for defect in ('missing', 'duplicate', 'invented', 'method', 'token_count', 'header_names', 'body', 'content_type', 'status'):
            evidence = copy.deepcopy(good)
            check = evidence['checks'][-1]
            if defect == 'missing':
                evidence['checks'].pop()
            elif defect == 'duplicate':
                evidence['checks'][-1] = copy.deepcopy(evidence['checks'][0])
            elif defect == 'invented':
                check['id'] = 'invented'
            elif defect == 'method':
                check['method'] = 'GET'
            elif defect == 'token_count':
                check['token_header_count'] = 1
            elif defect == 'header_names':
                check['token_header_names'] = ['X-Conformance-Token']
            elif defect == 'body':
                check['request_body_base64'] = base64.b64encode(b'{}').decode()
            elif defect == 'content_type':
                check['content_type'] = 'text/plain'
            else:
                check['status'] = 200
            with self.subTest(defect=defect):
                self.assertTrue(auth.validate_evidence(evidence, True))

    def test_cached_counter_lifecycle_map_and_process_changes_cannot_be_hidden_by_new_baseline(self):
        good = self.evidence()
        for key, value in [('outstanding_bytes', 151), ('preparation_count', 1), ('preparation_rejected', 1),
                           ('closing', True), ('http_status_counts', {'404': 1}), ('pid', 999)]:
            evidence = copy.deepcopy(good)
            evidence['checks'][0]['after_state'][key] = value
            # Shifting every later observation and final state still cannot
            # disguise the change relative to the first actual baseline.
            for check in evidence['checks'][1:]:
                check['before_state'][key] = value
                check['after_state'][key] = value
            evidence['final_state'][key] = value
            with self.subTest(key=key):
                self.assertTrue(auth.validate_evidence(evidence, True))

    def test_incomplete_noninteger_unbalanced_or_partial_proof_never_passes(self):
        good = self.evidence()
        for defect in ('missing_state', 'boolean_count', 'unbalanced', 'flag', 'error', 'profile', 'version', 'lifecycle_type'):
            evidence = copy.deepcopy(good)
            if defect == 'missing_state':
                del evidence['checks'][0]['before_state']
            elif defect == 'boolean_count':
                evidence['checks'][0]['after_state']['admitted'] = False
            elif defect == 'unbalanced':
                evidence['checks'][0]['after_state']['admitted'] = 1
            elif defect == 'flag':
                evidence['passed'] = False
            elif defect == 'error':
                evidence['errors'] = ['partial network failure']
            elif defect == 'profile':
                evidence['enabled'] = 'true'
            elif defect == 'version':
                evidence['schema_version'] = True
            else:
                evidence['checks'][0]['after_state']['closing'] = 'false'
            with self.subTest(defect=defect):
                self.assertTrue(auth.validate_evidence(evidence, True))

    def test_overall_deadline_retains_actual_partial_baseline_and_attempt(self):
        with Fixture(defect='slow') as fixture:
            started = time.monotonic()
            evidence = auth.probe(fixture.url, True, TOKEN, timeout=.15)
            self.assertLess(time.monotonic() - started, .9)
        self.assertFalse(evidence['passed'])
        self.assertEqual(len(evidence['checks']), 1)
        self.assertIn('initial_state', evidence)
        self.assertIn('before_state', evidence['checks'][0])
        self.assertTrue(auth.validate_evidence(evidence, True))

    def test_oversized_response_and_multiworker_state_are_rejected(self):
        for defect in ('oversized', 'multiworker'):
            with self.subTest(defect=defect), Fixture(defect=defect) as fixture:
                evidence = auth.probe(fixture.url, True, TOKEN, timeout=2)
                self.assertFalse(evidence['passed'])
                self.assertTrue(evidence['errors'])
                self.assertTrue(auth.validate_evidence(evidence, True))


if __name__ == '__main__':
    unittest.main()
