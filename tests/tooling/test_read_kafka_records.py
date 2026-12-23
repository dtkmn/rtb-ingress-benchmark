"""Execute the real reader against an isolated SDK fake; no broker/socket I/O.

These tests prove observer failure guards, not KafkaJS or receiver conformance.
The fake models run() resolving after a terminal CRASH and delayed startup
resuming during cleanup, which ordinary synchronous mocks would miss.
"""
import base64
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import time
import unittest


READER = Path(__file__).resolve().parents[2] / "scripts/lib/read-kafka-records.mjs"
FAKE_SDK = r"""
const fs = require('node:fs');
const scenario = process.env.READER_TEST_SCENARIO;
const trace = (event, details = {}) => fs.appendFileSync(process.env.READER_TEST_TRACE,
  JSON.stringify({ event, at_ms: performance.now(), ...details }) + '\n');
const delay = (ms) => new Promise(resolve => setTimeout(resolve, ms));
async function startupStep(step) {
  trace(step);
  if (scenario === 'delay_' + step) await delay(160);
  trace(step + '.resolved');
}
async function crash(listener, restartOnFailure, code) {
  const error = new Error('Failed to join consumer group');
  if (code) {
    Object.assign(error, { name: 'KafkaJSProtocolError', code, retriable: true,
      type: code === 14 ? 'GROUP_LOAD_IN_PROGRESS' : 'GROUP_COORDINATOR_NOT_AVAILABLE' });
  } else {
    Object.assign(error, { name: 'KafkaJSGroupCoordinatorNotFound', retriable: false });
  }
  const restart = error.retriable && (!restartOnFailure || await restartOnFailure(error));
  listener({ payload: { error, restart } });
  return restart;
}
class Kafka {
  constructor(options) { trace('kafka.construct', { retry: options.retry }); }
  admin() {
    return {
      connect: () => startupStep('admin.connect'),
      async fetchTopicOffsets() {
        await startupStep('admin.offsets');
        const offset = scenario === 'offset_extra' ? '2' : scenario === 'offset_missing' ? '0' : '1';
        return [{ partition: 0, offset, high: offset, low: '0' }];
      },
      async disconnect() {
        trace('admin.disconnect', { output_exists: fs.existsSync(process.env.READER_TEST_OUTPUT) });
        // Let delayed startup finish *after* cancellation, while cleanup is
        // still active. An unfenced read would now start a consumer.
        if (scenario.startsWith('delay_')) await delay(220);
        trace('admin.disconnect.resolved');
      },
    };
  }
  consumer(options) {
    trace('consumer.construct', { retries: options.retry?.retries });
    let listener, attempts = 0;
    return {
      events: { CRASH: 'consumer.crash' },
      on(event, callback) { trace('consumer.listen', { type: event }); listener = callback; },
      connect: () => startupStep('consumer.connect'),
      subscribe: () => startupStep('consumer.subscribe'),
      async run({ eachMessage }) {
        trace('consumer.run');
        if (scenario === 'startup_crash') { await crash(listener, options.retry?.restartOnFailure); return; }
        if (scenario === 'loading_always' || (scenario === 'loading_once' && attempts++ === 0)
            || scenario === 'other_retriable') {
          if (await crash(listener, options.retry.restartOnFailure, scenario === 'other_retriable' ? 15 : 14)) {
            // KafkaJS resolves run() before its scheduled restart delivers records.
            setTimeout(() => this.run({ eachMessage }), 10);
          }
          return;
        }
        if (scenario === 'no_records') return;
        await eachMessage({ topic: 'guard-topic', partition: 0,
          message: { offset: '0', key: Buffer.from([97, 0, 98]), value: Buffer.from('{"unicode":"😀"}') } });
        if (scenario === 'loading_after_data') await crash(listener, options.retry.restartOnFailure, 14);
        if (scenario === 'extra_record') {
          await eachMessage({ topic: 'guard-topic', partition: 0,
            message: { offset: '1', key: Buffer.from('extra'), value: Buffer.from('{}') } });
        }
      },
      async stop() { trace('consumer.stop'); },
      async disconnect() {
        trace('consumer.disconnect', { output_exists: fs.existsSync(process.env.READER_TEST_OUTPUT) });
        if (scenario === 'cleanup_failure') throw new Error('Injected consumer cleanup failure');
        if (scenario === 'cleanup_crash') { await delay(10); await crash(listener, options.retry?.restartOnFailure); }
        trace('consumer.disconnect.resolved');
      },
    };
  }
}
module.exports = { Kafka, logLevel: { NOTHING: 0 } };
"""


class KafkaReaderGuardTests(unittest.TestCase):
    def invoke(self, scenario, *, count=1, timeout_ms=300, prior_output=None, offsets_only=False, retries=None):
        node = shutil.which("node")
        if not node:
            self.skipTest("Node.js is required to execute the reader")
        with tempfile.TemporaryDirectory(prefix="rtb-reader-guards-") as directory:
            root = Path(directory)
            script = root / "scripts/lib/read-kafka-records.mjs"
            script.parent.mkdir(parents=True)
            shutil.copyfile(READER, script)
            service = root / "services/node-receiver"
            sdk = service / "node_modules/kafkajs"
            sdk.mkdir(parents=True)
            (service / "package.json").write_text('{"name":"node-receiver"}')
            (sdk / "package.json").write_text('{"name":"kafkajs","main":"index.js"}')
            (sdk / "index.js").write_text(FAKE_SDK)
            output, trace = root / "records.json", root / "events.ndjson"
            if prior_output is not None:
                output.write_text(json.dumps(prior_output))
            env = {**os.environ, "READER_TEST_SCENARIO": scenario,
                   "READER_TEST_TRACE": str(trace), "READER_TEST_OUTPUT": str(output)}
            started = time.monotonic()
            result = subprocess.run([node, str(script), "--topic", "guard-topic",
                                     "--count", str(count), "--output", str(output),
                                     "--bootstrap", "isolated-fake:1", "--timeout-ms", str(timeout_ms),
                                     *(["--retries", str(retries)] if retries is not None else []),
                                     *(["--offsets-only", "true"] if offsets_only else [])],
                                    env=env, capture_output=True, text=True, timeout=3)
            elapsed = time.monotonic() - started
            self.assertTrue(output.exists(), result.stderr)
            evidence = json.loads(output.read_text())
            events = [json.loads(line) for line in trace.read_text().splitlines()]
            return result, evidence, events, elapsed

    def assert_failure(self, result, evidence, message):
        self.assertNotEqual(result.returncode, 0, evidence)
        self.assertIn("error", evidence, result.stderr)
        self.assertIn(message, evidence["error"]["message"], evidence)

    def test_complete_proof_preserves_binary_records_and_writes_only_after_cleanup(self):
        result, evidence, events, _ = self.invoke("healthy")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn("error", evidence)
        self.assertEqual(evidence["broker_offsets"][0]["offset"], "1")
        self.assertEqual(evidence["records"], [{"topic": "guard-topic", "partition": 0,
            "offset": "0", "key_base64": base64.b64encode(b"a\0b").decode(),
            "value_base64": base64.b64encode('{"unicode":"😀"}'.encode()).decode()}])
        cleanup = [event for event in events if event["event"] in ("admin.disconnect", "consumer.disconnect")]
        self.assertEqual(len(cleanup), 2)
        self.assertTrue(all(event["output_exists"] is False for event in cleanup))
        self.assertEqual(evidence["observer_policy"]["retries"], 5)
        self.assertEqual(evidence["coordinator_restarts"], 0)
        self.assertEqual(next(event for event in events if event["event"] == "kafka.construct")["retry"]["retries"], 5)
        self.assertEqual(next(event for event in events if event["event"] == "consumer.construct")["retries"], 5)

    def test_loading_coordinator_restarts_before_data_and_still_reads_the_record(self):
        result, evidence, _, _ = self.invoke("loading_once")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(evidence["coordinator_restarts"], 1)
        record, = evidence["records"]
        self.assertEqual(base64.b64decode(record["key_base64"]), b"a\0b")

    def test_coordinator_restart_guards_preserve_terminal_crashes(self):
        for scenario, retries, restarts, code in (("loading_once", 0, 0, 14), ("loading_always", 2, 2, 14),
                                                  ("loading_after_data", 2, 0, 14), ("other_retriable", 2, 0, 15)):
            with self.subTest(scenario=scenario):
                result, evidence, _, _ = self.invoke(scenario, retries=retries)
                self.assert_failure(result, evidence, "Kafka consumer crashed")
                self.assertEqual(evidence["consumer_evidence"]["crash"]["code"], code)
                self.assertFalse(evidence["consumer_evidence"]["restart"])
                self.assertEqual(evidence["coordinator_restarts"], restarts)

    def test_terminal_startup_crash_fails_without_waiting_for_record_deadline(self):
        result, evidence, events, elapsed = self.invoke("startup_crash")
        self.assert_failure(result, evidence, "Kafka consumer crashed")
        self.assertEqual(evidence["records"], [])
        self.assertEqual(evidence["consumer_evidence"]["crash"]["name"], "KafkaJSGroupCoordinatorNotFound")
        self.assertFalse(evidence["consumer_evidence"]["restart"])
        self.assertLess(elapsed, 1)
        order = [event["event"] for event in events]
        self.assertLess(order.index("consumer.listen"), order.index("consumer.run"))

    def test_deadline_fences_startup_that_resumes_during_cleanup(self):
        for step, forbidden in (("admin.connect", "admin.offsets"),
                                ("admin.offsets", "consumer.connect"),
                                ("consumer.connect", "consumer.subscribe"),
                                ("consumer.subscribe", "consumer.run")):
            with self.subTest(step=step):
                result, evidence, events, _ = self.invoke("delay_" + step, timeout_ms=100)
                self.assert_failure(result, evidence, "absolute deadline")
                order = [event["event"] for event in events]
                self.assertIn(step + ".resolved", order)
                self.assertLess(order.index("admin.disconnect"), order.index(step + ".resolved"))
                self.assertNotIn(forbidden, order)

    def test_cleanup_failure_replaces_stale_healthy_output_with_failure_evidence(self):
        result, evidence, _, _ = self.invoke("cleanup_failure", prior_output={"records": [], "old_success": True})
        self.assert_failure(result, evidence, "Injected consumer cleanup failure")
        self.assertNotIn("old_success", evidence)
        self.assertEqual(len(evidence["records"]), 1)  # Completed records do not hide failed cleanup.

    def test_crash_during_cleanup_cannot_be_hidden_by_completed_record_count(self):
        result, evidence, _, _ = self.invoke("cleanup_crash")
        self.assert_failure(result, evidence, "Kafka consumer crashed")
        self.assertEqual(len(evidence["records"]), 1)
        self.assertEqual(evidence["consumer_evidence"]["crash"]["name"], "KafkaJSGroupCoordinatorNotFound")

    def test_extra_observed_record_is_rejected_even_with_exact_log_end_count(self):
        result, evidence, _, _ = self.invoke("extra_record")
        self.assert_failure(result, evidence, "Observed record count differs")
        self.assertEqual(evidence["broker_offsets"][0]["offset"], "1")
        self.assertEqual(len(evidence["records"]), 2)

    def test_offsets_only_checks_the_count_without_collecting_payloads(self):
        result, evidence, events, _ = self.invoke("no_records", offsets_only=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(evidence["offsets_only"])
        self.assertEqual(evidence["broker_offsets"][0]["offset"], "1")
        self.assertEqual(evidence["records"], [])
        self.assertNotIn("consumer.connect", [e["event"] for e in events])
        result, evidence, _, _ = self.invoke("no_records", offsets_only=True, count=0)
        self.assert_failure(result, evidence, "Broker log-end")

    def test_nonempty_or_excess_log_end_count_blocks_consumer_start(self):
        for count in (0, 1):
            with self.subTest(count=count):
                result, evidence, events, _ = self.invoke("offset_extra", count=count)
                self.assert_failure(result, evidence, "Broker log-end record count differs")
                self.assertEqual(evidence["records"], [])
                self.assertNotIn("consumer.connect", [event["event"] for event in events])

    def test_missing_offsets_or_records_cannot_be_promoted_after_deadline(self):
        for scenario in ("offset_missing", "no_records"):
            with self.subTest(scenario=scenario):
                result, evidence, _, _ = self.invoke(scenario, timeout_ms=100)
                self.assert_failure(result, evidence, "absolute deadline")
                self.assertEqual(evidence["records"], [])


if __name__ == "__main__":
    unittest.main()
