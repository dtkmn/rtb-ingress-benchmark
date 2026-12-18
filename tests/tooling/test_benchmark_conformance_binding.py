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
    @unittest.skipUnless(shutil.which('k6'), 'requires the benchmark host k6 binary')
    def test_k6_selects_only_the_requested_executor(self):
        def scenario(*settings):
            args = [arg for setting in settings for arg in ('-e', setting)]
            config = subprocess.check_output(
                ['k6', 'inspect', '--execution-requirements', *args, 'k6/load-test.js'],
                cwd=MATRIX.parents[1], timeout=15)
            executor, = json.loads(config)['scenarios'].values()
            return executor

        self.assertEqual(scenario('VUS=100')['executor'], 'constant-vus')
        self.assertEqual(scenario('RATE=200')['executor'], 'constant-arrival-rate')
        ramp = scenario('TRAFFIC_RATES=20,50,100,150,50,20', 'PREALLOCATED_VUS=8')
        self.assertEqual(ramp['executor'], 'ramping-arrival-rate')
        self.assertEqual((ramp['startRate'], ramp['preAllocatedVUs'], ramp['maxVUs']), (20, 8, 8))
        self.assertEqual([s['duration'] for s in ramp['stages']], ['15s'] + ['5s', '10s'] * 5)
        self.assertEqual([s['target'] for s in ramp['stages']], [20, 50, 50, 100, 100, 150, 150, 50, 50, 20, 20])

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
            # Even an executable named k6 on PATH cannot override the approved surge installations.
            result = subprocess.run(['/bin/bash', str(MATRIX)], cwd=tmp,
                                    env=dict(env, BENCHMARK_WORKLOAD='level4', BENCHMARK_K6_BIN=str(k6)),
                                    capture_output=True, text=True, timeout=30)
            self.assertEqual(result.returncode, 2)
            self.assertIn('BENCHMARK_K6_BIN', result.stderr)
            self.assertFalse(output.exists())

    def run_matrix(self, *, cached=True, report=None, actual=None, services=('go-receiver',),
                   runtime_fail=False, strict=False, stats_fail=False, reuse_output=False, override='',
                   workload=None, local_override=False):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        if local_override:
            (root / 'docker-compose.override.yml').write_text('services: {}\n')
        (root / 'scripts').mkdir()
        shutil.copyfile(MATRIX, root / 'scripts/run-benchmark-matrix.sh')
        if workload and ('BENCHMARK_K6_HOST' in workload or 'BENCHMARK_TARGET_IP' in workload):
            (root / 'k6').mkdir()
            for name in ('remote.py', 'calibrate.mjs', 'load-test.js'):
                shutil.copyfile(MATRIX.parents[1] / 'k6' / name, root / 'k6' / name)
            # Exercise the calibration runner and its child processes without opening a socket.
            (root / 'offline.cjs').write_text("""
require('node:http').Server.prototype.listen = function (port, host) {
    require('node:assert').deepStrictEqual([port, host], [8074, process.env.BENCHMARK_TARGET_IP]);
    this.address = () => ({ port });
    this.close = () => {};
    process.nextTick(() => this.emit('listening'));
};
""")
            (root / 'ssh-result').write_text(workload.get('BINDING_SSH_RESULT', '0'))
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
    if script == 'k6/remote.py':
        sys.exit('The generator must not reuse the Python shim cached from PATH')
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
        Path(args[args.index('--output')+1]).write_text('{"aggregate":{"client_succeeded":123}}')
        event('drain_guard'); sys.exit(0)
    if script == 'scripts/collate-benchmark-results.py':
        if '--calibration' in args:
            event('calibration_check'); sys.exit(int(os.getenv('BINDING_CALIBRATION_EXIT', '0')))
        event('collate'); sys.exit(0)
    os.execv(os.environ['BINDING_REAL_PYTHON'], [os.environ['BINDING_REAL_PYTHON'], *args])
elif name == 'git':
    if args and args[0] == 'rev-parse': print('fixture-head')
elif name == 'docker':
    event('docker', args=args, gomaxprocs=os.environ.get('GOMAXPROCS'), compose_file=os.getenv('COMPOSE_FILE'))
    if args[:1] == ['version'] or args[:2] == ['compose', 'version']: print('fixture-version')
    elif args[:2] == ['context', 'inspect']: print('unix:///fixture.sock')
    elif args[:2] == ['compose', 'ps']: print(format(list(json.loads(os.environ['BINDING_ACTUAL'])).index(args[-1]), '064x'))
    elif args[:2] == ['compose', 'exec']:
        if os.getenv('BINDING_FAIL_ADMIN') in args: sys.exit(1)
        if '--describe' in args: print('Topic: bids-strict-1 PartitionCount: 1 ReplicationFactor: 1')
    elif args[:1] == ['inspect']:
        if '--format' in args:
            fmt = args[args.index('--format')+1]
            if 'NanoCpus' in fmt:
                print(os.getenv('BINDING_KAFKA_LIMITS', '2000000000 1073741824'))
            else:
                print('2026-10-15T00:00:00Z' if 'StartedAt' in fmt else 'running')
        else:
            service = list(json.loads(os.environ['BINDING_ACTUAL']))[int(args[-1], 16)]
            actual = json.loads(os.environ['BINDING_ACTUAL'])[service]
            env = [key + '=' + os.environ[key] for key in ('BENCHMARK_DELIVERY_MODE', 'BENCHMARK_KAFKA_ACKS',
                                                          'BENCHMARK_KAFKA_LINGER_MS', 'BENCHMARK_KAFKA_BATCH_BYTES')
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
    if os.getenv('BENCHMARK_K6_HOST'): event('curl', args=args)
    print('200' if '--write-out' in args else '{}')
elif name == 'node':
    if '--offsets-only' in args:
        event('offsets', count=args[args.index('--count')+1])
    elif 'BENCHMARK_K6_HOST' in os.environ or 'BENCHMARK_TARGET_IP' in os.environ:
        node = os.environ['BINDING_NODE']
        os.execv(node, [node, '--require', './offline.cjs', *args])
    elif args == ['k6/calibrate.mjs', '--print-generator']:
        print(Path.cwd() / 'selected bin' / 'k6')
    else:
        assert args == ['k6/calibrate.mjs', str(Path(os.environ['OUT_DIR']) / 'calibration')]
        assert os.environ['BENCHMARK_K6_BIN'] == str(Path.cwd() / 'selected bin' / 'k6')
        event('calibration', rates=os.environ['TRAFFIC_RATES'], gomaxprocs=os.getenv('GOMAXPROCS'))
elif name == 'ssh':
    import subprocess
    assert 'AWS_SESSION_TOKEN' not in os.environ and 'GOMAXPROCS' not in os.environ
    os.environ['BINDING_EVENTS'] = str(Path.cwd() / 'events.jsonl')
    script = sys.stdin.read()
    subprocess.run(['/bin/bash', '-n'], input=script, text=True, check=True)
    event('ssh', args=args, script=script)
    print('remote progress', file=sys.stderr)
    result = Path('ssh-result').read_text()
    if result == '255': sys.exit(255)
    if result == 'missing': sys.exit(0)
    print('{"metrics":{"http_reqs":{"count":0}}}')
    if ':8072 ' in script and 'DURATION=90s' in script: sys.exit(int(result))
elif name == 'k6':
    event('k6', base_url=os.environ['BASE_URL'], warmup='--quiet' in args, gomaxprocs=os.environ.get('GOMAXPROCS'),
          traffic=[os.environ.get(key) for key in ('TRAFFIC_RATES', 'RATE', 'DURATION', 'PREALLOCATED_VUS', 'MAX_VUS')])
    if '--quiet' not in args and os.environ['BINDING_STATS_FAIL'] == '1':
        import time
        time.sleep(0.3)  # Let the failed collector exit before the simulated run finishes.
    if '--summary-export' in args: Path(args[args.index('--summary-export')+1]).write_text('{}')
    if '--quiet' not in args: sys.exit(int(os.getenv('BINDING_K6_EXIT', '0')))
else:
    raise RuntimeError('Unexpected stub command: ' + name)
"""
        for name in ('python3', 'git', 'docker', 'curl', 'k6', 'node', 'ssh'):
            command = commands / name
            command.write_text('#!' + sys.executable + '\n' + stub)
            command.chmod(0o755)
        env = {key: value for key, value in os.environ.items()
               if not key.startswith('BENCHMARK_') and key not in ('HTTP_SERVER_WORKERS', 'GOMAXPROCS', 'QUARKUS_HTTP_IO_THREADS',
                                                                  'TRAFFIC_RATES', 'VUS', 'RATE', 'MAX_VUS', 'PREALLOCATED_VUS',
                                                                  'COMPOSE_FILE', 'COMPOSE_PATH_SEPARATOR')}
        env.update(PATH=str(commands) + os.pathsep + env['PATH'], OUT_DIR=str(output), BUILD_IMAGES='0',
                   REPEATS='1', WARMUP_DURATION='1s', DURATION='1s', BENCHMARK_PRESET='custom',
                   BENCHMARK_DELIVERY_MODE='http-only', BENCHMARK_FAIRNESS_PROFILE='fixed-envelope',
                   BENCHMARK_SERVICES=' '.join(services), BENCHMARK_CONFORMANCE_REPORT=str(report_path) if cached else '',
                   BINDING_EVENTS=str(events), BINDING_REPORT=json.dumps(report), BINDING_ACTUAL=json.dumps(actual),
                   BINDING_REAL_PYTHON=sys.executable, BINDING_NODE=shutil.which('node') or '',
                   BINDING_RUNTIME_FAIL='1' if runtime_fail else '0',
                   BINDING_STATS_FAIL='1' if stats_fail else '0', BINDING_OVERRIDE=override)
        if workload:
            env.pop('DURATION')
            if workload.get('BENCHMARK_WORKLOAD') == 'level4':
                # Calibration and every window must use the selected binary, even with a different k6 on PATH.
                pinned = root / 'selected bin' / 'k6'
                pinned.parent.mkdir()
                shutil.copy2(commands / 'k6', pinned)
                (commands / 'k6').write_text('#!/bin/sh\nexit 92\n')
            env.update(workload)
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
        files = 'docker-compose.yml:network.yml'
        result, calls, output, _ = self.run_matrix(strict=True, workload={'COMPOSE_FILE': files})
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assert_go_receiver_isolated_from_k6(calls, '1')
        self.assertIn('PartitionCount: 1', (output / 'kafka-topic-describe.txt').read_text())
        self.assertEqual(sum('--describe' in e.get('args', []) for e in calls), 1)
        sequence = []
        for call in calls:
            args = call.get('args', [])
            if args[:1] == ['compose'] and args[1] != 'version':
                self.assertEqual(call['compose_file'], files + ':docker-compose.benchmark.yml')
                if args[1] == 'exec':
                    sequence.append(args[4])
                elif args[1] == 'up':
                    sequence.append(args[-1])
            elif call['kind'] in ('k6', 'collate'):
                sequence.append(call['kind'])
        self.assertEqual(sequence, ['kafka', '/scripts/create-kafka-topics.sh', 'kafka-topics',
                                    'go-receiver', 'k6', 'k6', 'kafka-broker-api-versions', 'collate'])
        self.assertIn('benchmark_preset=strict-1', (output / 'run-meta.txt').read_text())
        self.assertTrue(any(e['kind'] == 'collate' for e in calls))

    def test_failed_kafka_setup_blocks_start_and_failed_final_check_blocks_results(self):
        for command, started in [('/scripts/create-kafka-topics.sh', False), ('kafka-broker-api-versions', True)]:
            with self.subTest(command=command):
                result, calls, _, _ = self.run_matrix(strict=True, local_override=True,
                                                      workload={'BINDING_FAIL_ADMIN': command})
                self.assertNotEqual(result.returncode, 0)
                setup = next(e for e in calls if '/scripts/create-kafka-topics.sh' in e.get('args', []))
                self.assertEqual(setup['compose_file'],
                                 'docker-compose.yml:docker-compose.override.yml:docker-compose.benchmark.yml')
                self.assertEqual(any(e['kind'] == 'k6' for e in calls), started)
                self.assertEqual(any(e.get('args', [])[:2] == ['compose', 'up'] and e['args'][-1] == 'go-receiver'
                                     for e in calls), started)
                self.assertFalse(any(e['kind'] == 'collate' for e in calls))

    def test_variable_traffic_keeps_warmup_separate_and_preserves_threshold_failure(self):
        rates = '20,50,100,150,50,20'
        result, calls, output, _ = self.run_matrix(strict=True, workload=dict(
            TRAFFIC_RATES=rates, PREALLOCATED_VUS='8', MAX_VUS='12', BINDING_K6_EXIT='99'))
        self.assertEqual(result.returncode, 99, result.stdout + result.stderr)
        self.assert_go_receiver_isolated_from_k6(calls, '1')
        self.assertEqual([e['traffic'] for e in calls if e['kind'] == 'k6'],
                         [['', '20', '1s', '8', '12'], [rates, '0', '90s', '8', '12']])
        meta = (output / 'run-meta.txt').read_text().splitlines()
        self.assertIn('traffic_timing=traffic_start_ms', meta)
        for line in ('traffic_rates=' + rates, 'warmup_rate=20', 'duration=90s', 'preallocated_vus=8', 'max_vus=12'):
            self.assertIn(line, meta)
        self.assertTrue(any(e['kind'] == 'drain_guard' for e in calls))
        self.assertTrue(any(e['kind'] == 'collate' for e in calls))

    @unittest.skipUnless(shutil.which('node'), 'requires Node.js for calibration')
    def test_calibration_rejects_executable_arguments_and_unapproved_installs(self):
        with tempfile.TemporaryDirectory() as tmp:
            # Fail safely if a regression reaches a child or opens the responder.
            guard = Path(tmp) / 'guard.cjs'
            guard.write_text("""
const unexpected = () => { throw new Error('Unexpected calibration startup'); };
require('node:child_process').execFileSync = unexpected;
require('node:child_process').spawn = unexpected;
require('node:http').Server.prototype.listen = unexpected;
require('node:module').syncBuiltinESMExports();
""")
            cmd = [shutil.which('node'), '--require', str(guard), 'k6/calibrate.mjs']
            remote = dict(BENCHMARK_K6_HOST='10.0.0.2', BENCHMARK_TARGET_IP='10.0.0.3')
            for settings, args, message in [
                    ({}, [tmp, sys.executable], 'Usage:'),
                    (remote, [tmp, sys.executable], 'Usage:'),
                    (dict(BENCHMARK_K6_BIN='k6'), ['--print-generator'], 'BENCHMARK_K6_BIN'),
                    (dict(BENCHMARK_K6_BIN=sys.executable), [tmp], 'BENCHMARK_K6_BIN')]:
                with self.subTest(args=args, settings=settings):
                    result = subprocess.run([*cmd, *args], cwd=MATRIX.parents[1], env=settings,
                                            capture_output=True, text=True, timeout=5)
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn(message, result.stderr)
                    self.assertNotIn('Unexpected calibration startup', result.stderr)

    def test_level4_calibrates_then_conditions_and_warms_the_same_receiver(self):
        workload = {'BENCHMARK_WORKLOAD': 'level4', 'WARMUP_DURATION': '10s'}
        rates = '3000,3000,3000,4500,3000,3000'
        result, calls, output, _ = self.run_matrix(strict=True, workload=workload)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual([e['kind'] for e in calls if e['kind'] in ('calibration', 'calibration_check', 'gate', 'k6')],
                         ['calibration', 'calibration_check', 'gate', 'k6', 'k6', 'k6'])
        self.assertIn({'kind': 'calibration', 'rates': rates, 'gomaxprocs': None}, calls)
        self.assertEqual([e['count'] for e in calls if e['kind'] == 'offsets'], ['0', '123'])
        warm = ['', '3000', '10s', '400', '400']
        self.assertEqual([e['traffic'] for e in calls if e['kind'] == 'k6'],
                         [warm, warm, [rates, '0', '90s', '400', '400']])
        self.assertEqual(sum(e.get('args', [])[:2] == ['compose', 'up'] and e['args'][-1] == 'go-receiver'
                             for e in calls), 1)
        for name in ('condition.json', 'condition-settled.json', 'warmup.json', 'run-00-settled.json'):
            self.assertTrue((output / ('go-receiver-' + name)).is_file(), name)
        meta = (output / 'run-meta.txt').read_text().splitlines()
        for line in ('workload=level4', 'warmup_count=2', 'kafka_linger_ms=0', 'traffic_rates=' + rates):
            self.assertIn(line, meta)
        result, calls, _, _ = self.run_matrix(strict=True, workload={**workload, 'BINDING_CALIBRATION_EXIT': '1'})
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(any(e['kind'] in ('gate', 'k6') for e in calls))
        result, calls, _, _ = self.run_matrix(strict=True, workload={**workload, 'BINDING_KAFKA_LIMITS': '0 0'})
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('2 CPUs and 1 GiB', result.stderr)
        self.assertFalse(any(e['kind'] == 'k6' for e in calls))

    def test_level4_rejects_conflicting_settings_before_startup(self):
        for key, value in [('WARMUP_DURATION', '0s'), ('MAX_VUS', '500'), ('BENCHMARK_KAFKA_LINGER_MS', '10'),
                           ('TRAFFIC_RATES', '3000,3000,3000,5000,3000,3000')]:
            with self.subTest(key=key):
                result, calls, _, _ = self.run_matrix(strict=True, workload={
                    'BENCHMARK_WORKLOAD': 'level4', 'WARMUP_DURATION': '10s', key: value})
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(key, result.stderr)
                self.assertFalse(calls)

    @unittest.skipUnless(shutil.which('node'), 'requires Node.js for Level 4 calibration')
    def test_separate_generator_routes_all_five_windows_and_keeps_threshold_evidence(self):
        workload = dict(BENCHMARK_WORKLOAD='level4', WARMUP_DURATION='10s', BENCHMARK_K6_HOST='10.0.0.2',
                        BENCHMARK_TARGET_IP='10.0.0.3', AWS_SESSION_TOKEN='fixture-only', BINDING_SSH_RESULT='99',
                        BENCHMARK_K6_BIN='ignored-on-target')
        result, calls, output, _ = self.run_matrix(strict=True, workload=workload)
        self.assertEqual(result.returncode, 99, result.stdout + result.stderr)
        self.assertFalse(any(e['kind'] == 'k6' for e in calls))
        self.assertTrue(any(e['kind'] == 'collate' for e in calls))
        self.assertTrue(any(e['kind'] == 'curl' and 'http://localhost:8072/benchmark/state' in e['args'] for e in calls))
        remote = [e for e in calls if e['kind'] == 'ssh']
        self.assertEqual(len(remote), 5)
        for call, port, duration in zip(remote, [8074, 8074, 8072, 8072, 8072], [10, 90, 10, 10, 90]):
            self.assertIn('ubuntu@10.0.0.2', call['args'])
            self.assertIn(f'BASE_URL=http://10.0.0.3:{port} DURATION={duration}s', call['script'])
            self.assertIn('PREALLOCATED_VUS=400 MAX_VUS=400', call['script'])
            self.assertNotIn('fixture-only', str(call))
        for subdir in (output, output / 'calibration'):
            self.assertIn('generator=external', (subdir / 'run-meta.txt').read_text().splitlines())
        self.assertIn('remote progress', (output / 'go-receiver-run-01.txt').read_text())
        self.assertIn('metrics', json.loads((output / 'go-receiver-run-01-summary.json').read_text()))
        self.assertEqual((output / 'go-receiver-run-01-summary.exit').read_text().strip(), '99')
        self.assertEqual((output / 'calibration/calibration-warmup.exit').read_text().strip(), '0')

    @unittest.skipUnless(shutil.which('node'), 'requires Node.js for Level 4 calibration')
    def test_separate_generator_failure_never_falls_back_to_local_k6(self):
        workload = dict(BENCHMARK_WORKLOAD='level4', WARMUP_DURATION='10s', BENCHMARK_K6_HOST='10.0.0.2',
                        BENCHMARK_TARGET_IP='10.0.0.3')
        for failure in ('255', 'missing'):
            with self.subTest(failure=failure):
                result, calls, output, _ = self.run_matrix(strict=True, workload=dict(workload, BINDING_SSH_RESULT=failure))
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(sum(e['kind'] == 'ssh' for e in calls), 1)
                self.assertFalse(any(e['kind'] in ('k6', 'gate', 'collate') for e in calls))
                self.assertFalse((output / 'calibration/calibration-warmup.json').exists())

    def test_separate_generator_rejects_leftover_summary_before_connecting(self):
        with tempfile.TemporaryDirectory() as tmp:
            summary = Path(tmp) / 'go-receiver-run-01-summary.json'
            summary.write_text('earlier summary')
            env = dict(PATH=tmp, BENCHMARK_K6_HOST='10.0.0.2', BENCHMARK_TARGET_IP='10.0.0.3',
                       DURATION='90s', RATE='0', TRAFFIC_RATES='3000,3000,3000,4500,3000,3000')
            result = subprocess.run([sys.executable, 'k6/remote.py', '8072', str(summary)], cwd=MATRIX.parents[1],
                                    env=env, capture_output=True, text=True, timeout=5)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn('Refusing to reuse', result.stderr)
            self.assertEqual(summary.read_text(), 'earlier summary')

    def test_separate_generator_requires_distinct_private_ips_before_startup(self):
        for target in ('', '127.0.0.1', '10.0.0.2', '10.0.0.3;false', '203.0.113.1'):
            with self.subTest(target=target):
                result, calls, _, _ = self.run_matrix(strict=True, workload=dict(
                    BENCHMARK_WORKLOAD='level4', WARMUP_DURATION='10s',
                    BENCHMARK_K6_HOST='10.0.0.2', BENCHMARK_TARGET_IP=target))
                self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
                self.assertFalse(calls)

    def test_invalid_traffic_stops_before_startup(self):
        for change in (dict(TRAFFIC_RATES='1,2,3'), dict(TRAFFIC_RATES='1,2,0,4,2,1'),
                       dict(VUS='100'), dict(RATE='1'), dict(K6_VUS='1'), dict(DURATION='30s'), dict(MAX_VUS='2')):
            with self.subTest(change=change):
                result, calls, output, _ = self.run_matrix(workload={'TRAFFIC_RATES': '1,2,3,4,2,1', **change})
                self.assertEqual(result.returncode, 2)
                self.assertFalse(calls)
                self.assertFalse(output.exists())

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
                self.assertFalse(any(e.get('args', [])[:2] == ['compose', 'exec'] for e in calls))
                self.assertFalse(any('docker-compose.benchmark.yml' in (e.get('compose_file') or '') for e in calls))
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
