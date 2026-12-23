"""Exercise sustained transport with mocked SSH and counting responder only."""
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from k6 import remote_sustained


ROOT = Path(__file__).resolve().parents[2]
HOSTS = dict(BENCHMARK_AWS_SUSTAINED="1", BENCHMARK_WORKLOAD="sustained-trial",
             BENCHMARK_K6_HOST="10.0.0.2", BENCHMARK_TARGET_IP="10.0.0.3")
FIXED = dict(PREALLOCATED_VUS="400", MAX_VUS="400", TRAFFIC_RATES="", LMT_PERCENT="0", BLOCKED_IP_PERCENT="0")
TRIAL = dict(RATE="8000", DURATION="3m", SUSTAINED_MINUTES="3")
CALIBRATION = dict(RATE="3750", DURATION="1m", SUSTAINED_MINUTES="1")
GO_MODE = dict(BENCHMARK_WORKLOAD="go-kafka-trial", BENCHMARK_AWS_GO_DIAGNOSTIC="1")
H2O_MODE = dict(BENCHMARK_AWS_H2O_ONLY="1")


class TransportTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.home = Path(directory.name)
        self.output = self.home / "aws-sustained" / "window.json"
        self.output.parent.mkdir()
        self.status = self.output.with_suffix(".exit")
        mock = patch.object(remote_sustained.subprocess, "run")
        self.ssh = mock.start()
        self.addCleanup(mock.stop)
        self.ssh.return_value = subprocess.CompletedProcess([], 0, b'{"metrics":{"iterations":{"count":1}}}')

    def invoke(self, port="8070", window=TRIAL, **overrides):
        env = HOSTS | FIXED | window | overrides | {"HOME": str(self.home), "PATH": "/offline",
                                                  "AWS_SESSION_TOKEN": "fixture-only"}
        args = [port] if port == "--check" else [port, str(self.output)]
        with patch.dict(os.environ, env, clear=True), patch.object(sys, "argv", ["remote_sustained.py", *args]):
            return remote_sustained.main()

    def test_check_is_offline_and_requires_explicit_opt_in_and_private_hosts(self):
        self.assertEqual(self.invoke("--check"), 0)
        for change in (dict(BENCHMARK_AWS_SUSTAINED=""), dict(BENCHMARK_K6_BIN="k6"),
                       dict(BENCHMARK_TARGET_IP="10.0.0.2"), dict(BENCHMARK_K6_HOST="127.0.0.1"),
                       dict(BENCHMARK_TARGET_IP="203.0.113.1"), dict(BENCHMARK_K6_HOST="10.0.0.2;false")):
            with self.subTest(change=change), self.assertRaises(ValueError):
                self.invoke("--check", **change)
        self.ssh.assert_not_called()

    def test_invalid_schedule_or_filter_never_starts_ssh(self):
        for port, settings in (("8074", TRIAL), ("8071", CALIBRATION), ("8078", TRIAL), ("8070;", TRIAL),
                               ("8070", {"DURATION": "10s", "RATE": "3001"}), ("8072", dict(TRIAL, DURATION="10m")),
                               ("8074", dict(CALIBRATION, RATE="12500")), ("8072", dict(TRIAL, RATE="10000")),
                               ("8072", dict(TRIAL, DURATION="10m", SUSTAINED_MINUTES="10")),
                               ("8070", TRIAL | {"RATE": "3000;false"}), ("8072", TRIAL | {"VUS": "100"}),
                               ("8073", TRIAL | {"TRAFFIC_RATES": "1,2,3"}), ("8073", TRIAL | {"MAX_VUS": "401"}),
                               ("8070", TRIAL | {"LMT_PERCENT": "1"}), ("8072", TRIAL | {"BLOCKED_IP_PERCENT": "1"})):
            with self.subTest(port=port, settings=settings), self.assertRaises(ValueError):
                self.invoke(port, settings)
        self.ssh.assert_not_called()
        self.assertFalse(self.status.exists())

    def test_h2o_transport_is_separate_from_the_campaign_and_go_diagnostic(self):
        for port, settings in (("8079", TRIAL), ("8070", H2O_MODE | TRIAL),
                               ("8079", H2O_MODE | dict(TRIAL, RATE="10000")),
                               ("8074", H2O_MODE | dict(CALIBRATION, RATE="12500")),
                               ("--check", dict(BENCHMARK_AWS_H2O_ONLY="0")),
                               ("--check", H2O_MODE | GO_MODE)):
            with self.subTest(port=port, settings=settings), self.assertRaises(ValueError):
                self.invoke(port, settings)
        self.ssh.assert_not_called()
        self.assertFalse(self.status.exists())

    def test_go_diagnostic_rejects_other_modes_receivers_and_windows_before_ssh(self):
        self.assertEqual(self.invoke("--check", **GO_MODE), 0)
        for mismatch in (dict(BENCHMARK_AWS_GO_DIAGNOSTIC="1"), dict(BENCHMARK_WORKLOAD="go-kafka-trial"),
                         dict(GO_MODE, BENCHMARK_AWS_GO_DIAGNOSTIC="0")):
            with self.subTest(mismatch=mismatch), self.assertRaises(ValueError):
                self.invoke("--check", **mismatch)
        for port, settings in (("8073", dict(DURATION="10s", RATE="3000")),
                               ("8076", dict(TRIAL, RATE="10000")), ("8072", TRIAL), ("8074", CALIBRATION),
                               ("8072", dict(RATE="10000", DURATION="10m", SUSTAINED_MINUTES="10")),
                               ("8074", dict(TRIAL, RATE="12500"))):
            with self.subTest(port=port, settings=settings), self.assertRaises(ValueError):
                self.invoke(port, settings, **GO_MODE)
        self.ssh.assert_not_called()
        self.assertFalse(self.status.exists())

    def test_window_binds_script_digest_target_timeout_and_threshold_exit(self):
        digest = hashlib.sha256((ROOT / "k6/load-test.js").read_bytes()).hexdigest()
        warmup = dict(DURATION="10s", RATE="3000")
        for port, settings, seconds in (("8070", warmup, 10), ("8074", warmup, 10),
                                        ("8074", CALIBRATION, 60), ("8074", dict(CALIBRATION, RATE="10000"), 60),
                                        ("8071", TRIAL, 180), ("8072", TRIAL, 180), ("8073", TRIAL, 180),
                                        ("8075", TRIAL, 180), ("8076", TRIAL, 180), ("8077", TRIAL, 180)):
            with self.subTest(port=port, settings=settings):
                code = 99 if port == "8073" else 0
                self.ssh.return_value.returncode = code
                self.assertEqual(self.invoke(port, settings), code)
                args, kwargs = self.ssh.call_args
                self.assertIn("ubuntu@10.0.0.2", args[0])
                self.assertIn("-oStrictHostKeyChecking=yes", args[0])
                self.assertNotIn("fixture-only", str(self.ssh.call_args))
                script = kwargs["input"].decode()
                self.assertIn(f"{digest}  k6/load-test.js", script)
                self.assertIn(f"BASE_URL=http://10.0.0.3:{port} DURATION={settings['DURATION']} "
                              f"RATE={settings['RATE']} ", script)
                self.assertIn("BENCHMARK_AWS_SUSTAINED=1 BENCHMARK_TARGET_IP=10.0.0.3", script)
                self.assertIn("PREALLOCATED_VUS=400 MAX_VUS=400 LMT_PERCENT=0 BLOCKED_IP_PERCENT=0", script)
                self.assertEqual("SUSTAINED_MINUTES=" in script, seconds != 10)
                self.assertIn(f"timeout -k 5s {seconds + 60}s", script)
                self.assertEqual(kwargs["timeout"], seconds + 90)
                self.assertEqual(self.output.read_bytes(), self.ssh.return_value.stdout)
                self.assertEqual(self.status.read_text().strip(), str(code))
                self.output.unlink()
                self.status.unlink()

    def test_output_escape_is_rejected_before_creating_evidence_or_starting_ssh(self):
        root = self.output.parent
        sibling = self.home / "aws-sustained-other"
        sibling.mkdir()
        (root / "link").symlink_to(sibling, target_is_directory=True)
        for parent in (root / ".." / sibling.name, root / "link"):
            self.output = parent / "window.json"
            with self.subTest(parent=parent), self.assertRaisesRegex(ValueError, "aws-sustained"):
                self.invoke()
        self.assertEqual(list(sibling.iterdir()), [])
        self.ssh.assert_not_called()

    def test_missing_summary_and_reused_evidence_cannot_pass(self):
        self.ssh.return_value.stdout = b'{"metrics":{}}'
        with self.assertRaises(ValueError):
            self.invoke()
        self.assertFalse(self.output.exists())
        self.assertTrue(self.status.exists())
        with self.assertRaises(ValueError):
            self.invoke()
        self.status.unlink()
        self.output.write_text("earlier observation")
        with self.assertRaises(ValueError):
            self.invoke()
        self.assertEqual(self.output.read_text(), "earlier observation")
        self.output.unlink()
        self.output.symlink_to("unused.json")
        with self.assertRaises(ValueError):
            self.invoke()
        self.ssh.assert_called_once()

    def test_connection_failure_keeps_exit_status_without_a_local_retry(self):
        self.ssh.return_value = subprocess.CompletedProcess([], 255, b"")
        self.assertEqual(self.invoke(), 255)
        self.assertEqual(self.status.read_text().strip(), "255")
        self.assertFalse(self.output.exists())
        self.ssh.assert_called_once()


class GeneratorTests(unittest.TestCase):
    @unittest.skipUnless(shutil.which("k6"), "requires k6 inspect")
    def test_script_accepts_only_explicit_private_target_and_matching_ports(self):
        for port, settings, valid in (("8070", TRIAL, True), ("8074", CALIBRATION, True),
                                      ("8074", dict(CALIBRATION, RATE="10000"), True),
                                      ("8074", dict(CALIBRATION, RATE="12500"), True),
                                      ("8072", dict(TRIAL, RATE="10000"), True),
                                      ("8073", dict(DURATION="10s", RATE="3000"), True),
                                      ("8075", TRIAL, True), ("8076", TRIAL, True), ("8077", TRIAL, True),
                                      ("8079", H2O_MODE | TRIAL, True),
                                      ("8079", H2O_MODE | dict(DURATION="10s", RATE="3000"), True),
                                      ("8074", H2O_MODE | CALIBRATION, True),
                                      ("8079", TRIAL, False), ("8072", H2O_MODE | TRIAL, False),
                                      ("8079", H2O_MODE | dict(TRIAL, RATE="10000"), False),
                                      ("8074", H2O_MODE | dict(CALIBRATION, RATE="12500"), False),
                                      ("8078", TRIAL, False), ("8074", TRIAL, False), ("8070", CALIBRATION, False),
                                      ("8070", TRIAL | {"BENCHMARK_AWS_SUSTAINED": "0"}, False),
                                      ("8070", TRIAL | {"BENCHMARK_TARGET_IP": "10.0.0.4"}, False),
                                      ("8070", TRIAL | {"BENCHMARK_TARGET_IP": "203.0.113.4",
                                                        "BASE_URL": "http://203.0.113.4:8070"}, False)):
            with self.subTest(port=port, settings=settings):
                env = HOSTS | FIXED | {"BASE_URL": f"http://10.0.0.3:{port}"} | settings
                args = [arg for key, value in env.items() for arg in ("-e", f"{key}={value}")]
                result = subprocess.run(["k6", "inspect", "--execution-requirements", *args, "k6/load-test.js"],
                                        cwd=ROOT, env=dict(PATH=os.environ["PATH"], K6_NO_USAGE_REPORT="true"),
                                        timeout=15, capture_output=True, text=True)
                self.assertEqual(result.returncode == 0, valid, result.stderr)
                if valid:
                    self.assertEqual(json.loads(result.stdout)["maxRedirects"], 0)
                else:
                    self.assertIn("Sustained traffic requires an approved target", result.stderr)

    @unittest.skipUnless(shutil.which("node"), "requires Node.js")
    def test_calibration_uses_distinct_remote_windows_and_counts_warmup(self):
        with tempfile.TemporaryDirectory() as tmp:
            stub = Path(tmp) / "offline.cjs"
            stub.write_text("""
const assert = require('node:assert/strict');
const cp = require('node:child_process');
const { EventEmitter } = require('node:events');
let server;
require('node:http').Server.prototype.listen = function (port, host) {
    assert.deepEqual([port, host], [8074, '10.0.0.3']);
    server = this;
    this.address = () => ({ port });
    this.close = () => {};
    process.nextTick(() => this.emit('listening'));
};
cp.execFileSync = (command, args) => assert.deepEqual(args, ['k6/remote_sustained.py', '--check']);
cp.spawn = (command, args, {env}) => {
    assert.deepEqual(args.slice(0, 2), ['k6/remote_sustained.py', '8074']);
    const warm = args[2].endsWith('warmup.json');
    assert.deepEqual([env.DURATION, env.RATE, env.SUSTAINED_MINUTES],
        warm ? ['10s', '3000', undefined] : ['1m', '3750', '1']);
    const count = warm ? 30000 : 225000;
    const req = { resume() {}, on(key, cb) { cb(); }, method: 'POST', url: '/bid-request' };
    const res = { writeHead() { return this; }, end() {} };
    for (let i = 0; i < count; ++i) server.emit('request', req, res);
    const metrics = { http_reqs: {count, rate: Number(env.RATE)}, iterations: {count},
        accepted_responses: {count}, http_req_failed: {value: 0}, vus_max: {value: 400},
        checks: {passes: count, fails: 0}, valid_responses: {passes: count, fails: 0} };
    if (warm && env.MISS === 'warmup') metrics.dropped_iterations = {count: 1};
    if (!warm && env.MISS === 'count') metrics.http_reqs.count--;
    require('node:fs').writeFileSync(args[2], JSON.stringify({metrics}));
    const proc = new EventEmitter();
    proc.stdout = new EventEmitter();
    proc.stderr = new EventEmitter();
    process.nextTick(() => proc.emit('close', 0));
    return proc;
};
require('node:module').syncBuiltinESMExports();
""")
            cmd = [shutil.which("node"), "--require", str(stub), "k6/calibrate.mjs"]
            env = HOSTS | FIXED | {"PATH": tmp}
            selection = subprocess.run([*cmd, "--print-generator"], cwd=ROOT, env=env,
                                       capture_output=True, text=True, timeout=5)
            self.assertEqual(selection.returncode, 0, selection.stderr)
            self.assertTrue(selection.stdout.strip().endswith("/python3"))
            for change in ({"BENCHMARK_AWS_GO_DIAGNOSTIC": "1"}, {"BENCHMARK_WORKLOAD": "go-kafka-trial"},
                           GO_MODE | CALIBRATION, GO_MODE | {"BENCHMARK_AWS_SUSTAINED": "0"}):
                with self.subTest(change=change):
                    rejected = subprocess.run([*cmd, "--print-generator"], cwd=ROOT, env=env | change,
                                              capture_output=True, text=True, timeout=5)
                    self.assertNotEqual(rejected.returncode, 0)
                    self.assertFalse(rejected.stdout)
            for fault, message in (("", ""), ("warmup", "warm-up failed"), ("count", "POST count mismatch")):
                with self.subTest(fault=fault):
                    output = Path(tmp) / f"result-{fault}"
                    output.mkdir()
                    run = subprocess.run([*cmd, str(output)], cwd=ROOT, env=env | CALIBRATION | {"MISS": fault},
                                         capture_output=True, text=True, timeout=5)
                    if message:
                        self.assertNotEqual(run.returncode, 0)
                        self.assertIn(message, run.stderr)
                    else:
                        self.assertEqual(run.returncode, 0, run.stderr)
                        self.assertEqual((output / "calibration-run-01-summary.count").read_text(), "225000")
