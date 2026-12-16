#!/usr/bin/env node
// Offline specification/fixture lint. This never connects to a receiver or Kafka.
import { readFileSync, writeFileSync } from 'node:fs';
import { createRequire } from 'node:module';
import { dirname, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';
import { isDeepStrictEqual } from 'node:util';

const root = resolve(dirname(fileURLToPath(import.meta.url)), '../..');
const require = createRequire(resolve(root, 'services/node-receiver/package.json'));
let Ajv2020;
try {
  Ajv2020 = require('ajv/dist/2020');
} catch {
  throw new Error('Fixture lint needs the locked Node receiver dependencies: run npm ci in services/node-receiver.');
}
const schema = JSON.parse(readFileSync(resolve(root, 'schema/rtb-receiver-v1.schema.json'), 'utf8'));
const ajv = new Ajv2020({ strict: true, allErrors: true, coerceTypes: false, useDefaults: false, removeAdditional: false });
const validateInput = ajv.compile(schema);
const modes = ['http-only', 'confirm', 'enqueue'];
const faults = {
  serialization_failure: { status: 500, record: false },
  producer_unavailable: { status: 503, record: false },
  admission_throw: { status: 503, record: false },
  admission_failed_future: { status: 503, record: false },
  backlog_record_limit: { status: 503, record: false },
  backlog_byte_limit: { status: 503, record: false },
  preparation_limit: { status: 503, record: false, allModes: true },
  final_slot_race: { status: 503, record: false },
  held_admission_then_success: { status: 200, record: true },
  held_admission_then_rejection: { status: 503, record: false },
  admission_deadline_then_late_receipt: { status: 503, record: false },
  held_delivery_then_success: { status: 200, record: true },
  source_mutation_after_receipt: { status: 200, record: true },
  duplicate_completion_callback: { status: 200, record: true },
  delivery_failure_after_receipt: { status: 503, record: true, enqueueStatus: 200 },
  response_deadline_then_late_success: { status: 503, record: true, enqueueStatus: 200 },
  drain_deadline_unsettled: { status: 503, record: true, enqueueStatus: 200 },
  confirm_ack_zero: { status: null, record: false, enqueueStatus: 200, enqueueRecord: true }
};

function ensure(condition, message) {
  if (!condition) throw new Error(message);
}

function hasExactKeys(value, expected) {
  if (!value) return false;
  const keys = Object.keys(value);
  return keys.length === expected.length && keys.every((key) => expected.includes(key));
}

function wellFormed(value) {
  if (typeof value === 'string') return value.isWellFormed();
  if (Array.isArray(value)) return value.every(wellFormed);
  if (value && typeof value === 'object') return Object.entries(value).every(([key, item]) => key.isWellFormed() && wellFormed(item));
  return true;
}

// Inspect raw tokens after JSON.parse has checked syntax. Decoded keys catch
// escaped duplicates; exact lmt tokens avoid binary64 rounding into 0 or 1.
function inspectRawJSON(text) {
  let cursor = 0;
  const whitespace = () => { while (/[\t\n\r ]/.test(text[cursor] ?? '') && cursor < text.length) cursor++; };
  const string = () => {
    const start = cursor++;
    while (cursor < text.length) {
      if (text[cursor] === '\\') { cursor += 2; continue; }
      if (text[cursor++] === '"') return JSON.parse(text.slice(start, cursor));
    }
    throw new Error('Unterminated JSON string');
  };
  const exactBit = (token) => {
    const match = /^(-?)(\d+)(?:\.(\d+))?(?:[eE]([+-]?\d+))?$/.exec(token);
    if (!match) return false;
    const fraction = match[3] ?? '';
    const digits = (match[2] + fraction).replace(/^0+/, '');
    if (!digits) return true;
    if (match[1] || !/^10*$/.test(digits)) return false;
    const trailing = digits.length - 1;
    return Number(match[4] ?? 0) - fraction.length + trailing === 0;
  };
  const value = (path) => {
    whitespace();
    if (text[cursor] === '{') {
      cursor++; whitespace();
      const seen = new Set();
      if (text[cursor] === '}') { cursor++; return; }
      for (;;) {
        whitespace();
        const key = string();
        ensure(!seen.has(key), `Duplicate member: ${key}`);
        seen.add(key); whitespace(); cursor++; // colon, already syntax-checked
        value([...path, key]); whitespace();
        if (text[cursor++] === '}') return;
      }
    }
    if (text[cursor] === '[') {
      cursor++; whitespace();
      if (text[cursor] === ']') { cursor++; return; }
      for (;;) {
        value([...path, '[]']); whitespace();
        if (text[cursor++] === ']') return;
      }
    }
    if (text[cursor] === '"') { string(); return; }
    const start = cursor;
    while (cursor < text.length && !/[\t\n\r ,}\]]/.test(text[cursor])) cursor++;
    const token = text.slice(start, cursor);
    if (path.length === 2 && path[0] === 'device' && path[1] === 'lmt' && /^-?\d/.test(token)) {
      ensure(exactBit(token), 'lmt is not exactly 0 or 1');
    }
  };
  value([]);
}

export function canonicalize(input) {
  const result = { id: input.id };
  for (const objectName of ['site', 'app', 'device', 'user']) {
    if (input[objectName] == null) continue;
    result[objectName] = Object.fromEntries(Object.entries(input[objectName]).filter(([, value]) => value != null));
  }
  result.device.lmt = input.device.lmt ?? 0;
  return result;
}

export function inspectRequest(request) {
  ensure(request?.method === 'POST' && request.path === '/bid-request', 'Corpus covers POST /bid-request only');
  ensure(Array.isArray(request.headers), 'headers must preserve raw duplicates in an array');
  for (const header of request.headers) {
    ensure(typeof header?.name === 'string' && /^[!#$%&'*+.^_`|~0-9A-Za-z-]+$/.test(header.name), 'Invalid fixture header name');
    ensure(typeof header.value === 'string' && !/[\r\n]/.test(header.value), 'Invalid fixture header value');
  }
  ensure(typeof request.body?.data === 'string' && ['utf-8', 'base64'].includes(request.body.encoding), 'Raw body encoding/data required');
  let bytes;
  if (request.body.encoding === 'base64') {
    bytes = Buffer.from(request.body.data, 'base64');
    ensure(bytes.toString('base64') === request.body.data, 'Body base64 must be canonical and padded');
  } else {
    ensure(request.body.data.isWellFormed(), 'Use base64 for malformed UTF-8 bytes');
    bytes = Buffer.from(request.body.data, 'utf8');
  }
  const values = (name) => request.headers.filter((header) => header.name.toLowerCase() === name).map((header) => header.value);
  const types = values('content-type');
  const encodings = values('content-encoding');
  const jsonMedia = /^[\t ]*application\/json[\t ]*(?:;[\t ]*charset[\t ]*=[\t ]*(?:utf-8|"utf-8")[\t ]*)?$/i;
  if (types.length !== 1 || !jsonMedia.test(types[0]) || encodings.length > 1 || (encodings.length === 1 && !/^[\t ]*identity[\t ]*$/i.test(encodings[0]))) {
    return { status: 415, bytes: bytes.length };
  }
  if (bytes.length > 65536) return { status: 413, bytes: bytes.length };
  try {
    ensure(!bytes.subarray(0, 3).equals(Buffer.from([0xef, 0xbb, 0xbf])), 'UTF-8 BOM is unsupported');
    const raw = new TextDecoder('utf-8', { fatal: true, ignoreBOM: true }).decode(bytes);
    const input = JSON.parse(raw);
    inspectRawJSON(raw);
    ensure(wellFormed(input), 'Unpaired Unicode surrogate');
    ensure(validateInput(input), JSON.stringify(validateInput.errors));
    const value = canonicalize(input);
    const filtered = value.device.lmt === 1 || value.device.ip?.startsWith('10.10.') === true;
    return { status: filtered ? 204 : 200, bytes: bytes.length, value, key: input.id };
  } catch (error) {
    return { status: 400, bytes: bytes.length, diagnostic: error.message };
  }
}

export function validateCorpus(corpus) {
  ensure(corpus?.version === 1 && corpus.contract === 'rtb-receiver-v1', 'Unknown corpus version/contract');
  ensure(corpus.accounting_scope === 'fixture-attempt-delta-after-setup', 'Accounting must declare fixture-attempt deltas after setup');
  ensure(Array.isArray(corpus.cases) && corpus.cases.length > 0, 'Nonempty cases required');
  const ids = new Set();
  const results = [];
  for (const fixture of corpus.cases) {
    try {
      ensure(typeof fixture.id === 'string' && /^[a-z0-9][a-z0-9_-]*$/.test(fixture.id), 'Stable case id required');
      ensure(!ids.has(fixture.id), 'Duplicate case id'); ids.add(fixture.id);
      ensure(typeof fixture.category === 'string' && fixture.category && typeof fixture.description === 'string' && fixture.description, 'Case category/description required');
      const parsed = inspectRequest(fixture.request);
      const faultName = fixture.scenario?.fault;
      const fault = faultName ? faults[faultName] : undefined;
      ensure(!faultName || fault, `Unknown fault ${faultName}`);
      if (fault) {
        ensure(parsed.status === 200, 'Fault fixtures require valid unfiltered input');
        ensure(Array.isArray(fixture.scenario.events) && fixture.scenario.events.length > 0, 'Fault fixture needs event ordering');
      }
      if (faultName === 'confirm_ack_zero') ensure(String(fixture.scenario.config?.acks) === '0', 'ack-zero fixture config required');
      ensure(hasExactKeys(fixture.expectations, modes), 'Expect all three modes');
      for (const mode of modes) {
        const expectation = fixture.expectations[mode];
        let status = parsed.status;
        let ownsRecord = parsed.status === 200 && mode !== 'http-only';
        if (fault && (mode !== 'http-only' || fault.allModes)) {
          status = mode === 'enqueue' ? (fault.enqueueStatus ?? fault.status) : fault.status;
          ownsRecord = mode === 'enqueue' ? (fault.enqueueRecord ?? fault.record) : fault.record;
        }
        ensure(expectation?.status === status, `${mode} status: expected ${status}, found ${expectation?.status}`);
        if (status === null) ensure(expectation.outcome === 'unsupported', 'Unsupported profile needs explicit outcome');
        else ensure(expectation.outcome !== 'unsupported', 'HTTP outcome cannot be unsupported');
        if (fault) ensure(Array.isArray(expectation.assertions) && expectation.assertions.length > 0 && expectation.assertions.every((item) => typeof item === 'string' && item.length > 0), `${mode} fault assertions required`);
        if (ownsRecord) {
          ensure(hasExactKeys(expectation.record, ['key', 'topic', 'value']), `${mode} record shape required`);
          ensure(expectation.record.topic === 'configured-topic' && expectation.record.key === parsed.key, `${mode} record routing differs`);
          ensure(isDeepStrictEqual(expectation.record.value, parsed.value), `${mode} canonical value differs`);
        } else ensure(expectation.record == null, `${mode} must not own a record`);
        const countNames = ['admission_candidates', 'admitted', 'admission_rejected', 'admission_undecided', 'client_succeeded', 'client_failed', 'abandoned_unknown', 'outstanding'];
        const checkCounts = (counts, phase) => {
          ensure(counts && countNames.every((name) => name in counts), `${mode} ${phase} accounting fields required`);
          for (const [name, count] of Object.entries(counts)) ensure(Number.isSafeInteger(count) && count >= 0, `${mode} invalid ${phase} ${name} count`);
          ensure(counts.admission_candidates === counts.admitted + counts.admission_rejected + counts.admission_undecided, `${mode} ${phase} admission accounting does not balance`);
          ensure(counts.admitted === counts.client_succeeded + counts.client_failed + counts.abandoned_unknown + counts.outstanding, `${mode} ${phase} terminal accounting does not balance`);
        };
        checkCounts(expectation.accounting, 'final');
        const expectedCounts = Object.fromEntries(countNames.map((name) => [name, 0]));
        if (status !== null && mode !== 'http-only' && parsed.status === 200 && faultName !== 'preparation_limit') {
          expectedCounts.admission_candidates = 1;
          if (ownsRecord) {
            expectedCounts.admitted = 1;
            expectedCounts[faultName === 'delivery_failure_after_receipt' ? 'client_failed' : faultName === 'drain_deadline_unsettled' ? 'abandoned_unknown' : 'client_succeeded'] = 1;
          } else expectedCounts.admission_rejected = 1;
        }
        for (const name of countNames) ensure(expectation.accounting[name] === expectedCounts[name], `${mode} final ${name}: expected ${expectedCounts[name]}`);
        if (faultName === 'preparation_limit') ensure(expectation.accounting.preparation_rejected === 1, `${mode} preparation rejection must be separate`);
        if (expectation.intermediate_accounting) checkCounts(expectation.intermediate_accounting, 'intermediate');
        if (mode !== 'http-only' && ['held_delivery_then_success', 'response_deadline_then_late_success'].includes(faultName)) {
          checkCounts(expectation.intermediate_accounting, 'intermediate');
          ensure(expectation.intermediate_accounting.admitted === 1 && expectation.intermediate_accounting.outstanding === 1 && expectation.intermediate_accounting.client_failed === 0, `${mode} pending outcome must retain admitted work`);
        }
      }
      results.push({ id: fixture.id, outcome: 'pass', request_bytes: parsed.bytes, ...(faultName ? { fault: faultName } : {}) });
    } catch (error) {
      results.push({ id: fixture.id ?? '(missing)', outcome: 'fail', diagnostic: error.message });
    }
  }
  const failed = results.filter((result) => result.outcome === 'fail').length;
  return { kind: 'offline-fixture-lint', contract: corpus.contract, schema_valid: true, case_count: results.length, passed: results.length - failed, failed, receiver_conformance_tested: false, fault_assertions_executed: false, results };
}

if (process.argv[1] && resolve(process.argv[1]) === fileURLToPath(import.meta.url)) {
  const args = process.argv.slice(2);
  const outputIndex = args.indexOf('--output');
  const outputPath = outputIndex >= 0 ? args[outputIndex + 1] : undefined;
  ensure(outputIndex < 0 || (typeof outputPath === 'string' && !outputPath.startsWith('--')), '--output needs a report path');
  if (outputIndex >= 0) args.splice(outputIndex, 2);
  ensure(args.length <= 1 && !args.some((arg) => arg.startsWith('--')), 'Usage: node scripts/lib/validate-conformance-corpus.mjs [corpus.json] [--output report.json]');
  const corpus = JSON.parse(readFileSync(resolve(args[0] ?? resolve(root, 'tests/conformance/corpus.json')), 'utf8'));
  const report = validateCorpus(corpus);
  if (outputPath) writeFileSync(resolve(outputPath), JSON.stringify(report, null, 2) + '\n');
  process.stdout.write(`Offline fixture lint: ${report.passed}/${report.case_count} passed; receivers and fault assertions were not executed.\n`);
  for (const result of report.results.filter((item) => item.outcome === 'fail')) process.stderr.write(`${result.id}: ${result.diagnostic}\n`);
  process.exitCode = report.failed ? 1 : 0;
}
