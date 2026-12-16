#!/usr/bin/env python3
"""Check F3 raw HTTP fixtures and healthy Kafka value/key/topic parity.

Targets an already running receiver with one worker and a fresh topic. This is
the 52 non-fault business cases, not the full F5 fault/image/performance gate.
"""
import argparse
import base64
from collections import Counter
import http.client
import json
from pathlib import Path
import subprocess
import time
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parents[2]
COUNT_KEYS = ('admission_candidates', 'admitted', 'admission_rejected', 'admission_undecided',
              'client_succeeded', 'client_failed', 'abandoned_unknown', 'outstanding')


def exchange(base_url, method, path, headers=(), body=None, chunked=False):
    target = urlsplit(base_url)
    if target.scheme != 'http' or target.path not in ('', '/'):
        raise ValueError('Use an HTTP receiver origin without a path')
    client = http.client.HTTPConnection(target.hostname, target.port or 80, timeout=35)
    try:
        client.putrequest(method, path, skip_accept_encoding=True)
        for header in headers:
            client.putheader(header['name'], header['value'])
        if body is not None:
            client.putheader('Transfer-Encoding' if chunked else 'Content-Length', 'chunked' if chunked else str(len(body)))
        client.putheader('Connection', 'close')
        client.endheaders()
        if body is not None:
            if chunked:
                for offset in range(0, len(body), 8192):
                    part = body[offset:offset + 8192]
                    client.send(format(len(part), 'x').encode() + b'\r\n' + part + b'\r\n')
                client.send(b'0\r\n\r\n')
            else:
                client.send(body)
        result = client.getresponse()
        return result.status, result.read()
    finally:
        client.close()


def state(base_url):
    status, body = exchange(base_url, 'GET', '/benchmark/state')
    if status != 200:
        raise AssertionError(f'Benchmark state returned {status}')
    value = json.loads(body)
    for key in COUNT_KEYS:
        if type(value.get(key)) is not int or value[key] < 0:
            raise AssertionError(f'Invalid accounting field {key}')
    if value['admission_candidates'] != value['admitted'] + value['admission_rejected'] + value['admission_undecided']:
        raise AssertionError('Admission identity does not balance')
    if value['admitted'] != value['client_succeeded'] + value['client_failed'] + value['abandoned_unknown'] + value['outstanding']:
        raise AssertionError('Terminal identity does not balance')
    return value


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':'), ensure_ascii=False)


def boundary_cases(mode):
    """Additional compound faults and lexical boundaries from the same contract."""
    headers = [{'name': 'Content-Type', 'value': 'application/json'}]
    base = {'id': 'boundary', 'site': {}, 'device': {}}
    values = [
        ('invalid_media_precedes_oversize', b' ' * 65537, 415, None,
         [{'name': 'Content-Type', 'value': 'text/plain'}]),
        ('invalid_encoding_precedes_oversize', b' ' * 65537, 415, None,
         headers + [{'name': 'Content-Encoding', 'value': 'gzip'}]),
        ('invalid_size_precedes_json', b'{' + b' ' * 65536, 413, None, headers),
        ('invalid_media_extra_parameter', canonical(base).encode(), 415, None,
         [{'name': 'Content-Type', 'value': 'application/json; version=1'}]),
        ('invalid_lmt_rounding_near_zero', b'{"id":"round-zero","site":{},"device":{"lmt":1e-10000}}', 400, None, headers),
        ('valid_lmt_zero_huge_exponent', b'{"id":"huge-zero","site":{},"device":{"lmt":-0e999999999999999999999999}}', 200,
         {'id': 'huge-zero', 'site': {}, 'device': {'lmt': 0}}, headers),
        ('filtered_lmt_scaled_one', b'{"id":"scaled-one","site":{},"device":{"lmt":100e-2}}', 204, None, headers),
        ('invalid_optional_before_filter', b'{"id":"bad-filter","site":{"domain":false},"device":{"lmt":1}}', 400, None, headers),
        ('valid_lossless_control_key', b'{"id":"a\\u0000b\\tc\\nd","site":{},"device":{}}', 200,
         {'id': 'a\0b\tc\nd', 'site': {}, 'device': {'lmt': 0}}, headers),
        ('valid_media_whitespace', canonical(base).encode(), 200,
         {'id': 'boundary', 'site': {}, 'device': {'lmt': 0}},
         [{'name': 'Content-Type', 'value': 'application/json ; charset = "utf-8"'},
          {'name': 'Content-Encoding', 'value': 'IDENTITY'}]),
    ]
    result = []
    for name, body, status, value, raw_headers in values:
        expectation = {'status': status}
        if value is not None and mode != 'http-only':
            expectation['record'] = {'key': value['id'], 'value': value, 'topic': 'configured-topic'}
        result.append({'id': name, 'request': {'headers': raw_headers, 'body': {'encoding': 'base64', 'data': base64.b64encode(body).decode()}},
                       'expectations': {mode: expectation}})
    return result


def wire_status(service, fixture, mode):
    """Actix HTTP rejects repeated Content-Type fields before the handler runs."""
    status = fixture['expectations'][mode]['status']
    if service == 'rust-receiver' and fixture['id'] == 'invalid_duplicate_content_type' and status == 415:
        return 400
    return status


def validate(args):
    fixtures = [f for f in json.loads((ROOT / 'tests/conformance/corpus.json').read_text())['cases'] if not f.get('scenario')]
    report = {'scope': 'F3 non-fault raw HTTP and healthy broker parity; not full F5 conformance',
              'service': args.service, 'mode': args.mode, 'base_url': args.base_url, 'topic': args.topic,
              'cases': [], 'errors': [], 'passed': False}
    expected_records = []
    try:
        initial = state(args.base_url)
        report['initial_state'] = initial
        if initial.get('scope') == 'worker_process':
            workers = initial.get('bounds', {}).get('worker_count', initial.get('effective_bounds', {}).get('workers'))
            if workers != 1:
                raise ValueError('This bounded checker requires one Node/Python process worker; aggregate worker validation belongs to the full gate')
        if args.mode != 'http-only':
            if not args.topic:
                raise ValueError('Kafka mode requires a fresh --topic and matching receiver configuration')
            fresh_file = args.output.with_name(args.output.stem + '-initial-broker-offsets.json')
            fresh = subprocess.run(['node', str(ROOT / 'scripts/lib/read-kafka-records.mjs'), '--bootstrap', args.bootstrap,
                                    '--topic', args.topic, '--count', '0', '--output', str(fresh_file)],
                                   capture_output=True, text=True, timeout=15)
            if fresh.returncode:
                raise AssertionError('Fresh empty topic not established: ' + fresh.stderr[-1200:])
            report['initial_broker_offsets'] = json.loads(fresh_file.read_text())['broker_offsets']
        for fixture in fixtures + boundary_cases(args.mode):
            expected = fixture['expectations'][args.mode]
            status = wire_status(args.service, fixture, args.mode)
            raw = fixture['request']['body']
            body = base64.b64decode(raw['data'], validate=True) if raw['encoding'] == 'base64' else raw['data'].encode('utf-8')
            case = {'id': fixture['id'], 'expected_status': status, 'request_body_bytes': len(body)}
            try:
                code, response = exchange(args.base_url, 'POST', '/bid-request', fixture['request']['headers'], body)
                case['status'] = code
                case['response_body_base64'] = base64.b64encode(response).decode()
                if code != status:
                    raise AssertionError(f'Expected {status}, received {code}: {response[:200]!r}')
                if code == 200 and json.loads(response) != {'status': 'accepted'}:
                    raise AssertionError('Incorrect accepted response')
                if code == 204 and response:
                    raise AssertionError('Filtered response is not empty')
                case['outcome'] = 'pass'
                if expected.get('record'):
                    expected_records.append((fixture['id'], expected['record']))
            except Exception as error:
                case.update(outcome='fail', error=str(error))
                report['errors'].append(f'{fixture["id"]}: {error}')
            report['cases'].append(case)

        # Preserve unknown-length wire framing; size includes trailing whitespace.
        for fixture in fixtures:
            if fixture['id'] not in ('valid_body_65536_bytes', 'invalid_body_65537_bytes'):
                continue
            body = fixture['request']['body']['data'].encode()
            expected = fixture['expectations'][args.mode]
            code, response = exchange(args.base_url, 'POST', '/bid-request', fixture['request']['headers'], body, chunked=True)
            case = {'id': fixture['id'] + '_chunked', 'expected_status': expected['status'], 'status': code, 'request_body_bytes': len(body)}
            case['response_body_base64'] = base64.b64encode(response).decode()
            case['outcome'] = 'pass' if code == expected['status'] else 'fail'
            if code == 200 and json.loads(response) != {'status': 'accepted'}:
                case.update(outcome='fail', error='Incorrect accepted response')
            if code == 204 and response:
                case.update(outcome='fail', error='Filtered response is not empty')
            if case['outcome'] == 'fail':
                report['errors'].append(f'{case["id"]}: expected {expected["status"]}, received {code}')
            elif expected.get('record'):
                expected_records.append((case['id'], expected['record']))
            report['cases'].append(case)

        deadline = time.monotonic() + 30
        while True:
            final = state(args.base_url)
            if final['outstanding'] == 0 and final['admission_undecided'] == 0:
                break
            if time.monotonic() >= deadline:
                raise AssertionError('Client outcomes did not settle within the bounded check')
            time.sleep(.05)
        report['final_state'] = final
        count = len(expected_records)
        delta = {key: final[key] - initial[key] for key in COUNT_KEYS}
        report['accounting_delta'] = delta
        if delta != {key: count if key in ('admission_candidates', 'admitted', 'client_succeeded') else 0 for key in COUNT_KEYS}:
            raise AssertionError(f'Unexpected accounting delta: {delta}')
        if final.get('preparation_count') != 0 or final.get('outstanding_bytes') != 0:
            raise AssertionError('Temporary or owned credits remain live')

        if args.mode != 'http-only':
            if not args.topic:
                raise ValueError('Kafka mode requires a fresh --topic and matching receiver configuration')
            broker_file = args.output.with_name(args.output.stem + '-broker-records.json')
            result = subprocess.run(['node', str(ROOT / 'scripts/lib/read-kafka-records.mjs'), '--bootstrap', args.bootstrap,
                                     '--topic', args.topic, '--count', str(count), '--output', str(broker_file)],
                                    capture_output=True, text=True, timeout=45)
            if result.returncode:
                raise AssertionError('Broker reader failed: ' + result.stderr[-1500:])
            broker = json.loads(broker_file.read_text())
            expected = Counter((record['key'], canonical(record['value'])) for _, record in expected_records)
            observed = Counter()
            records = []
            for record in broker['records']:
                key_bytes = base64.b64decode(record['key_base64'], validate=True)
                value_bytes = base64.b64decode(record['value_base64'], validate=True)
                key, value = key_bytes.decode('utf-8'), json.loads(value_bytes.decode('utf-8'))
                if record['topic'] != args.topic:
                    raise AssertionError('Kafka topic mismatch')
                observed[(key, canonical(value))] += 1
                records.append({'topic': record['topic'], 'key': key, 'value': value,
                                'key_bytes': len(key_bytes), 'value_bytes': len(value_bytes)})
            if observed != expected:
                raise AssertionError('Observed Kafka key/value multiset differs from canonical fixture expectations')
            report['broker_records'] = records
            report['broker_offsets'] = broker['broker_offsets']
            report['fixture_record_sizes'] = []
            for case_id, record in expected_records:
                match = next(r for r in records if r['key'] == record['key'] and canonical(r['value']) == canonical(record['value']))
                report['fixture_record_sizes'].append({'id': case_id, 'key_bytes': match['key_bytes'], 'value_bytes': match['value_bytes']})
        report['passed'] = not report['errors']
    except Exception as error:
        report['errors'].append(str(error))
    report['status'] = 'pass' if report['passed'] else 'fail'
    args.output.write_text(json.dumps(report, ensure_ascii=False, indent=2) + '\n')
    print(f'{args.mode}: {report["status"]}; {len(report["cases"])} raw cases')
    return 0 if report['passed'] else 1


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--base-url', required=True)
    parser.add_argument('--service', help='Receiver name for HTTP parser checks, e.g. rust-receiver')
    parser.add_argument('--mode', choices=['http-only', 'confirm', 'enqueue'], required=True)
    parser.add_argument('--topic')
    parser.add_argument('--bootstrap', default='localhost:9392')
    parser.add_argument('--output', required=True, type=Path)
    raise SystemExit(validate(parser.parse_args()))
