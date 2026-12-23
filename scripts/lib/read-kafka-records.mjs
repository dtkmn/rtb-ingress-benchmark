#!/usr/bin/env node
// Bounded healthy integration evidence. Binary keys/values remain lossless.
import { createRequire } from 'node:module';
import { dirname, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';
import { writeFileSync } from 'node:fs';
import { randomUUID } from 'node:crypto';

const root = resolve(dirname(fileURLToPath(import.meta.url)), '../..');
const require = createRequire(resolve(root, 'services/node-receiver/package.json'));
const { Kafka, logLevel } = require('kafkajs');
const args = Object.fromEntries(Array.from({ length: (process.argv.length - 2) / 2 }, (_, i) => [process.argv[2 + i * 2], process.argv[3 + i * 2]]));
const topic = args['--topic'], count = Number(args['--count']), timeoutMs = Number(args['--timeout-ms'] || 30000);
const retries = Number(args['--retries'] ?? 5);
if (!topic || !Number.isSafeInteger(count) || count < 0 || !args['--output']
    || !Number.isSafeInteger(timeoutMs) || timeoutMs <= 0 || !Number.isSafeInteger(retries) || retries < 0) {
  throw new Error('Require --topic TOPIC --count N --output FILE, positive integer --timeout-ms and nonnegative integer --retries');
}
// Observer retries are separate from the receiver settings under comparison.
const observerPolicy = { timeout_ms: timeoutMs, retries, initial_retry_time_ms: 100, max_retry_time_ms: 1000,
  connection_timeout_ms: 5000, request_timeout_ms: 5000, automatic_restart: retries > 0,
  restart_before_first_record_on: 'GROUP_LOAD_IN_PROGRESS' };
const kafka = new Kafka({ clientId: 'receiver-parity-check', brokers: (args['--bootstrap'] || 'localhost:9392').split(','), logLevel: logLevel.NOTHING,
  connectionTimeout: 5000, requestTimeout: 5000, retry: { retries, initialRetryTime: 100, maxRetryTime: 1000 } });
const admin = kafka.admin();
const consumer = kafka.consumer({ groupId: 'receiver-parity-' + randomUUID(), allowAutoTopicCreation: false,
  retry: { retries, initialRetryTime: 100, maxRetryTime: 1000, restartOnFailure } });
const records = [];
let timer;
let consumerStarted = false;
let cancelled = false;
let crashEvidence;
let approvedRestart;
let coordinatorRestarts = 0;
let offsets;
let completed;
const done = new Promise((resolve) => { completed = resolve; });
function errorEvidence(error) {
  return error && { name: error.name, message: error.message, type: error.type, code: error.code, retriable: error.retriable, cause: errorEvidence(error.cause) };
}
// KafkaJS can fail the initial group join while the coordinator loads. Rejoining
// after consuming any records could replay them because auto-commit is off.
async function restartOnFailure(error) {
  if (cancelled || crashEvidence || records.length || coordinatorRestarts >= retries ||
      error?.type !== observerPolicy.restart_before_first_record_on || error.code !== 14 || error.retriable !== true) return false;
  approvedRestart = error;
  return true;
}
consumer.on(consumer.events.CRASH, ({ payload }) => {
  // KafkaJS emits CRASH even when it schedules a restart. Keep waiting for records.
  if (payload.restart === true && approvedRestart && payload.error === approvedRestart && !cancelled) {
    approvedRestart = undefined;
    coordinatorRestarts++;
    return;
  }
  crashEvidence = { crash: errorEvidence(payload.error), restart: payload.restart };
  completed(crashEvidence);
});
function checkActive() {
  if (cancelled) throw new Error('Kafka observer operation cancelled');
  if (crashEvidence) {
    const error = new Error('Kafka consumer crashed: ' + JSON.stringify(crashEvidence));
    error.consumer_evidence = crashEvidence;
    throw error;
  }
}
const deadline = new Promise((_, reject) => { timer = setTimeout(() => {
  cancelled = true;
  reject(new Error('Kafka observer exceeded its absolute deadline'));
}, timeoutMs); });
async function read() {
  await admin.connect();
  checkActive();
  for (;;) {
    offsets = await admin.fetchTopicOffsets(topic);
    checkActive();
    const total = offsets.reduce((sum, item) => sum + BigInt(item.offset), 0n);
    if (total === BigInt(count)) break;
    if (count === 0 || total > BigInt(count)) {
      throw new Error('Broker log-end record count differs from expected healthy admissions: ' + JSON.stringify(offsets));
    }
    await new Promise((resolve) => setTimeout(resolve, 50));
    checkActive();
  }
  // Large benchmark windows need the aggregate log end, without consuming the topic.
  if (count === 0 || args['--offsets-only'] === 'true') {
    return;
  } else {
    consumerStarted = true;
    await consumer.connect();
    checkActive();
    await consumer.subscribe({ topic, fromBeginning: true });
    checkActive();
    await consumer.run({ autoCommit: false, eachMessage: async ({ topic, partition, message }) => {
      records.push({ topic, partition, offset: message.offset, key_base64: message.key?.toString('base64') ?? null, value_base64: message.value?.toString('base64') ?? null });
      if (records.length >= count) completed();
    } });
    checkActive();
    await done;
    checkActive();
    await consumer.stop();
    checkActive();
    if (records.length !== count) throw new Error('Observed record count differs from expected');
  }
}
let failure;
try {
  await Promise.race([read(), deadline]);
} catch (error) {
  cancelled = true;
  failure = error;
} finally {
  clearTimeout(timer);
  cancelled = true;
  let cleanupTimer;
  try {
    await Promise.race([
      Promise.all([consumerStarted ? consumer.disconnect() : Promise.resolve(), admin.disconnect()]),
      new Promise((_, reject) => { cleanupTimer = setTimeout(() => reject(new Error('Kafka observer cleanup deadline')), 10000); })
    ]);
  } catch (error) {
    failure ??= error;
  } finally {
    clearTimeout(cleanupTimer);
  }
}
if (crashEvidence && !failure) {
  failure = new Error('Kafka consumer crashed: ' + JSON.stringify(crashEvidence));
  failure.consumer_evidence = crashEvidence;
}
writeFileSync(args['--output'], JSON.stringify({ topic, expected_records: count, observer_policy: observerPolicy,
  coordinator_restarts: coordinatorRestarts,
  ...(args['--offsets-only'] === 'true' && { offsets_only: true }),
  broker_offsets: offsets, records, ...(failure ? { error: errorEvidence(failure), consumer_evidence: crashEvidence } : {}) }, null, 2) + '\n');
if (failure) throw failure;
