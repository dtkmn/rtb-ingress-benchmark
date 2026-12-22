#!/usr/bin/env python3
"""Run F5 against actual images in an owned, isolated Compose project.

Default coverage is eight lanes/all three modes. No timed load is generated.
The same tagged images can subsequently be used by the benchmark matrix.
"""
import argparse
import base64
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
import copy
import datetime
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import socket
import subprocess
import sys
import time
import threading
import uuid

from . import benchmark_inputs as inputs
from . import conformance_auth as auth
from . import validate_receiver_drain as drain
from . import validate_receiver_faults as faults
from . import validate_receiver_parity as parity
from . import validate_receiver_runtime as runtime

ROOT = Path(__file__).resolve().parents[2]
SERVICES = ('quarkus-receiver', 'quarkus-receiver-native', 'go-receiver', 'rust-receiver',
            'python-receiver', 'spring-receiver', 'spring-virtual-receiver', 'node-receiver')
MODES = ('http-only', 'confirm', 'enqueue')
SOURCE_LABEL = 'io.rtb.conformance.source-sha256'
GATE_FILES = ('scripts/lib/run_conformance_gate.py', 'scripts/lib/benchmark_inputs.py', 'scripts/lib/validate_receiver_faults.py',
              'scripts/run-benchmark-matrix.sh', 'scripts/create-kafka-topics.sh',
              'docker-compose.yml', 'docker-compose.benchmark.yml',
              'scripts/lib/validate_receiver_parity.py', 'scripts/lib/validate_receiver_runtime.py',
              'scripts/lib/capture_receiver_runtime.py', 'scripts/lib/validate_receiver_drain.py',
              'scripts/lib/read-kafka-records.mjs', 'tests/conformance/corpus.json',
              'scripts/lib/conformance_auth.py',
              'tests/conformance/fault-adapter-protocol.md', 'schema/rtb-receiver-v1.schema.json',
              'docs/BENCHMARK_CONTRACT.md')


def stamp():
    return datetime.datetime.now(datetime.timezone.utc).isoformat()


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def fingerprint(paths):
    return hashlib.sha256(json.dumps({str(p.relative_to(ROOT)): sha(p) for p in sorted(paths)},
                                    sort_keys=True, separators=(',', ':')).encode()).hexdigest()


def gate_fingerprint():
    return fingerprint([ROOT / f for f in GATE_FILES])


def service_fingerprint(service):
    directory = ROOT / 'services' / ('quarkus-receiver' if service == 'quarkus-receiver-native' else service)
    names = subprocess.check_output(['git', 'ls-files', '--cached', '--others', '--exclude-standard', '-z',
                                     str(directory.relative_to(ROOT))], cwd=ROOT).decode().split('\0')
    paths = [ROOT / n for n in names if n and (ROOT / n).is_file()]
    if not paths:
        raise ValueError('Missing receiver source context ' + service)
    if directory.name == 'quarkus-receiver':
        paths.append(ROOT / 'services/quarkus-parent/pom.xml')
    if service == 'quarkus-receiver-native':
        paths.append(ROOT / 'services/quarkus-parent/native-compatibility.properties')
    return fingerprint(paths)


def command(args, output=None, timeout=90, env=None, check=True):
    result = subprocess.run(args, cwd=ROOT, capture_output=True, text=True, timeout=timeout, env=env)
    combined = result.stdout + result.stderr
    if output:
        output.write_text(combined)
    if check and result.returncode:
        raise RuntimeError(' '.join(args[:5]) + ': ' + combined[-2000:])
    return result


def json_command(args):
    return json.loads(command(args).stdout)


def receiver_config(services):
    # Plain Compose startup intentionally leaves every receiver offline.
    selected = [name for name in runtime.LANES if name in services]
    if not selected or len(selected) != len(services):
        raise ValueError('Expected distinct, known benchmark receivers')
    return json_command(['docker', 'compose', 'config', '--format', 'json', 'kafka', *selected])


def receiver_envelope(config, services):
    lanes = config['services']
    return {name: {
        'cpus': lanes[name]['cpus'],
        'memory_bytes': int(lanes[name]['mem_limit']),
        'native_command': lanes[name].get('command') if name == 'quarkus-receiver-native' else None,
    } for name in services}


def unused_port():
    with socket.socket() as sock:
        sock.bind(('127.0.0.1', 0))
        return sock.getsockname()[1]


def request(base_url, path, token=None):
    import http.client
    host, port = inputs.receiver_address(base_url)
    client = http.client.HTTPConnection(host, port, timeout=3)
    try:
        client.request('GET', path, headers={} if token is None else {'X-Conformance-Token': token})
        response = client.getresponse()
        body = response.read(1048577)
        if len(body) > 1048576:
            raise ValueError('Receiver metadata exceeds one MiB')
        return response.status, body
    finally:
        client.close()


def image_info(service, tag):
    info = json_command(['docker', 'image', 'inspect', f'{service}:{tag}'])
    if len(info) != 1:
        raise ValueError('One immutable image is required')
    return info[0]


def require_offsets(offsets, end):
    if (not isinstance(offsets, list) or len(offsets) != 1 or type(offsets[0].get('partition')) is not int
            or offsets[0]['partition'] != 0 or str(offsets[0].get('offset')) != str(end)
            or str(offsets[0].get('high')) != str(end) or str(offsets[0].get('low')) != '0'):
        raise AssertionError('Fresh single-partition actual broker offsets differ')


def profile_acks(mode):
    """Only an enqueue run overrides the gate's standard leader acknowledgements."""
    if mode == 'http-only':
        return '0'
    if mode != 'enqueue' or os.environ.get('BENCHMARK_DELIVERY_MODE', '').lower() != 'enqueue':
        return '1'
    value = (os.environ.get('BENCHMARK_KAFKA_ACKS') or '1').lower()
    value = {'none': '0', 'leader': '1', '-1': 'all'}.get(value, value)
    if value not in ('0', '1', 'all'):
        raise ValueError('Expected BENCHMARK_KAFKA_ACKS=0, 1 or all for enqueue')
    return value


def verify_profile_evidence(item, service, mode, faults_enabled, image_id, budget):
    """Re-run validators over retained observations, including records and teardown."""
    info, snapshots = item['runtime_inspection'], item['runtime_snapshots']
    if info.get('Image') != image_id or info.get('Id') != item['container_id']:
        raise AssertionError('Runtime container/image identity differs')
    entries = info['Config'].get('Env', [])
    env = dict(entry.split('=', 1) for entry in entries if '=' in entry)
    if env.get('BENCHMARK_DELIVERY_MODE') != mode or any(s.get('delivery_mode') != mode for s in snapshots):
        raise AssertionError('Runtime delivery mode differs from the profile')
    if mode != 'http-only':
        acks = [entry for entry in entries if entry.startswith('BENCHMARK_KAFKA_ACKS=')]
        if acks != ['BENCHMARK_KAFKA_ACKS=' + profile_acks(mode)]:
            raise AssertionError('Expected one runtime Kafka acknowledgement setting matching the profile')
    if env.get('BENCHMARK_KAFKA_TOPIC') != item['topic']:
        raise AssertionError('Runtime configured topic differs from the profile')
    checked = runtime.validate(service, snapshots, [info], budget['cpus'], budget['memory_bytes'], 'fixed-envelope', conformance=faults_enabled)
    if not checked['passed']:
        raise AssertionError('Runtime replay rejected: ' + '; '.join(checked['errors']))
    errors = auth.validate_evidence(item['authorization'], enabled=faults_enabled)
    if errors:
        raise AssertionError('Authorization replay rejected: ' + '; '.join(errors))
    ended = item['terminal_inspection']
    allowed_exits = (0, 1, 143) if faults_enabled and mode != 'http-only' else (0, 143)
    if (ended.get('Image') != image_id or ended.get('Id') != item['container_id']
            or ended['State']['Running'] is not False or ended['State']['ExitCode'] not in allowed_exits):
        raise AssertionError('Actual terminal container identity/exit differs')
    terminal = drain.validate_lines(item['terminal_log'].splitlines(), 1)
    expected_format = ('java' if service.startswith(('quarkus-', 'spring-')) else
                       'go' if service == 'go-receiver' else 'node' if service == 'node-receiver' else 'python_or_rust')
    if terminal['observed_workers'] != 1 or terminal['workers'][0]['source_format'] != expected_format:
        raise AssertionError('Terminal worker format/identity differs from the actual lane')
    last_state = (item['cases'][-1]['final']['state'] if faults_enabled else item['parity_evidence']['final_state'])
    if faults.accounting(terminal['workers'][0]['snapshot']) != faults.accounting(last_state):
        raise AssertionError('Terminal accounting differs from the last actual observed pipeline ledger')
    if not faults_enabled or mode == 'http-only':
        if terminal['passed'] is not True:
            raise AssertionError('Healthy terminal drain replay rejected')
    else:
        if terminal['passed'] or terminal['observed_workers'] != 1:
            raise AssertionError('Expected fault drain did not retain its actual terminal worker')
        expiration = {'node-receiver': 'deadline_exceeded', 'python-receiver': 'timed_out',
                      'rust-receiver': 'timed_out', 'c-h2o-receiver': 'timed_out', 'go-receiver': 'incomplete'}.get(service)
        lifecycle = (r'drain_complete must be true|drain_timed_out must be false' if expected_format == 'java'
                     else r"drain_result must be settled \(observed '" + re.escape(expiration) + r"'\)")
        allowed = re.compile(r'^(?:pid:\d+|single_process): (?:'
                             r'(?:client_failed|abandoned_unknown) must be zero for a successful benchmark run \(observed \d+\)|'
                             + lifecycle + r')$')
        if not terminal['errors'] or any(not allowed.fullmatch(error) for error in terminal['errors']):
            raise AssertionError('Fault terminal log contains undeclared parser/identity/lifecycle failure')
        state = terminal['workers'][0]['snapshot']
        faults.accounting(state)
        if not (state['client_failed'] or state['abandoned_unknown']) or any(state[k] for k in ('outstanding', 'outstanding_bytes', 'preparation_count', 'admission_undecided')):
            raise AssertionError('Fault drain lacks settled terminal failed/unknown proof')
        if not faults.teardown_confirmed(state):
            raise AssertionError('Fault producer teardown unconfirmed')
    if faults_enabled:
        if mode != 'http-only':
            broker = item['broker_zero']
            offsets = broker.get('broker_offsets')
            require_offsets(offsets, 0)
            if (broker.get('topic') != item['topic'] or broker.get('expected_records') != 0
                    or broker.get('records') != [] or not isinstance(offsets, list) or not offsets
                    or len({r['partition'] for r in offsets}) != len(offsets)
                    or any(type(r['partition']) is not int or r['partition'] < 0 or str(r['offset']) != '0' for r in offsets)
                    or broker.get('error') or broker.get('crash')):
                raise AssertionError('Controlled transport accidentally reached the actual broker')
        return
    proof = item['parity_evidence']
    if (proof.get('service') != service or proof.get('mode') != mode
            or proof.get('cases') != item['cases'] or proof.get('passed') is not True
            or proof.get('topic') != (None if mode == 'http-only' else item['topic'])):
        raise AssertionError('Healthy parity profile identity differs')
    before, after = faults.accounting(proof['initial_state']), faults.accounting(proof['final_state'])
    count = 0 if mode == 'http-only' else 17
    expected_delta = {k: count if k in ('admission_candidates', 'admitted', 'client_succeeded') else 0 for k in faults.COUNTS}
    if {k: after[k] - before[k] for k in faults.COUNTS} != expected_delta or after['outstanding_bytes'] or after['preparation_count']:
        raise AssertionError('Healthy admission/delivery accounting differs')
    fixtures = [c for c in json.loads((ROOT / 'tests/conformance/corpus.json').read_text())['cases'] if c['category'] != 'fault'] + parity.boundary_cases(mode)
    records = [c['expectations'][mode]['record'] for c in fixtures if c['expectations'][mode].get('record')]
    records += [c['expectations'][mode]['record'] for c in fixtures if c['id'] == 'valid_body_65536_bytes' and c['expectations'][mode].get('record')]
    wanted = Counter((r['key'], parity.canonical(r['value'])) for r in records)
    observed = Counter()
    for record in proof.get('broker_records', []):
        if record['topic'] != item['topic']:
            raise AssertionError('Healthy actual broker topic differs')
        observed[(record['key'], parity.canonical(record['value']))] += 1
    if observed != wanted or len(proof.get('broker_records', [])) != count:
        raise AssertionError('Healthy actual broker record multiset differs')
    if mode != 'http-only':
        require_offsets(proof['initial_broker_offsets'], 0)
        require_offsets(proof['broker_offsets'], count)
    for case in item['cases']:
        raw = base64.b64decode(case['response_body_base64'], validate=True)
        if case['status'] == 200 and json.loads(raw) != {'status': 'accepted'} or case['status'] == 204 and raw:
            raise AssertionError('Healthy response body differs')


def verify_summary(report, services, images, source_digests, fingerprint_value, envelope):
    """Fail closed on partial, stale, unsupported or mismatched cached evidence."""
    errors = []
    if report.get('schema_version') != 1 or report.get('status') != 'pass' or report.get('passed') is not True:
        errors.append('Conformance report is not a successful v1 gate')
    if report.get('gate_fingerprint') != fingerprint_value:
        errors.append('Gate/corpus/contract fingerprint changed')
    if report.get('envelope') != envelope:
        errors.append('Conformance resource envelope differs')
    if report.get('cleanup', {}).get('passed') is not True:
        errors.append('Owned-resource cleanup was not verified')
    entries = report.get('profiles', [])
    corpus = json.loads((ROOT / 'tests/conformance/corpus.json').read_text())['cases']
    fault_cases = {c['id']: c for c in corpus if c['category'] == 'fault'}
    for service in services:
        if (images[service].get('Config', {}).get('Labels') or {}).get(SOURCE_LABEL) != source_digests[service]:
            errors.append(service + ': immutable image lacks matching source-context label')
        identity = report.get('images', {}).get(service, {})
        if identity.get('id') != images[service]['Id'] or identity.get('source_sha256') != source_digests[service]:
            errors.append(service + ': image/source identity changed')
        for mode in MODES:
            for kind in ('healthy', 'faults'):
                matching = [p for p in entries if p.get('service') == service and p.get('mode') == mode and p.get('kind') == kind]
                if len(matching) != 1 or matching[0].get('status') != 'pass' or matching[0].get('image_id') != images[service]['Id']:
                    errors.append(f'{service}/{mode}/{kind}: required profile missing, failed or duplicated')
                    continue
                item = matching[0]
                cases = item.get('cases')
                wanted = 64 if kind == 'healthy' else 18
                if not isinstance(cases, list) or len(cases) != wanted:
                    errors.append(f'{service}/{mode}/{kind}: wrong case denominator')
                    continue
                if len({case.get('id') for case in cases}) != wanted:
                    errors.append(f'{service}/{mode}/{kind}: duplicate/missing case identity')
                expected_fault_ids = {c['id'] for c in corpus if c['category'] == 'fault'}
                if kind == 'faults' and {c.get('id') for c in cases} != expected_fault_ids:
                    errors.append(f'{service}/{mode}: required fault coverage differs')
                healthy = {c['id']: parity.wire_status(service, c, mode) for c in corpus if c['category'] != 'fault'}
                healthy.update({c['id']: c['expectations'][mode]['status'] for c in parity.boundary_cases(mode)})
                healthy.update(valid_body_65536_bytes_chunked=200, invalid_body_65537_bytes_chunked=413)
                if kind == 'healthy' and {c.get('id') for c in cases} != set(healthy):
                    errors.append(f'{service}/{mode}: required raw HTTP coverage differs')
                for case in cases:
                    outcome = case.get('outcome')
                    allowed = kind == 'faults' and mode == 'confirm' and case.get('id') == 'fault_confirm_ack_zero'
                    if outcome == 'unsupported' and allowed:
                        evidence = case.get('startup_evidence', {})
                        try:
                            faults.verify_case_evidence(case, fault_cases[case['id']], mode, item['topic'], service, images[service]['Id'])
                        except (AssertionError, KeyError, TypeError, ValueError) as error:
                            errors.append(f'{service}: actual unsupported startup proof is invalid: {error}')
                        if not (case.get('expected_unsupported') is True and evidence.get('image_id') == images[service]['Id']
                                and evidence.get('service') == service and evidence.get('status') == 'unsupported'
                                and evidence.get('running') is False and type(evidence.get('exit_code')) is int
                                and evidence['exit_code'] != 0 and evidence.get('failure_boundary') == 'startup'
                                and str(evidence.get('acks')) == '0' and evidence.get('mode') == 'confirm'
                                and bool(evidence.get('diagnostic'))):
                            errors.append(f'{service}: unsupported startup proof is incomplete')
                    elif outcome != 'pass':
                        errors.append(f'{service}/{mode}: required case {case.get("id")} did not pass')
                    elif kind == 'healthy' and (case.get('status') != healthy.get(case.get('id'))
                                               or case.get('expected_status') != healthy.get(case.get('id'))):
                        errors.append(f'{service}/{mode}: raw case status evidence differs')
                    elif kind == 'faults' and case.get('id') in fault_cases:
                        fixture = fault_cases[case['id']]
                        expected = fixture['expectations'][mode]
                        try:
                            faults.verify_case_evidence(case, fixture, mode, item['topic'], service, images[service]['Id'])
                        except (AssertionError, KeyError, TypeError, ValueError) as error:
                            errors.append(f'{service}/{mode}/{case.get("id")}: missing/invalid fault evidence: {error}')
                try:
                    verify_profile_evidence(item, service, mode, kind == 'faults', images[service]['Id'], envelope[service])
                except (AssertionError, KeyError, TypeError, ValueError) as error:
                    errors.append(f'{service}/{mode}/{kind}: missing/invalid profile evidence: {error}')
                if kind == 'healthy' and (item.get('runtime_passed') is not True or item.get('drain_passed') is not True
                                         or item.get('observed_receiver_records') != (0 if mode == 'http-only' else 17)):
                    errors.append(f'{service}/{mode}: healthy runtime/drain/broker proof is incomplete')

    return errors


class Gate:
    def __init__(self, args):
        self.args = args
        self.save_lock = threading.Lock()
        self.out = args.output
        self.out.mkdir(parents=True, exist_ok=True)
        if any(self.out.iterdir()):
            raise ValueError('Use an empty conformance output directory for a fresh run')
        self.project = 'rtb-f5-' + uuid.uuid4().hex[:12]
        self.broker_port = unused_port()
        self.token = secrets.token_hex(24)
        self.config = receiver_config(args.services)
        self.sources = {s: service_fingerprint(s) for s in args.services}
        self.gate_sha = gate_fingerprint()
        self.envelope = receiver_envelope(self.config, args.services)
        self.report = {'schema_version': 1, 'scope': 'F5 actual built-image conformance, not performance or publication',
                       'project': self.project, 'started_utc': stamp(), 'status': 'running', 'passed': False,
                       'base_head': command(['git', 'rev-parse', 'HEAD']).stdout.strip(),
                       'gate_fingerprint': self.gate_sha, 'envelope': self.envelope,
                       'images': {}, 'profiles': [], 'errors': []}
        self.report['parallel_lanes'] = args.parallelism if hasattr(args, 'parallelism') else 1
        self.before = self.inventory()
        (self.out / 'containers-before.json').write_text(json.dumps(self.before, indent=2) + '\n')
        self.base = self.compose()
        self.file = self.out / 'compose.json'
        self.file.write_text(json.dumps(self.base, indent=2) + '\n')
        self.compose_args = ['docker', 'compose', '-p', self.project, '-f', str(self.file)]
        self.broker_started = False
        self.images = {}

    @staticmethod
    def inventory():
        raw = command(['docker', 'ps', '--format', '{{json .}}']).stdout
        return [json.loads(line) for line in raw.splitlines()]

    def compose(self):
        source = copy.deepcopy(self.config)
        source['name'] = self.project
        source['services'] = {s: source['services'][s] for s in ('kafka',) + tuple(self.args.services)}
        source['networks'] = {'default': {'name': self.project + '_default'}}
        source['volumes'] = {'kafka_data': {'name': self.project + '_kafka_data'}}
        broker = source['services']['kafka']
        # The advertised host port is random and only reachable from the host.
        broker['healthcheck']['test'] = ['CMD', 'kafka-broker-api-versions', '--bootstrap-server', 'kafka:29092']
        broker['ports'] = [{'target': 9092, 'published': str(self.broker_port), 'host_ip': '127.0.0.1', 'protocol': 'tcp'}]
        broker['environment'].update(KAFKA_ADVERTISED_LISTENERS=f'PLAINTEXT://localhost:{self.broker_port},INTERNAL://kafka:29092',
                                      BENCHMARK_KAFKA_TOPIC='f5-startup', BENCHMARK_KAFKA_TOPIC_PARTITIONS='1', KAFKA_NUM_PARTITIONS='1')
        for service in self.args.services:
            lane = source['services'][service]
            # The isolated project already contains only the selected lanes.
            lane.pop('profiles', None)
            lane['image'] = f'{service}:{self.args.image_tag}'
            lane['build'].setdefault('labels', {})[SOURCE_LABEL] = self.sources[service]
            lane['ports'] = [{'target': 8080, 'host_ip': '127.0.0.1', 'protocol': 'tcp'}]
            lane['environment'].update(BENCHMARK_DELIVERY_MODE='http-only', BENCHMARK_TELEMETRY_PROFILE='controlled',
                                      BENCHMARK_KAFKA_ACKS='0', BENCHMARK_KAFKA_LINGER_MS='0',
                                      BENCHMARK_KAFKA_BATCH_BYTES='16384', BENCHMARK_KAFKA_RETRIES='0',
                                      BENCHMARK_KAFKA_RETRY_BACKOFF_MS='100', BENCHMARK_KAFKA_REQUEST_TIMEOUT_MS='5000',
                                      BENCHMARK_KAFKA_PRODUCER_POOL_SIZE='1', HTTP_SERVER_WORKERS='1', GOMAXPROCS='1',
                                      QUARKUS_HTTP_IO_THREADS='1', BENCHMARK_PIPELINE_MAX_RECORDS='1024',
                                      BENCHMARK_PIPELINE_MAX_BYTES='16777216', BENCHMARK_PREPARATION_MAX_REQUESTS='128',
                                      BENCHMARK_HTTP_OUTCOME_TIMEOUT_MS='30000', BENCHMARK_DRAIN_TIMEOUT_MS='30000',
                                      BENCHMARK_CONFORMANCE='0', BENCHMARK_CONFORMANCE_TOKEN='')
        return source

    def save(self):
        with self.save_lock:
            temporary = self.out / 'summary.json.tmp'
            temporary.write_text(json.dumps(self.report, indent=2) + '\n')
            temporary.replace(self.out / 'summary.json')

    def build_images(self):
        for service in self.args.services:
            if self.args.build:
                print('Building conformance image:', service, flush=True)
                command(self.compose_args + ['build', service], self.out / (service + '-image-build.log'), timeout=1800)
            info = image_info(service, self.args.image_tag)
            if (info['Config'].get('Labels') or {}).get(SOURCE_LABEL) != self.sources[service]:
                raise AssertionError(service + ': image has no matching source-context label; run the gate with --build')
            if service_fingerprint(service) != self.sources[service]:
                raise AssertionError(service + ': receiver source changed during image build')
            self.images[service] = info
            self.report['images'][service] = {'id': info['Id'], 'source_sha256': self.sources[service],
                                              'tag': f'{service}:{self.args.image_tag}', 'platform': info['Os'] + '/' + info['Architecture']}
            (self.out / (service + '-image-inspection.json')).write_text(json.dumps(info, indent=2) + '\n')
            self.save()

    def profile_config(self, service, mode, faults=False, ack_zero=False):
        cfg = copy.deepcopy(self.base)
        env = cfg['services'][service]['environment']
        topic = 'f5-' + service + '-' + mode + '-' + uuid.uuid4().hex[:10]
        env.update(BENCHMARK_DELIVERY_MODE=mode, BENCHMARK_KAFKA_TOPIC=topic,
                   BENCHMARK_KAFKA_ACKS='0' if ack_zero else profile_acks(mode),
                   KAFKA_BOOTSTRAP_SERVERS='127.0.0.1:65534' if mode == 'http-only' else 'kafka:29092',
                   BENCHMARK_CONFORMANCE='1' if faults else '0',
                   BENCHMARK_CONFORMANCE_TOKEN=self.token if faults else '')
        kind = 'ack-zero' if ack_zero else 'faults' if faults else 'healthy'
        name = service + '-' + mode + '-' + kind
        file = self.out / (name + '-compose.json')
        file.write_text(json.dumps(cfg, indent=2) + '\n')
        return name, topic, cfg, ['docker', 'compose', '-p', self.project, '-f', str(file)]

    def start(self, compose, service):
        command(compose + ['up', '-d', '--no-deps', '--no-build', '--force-recreate', service])
        container = command(compose + ['ps', '-q', service]).stdout.strip()
        if not container:
            container = command(compose + ['ps', '-a', '-q', service]).stdout.strip()
        if not container:
            raise AssertionError('Created receiver container identity unavailable')
        return container

    def inspect(self, container):
        return json_command(['docker', 'inspect', container])[0]

    def logs(self, container, output):
        return command(['docker', 'logs', container], output=output).stdout

    def readiness(self, container, service):
        deadline = time.monotonic() + 120
        while True:
            info = self.inspect(container)
            if not info['State']['Running']:
                raise AssertionError('Receiver exited during readiness: ' + command(['docker', 'logs', container]).stdout[-1200:])
            ports = info['NetworkSettings']['Ports'].get('8080/tcp')
            if ports:
                url = 'http://127.0.0.1:' + ports[0]['HostPort']
                try:
                    status, _ = request(url, '/q/health' if service.startswith('quarkus-') else '/health')
                    if status == 200:
                        return url, info
                except (OSError, ValueError):
                    pass
            if time.monotonic() >= deadline:
                raise AssertionError('Receiver readiness deadline')
            time.sleep(.1)

    def create_topic(self, topic, name):
        command(self.compose_args + ['exec', '-T', 'kafka', 'kafka-topics', '--bootstrap-server', 'kafka:29092',
                                     '--create', '--topic', topic, '--partitions', '1', '--replication-factor', '1'])
        text = command(self.compose_args + ['exec', '-T', 'kafka', 'kafka-topics', '--bootstrap-server', 'kafka:29092',
                                            '--describe', '--topic', topic]).stdout
        (self.out / (name + '-topic-describe.txt')).write_text(text)
        if not re.search(r'PartitionCount:\s*1\b', text):
            raise AssertionError('Effective validation topic is not single-partition')

    def unsupported_startup(self, service):
        name, _, _, compose = self.profile_config(service, 'confirm', ack_zero=True)
        container = self.start(compose, service)
        proof = {'service': service, 'mode': 'confirm', 'acks': '0', 'image_id': self.images[service]['Id'],
                 'container_id': container, 'status': 'fail', 'failure_boundary': 'startup'}
        try:
            deadline = time.monotonic() + 30
            while True:
                info = self.inspect(container)
                if not info['State']['Running']:
                    break
                if time.monotonic() >= deadline:
                    raise AssertionError('Unsupported confirm acks=0 did not fail at startup')
                time.sleep(.1)
            logged = command(['docker', 'logs', container])
            logs = logged.stdout + logged.stderr
            (self.out / (name + '-runtime.log')).write_text(logs)
            diagnostic = next((line for line in logs.splitlines()
                               if re.search(r'confirm.*ack|ack.*confirm', line, re.I)
                               and re.search(r'requir|unsupported|invalid|must|reject|cannot|not support', line, re.I)), '')
            if info['Image'] != self.images[service]['Id'] or info['State']['ExitCode'] == 0 or not diagnostic:
                raise AssertionError('Actual failed startup lacks explicit confirm/acknowledgement rejection')
            proof.update(status='unsupported', running=False, exit_code=info['State']['ExitCode'], diagnostic=diagnostic)
            proof.update(inspection=info, runtime_log=logs)
            (self.out / (name + '-inspect.json')).write_text(json.dumps(info, indent=2) + '\n')
        except Exception as error:
            proof['error'] = str(error)
            raise
        finally:
            command(compose + ['stop', service], check=False)
            (self.out / (name + '-execution.json')).write_text(json.dumps(proof, indent=2) + '\n')
        return self.out / (name + '-execution.json')

    def profile(self, service, mode, faults=False, ack_zero_report=None):
        name, topic, cfg, compose = self.profile_config(service, mode, faults)
        item = {'name': name, 'service': service, 'mode': mode, 'kind': 'faults' if faults else 'healthy',
                'image_id': self.images[service]['Id'], 'topic': topic, 'started_utc': stamp(), 'status': 'running', 'cases': []}
        container = None
        try:
            if mode != 'http-only':
                self.create_topic(topic, name)
            elif self.broker_started:
                raise AssertionError('HTTP-only gate must precede owned broker startup')
            container = self.start(compose, service)
            url, info = self.readiness(container, service)
            if info['Image'] != self.images[service]['Id']:
                raise AssertionError('Running receiver image differs from frozen target')
            item['container_id'] = container
            inspection = self.out / (name + '-inspect.json')
            inspection.write_text(json.dumps([info], indent=2) + '\n')
            command(['docker', 'top', container, '-eo', 'pid,ppid,args'], self.out / (name + '-processes.txt'))
            runtime = self.out / (name + '-runtime.json')
            command([sys.executable, '-m', 'scripts.lib.capture_receiver_runtime', '--base-url', url,
                     '--workers', '1', '--output', str(runtime)])
            item['runtime_inspection'] = info
            item['runtime_snapshots'] = json.loads(runtime.read_text())
            item['authorization'] = auth.probe(url, enabled=faults, token=self.token)
            if auth.validate_evidence(item['authorization'], enabled=faults):
                raise AssertionError('Actual conformance authorization boundary failed')
            lane = cfg['services'][service]
            runtime_check = [sys.executable, '-m', 'scripts.lib.validate_receiver_runtime', '--service', service,
                             '--runtime', str(runtime), '--inspect', str(inspection), '--cpus', str(lane['cpus']),
                             '--memory', str(lane['mem_limit']), '--fairness-profile', 'fixed-envelope',
                             '--output', str(self.out / (name + '-runtime-validation.json'))]
            command(runtime_check + (['--conformance'] if faults else []))
            item['runtime_passed'] = True
            if faults:
                checker = [sys.executable, '-m', 'scripts.lib.validate_receiver_faults', '--base-url', url,
                           '--service', service, '--image-id', item['image_id'], '--mode', mode,
                           '--topic', topic, '--output', str(self.out / (name + '-faults.json'))]
                if ack_zero_report:
                    checker += ['--ack-zero-report', str(ack_zero_report)]
                env = dict(os.environ, BENCHMARK_CONFORMANCE_TOKEN=self.token)
                command(checker, self.out / (name + '-fault-check.log'), timeout=600, env=env)
                result = json.loads((self.out / (name + '-faults.json')).read_text())
                item['cases'] = result['cases']
                if result.get('passed') is not True:
                    raise AssertionError('Required fault profile failed')
                if mode != 'http-only':
                    # Fault transports capture intent; they must not accidentally send to Kafka.
                    command(['node', str(ROOT / 'scripts/lib/read-kafka-records.mjs'), '--bootstrap', f'localhost:{self.broker_port}',
                             '--topic', topic, '--count', '0', '--output', str(self.out / (name + '-broker-zero.json'))], timeout=20)
                    item['broker_zero'] = json.loads((self.out / (name + '-broker-zero.json')).read_text())
            else:
                if request(url, '/benchmark/conformance')[0] != 404 or request(url, '/benchmark/conformance', self.token)[0] != 404:
                    raise AssertionError('Conformance adapter reachable in ordinary image profile')
                checker = [sys.executable, '-m', 'scripts.lib.validate_receiver_parity', '--base-url', url,
                           '--service', service, '--mode', mode, '--output', str(self.out / (name + '-parity.json'))]
                if mode != 'http-only':
                    checker += ['--topic', topic, '--bootstrap', f'localhost:{self.broker_port}']
                command(checker, self.out / (name + '-parity-check.log'), timeout=180)
                result = json.loads((self.out / (name + '-parity.json')).read_text())
                item['cases'] = result['cases']
                item['observed_receiver_records'] = len(result.get('broker_records', []))
                item['parity_evidence'] = result
                if result.get('passed') is not True:
                    raise AssertionError('Required healthy parity/broker profile failed')
            command(compose + ['stop', service], timeout=65)
            logs = self.out / (name + '-runtime.log')
            command(['docker', 'logs', container], logs)
            ended = self.inspect(container)
            if ended['State']['Running'] or ended['State']['ExitCode'] not in ((0, 1, 143) if faults and mode != 'http-only' else (0, 143)):
                raise AssertionError('Receiver teardown/exit not confirmed')
            item['exit_code'] = ended['State']['ExitCode']
            item['terminal_inspection'] = ended
            item['terminal_log'] = logs.read_text()
            if not faults or mode == 'http-only':
                command([sys.executable, '-m', 'scripts.lib.validate_receiver_drain', str(logs),
                         '--expected-workers', '1', '--output', str(self.out / (name + '-drain.json'))])
                item['drain_passed'] = True
            else:
                # Expected failed/abandoned outcomes must remain rejected by the healthy gate.
                negative = command([sys.executable, '-m', 'scripts.lib.validate_receiver_drain', str(logs),
                                    '--expected-workers', '1', '--output', str(self.out / (name + '-drain-negative.json'))], check=False)
                if negative.returncode == 0:
                    raise AssertionError('Expected fault evidence was falsely accepted as a healthy benchmark drain')
                item['healthy_drain_rejects_faults'] = True
            verify_profile_evidence(item, service, mode, faults, item['image_id'], self.envelope[service])
            item['status'] = 'pass'
        except Exception as error:
            item.update(status='fail', error=str(error))
            # Keep partial per-case evidence even when the checker exits nonzero.
            partial = self.out / (name + ('-faults.json' if faults else '-parity.json'))
            if partial.exists():
                item['cases'] = json.loads(partial.read_text()).get('cases', [])
            self.report['errors'].append(name + ': ' + str(error))
        finally:
            if container:
                command(compose + ['stop', service], timeout=65, check=False)
                command(['docker', 'logs', container], self.out / (name + '-runtime.log'), check=False)
            item['finished_utc'] = stamp()
            self.report['profiles'].append(item)
            (self.out / (name + '-execution.json')).write_text(json.dumps(item, indent=2) + '\n')
            self.save()
            print(name + ': ' + item['status'] + (' ' + item.get('error', '') if item['status'] == 'fail' else ''), flush=True)

    def cleanup(self):
        result = command(self.compose_args + ['down', '-v'], self.out / 'cleanup.log', timeout=90, check=False)
        containers = command(['docker', 'ps', '-a', '--filter', 'label=com.docker.compose.project=' + self.project, '-q']).stdout.strip()
        volume = command(['docker', 'volume', 'ls', '--filter', 'name=' + self.project + '_kafka_data', '-q']).stdout.strip()
        network = command(['docker', 'network', 'ls', '--filter', 'name=' + self.project + '_default', '-q']).stdout.strip()
        after = self.inventory()
        before_ids = {c['ID'] for c in self.before}; after_ids = {c['ID'] for c in after}
        proof = {'passed': result.returncode == 0 and not containers and not volume and not network and before_ids <= after_ids,
                 'unrelated_running_ids_preserved': sorted(before_ids), 'owned_containers_remaining': containers,
                 'owned_volume_remaining': volume, 'owned_network_remaining': network}
        (self.out / 'containers-after.json').write_text(json.dumps(after, indent=2) + '\n')
        (self.out / 'cleanup-proof.json').write_text(json.dumps(proof, indent=2) + '\n')
        self.report['cleanup'] = proof
        if not proof['passed']:
            self.report['errors'].append('Owned cleanup or unrelated-container preservation failed')

    def run(self):
        try:
            self.build_images()
            def http_stage(service):
                self.profile(service, 'http-only')
                self.profile(service, 'http-only', faults=True)
            parallelism = self.report['parallel_lanes']
            with ThreadPoolExecutor(max_workers=parallelism) as pool:
                list(pool.map(http_stage, self.args.services))
            if self.report['errors']:
                raise AssertionError('HTTP-only conformance failed; broker stage was not started')
            command(self.compose_args + ['up', '-d', '--wait', 'kafka'], self.out / 'broker-start.log', timeout=180)
            self.broker_started = True
            def broker_stage(service):
                ack_zero = self.unsupported_startup(service)
                for mode in ('confirm', 'enqueue'):
                    self.profile(service, mode)
                    self.profile(service, mode, faults=True, ack_zero_report=ack_zero)
            with ThreadPoolExecutor(max_workers=parallelism) as pool:
                list(pool.map(broker_stage, self.args.services))
            command(self.compose_args + ['logs', '--no-color', 'kafka'], self.out / 'broker-runtime.log')
            if gate_fingerprint() != self.gate_sha or any(service_fingerprint(s) != self.sources[s] for s in self.args.services):
                raise AssertionError('Gate/receiver source changed during conformance validation')
        except Exception as error:
            self.report['errors'].append(str(error))
        finally:
            try:
                self.cleanup()
            except Exception as error:
                self.report['errors'].append('Cleanup error: ' + str(error))
            self.report['finished_utc'] = stamp()
            self.report['passed'] = not self.report['errors']
            self.report['status'] = 'pass' if self.report['passed'] else 'fail'
            if self.report['passed']:
                errors = verify_summary(self.report, self.args.services, self.images, self.sources, self.gate_sha, self.envelope)
                self.report['errors'].extend(errors)
                self.report['passed'] = not errors
                self.report['status'] = 'pass' if self.report['passed'] else 'fail'
            self.save()
        return 0 if self.report['passed'] else 1


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--services', choices=runtime.LANES, nargs='+', default=list(SERVICES))
    parser.add_argument('--image-tag', default='benchmark-local')
    parser.add_argument('--build', action='store_true')
    parser.add_argument('--parallelism', type=int, choices=(1, 2, 3, 4), default=2,
                        help='Disjoint conformance lanes in one owned project; never timed load')
    parser.add_argument('--output', type=inputs.evidence_path, help='Empty gate directory under results/ or OUT_DIR')
    parser.add_argument('--verify-report', type=Path)
    parser.add_argument('--check-inputs', action='store_true', help='Check local prerequisites without starting containers')
    args = parser.parse_args()
    if args.output is None:
        run_name = datetime.datetime.now(datetime.timezone.utc).strftime('conformance-%Y%m%dT%H%M%SZ')
        args.output = inputs.evidence_path(Path(os.environ.get('OUT_DIR') or inputs.RESULTS) / run_name)
    if not re.fullmatch(r'[a-zA-Z0-9_][a-zA-Z0-9_.-]{0,127}', args.image_tag):
        parser.error('Invalid local image tag')
    if len(set(args.services)) != len(args.services):
        parser.error('Services cannot be duplicated')
    try:
        profile_acks('enqueue')
    except ValueError as error:
        parser.error(str(error))
    for name in (*GATE_FILES, 'scripts/collate-benchmark-results.py', 'k6/load-test.js'):
        if not (ROOT / name).is_file():
            parser.error(f'Missing benchmark input: {name}')
    if args.verify_report:
        if not args.verify_report.is_file():
            parser.error(f'Missing conformance report: {args.verify_report}')
    else:
        # Even an HTTP-only measurement first proves all delivery modes.
        try:
            subprocess.run(['node', '-e', "require('kafkajs')"], cwd=ROOT / 'services/node-receiver',
                           check=True, capture_output=True, timeout=15)
        except (OSError, subprocess.SubprocessError):
            parser.error('KafkaJS requires Node.js 24–26 on the host. Run npm ci --prefix services/node-receiver --ignore-scripts --no-audit --no-fund')
    if args.check_inputs:
        receiver_envelope(receiver_config(args.services), args.services)
        return 0
    if args.verify_report:
        report = json.loads(args.verify_report.read_text())
        images = {s: image_info(s, args.image_tag) for s in args.services}
        sources = {s: service_fingerprint(s) for s in args.services}
        envelope = receiver_envelope(receiver_config(args.services), args.services)
        errors = verify_summary(report, args.services, images, sources, gate_fingerprint(), envelope)
        if errors:
            for error in errors:
                print(error)
            return 1
        print('Matching immutable-image conformance evidence verified')
        return 0
    return Gate(args).run()


if __name__ == '__main__':
    raise SystemExit(main())
