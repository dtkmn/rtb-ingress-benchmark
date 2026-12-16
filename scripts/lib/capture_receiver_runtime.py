#!/usr/bin/env python3
"""Collect runtime metadata or settled pipeline state from every routed process worker."""
import argparse
import http.client
import json
import math
import queue
import threading
import time

if __package__:
    from . import benchmark_inputs as inputs
    from . import validate_receiver_drain as drain
else:
    import benchmark_inputs as inputs
    import validate_receiver_drain as drain

MAX_RESPONSE_BYTES = 1024 * 1024


def fetch(base_url, timeout, *, settled=False):
    """A daemon reader cannot hold the evidence collector past its deadline."""
    host, port = inputs.receiver_address(base_url)
    completed = queue.Queue(maxsize=1)

    def read():
        client = http.client.HTTPConnection(host, port, timeout=min(5, timeout))
        try:
            client.request('GET', '/benchmark/state' if settled else '/benchmark/runtime')
            with client.getresponse() as response:
                if response.status != 200:
                    raise ValueError(f'Unexpected receiver status {response.status}')
                body = response.read(MAX_RESPONSE_BYTES + 1)
            if len(body) > MAX_RESPONSE_BYTES:
                raise ValueError('Receiver response exceeds the 1 MiB evidence bound')
            completed.put((json.loads(body), None))
        except Exception as failure:
            completed.put((None, failure))
        finally:
            client.close()

    threading.Thread(target=read, daemon=True).start()
    try:
        result, failure = completed.get(timeout=timeout)
    except queue.Empty:
        raise TimeoutError('Receiver request exceeded the capture deadline') from None
    if failure:
        raise failure
    return result


def is_settled(snapshot):
    for name in drain.ZERO_FIELDS:
        if name in drain.RESERVATIONS and name not in snapshot:
            continue  # Only Java exposes separate reservation counters.
        if not drain.nonnegative_integer(snapshot.get(name)):
            raise ValueError(f'Missing or invalid pipeline count {name}')
    return not any(snapshot.get(name) for name in drain.ZERO_FIELDS)


def capture(base_url, workers, output, timeout=30, *, settled=False):
    if workers < 1 or not math.isfinite(timeout) or timeout <= 0:
        raise ValueError('Workers and timeout must be positive')
    observed = {}
    ready = set()
    deadline = time.monotonic() + timeout
    error = None
    try:
        while len(ready) < workers:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                action = 'settled' if settled else 'observed'
                raise TimeoutError(f'Only {len(ready)} of {workers} requested process workers {action}')
            snapshot = fetch(base_url, remaining, settled=settled)
            pid = snapshot.get('pid') if settled else snapshot.get('runtime', {}).get('pid')
            shared = (settled and workers == 1 and 'pid' not in snapshot
                      and snapshot.get('scope') in (None, 'container_process'))
            if not shared and (type(pid) is not int or pid < 1):
                raise ValueError('Running receiver omitted its process identity')
            if pid not in observed and len(observed) == workers:
                raise ValueError('Receiver process identity changed during settlement')
            observed[pid] = snapshot
            if settled and time.monotonic() > deadline:
                raise TimeoutError('Receiver state arrived after the settlement deadline')
            if settled and not is_settled(snapshot):
                ready.discard(pid)
            elif pid not in ready:
                ready.add(pid)
                continue
            if settled:
                time.sleep(min(.05, max(0, deadline - time.monotonic())))
    except Exception as failure:
        error = failure
    snapshots = [observed[pid] for pid in sorted(observed)]
    output.write_text(json.dumps(snapshots, indent=2) + '\n')
    if error is not None:
        raise RuntimeError(str(error)) from error
    return snapshots


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--base-url', required=True)
    parser.add_argument('--workers', type=int, default=1)
    parser.add_argument('--timeout', type=float, default=30)
    parser.add_argument('--settled', action='store_true', help='Wait for all workers to release live pipeline credits')
    args = inputs.report_args(parser)
    capture(args.base_url, args.workers, args.output, args.timeout, settled=args.settled)
