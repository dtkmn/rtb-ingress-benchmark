#!/usr/bin/env python3
"""Validate F4 running receiver metadata against its container and requested budget.

This is configuration/optional-work evidence, not the complete F5 conformance
gate or a performance measurement. Input includes every Node/Python worker.
The explicit conformance path checks controlled fault-runtime configuration;
it never certifies Kafka SDK construction, settings, readback or delivery.
"""
import argparse
from decimal import Decimal
import json
import re
import shlex

if __package__:
    from . import benchmark_inputs as inputs
else:
    import benchmark_inputs as inputs


OPTIONAL_WORK = ('access_log', 'tracing', 'trace_export', 'body_size_metrics',
                 'request_latency_histogram')
CONTROLS = {
    'acks': ('BENCHMARK_KAFKA_ACKS', '1'),
    'linger_ms': ('BENCHMARK_KAFKA_LINGER_MS', '10'),
    'batch_bytes': ('BENCHMARK_KAFKA_BATCH_BYTES', '131072'),
    'retries': ('BENCHMARK_KAFKA_RETRIES', '5'),
    'retry_backoff_ms': ('BENCHMARK_KAFKA_RETRY_BACKOFF_MS', '100'),
    'request_timeout_ms': ('BENCHMARK_KAFKA_REQUEST_TIMEOUT_MS', '5000'),
    'producer_pool_size': ('BENCHMARK_KAFKA_PRODUCER_POOL_SIZE', '1'),
}
PROCESS_WORKERS = ('node-receiver', 'python-receiver')
LANES = {'quarkus-receiver': 'quarkus-jvm', 'quarkus-receiver-native': 'quarkus-native',
         'spring-receiver': 'spring-webflux', 'spring-virtual-receiver': 'spring-virtual',
         'go-receiver': 'go', 'rust-receiver': 'rust', 'python-receiver': 'python', 'node-receiver': 'node',
         'c-h2o-receiver': 'c-h2o'}


def byte_size(value):
    if type(value) is int:
        return value
    match = re.fullmatch(r'(\d+(?:\.\d+)?)\s*([kmgt]?)(?:i?b)?', str(value).lower())
    if not match:
        raise ValueError(f'Invalid byte size: {value}')
    return int(Decimal(match[1]) * (1024 ** ('kmgt'.index(match[2]) + 1 if match[2] else 0)))


def number(value, acks=False):
    if isinstance(value, bool) or value is None:
        raise ValueError('A numeric setting cannot be boolean or absent')
    if acks:
        aliases = {'all': '-1', 'leader': '1', 'none': '0'}
        value = aliases.get(str(value).lower(), value)
    return Decimal(str(value))


def normalized_cpuset(value):
    """Canonical finite interval union; never expand ranges into CPU-ID lists."""
    if not isinstance(value, str) or len(value) > 8192:
        raise ValueError('CPU set must be text within the 8192-character evidence bound')
    if not value.strip():
        return ()
    ranges = []
    for token in value.split(','):
        match = re.fullmatch(r'([0-9]+)(?:-([0-9]+))?', token.strip())
        if not match:
            raise ValueError('CPU set must contain nonnegative integer IDs or ordered ranges')
        start = int(match[1])
        end = int(match[2]) if match[2] is not None else start
        if start > end:
            raise ValueError('CPU set range start exceeds its end')
        ranges.append((start, end))
    merged = []
    for start, end in sorted(ranges):
        if merged and start <= merged[-1][1] + 1:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))
        else:
            merged.append((start, end))
    return tuple(merged)


def validate(service, snapshots, inspect, cpus, memory, fairness_profile, cpuset=None, conformance=False):
    errors, limitations = [], []

    def require(condition, message):
        if not condition:
            errors.append(message)

    try:
        require(type(conformance) is bool, 'Conformance selection must be an explicit boolean')
        require(isinstance(inspect, list) and len(inspect) == 1, 'Exactly one container inspection is required')
        container = inspect[0]
        require(container['State']['Running'] is True, 'Inspected receiver is not running')
        require(container.get('Image'), 'Missing immutable container image ID')
        env = dict(entry.split('=', 1) for entry in container['Config'].get('Env', []) if '=' in entry)
        if conformance:
            require(env.get('BENCHMARK_CONFORMANCE') == '1',
                    'Fault runtime proof requires the active BENCHMARK_CONFORMANCE=1 opt-in')
            require(bool(env.get('BENCHMARK_CONFORMANCE_TOKEN', '').strip()),
                    'Fault runtime proof requires a nonempty conformance token')
            limitations.append({'reason': 'Controlled fault-runtime proof only: no Kafka SDK settings, applied arguments, '
                                          'public readbacks or delivery are verified. Authenticated adapter availability '
                                          'and actual fault behavior require the separate built-image conformance gate.'})
        else:
            require(env.get('BENCHMARK_CONFORMANCE', '0') == '0',
                    'Conformance fault adapters must be disabled for normal runtime/benchmark proof')
        mode = env.get('BENCHMARK_DELIVERY_MODE', 'confirm')
        require(mode in ('http-only', 'confirm', 'enqueue'), 'Unknown delivery mode')
        profile = env.get('BENCHMARK_TELEMETRY_PROFILE', 'controlled')
        require(profile == 'controlled', 'Only the defined controlled telemetry profile is comparable')
        require(fairness_profile != 'strict-1' or service != 'spring-virtual-receiver',
                'Spring virtual threads are unsupported in strict-1')
        host = container['HostConfig']
        pinned_cpus = normalized_cpuset(host.get('CpusetCpus', ''))
        requested_cpus = normalized_cpuset(cpuset) if cpuset is not None else ()
        if requested_cpus:
            require(pinned_cpus == requested_cpus,
                    'Docker CPU set differs from the declared receiver pinning request')
        quota = (Decimal(host.get('NanoCpus', 0)) / Decimal(10 ** 9)
                 if host.get('NanoCpus') else Decimal(host.get('CpuQuota', 0)) / Decimal(host.get('CpuPeriod') or 100000))
        require(quota == Decimal(str(cpus)), 'Docker CPU ceiling differs from the declared receiver budget')
        memory_bytes = byte_size(memory)
        require(host.get('Memory') == memory_bytes, 'Docker memory ceiling differs from the declared receiver budget')
        workers = int(env.get('HTTP_SERVER_WORKERS', '1')) if service in PROCESS_WORKERS else 1
        require(workers >= 1, 'A receiver must have at least one process worker')
        if conformance:
            require(workers == 1, 'Built-image fault schedules require one process worker')
        require(isinstance(snapshots, list) and len(snapshots) > 0 and len(snapshots) == workers,
                'Missing or extra process-worker runtime snapshots')
        seen_pids = set()
        producer_count = 0
        expected_producers = (0 if conformance or mode == 'http-only' else
                              workers if service in PROCESS_WORKERS else
                              1 if service == 'go-receiver' else int(env.get('BENCHMARK_KAFKA_PRODUCER_POOL_SIZE', '1')))
        for index, snapshot in enumerate(snapshots):
            label = f'worker {index + 1}'
            require(snapshot.get('schema_version') == 1, f'{label}: runtime schema version is not 1')
            require(snapshot.get('lane') == LANES[service], f'{label}: runtime lane identity differs from target service')
            require(snapshot.get('scope') == ('worker_process' if service in PROCESS_WORKERS else 'process'),
                    f'{label}: running accounting/process scope is absent or inconsistent')
            require(snapshot.get('delivery_mode') == mode, f'{label}: delivery mode differs from container')
            telemetry = snapshot['telemetry']
            require(telemetry.get('profile') == profile, f'{label}: telemetry profile differs from container')
            if service == 'go-receiver':
                diagnostics = env.get('BENCHMARK_GO_KAFKA_DIAGNOSTICS') == '1'
                require(telemetry.get('kafka_diagnostics', False) is diagnostics,
                        f'{label}: Go Kafka diagnostics differ from container')
            for field in OPTIONAL_WORK:
                require(telemetry.get(field) is False, f'{label}: optional {field} is enabled or unproved')
            require(bool(telemetry.get('evidence')), f'{label}: telemetry evidence is absent')
            runtime = snapshot['runtime']
            require(bool(runtime.get('kind')), f'{label}: runtime identity missing')
            if service == 'c-h2o-receiver':
                require(runtime.get('kind') == 'c-h2o', f'{label}: expected the native C + H2O runtime')
            require(bool(runtime.get('version')) or service == 'rust-receiver' and bool(runtime.get('version_evidence')),
                    f'{label}: runtime version or declared native version limit missing')
            if service.startswith(('spring-', 'quarkus-')):
                require(runtime.get('kind') == ('native' if service == 'quarkus-receiver-native' else 'jvm'),
                        f'{label}: JVM/native runtime identity differs from target service')
            pid = runtime.get('pid')
            require(type(pid) is int and pid > 0 and pid not in seen_pids, f'{label}: missing or duplicate process identity')
            seen_pids.add(pid)
            cgroup = runtime['cgroup']
            if pinned_cpus or requested_cpus:
                kernel_cpuset = cgroup.get('cpuset_cpus_effective')
                require(isinstance(kernel_cpuset, str) and bool(kernel_cpuset.strip()),
                        f'{label}: pinned receiver lacks kernel effective CPU-set readback')
                if isinstance(kernel_cpuset, str) and kernel_cpuset.strip():
                    require(normalized_cpuset(kernel_cpuset) == pinned_cpus,
                            f'{label}: kernel effective CPU set differs from Docker pinning')
            require(cgroup.get('memory_max_bytes') == memory_bytes, f'{label}: kernel memory ceiling differs from Docker/budget')
            period, cpu_quota = cgroup.get('cpu_period_us'), cgroup.get('cpu_quota_us')
            require(type(period) is int and period > 0 and type(cpu_quota) is int and cpu_quota > 0,
                    f'{label}: finite kernel CPU ceiling is not proved')
            if type(period) is int and period > 0 and type(cpu_quota) is int:
                require(Decimal(cpu_quota) / Decimal(period) == Decimal(str(cpus)),
                        f'{label}: kernel CPU ceiling differs from Docker/budget')
            parallelism = runtime['http_parallelism']
            if service == 'spring-virtual-receiver':
                require(parallelism.get('effective') is None and bool(parallelism.get('evidence')),
                        f'{label}: virtual threads must disclose no fixed HTTP concurrency equivalent')
                require('VirtualThreadExecutor' in str(parallelism.get('executor_class'))
                        and parallelism.get('current_request_thread_virtual') is True,
                        f'{label}: actual virtual executor and serving thread are not proved')
            else:
                control = ('GOMAXPROCS' if service == 'go-receiver' else
                           'QUARKUS_HTTP_IO_THREADS' if service.startswith('quarkus-') else 'HTTP_SERVER_WORKERS')
                requested = int(env.get(control, '1'))
                effective = 1 if service in PROCESS_WORKERS else requested
                require(parallelism.get('control') == control, f'{label}: wrong HTTP concurrency control')
                require(number(parallelism.get('requested')) == requested, f'{label}: HTTP parallelism request mismatch')
                require(number(parallelism.get('effective')) == effective, f'{label}: actual HTTP parallelism mismatch')
                require(bool(parallelism.get('evidence')), f'{label}: HTTP parallelism evidence absent')
                if fairness_profile == 'strict-1':
                    require(requested == 1 and effective == 1, f'{label}: strict-1 requires one actual HTTP execution lane')
            producer = snapshot['producer']
            if conformance:
                if mode != 'http-only':
                    require(producer.get('conformance_transport') is True or producer.get('validation_transport') is True,
                            f'{label}: Kafka fault runtime must identify its controlled fault transport')
            else:
                require(producer.get('conformance_transport') is not True and producer.get('validation_transport') is not True,
                        f'{label}: controlled fault transport cannot establish healthy SDK/runtime proof')
                require(bool(producer.get('client')) and bool(producer.get('version')),
                        f'{label}: Kafka SDK identity/version is missing')
            instances = producer.get('instances')
            require(type(instances) is int and instances >= 0, f'{label}: actual producer count missing')
            if conformance:
                require(type(instances) is int and instances == 0,
                        f'{label}: controlled fault runtime must construct zero Kafka SDK producers')
            if type(instances) is int:
                producer_count += instances
            controls = producer.get('controls', {}) if conformance else producer['controls']
            for key, (env_name, fallback) in (() if conformance else CONTROLS.items()):
                setting = controls[key]
                status = setting.get('status')
                require(status in ('applied', 'unsupported', 'not_applicable'), f'{label}: invalid {key} status')
                require(bool(setting.get('evidence')), f'{label}: missing {key} evidence')
                wanted = number(env.get(env_name, fallback), key == 'acks')
                require(number(setting.get('requested'), key == 'acks') == wanted,
                        f'{label}: {key} requested metadata differs from environment')
                if mode != 'http-only' and key == 'linger_ms' and wanted == 0:
                    if service == 'go-receiver':
                        require(status == 'unsupported', f'{label}: Go must disclose the 1ns approximation')
                    elif service == 'node-receiver':
                        require(status == 'unsupported' and setting.get('applied') is None
                                and setting.get('effective') is None, f'{label}: KafkaJS cannot set zero linger')
                    elif service.startswith(('quarkus-', 'spring-')):
                        require(setting.get('effective') is not None, f'{label}: missing zero linger SDK readback')
                if mode == 'http-only':
                    require(status == 'not_applicable', f'{label}: HTTP-only must not claim applied producer {key}')
                    require(setting.get('applied') is None and setting.get('effective') is None,
                            f'{label}: HTTP-only contains stale applied/effective producer {key}')
                elif status == 'not_applicable':
                    require(False, f'{label}: Kafka {key} cannot be not_applicable')
                elif status == 'unsupported':
                    allowed = (service in PROCESS_WORKERS and key == 'producer_pool_size'
                               or service == 'python-receiver' and key == 'retries'
                               or service == 'node-receiver' and key in ('linger_ms', 'batch_bytes')
                               or service == 'go-receiver' and (key == 'producer_pool_size' or key == 'linger_ms' and wanted == 0))
                    require(allowed, f'{label}: unexpected unsupported control {key}')
                    if service == 'go-receiver' and key == 'linger_ms' and wanted == 0:
                        require(number(setting.get('applied')) == Decimal('0.000001')
                                and number(setting.get('effective')) == Decimal('0.000001'),
                                f'{label}: Go zero-linger approximation must be the declared 1ns timer')
                    limitations.append({'worker_pid': pid, 'control': key, **setting})
                else:
                    require(number(setting.get('applied'), key == 'acks') == wanted,
                            f'{label}: {key} applied value differs from request')
                    if setting.get('effective') is not None:
                        require(number(setting['effective'], key == 'acks') == wanted,
                                f'{label}: {key} SDK readback differs from request')
                    else:
                        limitations.append({'worker_pid': pid, 'control': key,
                                            'reason': 'Applied arguments verified; no public SDK readback',
                                            'evidence': setting['evidence']})
            pipeline = snapshot['pipeline']
            bounds = pipeline.get('effective_bounds', pipeline.get('bounds', pipeline))
            actual_records = bounds.get('max_records', bounds.get('pipeline_records', pipeline.get('effective_max_records')))
            actual_bytes = bounds.get('max_bytes', bounds.get('pipeline_bytes', pipeline.get('effective_max_bytes')))
            actual_preparations = bounds.get('max_preparations', bounds.get('max_preparation_requests',
                                 bounds.get('preparation_requests', pipeline.get('effective_preparation_max_requests'))))
            divisor = workers if service in PROCESS_WORKERS else 1
            for value, env_name, default in [(actual_records, 'BENCHMARK_PIPELINE_MAX_RECORDS', '1024'),
                                             (actual_bytes, 'BENCHMARK_PIPELINE_MAX_BYTES', '16777216'),
                                             (actual_preparations, 'BENCHMARK_PREPARATION_MAX_REQUESTS', '128')]:
                require(type(value) is int and value == int(env.get(env_name, default)) // divisor,
                        f'{label}: actual {env_name} bound differs from the allocated budget')
                if conformance:
                    require(int(env.get(env_name, default)) == int(default) and type(value) is int and value == int(default),
                            f'{label}: fault runtime must retain the reference {env_name} capacity')
            for key, env_name in [('http_outcome_timeout_ms', 'BENCHMARK_HTTP_OUTCOME_TIMEOUT_MS'),
                                  ('drain_timeout_ms', 'BENCHMARK_DRAIN_TIMEOUT_MS')]:
                value = bounds.get(key, pipeline.get(key))
                require(type(value) is int and value == int(env.get(env_name, '30000')),
                        f'{label}: actual {env_name} deadline differs from request')
                if conformance:
                    require(int(env.get(env_name, '30000')) == 30000 and type(value) is int and value == 30000,
                            f'{label}: fault runtime must retain the real 30000ms {env_name} deadline')
            if service == 'quarkus-receiver-native':
                args = container['Config'].get('Cmd') or []
                max_heap = next((a[4:] for a in args if a.startswith('-Xmx')), None)
                require(max_heap is not None, 'Native max heap must reach actual executable arguments')
                if max_heap is not None:
                    require(runtime['heap'].get('max_bytes') == byte_size(max_heap),
                            'Native maxMemory differs from its executable argument')
                require(bool(runtime['heap'].get('gc')) and bool(runtime['heap'].get('evidence')),
                        'Native GC identity must be reported by the running binary')
            elif runtime.get('kind') == 'jvm':
                args = (shlex.split(env.get('JAVA_TOOL_OPTIONS', ''))
                        + shlex.split(env.get('JDK_JAVA_OPTIONS', ''))
                        + shlex.split(env.get('_JAVA_OPTIONS', ''))
                        + (container['Config'].get('Entrypoint') or [])
                        + (container['Config'].get('Cmd') or []))
                heap_arguments = {byte_size(arg[4:]) for arg in args if arg.startswith('-Xmx')}
                require(len(heap_arguments) == 1, 'JVM max heap argument is missing or contradictory')
                if len(heap_arguments) == 1:
                    vm_max = runtime['heap'].get('vm_max_heap_bytes')
                    usable = runtime['heap'].get('max_bytes')
                    require(vm_max == next(iter(heap_arguments)),
                            'JVM MaxHeapSize runtime flag differs from its launch configuration')
                    require(type(usable) is int and usable > 0 and type(vm_max) is int and usable <= vm_max,
                            'JVM usable maxMemory must be positive and within its observed VM heap ceiling')
                require(bool(runtime['heap'].get('gc')) and bool(runtime['heap'].get('evidence')),
                        'JVM GC identity must be reported by the running process')
        require(producer_count == expected_producers, 'Observed constructed producer count differs from expected topology')
        if fairness_profile == 'strict-1':
            require(workers == 1 and expected_producers == (0 if conformance or mode == 'http-only' else 1),
                    'strict-1 worker/producer topology differs')
            if mode != 'http-only':
                require(number(env.get('BENCHMARK_KAFKA_PRODUCER_POOL_SIZE', '1')) == 1,
                        'strict-1 requires one requested logical producer lane')
                require(number(env.get('BENCHMARK_KAFKA_RETRIES', '5')) == 0,
                        'strict-1 requires zero requested fixed-count retries')
        if mode == 'confirm':
            require(number(env.get('BENCHMARK_KAFKA_ACKS', '1'), True) != 0,
                    'confirm cannot use acknowledgements=0')
    except (KeyError, TypeError, ValueError, ArithmeticError, IndexError) as error:
        errors.append(f'Incomplete or invalid runtime evidence: {error}')
    return {'status': 'fail' if errors else 'pass', 'passed': not errors,
            'service': service, 'scope': ('F5 controlled fault-runtime configuration and optional-work proof; not healthy SDK/fault behavior/performance/publication'
                                         if conformance else 'F4 configuration and optional-work proof; not F5/performance/publication'),
            'conformance': conformance,
            'errors': errors, 'limitations': limitations,
            'process_workers_observed': len(snapshots) if isinstance(snapshots, list) else 0}


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--service', required=True)
    parser.add_argument('--runtime', required=True, type=inputs.report_file)
    parser.add_argument('--inspect', required=True, type=inputs.report_file)
    parser.add_argument('--cpus', required=True)
    parser.add_argument('--memory', required=True)
    parser.add_argument('--cpuset', help='Declared receiver CPU pinning request, when configured')
    parser.add_argument('--conformance', action='store_true', help='Validate the explicitly enabled zero-SDK fault runtime, never healthy Kafka SDK proof')
    parser.add_argument('--fairness-profile', choices=['strict-1', 'fixed-envelope', 'idiomatic'], required=True)
    args = inputs.report_args(parser)
    snapshots = json.loads(args.runtime.read_text())
    if isinstance(snapshots, dict):
        snapshots = [snapshots]
    result = validate(args.service, snapshots, json.loads(args.inspect.read_text()), args.cpus, args.memory, args.fairness_profile, args.cpuset, conformance=args.conformance)
    args.output.write_text(json.dumps(result, indent=2) + '\n')
    print(f'{args.service} runtime: {result["status"]}')
    raise SystemExit(0 if result['passed'] else 1)
