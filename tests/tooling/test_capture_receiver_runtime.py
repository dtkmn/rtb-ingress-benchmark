"""Exercise bounded F4 collection against small owned loopback HTTP fixtures."""
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from scripts.lib import capture_receiver_runtime as collector


def snapshot(pid):
    return {'runtime': {'pid': pid}, 'marker': f'worker-{pid}'}


def state(**fields):
    return dict(outstanding=0, outstanding_bytes=0, preparation_count=0, admission_undecided=0) | fields


class RuntimeFixture:
    """Finite fixture responses; after the supplied sequence, repeat its last item."""
    def __init__(self, responses):
        self.responses = responses
        self.requests = 0
        self.stop = threading.Event()
        fixture = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                if self.path != '/benchmark/runtime':
                    self.send_error(404)
                    return
                index = fixture.requests
                fixture.requests += 1
                kind, value = fixture.responses[min(index, len(fixture.responses) - 1)]
                if kind == 'redirect':
                    self.send_response(302)
                    self.send_header('Location', '/benchmark/runtime')
                    self.end_headers()
                    return
                if kind == 'slow_headers':
                    fixture.stop.wait(2)
                body = value if isinstance(value, bytes) else json.dumps(value).encode()
                try:
                    self.send_response(200)
                    self.send_header('Content-Type', 'application/json')
                    self.send_header('Content-Length', str(len(body)))
                    self.end_headers()
                    if kind == 'trickle':
                        # Each byte arrives before the socket timeout. The complete
                        # document takes much longer than the overall capture budget.
                        for byte in body:
                            if fixture.stop.wait(.015):
                                break
                            self.wfile.write(bytes([byte]))
                            self.wfile.flush()
                    else:
                        self.wfile.write(body)
                except (BrokenPipeError, ConnectionResetError, OSError):
                    # Deadline cancellation can close the owned client first.
                    pass

        self.server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        self.server.daemon_threads = True
        self.thread = threading.Thread(
            target=lambda: self.server.serve_forever(poll_interval=.01), daemon=True)
        self.base_url = f'http://127.0.0.1:{self.server.server_address[1]}'

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *args):
        self.stop.set()
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=1)


class RuntimeCaptureTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.output = Path(self.directory.name) / 'runtime.json'

    def saved(self):
        return json.loads(self.output.read_text())

    def test_settled_waits_for_each_routed_worker_and_keeps_full_state(self):
        first = state(pid=11, scope='worker_process', admitted=2, client_succeeded=2)
        second = state(pid=22, scope='worker_process', admitted=1, client_succeeded=1)
        pending = dict(first, outstanding=1, outstanding_bytes=10, client_succeeded=1)
        with patch.object(collector.http.client, 'HTTPConnection') as connection:
            response = connection.return_value.getresponse.return_value.__enter__.return_value
            response.status = 200
            response.read.side_effect = [json.dumps(s).encode() for s in (pending, second, second, first)]
            collector.capture('http://localhost:8072', 2, self.output, timeout=2, settled=True)
            self.assertEqual(connection.call_count, 4)
            connection.return_value.request.assert_called_with('GET', '/benchmark/state')
        self.assertEqual(self.saved(), [first, second])

    def test_settled_accepts_one_shared_registry_only_after_credits_return(self):
        final = state(reserved_records=0, reserved_bytes=0)
        with patch.object(collector, 'fetch', side_effect=[final | {key: 1} for key in final] + [final]):
            collector.capture('http://localhost:8072', 1, self.output, timeout=2, settled=True)
        self.assertEqual(self.saved(), [final])

    def test_settled_rejects_invalid_counts_or_missing_worker_identity(self):
        for workers, value in ((2, state()), (1, state(scope='worker_process')),
                               (1, state(pid=True)), (1, state(outstanding=False)), (1, {})):
            with self.subTest(value=value), patch.object(collector, 'fetch', return_value=value):
                with self.assertRaises(RuntimeError):
                    collector.capture('http://localhost:8072', workers, self.output, timeout=1, settled=True)

    def test_unsettled_worker_times_out_and_preserves_last_state(self):
        pending = state(outstanding=1)
        with patch.object(collector, 'fetch', return_value=pending) as fetch:
            with self.assertRaisesRegex(RuntimeError, 'settled'):
                collector.capture('http://localhost:8072', 1, self.output, timeout=.05, settled=True)
            self.assertLessEqual(fetch.call_count, 2)
        self.assertEqual(self.saved(), [pending])

    def deadline_failure(self, fixture, workers=1):
        started = time.monotonic()
        with self.assertRaises(RuntimeError):
            collector.capture(fixture.base_url, workers, self.output, timeout=.15)
        # Wide scheduling margin, still shorter than either slow fixture. This
        # checks collection completion, independently of the daemon reader's exit.
        self.assertLess(time.monotonic() - started, .9)

    def test_complete_two_worker_capture_passes_and_sorts_saved_evidence(self):
        first, second = snapshot(22), snapshot(11)
        with RuntimeFixture([('json', first), ('json', second)]) as fixture:
            result = collector.capture(fixture.base_url + '/', 2, self.output, timeout=2)
            self.assertEqual(fixture.requests, 2)
        self.assertEqual(result, [second, first])
        self.assertEqual(self.saved(), result)

    def test_duplicate_pid_cannot_fill_missing_worker_and_partial_evidence_remains(self):
        only_worker = snapshot(11)
        with RuntimeFixture([('json', only_worker)]) as fixture:
            self.deadline_failure(fixture, workers=2)
            self.assertGreaterEqual(fixture.requests, 2)
        self.assertEqual(self.saved(), [only_worker])

    def test_missing_or_invalid_pid_rejects_without_losing_previous_worker(self):
        first = snapshot(11)
        for pid in (None, True, 0, -1):
            with self.subTest(pid=pid):
                bad = {'runtime': {}} if pid is None else {'runtime': {'pid': pid}}
                with RuntimeFixture([('json', first), ('json', bad)]) as fixture:
                    with self.assertRaisesRegex(RuntimeError, 'process identity'):
                        collector.capture(fixture.base_url, 2, self.output, timeout=2)
                self.assertEqual(self.saved(), [first])

    def test_slow_response_cannot_hold_collector_past_overall_deadline(self):
        with RuntimeFixture([('slow_headers', snapshot(11))]) as fixture:
            self.deadline_failure(fixture)
        self.assertEqual(self.saved(), [])

    def test_runtime_redirect_is_never_followed(self):
        with RuntimeFixture([('redirect', None), ('json', snapshot(11))]) as fixture:
            with self.assertRaisesRegex(RuntimeError, '302'):
                collector.capture(fixture.base_url, 1, self.output, timeout=2)
            self.assertEqual(fixture.requests, 1)
        self.assertEqual(self.saved(), [])

    def test_trickling_response_cannot_extend_deadline_and_partial_evidence_remains(self):
        first = snapshot(11)
        trickle = {**snapshot(22), 'padding': 'x' * 100}
        with RuntimeFixture([('json', first), ('trickle', trickle)]) as fixture:
            self.deadline_failure(fixture, workers=2)
        self.assertEqual(self.saved(), [first])

    def test_oversized_response_rejected_before_json_parse_and_partial_evidence_remains(self):
        first = snapshot(11)
        oversized = b'x' * (collector.MAX_RESPONSE_BYTES + 1)
        with RuntimeFixture([('json', first), ('json', oversized)]) as fixture:
            with self.assertRaisesRegex(RuntimeError, '1 MiB evidence bound'):
                collector.capture(fixture.base_url, 2, self.output, timeout=2)
        self.assertEqual(self.saved(), [first])


if __name__ == '__main__':
    unittest.main()
