import test from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { inspectRequest, validateCorpus } from '../../scripts/lib/validate-conformance-corpus.mjs';

const corpus = JSON.parse(readFileSync(new URL('./corpus.json', import.meta.url), 'utf8'));
const baseline = corpus.cases.find((fixture) => fixture.id === 'valid_k6_baseline');

test('the complete golden corpus has consistent raw requests and expectations', () => {
  const report = validateCorpus(corpus);
  assert.equal(report.failed, 0, JSON.stringify(report.results.filter((result) => result.outcome === 'fail')));
  assert.equal(report.receiver_conformance_tested, false);
  assert.equal(report.fault_assertions_executed, false);
});

test('mode and record keys may be reordered but must match exactly', () => {
  const check = (expectations) => validateCorpus({ ...corpus, cases: [{ ...baseline, expectations }] }).results[0];
  const { enqueue, confirm, 'http-only': httpOnly } = baseline.expectations;
  const { topic, key, value } = confirm.record;
  const modes = { enqueue, confirm, 'http-only': httpOnly };
  const withRecord = (record) => ({ ...modes, confirm: { ...confirm, record } });
  assert.equal(check(withRecord({ topic, key, value })).outcome, 'pass');

  for (const record of [{ topic, key }, { topic, key, Value: value }, { topic, key, value, extra: true }]) {
    assert.match(check(withRecord(record)).diagnostic, /confirm record shape required/);
  }
  for (const invalid of [{ enqueue, confirm }, { enqueue, confirm, httpOnly }, { ...modes, extra: httpOnly }]) {
    assert.match(check(invalid).diagnostic, /Expect all three modes/);
  }
});

test('fixture lint rejects dropped workload fields and wrong topic/key expectations', () => {
  for (const mutate of [
    (record) => { delete record.value.site.id; },
    (record) => { delete record.value.device.ua; },
    (record) => { record.topic = 'other-topic'; },
    (record) => { record.key = 'trimmed-or-other-id'; }
  ]) {
    const altered = structuredClone(corpus);
    mutate(altered.cases.find((fixture) => fixture.id === baseline.id).expectations.enqueue.record);
    assert.equal(validateCorpus(altered).failed, 1);
  }
});

test('fixture lint rejects missing accounting, false timeout failure and premature credit release', () => {
  for (const mutate of [
    (expectation) => { delete expectation.accounting; },
    (expectation) => { expectation.accounting.client_succeeded = 0; expectation.accounting.client_failed = 1; },
    (expectation) => { expectation.intermediate_accounting.outstanding = 0; expectation.intermediate_accounting.client_failed = 1; }
  ]) {
    const altered = structuredClone(corpus);
    const fixture = altered.cases.find((item) => item.scenario?.fault === 'response_deadline_then_late_success');
    assert.ok(fixture, 'late-outcome fixture must remain present');
    mutate(fixture.expectations.confirm);
    assert.equal(validateCorpus(altered).failed, 1);
  }
});

test('fixture lint rejects duplicate ids and a fabricated HTTP result for an unsupported profile', () => {
  const duplicate = structuredClone(corpus);
  duplicate.cases[1].id = duplicate.cases[0].id;
  assert.equal(validateCorpus(duplicate).failed, 1);
  const unsupported = structuredClone(corpus);
  unsupported.cases.find((item) => item.scenario?.fault === 'confirm_ack_zero').expectations.confirm.status = 200;
  assert.equal(validateCorpus(unsupported).failed, 1);
});

test('raw number validation rejects precision loss while accepting exactly integral spellings', () => {
  for (const [token, status] of [
    ['0.0', 200], ['-0', 200], ['1e0', 204], ['0.01000e2', 204], ['10e-1', 204],
    ['1.00000000000000001', 400], ['1e-9999', 400], [`1.${'0'.repeat(4096)}1`, 400]
  ]) {
    const request = structuredClone(baseline.request);
    request.body.data = request.body.data.replace('"lmt":0', `"lmt":${token}`);
    assert.equal(inspectRequest(request).status, status, token);
  }
});

test('media errors take precedence over oversized or malformed JSON bodies', () => {
  const request = structuredClone(baseline.request);
  request.headers[0].value = 'text/plain';
  request.body.data = '{'.repeat(65537);
  assert.equal(inspectRequest(request).status, 415);
});
