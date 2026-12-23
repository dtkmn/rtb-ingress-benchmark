"""F4 fail-closed evidence guards; these tests do not launch receivers."""
import copy
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from scripts.lib import validate_receiver_runtime as validator


def proof(service='go-receiver', mode='confirm', workers=1):
    env = {name: default for name, default in validator.CONTROLS.values()}
    env.update(BENCHMARK_TELEMETRY_PROFILE='controlled', BENCHMARK_DELIVERY_MODE=mode,
               GOMAXPROCS='1', HTTP_SERVER_WORKERS=str(workers), QUARKUS_HTTP_IO_THREADS='1')
    container = [{'Image': 'sha256:immutable-image', 'State': {'Running': True},
                  'HostConfig': {'Memory': 805306368, 'NanoCpus': 2000000000},
                  'Config': {'Env': [f'{k}={v}' for k, v in env.items()], 'Cmd': ['-Xmx512m']}}]
    snapshots = []
    kind = {'quarkus-receiver-native': 'native', 'c-h2o-receiver': 'c-h2o'}.get(service, 'jvm')
    process_workers = service in validator.PROCESS_WORKERS
    for index in range(workers if process_workers else 1):
        controls = {key: {'status': 'not_applicable' if mode == 'http-only' else 'applied',
                          'requested': int(env[name]), 'applied': None if mode == 'http-only' else int(env[name]),
                          'effective': None if mode == 'http-only' else int(env[name]),
                          'evidence': 'Live public SDK setting readback'}
                    for key, (name, _) in validator.CONTROLS.items()}
        control = ('GOMAXPROCS' if service == 'go-receiver' else
                   'QUARKUS_HTTP_IO_THREADS' if service.startswith('quarkus-') else 'HTTP_SERVER_WORKERS')
        snapshots.append({'schema_version': 1, 'lane': validator.LANES[service], 'delivery_mode': mode,
                          'scope': 'worker_process' if process_workers else 'process',
                          'telemetry': {'profile': 'controlled', **{k: False for k in validator.OPTIONAL_WORK},
                                        'evidence': 'Live pipeline/registry inspection after traffic'},
                          'runtime': {'pid': 100 + index, 'kind': kind, 'version': 'observed runtime version',
                                      'http_parallelism': {'control': control, 'requested': int(env[control]),
                                                           'effective': 1, 'evidence': 'Live execution group'},
                                      'heap': {'max_bytes': 536870912, 'vm_max_heap_bytes': 536870912, 'gc': ['observed collector'], 'evidence': 'Live runtime APIs'},
                                      'cgroup': {'memory_max_bytes': 805306368, 'cpu_period_us': 100000, 'cpu_quota_us': 200000}},
                          'producer': {'client': 'test SDK', 'version': 'linked SDK version', 'instances': 0 if mode == 'http-only' else 1,
                                       'controls': controls},
                          'pipeline': {'effective_max_records': 1024 // (workers if process_workers else 1),
                                       'effective_max_bytes': 16777216 // (workers if process_workers else 1),
                                       'effective_preparation_max_requests': 128 // (workers if process_workers else 1),
                                       'http_outcome_timeout_ms': 30000, 'drain_timeout_ms': 30000}})
    return snapshots, container


def fault_proof(service='go-receiver', mode='confirm', workers=1):
    snapshots, container = proof(service, mode, workers)
    container[0]['Config']['Env'].extend(['BENCHMARK_CONFORMANCE=1', 'BENCHMARK_CONFORMANCE_TOKEN=fixture-token'])
    for snapshot in snapshots:
        # Fault adapters need no SDK identity or setting claims, only zero actual SDK construction.
        snapshot['producer'] = {'instances': 0}
        if mode != 'http-only':
            snapshot['producer']['conformance_transport'] = True
        if service == 'spring-virtual-receiver':
            snapshot['runtime']['http_parallelism'].update(effective=None, executor_class='observed.VirtualThreadExecutor',
                                                          current_request_thread_virtual=True)
    return snapshots, container


class RuntimeEvidenceTests(unittest.TestCase):
    def check(self, snapshots, container, service='go-receiver', fairness='fixed-envelope', cpuset=None, conformance=False):
        return validator.validate(service, snapshots, container, '2', '768m', fairness, cpuset, conformance=conformance)

    def rejects(self, snapshots, container, text, **kwargs):
        result = self.check(snapshots, container, **kwargs)
        self.assertFalse(result['passed'], result)
        self.assertTrue(any(text in error for error in result['errors']), result)

    def test_complete_live_proof_and_http_only_pass(self):
        for mode in ('confirm', 'enqueue', 'http-only'):
            snapshots, container = proof(mode=mode)
            self.assertTrue(self.check(snapshots, container)['passed'])

    def test_fault_adapters_cannot_certify_normal_http_only_or_kafka_runtime(self):
        for mode in ('http-only', 'confirm', 'enqueue'):
            snapshots, container = proof(mode=mode)
            container[0]['Config']['Env'].append('BENCHMARK_CONFORMANCE=1')
            self.rejects(snapshots, container, 'fault adapters')
            for flag in ('conformance_transport', 'validation_transport'):
                snapshots, container = proof(mode=mode)
                snapshots[0]['producer'][flag] = True
                self.rejects(snapshots, container, 'fault transport')

    def test_explicit_fault_proof_accepts_all_lanes_modes_without_sdk_claims(self):
        for service in validator.LANES:
            for mode in ('confirm', 'enqueue', 'http-only'):
                with self.subTest(service=service, mode=mode):
                    snapshots, container = fault_proof(service, mode)
                    result = self.check(snapshots, container, service=service, conformance=True)
                    self.assertTrue(result['passed'], result)
                    self.assertTrue(result['conformance'])
                    self.assertIn('not healthy SDK', result['scope'])
                    self.assertTrue(any('no Kafka SDK settings' in limit['reason'] for limit in result['limitations']))

    def test_fault_proof_requires_exact_opt_in_and_nonempty_token_without_echoing_token(self):
        for env_fault in ('disabled', 'missing', 'invalid', 'missing_token', 'empty_token', 'whitespace_token'):
            snapshots, container = fault_proof()
            env = container[0]['Config']['Env']
            if env_fault in ('disabled', 'missing', 'invalid'):
                env[:] = [entry for entry in env if not entry.startswith('BENCHMARK_CONFORMANCE=')]
                if env_fault != 'missing':
                    env.append('BENCHMARK_CONFORMANCE=' + ('0' if env_fault == 'disabled' else 'true'))
                message = 'active BENCHMARK_CONFORMANCE=1'
            else:
                env[:] = [entry for entry in env if not entry.startswith('BENCHMARK_CONFORMANCE_TOKEN=')]
                if env_fault == 'empty_token':
                    env.append('BENCHMARK_CONFORMANCE_TOKEN=')
                if env_fault == 'whitespace_token':
                    env.append('BENCHMARK_CONFORMANCE_TOKEN= \t ')
                message = 'nonempty conformance token'
            with self.subTest(env_fault=env_fault):
                self.rejects(snapshots, container, message, conformance=True)
                self.assertNotIn('fixture-token', json.dumps(self.check(snapshots, container, conformance=True)))

    def test_fault_proof_requires_zero_sdk_instances_including_http_only(self):
        for mode in ('confirm', 'enqueue', 'http-only'):
            for instances in (1, -1, None, False, '0'):
                snapshots, container = fault_proof(mode=mode)
                snapshots[0]['producer']['instances'] = instances
                with self.subTest(mode=mode, instances=instances):
                    self.rejects(snapshots, container, 'zero Kafka SDK', conformance=True)
        snapshots, container = fault_proof()
        snapshots[0]['producer'].pop('conformance_transport')
        self.rejects(snapshots, container, 'identify its controlled fault transport', conformance=True)
        snapshots[0]['producer']['validation_transport'] = True
        self.assertTrue(self.check(snapshots, container, conformance=True)['passed'])

    def test_fault_proof_does_not_certify_supplied_sdk_metadata(self):
        snapshots, container = fault_proof()
        snapshots[0]['producer'].update(client='unverified label', version='unverified version',
                                         controls={'acks': {'status':'applied', 'requested':None, 'applied':'unverified', 'effective':False}})
        result = self.check(snapshots, container, conformance=True)
        self.assertTrue(result['passed'], result)
        self.assertIn('no Kafka SDK settings', result['limitations'][0]['reason'])
        self.rejects(snapshots, container, 'fault adapters')  # Default remains the healthy, fail-closed path.

    def test_fault_proof_rejects_consistently_reduced_reference_capacities_and_deadlines(self):
        for env_name, key, altered in (
            ('BENCHMARK_PIPELINE_MAX_RECORDS', 'effective_max_records', 2),
            ('BENCHMARK_PIPELINE_MAX_BYTES', 'effective_max_bytes', 65536),
            ('BENCHMARK_PREPARATION_MAX_REQUESTS', 'effective_preparation_max_requests', 1),
            ('BENCHMARK_HTTP_OUTCOME_TIMEOUT_MS', 'http_outcome_timeout_ms', 10),
            ('BENCHMARK_DRAIN_TIMEOUT_MS', 'drain_timeout_ms', 10),
        ):
            snapshots, container = fault_proof()
            container[0]['Config']['Env'].append(f'{env_name}={altered}')
            snapshots[0]['pipeline'][key] = altered
            with self.subTest(env_name=env_name):
                self.assertFalse(self.check(snapshots, container, conformance=True)['passed'])

    def test_fault_proof_keeps_runtime_telemetry_heap_kernel_and_docker_guards(self):
        for fault in ('optional', 'parallelism', 'runtime', 'pid', 'heap', 'gc', 'kernel_memory', 'kernel_cpu',
                      'docker_memory', 'docker_cpu', 'kernel_cpuset', 'missing_worker'):
            snapshots, container = fault_proof('quarkus-receiver-native')
            runtime = snapshots[0]['runtime']
            if fault == 'optional': snapshots[0]['telemetry']['tracing'] = True
            if fault == 'parallelism': runtime['http_parallelism']['effective'] = 2
            if fault == 'runtime': runtime.pop('version')
            if fault == 'pid': runtime['pid'] = 0
            if fault == 'heap': runtime['heap']['max_bytes'] //= 2
            if fault == 'gc': runtime['heap']['gc'] = []
            if fault == 'kernel_memory': runtime['cgroup']['memory_max_bytes'] //= 2
            if fault == 'kernel_cpu': runtime['cgroup']['cpu_quota_us'] //= 2
            if fault == 'docker_memory': container[0]['HostConfig']['Memory'] //= 2
            if fault == 'docker_cpu': container[0]['HostConfig']['NanoCpus'] //= 2
            if fault == 'kernel_cpuset':
                container[0]['HostConfig']['CpusetCpus'] = '2-3'
                runtime['cgroup']['cpuset_cpus_effective'] = '0-1'
            if fault == 'missing_worker': snapshots = []
            with self.subTest(fault=fault):
                self.assertFalse(self.check(snapshots, container, service='quarkus-receiver-native', conformance=True)['passed'])

    def test_fault_proof_keeps_one_worker_strict_profile_and_ack_zero_guards(self):
        snapshots, container = fault_proof('python-receiver', workers=2)
        self.rejects(snapshots, container, 'one process worker', service='python-receiver', conformance=True)
        snapshots, container = fault_proof()
        self.rejects(snapshots, container, 'zero requested', fairness='strict-1', conformance=True)
        container[0]['Config']['Env'].append('BENCHMARK_KAFKA_RETRIES=0')
        self.assertTrue(self.check(snapshots, container, fairness='strict-1', conformance=True)['passed'])
        container[0]['Config']['Env'].append('BENCHMARK_KAFKA_ACKS=0')
        self.rejects(snapshots, container, 'acknowledgements=0', conformance=True)

    def test_cli_fault_proof_requires_explicit_conformance_switch(self):
        snapshots, container = fault_proof()
        with tempfile.TemporaryDirectory() as directory:
            directory = Path(directory)
            runtime, inspect, output = (directory/name for name in ('runtime.json', 'inspect.json', 'output.json'))
            runtime.write_text(json.dumps(snapshots))
            inspect.write_text(json.dumps(container))
            command = [sys.executable, str(Path(validator.__file__)), '--service', 'go-receiver',
                       '--runtime', str(runtime), '--inspect', str(inspect), '--cpus', '2', '--memory', '768m',
                       '--fairness-profile', 'fixed-envelope', '--output', str(output)]
            env = dict(os.environ, OUT_DIR=str(directory))
            normal = subprocess.run(command, capture_output=True, text=True, env=env)
            self.assertEqual(normal.returncode, 1)
            self.assertFalse(json.loads(output.read_text())['conformance'])
            fault = subprocess.run(command + ['--conformance'], capture_output=True, text=True, env=env)
            self.assertEqual(fault.returncode, 0, fault.stderr)
            self.assertTrue(json.loads(output.read_text())['conformance'])

    def test_docker_and_kernel_limits_are_both_required(self):
        for field in ('docker_memory', 'docker_cpu', 'kernel_memory', 'kernel_cpu'):
            snapshots, container = proof()
            if field == 'docker_memory': container[0]['HostConfig']['Memory'] //= 2
            if field == 'docker_cpu': container[0]['HostConfig']['NanoCpus'] //= 2
            if field == 'kernel_memory': snapshots[0]['runtime']['cgroup']['memory_max_bytes'] //= 2
            if field == 'kernel_cpu': snapshots[0]['runtime']['cgroup']['cpu_quota_us'] //= 2
            self.assertFalse(self.check(snapshots, container)['passed'], field)

    def test_equivalent_cpu_sets_normalize_ranges_without_expanding_ids(self):
        self.assertEqual(validator.normalized_cpuset('7, 2-4,3,5-6'), ((2, 7),))
        self.assertEqual(validator.normalized_cpuset('0-10000000000000000000'), ((0, 10000000000000000000),))
        snapshots, container = proof()
        container[0]['HostConfig']['CpusetCpus'] = '2-4,7'
        snapshots[0]['runtime']['cgroup']['cpuset_cpus_effective'] = '7,4,2-3'
        self.assertTrue(self.check(snapshots, container, cpuset='2,3,4,7')['passed'])

    def test_pinned_cpu_sets_require_request_docker_and_kernel_agreement(self):
        for fault in ('request', 'kernel', 'missing_kernel', 'empty_kernel', 'missing_docker'):
            snapshots, container = proof()
            container[0]['HostConfig']['CpusetCpus'] = '2,3'
            snapshots[0]['runtime']['cgroup']['cpuset_cpus_effective'] = '2-3'
            request = '2-3'
            if fault == 'request': request = '4-5'
            if fault == 'kernel': snapshots[0]['runtime']['cgroup']['cpuset_cpus_effective'] = '0-1'
            if fault == 'missing_kernel': snapshots[0]['runtime']['cgroup'].pop('cpuset_cpus_effective')
            if fault == 'empty_kernel': snapshots[0]['runtime']['cgroup']['cpuset_cpus_effective'] = ''
            if fault == 'missing_docker': container[0]['HostConfig'].pop('CpusetCpus')
            with self.subTest(fault=fault):
                self.assertFalse(self.check(snapshots, container, cpuset=request)['passed'], fault)
        # Existing Docker pinning must be checked even without a new declared request.
        snapshots, container = proof()
        container[0]['HostConfig']['CpusetCpus'] = '2,3'
        snapshots[0]['runtime']['cgroup']['cpuset_cpus_effective'] = '0'
        self.assertFalse(self.check(snapshots, container)['passed'])
        # An unpinned container has no CPU-set equivalence assertion.
        snapshots, container = proof()
        self.assertTrue(self.check(snapshots, container)['passed'])

    def test_malformed_or_oversized_cpu_set_evidence_fails_closed(self):
        for value in ('-1', '3-2', '2,,3', 'two', '2-', True, '0,' * 5000):
            with self.subTest(value=str(value)[:20]):
                with self.assertRaises(ValueError):
                    validator.normalized_cpuset(value)
                snapshots, container = proof()
                container[0]['HostConfig']['CpusetCpus'] = value
                self.assertFalse(self.check(snapshots, container)['passed'])

    def test_optional_work_and_stale_loop_setting_block(self):
        for field in validator.OPTIONAL_WORK:
            snapshots, container = proof()
            snapshots[0]['telemetry'][field] = True
            self.rejects(snapshots, container, field)
        snapshots, container = proof('quarkus-receiver')
        snapshots[0]['runtime']['http_parallelism']['effective'] = 4
        self.rejects(snapshots, container, 'parallelism mismatch', service='quarkus-receiver')

    def test_env_without_applied_readback_does_not_establish_setting(self):
        snapshots, container = proof()
        snapshots[0]['producer']['controls']['linger_ms']['applied'] = 1000
        self.rejects(snapshots, container, 'applied value differs')
        snapshots, container = proof()
        snapshots[0]['producer']['controls']['linger_ms']['effective'] = 1000
        self.rejects(snapshots, container, 'SDK readback differs')

    def test_zero_linger_requires_client_specific_evidence(self):
        for service, status, applied, effective, bad, expected in (
                ('go-receiver', 'unsupported', 1e-6, 1e-6, dict(status='applied', applied=0, effective=0), '1ns'),
                ('node-receiver', 'unsupported', None, None, dict(effective=9), 'KafkaJS'),
                ('spring-receiver', 'applied', 0, 0, dict(effective=None), 'SDK readback')):
            with self.subTest(service=service):
                snapshots, container = proof(service)
                env = container[0]['Config']['Env']
                env[env.index('BENCHMARK_KAFKA_LINGER_MS=10')] = 'BENCHMARK_KAFKA_LINGER_MS=0'
                setting = snapshots[0]['producer']['controls']['linger_ms']
                setting.update(requested=0, status=status, applied=applied, effective=effective)
                result = self.check(snapshots, container, service=service)
                self.assertTrue(result['passed'], result)
                setting.update(bad)
                self.rejects(snapshots, container, expected, service=service)

    def test_declared_sdk_readback_limit_is_retained(self):
        snapshots, container = proof('python-receiver')
        controls = snapshots[0]['producer']['controls']
        for key in ('retries', 'producer_pool_size'):
            controls[key].update(status='unsupported', applied=None, effective=None, evidence='SDK has no matching shared knob')
        controls['linger_ms']['effective'] = None
        result = self.check(snapshots, container, service='python-receiver')
        self.assertTrue(result['passed'], result)
        self.assertEqual(len(result['limitations']), 3)

    def test_missing_duplicate_workers_or_producers_block(self):
        snapshots, container = proof('python-receiver', workers=2)
        self.assertTrue(self.check(snapshots, container, service='python-receiver')['passed'])
        self.rejects(snapshots[:1], container, 'process-worker', service='python-receiver')
        snapshots[1]['runtime']['pid'] = snapshots[0]['runtime']['pid']
        self.rejects(snapshots, container, 'duplicate process', service='python-receiver')
        snapshots, container = proof()
        snapshots[0]['producer']['instances'] = 2
        self.rejects(snapshots, container, 'producer count')
        snapshots, container = proof('node-receiver', workers=0)
        self.rejects(snapshots, container, 'at least one', service='node-receiver')

    def test_native_heap_requires_actual_argv_and_runtime_gc(self):
        for fault in ('inert_env', 'wrong_heap', 'missing_gc'):
            snapshots, container = proof('quarkus-receiver-native')
            if fault == 'inert_env':
                container[0]['Config'].update(Cmd=[])
                container[0]['Config']['Env'].append('JAVA_OPTS=-Xmx512m')
            if fault == 'wrong_heap': snapshots[0]['runtime']['heap']['max_bytes'] //= 2
            if fault == 'missing_gc': snapshots[0]['runtime']['heap']['gc'] = []
            self.assertFalse(self.check(snapshots, container, service='quarkus-receiver-native')['passed'], fault)

    def test_jvm_vm_flag_and_usable_heap_are_distinct_required_facts(self):
        snapshots, container = proof('quarkus-receiver')
        snapshots[0]['runtime']['heap']['max_bytes'] = 518979584
        self.assertTrue(self.check(snapshots, container, service='quarkus-receiver')['passed'])
        snapshots[0]['runtime']['heap']['vm_max_heap_bytes'] = 268435456
        self.rejects(snapshots, container, 'MaxHeapSize runtime flag', service='quarkus-receiver')
        snapshots, container = proof('spring-receiver')
        snapshots[0]['runtime']['heap'].pop('vm_max_heap_bytes')
        self.rejects(snapshots, container, 'MaxHeapSize runtime flag', service='spring-receiver')

    def test_platform_thread_override_is_not_a_virtual_lane_proof(self):
        snapshots, container = proof('spring-virtual-receiver')
        snapshots[0]['runtime']['http_parallelism'].update(effective=None, executor_class='ThreadPoolExecutor',
                                                         current_request_thread_virtual=False)
        self.rejects(snapshots, container, 'actual virtual executor', service='spring-virtual-receiver')

    def test_go_diagnostics_must_match_the_running_process(self):
        snapshots, container = proof()
        snapshots[0]['telemetry']['kafka_diagnostics'] = True
        self.rejects(snapshots, container, 'Go Kafka diagnostics')
        del snapshots[0]['telemetry']['kafka_diagnostics']
        container[0]['Config']['Env'].append('BENCHMARK_GO_KAFKA_DIAGNOSTICS=1')
        self.rejects(snapshots, container, 'Go Kafka diagnostics')

    def test_http_only_cannot_claim_stale_applied_settings(self):
        snapshots, container = proof(mode='http-only')
        snapshots[0]['producer']['controls']['acks']['applied'] = 1
        self.rejects(snapshots, container, 'stale applied/effective')

    def test_http_only_cannot_hide_constructed_producer_or_changed_bounds(self):
        snapshots, container = proof(mode='http-only')
        snapshots[0]['producer']['instances'] = 1
        self.rejects(snapshots, container, 'producer count')
        snapshots, container = proof()
        snapshots[0]['pipeline']['effective_max_records'] = 100000
        self.rejects(snapshots, container, 'PIPELINE_MAX_RECORDS')

    def test_virtual_threads_cannot_enter_strict_1(self):
        snapshots, container = proof('spring-virtual-receiver')
        snapshots[0]['runtime']['http_parallelism'].update(effective=None, evidence='No fixed concurrency equivalent',
                                                         executor_class='observed.VirtualThreadExecutor', current_request_thread_virtual=True)
        self.assertTrue(self.check(snapshots, container, service='spring-virtual-receiver')['passed'])
        self.rejects(snapshots, container, 'unsupported in strict-1', service='spring-virtual-receiver', fairness='strict-1')

    def test_strict_1_rejects_consistent_but_wider_execution_configuration(self):
        for service, control in [('go-receiver', 'GOMAXPROCS'), ('rust-receiver', 'HTTP_SERVER_WORKERS'),
                                 ('quarkus-receiver', 'QUARKUS_HTTP_IO_THREADS'), ('spring-receiver', 'HTTP_SERVER_WORKERS')]:
            snapshots, container = proof(service)
            container[0]['Config']['Env'] = [entry for entry in container[0]['Config']['Env'] if not entry.startswith(control + '=')]
            container[0]['Config']['Env'].append(control + '=2')
            snapshots[0]['runtime']['http_parallelism'].update(requested=2, effective=2)
            self.assertTrue(self.check(snapshots, container, service=service)['passed'])
            self.rejects(snapshots, container, 'one actual HTTP', service=service, fairness='strict-1')

    def test_strict_retry_and_confirm_acknowledgement_guards_are_independent(self):
        snapshots, container = proof()
        self.rejects(snapshots, container, 'zero requested', fairness='strict-1')
        container[0]['Config']['Env'].append('BENCHMARK_KAFKA_RETRIES=0')
        snapshots[0]['producer']['controls']['retries'].update(requested=0, applied=0, effective=0)
        self.assertTrue(self.check(snapshots, container, fairness='strict-1')['passed'])
        container[0]['Config']['Env'].append('BENCHMARK_KAFKA_ACKS=0')
        snapshots[0]['producer']['controls']['acks'].update(requested=0, applied=0, effective=0)
        self.rejects(snapshots, container, 'acknowledgements=0', fairness='strict-1')


if __name__ == '__main__':
    unittest.main()
