"""Assess one constant-arrival k6 summary, grouping requests by their start minute."""
import math


P99_LIMIT_MS = 5.0


def _value(metrics, name, key):
    metric = metrics[name]
    value = metric.get("values", metric)[key]
    if type(value) not in (int, float) or not math.isfinite(value) or value < 0:
        raise ValueError(f"invalid {name}.{key}")
    return value


def _count(metrics, name, key="count"):
    value = _value(metrics, name, key)
    if int(value) != value:
        raise ValueError(f"fractional {name}.{key}")
    return int(value)


def _rate_counts(metrics, name):
    """k6 rates count true samples as passes, including for http_req_failed."""
    passed = _count(metrics, name, "passes")
    failed = _count(metrics, name, "fails")
    total = passed + failed
    key = "rate" if "rate" in metrics[name].get("values", metrics[name]) else "value"
    if total == 0 or not math.isclose(_value(metrics, name, key), passed / total):
        raise ValueError(f"inconsistent {name} rate")
    return passed, failed


def _minute(metrics, minute, rate):
    tag = f"{{minute:{minute}_{rate}}}"
    started = _count(metrics, "traffic_starts" + tag)
    accepted = _count(metrics, "accepted_responses" + tag)
    valid, errors = _rate_counts(metrics, "valid_responses" + tag)
    unavailable = _count(metrics, "http_503" + tag)
    if accepted > valid or unavailable > errors or valid + errors > started:
        raise ValueError(f"minute {minute} has contradictory HTTP counters")
    p95 = _value(metrics, "http_req_duration" + tag, "p(95)")
    p99 = _value(metrics, "http_req_duration" + tag, "p(99)")
    if not 0 < p95 <= p99:
        raise ValueError(f"minute {minute} has invalid latency percentiles")
    return {
        "minute": minute, "started": started, "started_rps": started / 60,
        "first_start_ms": _count(metrics, "traffic_start_ms" + tag, "min"),
        "last_start_ms": _count(metrics, "traffic_start_ms" + tag, "max"),
        "http_200": accepted, "http_204": valid - accepted, "http_503": unavailable,
        "other_errors": errors - unavailable, "unfinished": started - valid - errors,
        "p95_ms": p95, "p99_ms": p99,
    }


def assess(summary: dict, rate: int, minutes: int) -> dict:
    """Distinguish a measured miss from missing evidence or an unachieved load."""
    rows, holds, failures = [], [], []
    dropped = None
    drops_only = False
    try:
        if (type(minutes) is not int or type(rate) is not int
                or (minutes, rate) not in ((1, 3750), (1, 10000), (1, 12500), (3, 8000), (3, 10000))):
            raise ValueError("invalid sustained rate or duration")
        metrics = summary["metrics"]
        dropped = _count(metrics, "dropped_iterations")
        if any(_count(metrics, "vus_max", field) != 400 for field in ("value", "min", "max")):
            holds.append("expected a fixed pool of 400 VUs")
        per_minute = rate * 60
        tolerance = per_minute // 100
        for minute in range(1, minutes + 1):
            row = _minute(metrics, minute, rate)
            rows.append(row)
            # Distinct starts must cover both ends. Drops cannot explain excess starts.
            # Millisecond clock resolution can place a final start on the endpoint.
            start = (minute - 1) * 60000
            end = minute * 60000
            if (not 2 <= row["started"] <= per_minute + tolerance
                    or not start <= row["first_start_ms"] <= start + 600
                    or not end - 600 <= row["last_start_ms"] <= (end + 1 if minute == minutes else end - 1)):
                holds.append(f"minute {minute} has invalid start count or timing")
            if row["unfinished"]:
                holds.append(f"minute {minute} has unfinished requests")
            if row["http_204"] or row["http_503"] or row["other_errors"]:
                failures.append(f"minute {minute} has non-200 responses")
            if row["p99_ms"] > P99_LIMIT_MS:
                failures.append(f"minute {minute} p99 exceeded {P99_LIMIT_MS:g} ms")

        # k6 reports drops for the whole trial. Count each drop at most once
        # against the starts missing below each minute's 1% tolerance.
        shortfall = sum(max(0, per_minute - tolerance - row["started"]) for row in rows)
        if shortfall > dropped:
            holds.append(f"minute shortfalls exceed reported drops by {shortfall - dropped} starts")
        started = sum(row["started"] for row in rows)
        accepted = sum(row["http_200"] for row in rows)
        filtered = sum(row["http_204"] for row in rows)
        unavailable = sum(row["http_503"] for row in rows)
        valid = accepted + filtered
        errors = started - valid
        failed, succeeded = _rate_counts(metrics, "http_req_failed")
        if (any(_count(metrics, name) != started for name in ("traffic_starts", "iterations", "http_reqs"))
                or _count(metrics, "accepted_responses") != accepted
                or _count(metrics, "filtered_responses") != filtered
                or _count(metrics, "http_503") != unavailable
                or _rate_counts(metrics, "valid_responses") != (valid, errors)
                or _rate_counts(metrics, "checks") != (valid, errors)
                or failed + succeeded != started or not unavailable <= failed <= errors):
            holds.append("minute totals disagree with k6 run counters")
        if (_count(metrics, "traffic_start_ms", "min") != rows[0]["first_start_ms"]
                or _count(metrics, "traffic_start_ms", "max") != rows[-1]["last_start_ms"]):
            holds.append("minute start times disagree with k6 run timing")
        http_rate = _value(metrics, "http_reqs", "rate")
        # Completion time can include graceful shutdown, but cannot end early.
        if http_rate <= 0 or started / http_rate * 1000 + 1 < minutes * 60000:
            holds.append("incomplete k6 duration")
        # Drops never qualify for scoring. Distinguish a cleanly accounted
        # window from a timing, control, HTTP or counter failure without
        # parsing reason strings. A latency miss may accompany the drops.
        planned = per_minute * minutes
        drops_only = (bool(dropped) and not holds and accepted == started and failed == 0
                      and abs(started + dropped - planned) * 100 <= planned)
    except (AttributeError, KeyError, TypeError, ValueError, OverflowError) as exc:
        holds.append(f"missing or malformed sustained evidence: {exc}")

    if dropped:
        holds.insert(0, f"k6 dropped {dropped} iterations")
    return {"status": "HOLD" if holds else "FAIL" if failures else "PASS",
            "reasons": holds + failures, "dropped_iterations": dropped, "minutes": rows,
            "drops_only": drops_only}
