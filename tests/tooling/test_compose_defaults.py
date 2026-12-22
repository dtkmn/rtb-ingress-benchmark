"""Check the local Compose model without starting containers or pulling images."""
import json
import os
from pathlib import Path
import subprocess
import unittest


ROOT = Path(__file__).resolve().parents[2]


def render(*targets, profile=None, benchmark=False):
    command = ['docker', 'compose', '--env-file', os.devnull, '-f', 'docker-compose.yml']
    if benchmark:
        command.extend(['-f', 'docker-compose.benchmark.yml'])
    if profile:
        command.extend(['--profile', profile])
    # Keep the developer's .env, enabled profiles and credentials out of the model.
    env = {key: os.environ[key] for key in ('HOME', 'PATH', 'DOCKER_CONFIG') if key in os.environ}
    return json.loads(subprocess.check_output(
        [*command, 'config', '--format', 'json', *targets], cwd=ROOT, env=env, timeout=30))


class ComposeDefaults(unittest.TestCase):
    def test_benchmark_only_changes_kafka_startup_and_health_probe(self):
        normal = render(profile='*')['services']
        benchmark = render(profile='*', benchmark=True)['services']
        kafka = normal['kafka']
        self.assertIn('kafka-broker-api-versions', kafka['healthcheck']['test'])
        kafka['command'] = ['/etc/confluent/docker/run']
        kafka['healthcheck']['test'] = ['CMD', 'bash', '-c', 'exec 3<>/dev/tcp/127.0.0.1/9092']
        self.assertEqual(normal, benchmark)

    def test_kafka_receives_docker_stop_directly(self):
        startup = render('kafka')['services']['kafka']['command'][-1]
        # A background broker behind a waiting shell needed SIGKILL on shutdown.
        self.assertIn('/scripts/create-kafka-topics.sh', startup)
        self.assertTrue(startup.rstrip().endswith('& exec /etc/confluent/docker/run'), startup)

    def test_only_requested_services_and_their_dependencies_start(self):
        for targets, expected in [
            ((), {'kafka'}),
            (('postgres',), {'postgres'}),
            (('quarkus-receiver',), {'kafka', 'quarkus-receiver'}),
            (('c-h2o-receiver',), {'kafka', 'c-h2o-receiver'}),
            (('quarkus-sinker',), {'kafka', 'postgres', 'quarkus-sinker'}),
            (('grafana',), {'grafana', 'prometheus'}),
        ]:
            with self.subTest(targets=targets):
                self.assertEqual(set(render(*targets)['services']), expected)

    def test_all_published_ports_are_loopback_tcp(self):
        services = render(profile='*')['services']
        published = set()
        for name, service in services.items():
            self.assertNotEqual(service.get('network_mode'), 'host', name)
            for port in service.get('ports', []):
                self.assertEqual(port.get('host_ip'), '127.0.0.1', name)
                self.assertEqual(port['protocol'], 'tcp', name)
                published.add(int(port['published']))
        self.assertEqual(published, {3000, 5432, *range(8070, 8080), 9000, 9090, 9092})

    def test_grafana_requires_login_and_an_external_secret(self):
        config = render('grafana')
        grafana = config['services']['grafana']
        env = grafana['environment']
        self.assertEqual(env['GF_AUTH_ANONYMOUS_ENABLED'], 'false')
        self.assertNotIn('GF_AUTH_ANONYMOUS_ORG_ROLE', env)
        self.assertNotIn('GF_SECURITY_ADMIN_PASSWORD', env)
        secret, = grafana['secrets']
        self.assertEqual(config['secrets'][secret['source']]['environment'], 'GRAFANA_ADMIN_PASSWORD')
        self.assertEqual(env['GF_SECURITY_ADMIN_PASSWORD__FILE'], secret['target'])


if __name__ == '__main__':
    unittest.main()
