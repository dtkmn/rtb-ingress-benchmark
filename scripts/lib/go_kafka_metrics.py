"""Compute trial-only Kafka diagnostics from two settled Go process snapshots."""

from itertools import accumulate


def _uint(value):
    if type(value) is not int or not 0 <= value < 2**64:
        raise ValueError("Expected a nonnegative Go counter")
    return value


def _array(values, size):
    if not isinstance(values, list) or len(values) != size:
        raise ValueError("Unexpected Kafka histogram length")
    return [_uint(v) for v in values]


def _delta(before, after):
    return [_uint(b - a) for a, b in zip(before, after, strict=True)]


def _p99(counts):
    """Nearest rank. A latency bin only determines an upper bound."""
    threshold = 99 * sum(counts)
    return next(i for i, total in enumerate(accumulate(counts)) if 100 * total >= threshold)


def _snapshot(state):
    if state["delivery_mode"] != "confirm" or _uint(state["sdk_batch_max_records"]) != 100:
        raise ValueError("Expected Go confirmation with a 100-record cap")
    for field in ("admission_rejected", "admission_undecided", "client_failed", "abandoned_unknown",
                  "outstanding", "outstanding_bytes", "preparation_rejected", "preparation_count",
                  "http_deadlines", "http_disconnects"):
        if _uint(state[field]):
            raise ValueError(f"Unsettled or unsuccessful Go trial: {field}")
    records = _uint(state["client_succeeded"])
    statuses = state["http_statuses"]
    if (records != _uint(state["admitted"]) or records != _uint(state["admission_candidates"])
            or set(statuses) != {"200"} or records != _uint(statuses["200"])):
        raise ValueError("HTTP 200, admission and Kafka confirmation counts differ")
    diag = state["kafka_diagnostics"]
    sizes = _array(diag["batch_records"], 101)
    if _uint(diag["invalid"]) or sizes[0] or sum(i * n for i, n in enumerate(sizes)) != records:
        raise ValueError("Invalid Kafka observations or inconsistent batch records")
    return diag, sizes, records


def _check_time(bounds, counts, total_ns, expected):
    # The first interval begins at zero. Each next interval starts one
    # nanosecond beyond the preceding inclusive upper bound.
    minimum = sum((b * 1000 + 1) * n for b, n in zip(bounds, counts[1:]))
    maximum = sum(b * 1000 * n for b, n in zip(bounds, counts))
    if sum(counts) != expected or total_ns < minimum or (not counts[-1] and total_ns > maximum):
        raise ValueError("Kafka latency counts or sum disagree with observed buckets")


def _latency(before, after, previous, expected):
    bounds = before["bounds_us"]
    if (not isinstance(bounds, list) or 5000 not in bounds
            or any(_uint(a) >= _uint(b) for a, b in zip([0] + bounds, bounds))
            or _array(after["bounds_us"], len(bounds)) != bounds):
        raise ValueError("Invalid or changed Kafka latency bounds")
    old = _array(before["counts"], len(bounds) + 1)
    new = _array(after["counts"], len(bounds) + 1)
    old_ns = _uint(before["sum_ns"])
    _check_time(bounds, old, old_ns, previous)
    counts = _delta(old, new)
    elapsed_ns = _uint(after["sum_ns"]) - old_ns
    _check_time(bounds, counts, elapsed_ns, expected)
    return {"count": expected, "mean": elapsed_ns / (1000 * expected),
            "p99_upper_us": (bounds + [None])[_p99(counts)], "overflow": counts[-1]}


def summarize(before: dict, after: dict, expected: int) -> dict:
    """Exclude warm-up. Queue includes batching per record, ACK includes transport per batch."""
    try:
        first, old, previous = _snapshot(before)
        last, new, total = _snapshot(after)
        if not _uint(expected) or total - previous != expected:
            raise ValueError("Measured Kafka completions differ from k6 HTTP 200s")
        sizes = _delta(old, new)
        batches = sum(sizes)
        return {
            "batch_records": {"count": batches, "histogram": sizes, "mean": expected / batches,
                              "p99": _p99(sizes), "full_fraction": sizes[100] / batches},
            "queue_us": _latency(first["queue_us"], last["queue_us"], previous, expected),
            "ack_us": _latency(first["ack_us"], last["ack_us"], sum(old), batches),
        }
    except (KeyError, TypeError) as exc:
        raise ValueError(f"Missing or malformed Go diagnostics: {exc}") from exc
