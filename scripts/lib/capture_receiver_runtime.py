#!/usr/bin/env python3
"""Collect bounded F4 runtime metadata from every routed process worker."""
import argparse
import http.client
import json
import queue
import threading
import time

if __package__:
    from . import benchmark_inputs as inputs
else:
    import benchmark_inputs as inputs

MAX_RESPONSE_BYTES = 1024 * 1024


def fetch(base_url, timeout):
    """A daemon reader cannot hold the evidence collector past its deadline."""
    host, port = inputs.receiver_address(base_url)
    completed = queue.Queue(maxsize=1)

    def read():
        client = http.client.HTTPConnection(host, port, timeout=min(5, timeout))
        try:
            client.request('GET', '/benchmark/runtime')
            with client.getresponse() as response:
                if response.status != 200:
                    raise ValueError(f'Unexpected runtime metadata status {response.status}')
                body = response.read(MAX_RESPONSE_BYTES + 1)
            if len(body) > MAX_RESPONSE_BYTES:
                raise ValueError('Runtime metadata exceeds the 1 MiB evidence bound')
            completed.put((json.loads(body), None))
        except Exception as failure:
            completed.put((None, failure))
        finally:
            client.close()

    threading.Thread(target=read, daemon=True).start()
    try:
        result, failure = completed.get(timeout=timeout)
    except queue.Empty:
        raise TimeoutError('Runtime metadata request exceeded the capture deadline') from None
    if failure:
        raise failure
    return result


def capture(base_url, workers, output, timeout=30):
    if workers < 1 or timeout <= 0:
        raise ValueError('Workers and timeout must be positive')
    observed = {}
    deadline = time.monotonic() + timeout
    error = None
    try:
        while len(observed) < workers:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError(f'Only {len(observed)} of {workers} requested process workers observed')
            snapshot = fetch(base_url, remaining)
            pid = snapshot.get('runtime', {}).get('pid')
            if type(pid) is not int or pid < 1:
                raise ValueError('Running receiver omitted its process identity')
            observed[pid] = snapshot
            if len(observed) < workers and time.monotonic() >= deadline:
                raise TimeoutError(f'Only {len(observed)} of {workers} requested process workers observed')
    except Exception as failure:
        error = str(failure)
    snapshots = [observed[pid] for pid in sorted(observed)]
    output.write_text(json.dumps(snapshots, indent=2) + '\n')
    if error:
        raise RuntimeError(error)
    return snapshots


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--base-url', required=True)
    parser.add_argument('--workers', type=int, default=1)
    parser.add_argument('--timeout', type=float, default=30)
    args = inputs.report_args(parser)
    capture(args.base_url, args.workers, args.output, args.timeout)
