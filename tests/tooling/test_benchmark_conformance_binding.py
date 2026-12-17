"""Exercise the checkout and matrix without starting containers or load."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest


MATRIX = Path(__file__).resolve().parents[2] / 'scripts/run-benchmark-matrix.sh'
APPROVED = 'sha256:' + 'a' * 64
REPLACEMENT = 'sha256:' + 'b' * 64


class ImageBindingTests(unittest.TestCase):
    def test_checkout_validates_with_real_gate_and_no_engine(self):
        # Mocking Python below would hide a missing gate or one of its helpers.
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp) / 'output'
            k6 = Path(tmp) / 'k6'
            k6.write_text('#!/bin/sh\nexit 99\n')
            k6.chmod(0o700)
            env = {key: os.environ[key] for key in ('HOME', 'PATH', 'DOCKER_CONFIG') if key in os.environ}
            env.update(PATH=tmp + os.pathsep + env['PATH'], DOCKER_HOST=f'unix://{tmp}/offline.sock',
                       COMPOSE_ENV_FILES=os.devnull, BENCHMARK_VALIDATE_ONLY='1', OUT_DIR=str(output))
            for mode in ('confirm', 'enqueue', 'http-only'):
                result = subprocess.run(['/bin/bash', str(MATRIX)], cwd=tmp,
                                        env=dict(env, BENCHMARK_DELIVERY_MODE=mode),
                                        capture_output=True, text=True, timeout=30)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertIn(f'preset=strict-1 fairness_profile=strict-1 delivery_mode={mode} acks=1', result.stdout)
                self.assertEqual(result.stdout.split('services=')[-1].split(), [
                    'quarkus-receiver', 'quarkus-receiver-native', 'go-receiver', 'rust-receiver',
                    'python-receiver', 'spring-receiver', 'node-receiver'])
            result = subprocess.run(['/bin/bash', str(MATRIX)], cwd=tmp,
                                    env=dict(env, BENCHMARK_PRESET='custom', BENCHMARK_DELIVERY_MODE='enqueue'),
                                    capture_output=True, text=True, timeout=30)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertIn('fairness_profile=fixed-envelope delivery_mode=enqueue acks=0', result.stdout)
            self.assertIn('spring-virtual-receiver', result.stdout)
            self.assertFalse(output.exists())

    def run_matrix(self, *, cached=True, report=None, actual=None, services=('go-receiver',),
                   runtime_fail=False, strict=False, stats_fail=False, reuse_output=False, override=''):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        (root / 'scripts').mkdir()
        shutil.copyfile(MATRIX, root / 'scripts/run-benchmark-matrix.sh')
        commands = root / 'bin'
        commands.mkdir()
        events = root / 'events.jsonl'
        output = root / 'output'
        if reuse_output:
            output.mkdir()
            (output / 'run-meta.txt').write_text('previous run')
        report_path = root / 'cached-report.json'
        if report is None:
            report = {'schema_version': 1, 'status': 'pass', 'passed': True,
                      'images': {service: {'id': APPROVED} for service in services}}
        report_path.write_text(json.dumps(report))
        actual = actual or {service: APPROVED for service in services}
        stub = """import json, os, sys
from pathlib import Path
name = Path(sys.argv[0]).name
args = sys.argv[1:]
def event(kind, **extra):
    with open(os.environ['BINDING_EVENTS'], 'a') as stream:
        stream.write(json.dumps({'kind': kind, **extra}) + '\\n')
if name == 'python3':
    script = args[1] if args[:1] == ['-m'] else args[0]
    if script == 'scripts.lib.run_conformance_gate':
        event('gate', args=args)
        if '--output' in args:
            out = Path(args[args.index('--output') + 1]); out.mkdir(parents=True, exist_ok=True)
            (out / 'summary.json').write_text(os.environ['BINDING_REPORT'])
        sys.exit(0)
    if script == 'scripts.lib.capture_receiver_runtime':
        event('runtime_capture'); Path(args[args.index('--output')+1]).write_text('{}'); sys.exit(0)
    if script == 'scripts.lib.validate_receiver_runtime':
        event('runtime_guard'); sys.exit(int(os.environ['BINDING_RUNTIME_FAIL']))
    if script == 'scripts.lib.validate_receiver_drain':
        event('drain_guard'); sys.exit(0)
    if script == 'scripts/collate-benchmark-results.py':
        event('collate'); sys.exit(0)
    os.execv(os.environ['BINDING_REAL_PYTHON'], [os.environ['BINDING_REAL_PYTHON'], *args])
elif name == 'git':
    if args and args[0] == 'rev-parse': print('fixture-head')
elif name == 'docker':
    event('docker', args=args, gomaxprocs=os.environ.get('GOMAXPROCS'))
    if args[:1] == ['version'] or args[:2] == ['compose', 'version']: print('fixture-version')
    elif args[:2] == ['context', 'inspect']: print('unix:///fixture.sock')
    elif args[:2] == ['compose', 'ps']: print(format(list(json.loads(os.environ['BINDING_ACTUAL'])).index(args[-1]), '064x'))
    elif args[:2] == ['compose', 'exec']:
        if '--list' in args: print('bids-strict-1')
        if '--describe' in args: print('Topic: bids-strict-1 PartitionCount: 1 ReplicationFactor: 1')
    elif args[:1] == ['inspect']:
        if '--format' in args:
            print('2026-10-15T00:00:00Z' if 'StartedAt' in args[args.index('--format')+1] else 'running')
        else:
            service = list(json.loads(os.environ['BINDING_ACTUAL']))[int(args[-1], 16)]
            actual = json.loads(os.environ['BINDING_ACTUAL'])[service]
            env = [key + '=' + os.environ[key] for key in ('BENCHMARK_DELIVERY_MODE', 'BENCHMARK_KAFKA_ACKS')
                   if key != os.environ['BINDING_OVERRIDE']]
            print(json.dumps([{'Id': 'c'*64, 'Image': actual,
                               'Config': {'Env': env, 'Image': 'benchmark-local:stable-tag'}, 'State': {'Status': 'running'}}]))
    elif args[:1] == ['stats']:
        print('{}')
        if os.environ['BINDING_STATS_FAIL'] == '1': sys.exit(42)
        import signal
        signal.alarm(5)
        signal.pause()
elif name == 'curl':
    print('200' if '--write-out' in args else '{}')
elif name == 'k6':
    event('k6', base_url=os.environ['BASE_URL'], warmup='--quiet' in args, gomaxprocs=os.environ.get('GOMAXPROCS'))
    if '--quiet' not in args and os.environ['BINDING_STATS_FAIL'] == '1':
        import time
        time.sleep(0.3)  # Let the failed collector exit before the simulated run finishes.
    if '--summary-export' in args: Path(args[args.index('--summary-export')+1]).write_text('{}')
else:
    raise RuntimeError('Unexpected stub command: ' + name)
"""
        for name in ('python3', 'git', 'docker', 'curl', 'k6'):
            command = commands / name
            command.write_text('#!' + sys.executable + '\n' + stub)
            command.chmod(0o755)
        env = {key: value for key, value in os.environ.items()
               if not key.startswith('BENCHMARK_') and key not in ('HTTP_SERVER_WORKERS', 'GOMAXPROCS', 'QUARKUS_HTTP_IO_THREADS')}
        env.update(PATH=str(commands) + os.pathsep + env['PATH'], OUT_DIR=str(output), BUILD_IMAGES='0',
                   REPEATS='1', WARMUP_DURATION='1s', DURATION='1s', BENCHMARK_PRESET='custom',
                   BENCHMARK_DELIVERY_MODE='http-only', BENCHMARK_FAIRNESS_PROFILE='fixed-envelope',
                   BENCHMARK_SERVICES=' '.join(services), BENCHMARK_CONFORMANCE_REPORT=str(report_path) if cached else '',
                   BINDING_EVENTS=str(events), BINDING_REPORT=json.dumps(report), BINDING_ACTUAL=json.dumps(actual),
                   BINDING_REAL_PYTHON=sys.executable, BINDING_RUNTIME_FAIL='1' if runtime_fail else '0',
                   BINDING_STATS_FAIL='1' if stats_fail else '0', BINDING_OVERRIDE=override)
        if strict:
            for key in ('BENCHMARK_PRESET', 'BENCHMARK_DELIVERY_MODE', 'BENCHMARK_FAIRNESS_PROFILE'):
                del env[key]
            env['BINDING_ACTUAL'] = json.dumps({**actual, 'kafka': APPROVED})
        result = subprocess.run(['/bin/bash', str(root / 'scripts/run-benchmark-matrix.sh')], env=env,
                                capture_output=True, text=True, timeout=20)
        calls = [json.loads(line) for line in events.read_text().splitlines()] if events.exists() else []
        return result, calls, output, report_path

    def assert_go_receiver_isolated_from_k6(self, calls, expected):
        launches = [e['gomaxprocs'] for e in calls if e['kind'] == 'docker'
                    and e['args'][:2] == ['compose', 'up'] and e['args'][-1] == 'go-receiver']
        self.assertEqual(launches, [expected])
        self.assertEqual([(e['warmup'], e['gomaxprocs']) for e in calls if e['kind'] == 'k6'],
                         [(True, None), (False, None)])

    def test_default_confirm_uses_one_topic_description_for_validation_and_evidence(self):
        result, calls, output, _ = self.run_matrix(strict=True)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assert_go_receiver_isolated_from_k6(calls, '1')
        self.assertIn('PartitionCount: 1', (output / 'kafka-topic-describe.txt').read_text())
        self.assertEqual(sum('--describe' in e.get('args', []) for e in calls), 1)
        self.assertIn('benchmark_preset=strict-1', (output / 'run-meta.txt').read_text())
        self.assertTrue(any(e['kind'] == 'collate' for e in calls))

    def test_timed_mode_and_acks_must_match_before_warmup(self):
        for key in ('BENCHMARK_DELIVERY_MODE', 'BENCHMARK_KAFKA_ACKS'):
            result, calls, _, _ = self.run_matrix(strict=True, override=key)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn(key, result.stderr)
            self.assertFalse(any(e['kind'] == 'k6' for e in calls))

    def test_reused_output_cannot_overwrite_an_earlier_run(self):
        result, calls, output, _ = self.run_matrix(reuse_output=True)
        self.assertEqual(result.returncode, 2)
        self.assertIn('fresh OUT_DIR', result.stderr)
        self.assertEqual((output / 'run-meta.txt').read_text(), 'previous run')
        self.assertEqual(calls, [])

    def test_collector_failure_stops_before_ranking(self):
        result, calls, _, _ = self.run_matrix(stats_fail=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('docker stats', result.stderr)
        self.assertFalse(any(e['kind'] == 'collate' for e in calls))
        stops = [e['args'] for e in calls if e.get('args', [])[:2] == ['compose', 'stop']]
        self.assertEqual(stops, [['compose', 'stop', 'go-receiver']])

    def test_cached_and_new_reports_bind_actual_image_before_warmup(self):
        for cached in (True, False):
            with self.subTest(cached=cached):
                result, calls, output, report_path = self.run_matrix(cached=cached)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                binding = json.loads((output / 'go-receiver-conformance-image-binding.json').read_text())
                self.assertTrue(binding['passed'])
                self.assertEqual(binding['actual_image_id'], APPROVED)
                self.assertEqual(binding['expected_image_id'], APPROVED)
                expected_report = report_path if cached else output / 'conformance/summary.json'
                self.assertEqual(binding['conformance_report'], str(expected_report.resolve()))
                self.assertIn('conformance_report=' + str(expected_report), (output / 'run-meta.txt').read_text())
                self.assert_go_receiver_isolated_from_k6(calls, '2')
                self.assertLess(next(i for i, e in enumerate(calls) if e['kind'] == 'runtime_guard'),
                                next(i for i, e in enumerate(calls) if e['kind'] == 'k6'))

    def test_same_tag_but_replaced_actual_image_blocks_both_paths(self):
        for cached in (True, False):
            with self.subTest(cached=cached):
                result, calls, output, _ = self.run_matrix(cached=cached, actual={'go-receiver': REPLACEMENT})
                self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
                self.assertIn('actual container is not bound', result.stderr)
                self.assertFalse(any(e['kind'] in ('k6', 'runtime_capture') for e in calls))
                binding = json.loads((output / 'go-receiver-conformance-image-binding.json').read_text())
                self.assertFalse(binding['passed'])
                self.assertEqual(binding['actual_image_id'], REPLACEMENT)

    def test_missing_report_identity_and_missing_actual_identity_fail_closed(self):
        broken = [({'schema_version': 1, 'passed': True, 'status': 'pass', 'images': {}}, APPROVED),
                  ({'schema_version': 1, 'passed': True, 'status': 'pass', 'images': {'go-receiver': {}}}, APPROVED),
                  ({'schema_version': 1, 'passed': True, 'status': 'pass', 'images': {'go-receiver': {'id': 'stable-tag'}}}, APPROVED),
                  (None, None)]
        for report, image in broken:
            with self.subTest(report=report, image=image):
                result, calls, output, _ = self.run_matrix(report=report, actual={'go-receiver': image})
                self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
                self.assertFalse(any(e['kind'] == 'k6' for e in calls))
                self.assertFalse(json.loads((output / 'go-receiver-conformance-image-binding.json').read_text())['passed'])

    def test_each_started_lane_is_checked_before_its_own_warmup(self):
        result, calls, output, _ = self.run_matrix(services=('go-receiver', 'node-receiver'),
                                                 actual={'go-receiver': APPROVED, 'node-receiver': REPLACEMENT})
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertTrue(json.loads((output / 'go-receiver-conformance-image-binding.json').read_text())['passed'])
        self.assertFalse(json.loads((output / 'node-receiver-conformance-image-binding.json').read_text())['passed'])
        self.assertEqual([e['base_url'] for e in calls if e['kind'] == 'k6'], ['http://localhost:8072'] * 2)

    def test_image_match_does_not_bypass_effective_runtime_guard(self):
        result, calls, output, _ = self.run_matrix(runtime_fail=True)
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertTrue(json.loads((output / 'go-receiver-conformance-image-binding.json').read_text())['passed'])
        self.assertIn('effective configuration', result.stderr)
        self.assertTrue(any(e['kind'] == 'runtime_guard' for e in calls))
        self.assertFalse(any(e['kind'] == 'k6' for e in calls))


if __name__ == '__main__':
    unittest.main()
