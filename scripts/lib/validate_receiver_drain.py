#!/usr/bin/env python3
"""Validate final receiver lifecycle evidence before benchmark collation.

Accepts native process or Docker-prefixed logs from all receiver lanes. Node and
Python require their actual process worker count; Java, Go and Rust use one
process even when their HTTP server has several threads. This gate checks
terminal accounting and teardown, not the full receiver conformance contract.
"""
import argparse
import json
import re
import sys

if __package__:
    from . import benchmark_inputs as inputs
else:
    import benchmark_inputs as inputs


COUNTERS = (
    "admission_candidates", "admitted", "admission_rejected", "admission_undecided",
    "client_succeeded", "client_failed", "abandoned_unknown", "outstanding",
    "outstanding_bytes", "preparation_count",
)
RESERVATIONS = ("reserved_records", "reserved_bytes")
OPTIONAL_COUNTERS = ("preparation_rejected", "deadline_observations", "http_deadlines", "http_disconnects")
ZERO_FIELDS = ("outstanding", "outstanding_bytes", "preparation_count", "admission_undecided") + RESERVATIONS
NODE_MESSAGES = {
    "Receiver drain finished": "finished",
    "Receiver shutdown failed": "failed",
    "Receiver shutdown exceeded grace; outstanding work is unconfirmed": "watchdog",
}
ANSI = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")
MARKERS = (
    ("BENCHMARK_DRAIN", "java"),
    ("benchmark_drain_end", "python_or_rust"),
    ("benchmark drain after:", "go"),
)


def nonnegative_integer(value):
    # bool is an int subclass, but is not a valid accounting count.
    return type(value) is int and value >= 0


def unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate JSON key {key!r}")
        result[key] = value
    return result


def reject_constant(value):
    raise ValueError(f"non-finite JSON number {value!r}")


def load_json(payload):
    value = json.loads(payload, object_pairs_hook=unique_object, parse_constant=reject_constant)
    if not isinstance(value, dict):
        raise ValueError("lifecycle JSON must be an object")
    return value


def parse_snapshot(raw_line):
    """Return (state, format, event, outer PID), or None for unrelated logs."""
    line = ANSI.sub("", raw_line).strip()
    for marker, source_format in MARKERS:
        match = re.search(r"(?<![\w])" + re.escape(marker) + r"\s+", line)
        if match is None:
            continue
        record = load_json(line[match.end():].strip())
        if source_format == "java":
            state = record.get("after")
            if not isinstance(state, dict):
                raise ValueError("BENCHMARK_DRAIN requires an after object")
            return state, source_format, "finished", record.get("pid")
        return record, source_format, "finished", None

    # Node's Pino JSON can follow a Docker service prefix or timestamp. Only
    # terminal lifecycle messages qualify; ordinary benchmark_state logs do not.
    if not any(message in line for message in NODE_MESSAGES):
        return None
    start = line.find("{")
    if start == -1:
        raise ValueError("Node terminal lifecycle message has no JSON object")
    record = load_json(line[start:])
    event = NODE_MESSAGES.get(record.get("msg"))
    if event is None:
        return None
    state = record.get("benchmark_state")
    if not isinstance(state, dict):
        raise ValueError("Node terminal lifecycle message requires benchmark_state object")
    return state, "node", event, record.get("pid")


def worker_identity(state, outer_pid, line_number):
    errors = []
    pid = state.get("pid", outer_pid)
    if "pid" in state and outer_pid is not None and state["pid"] != outer_pid:
        errors.append("snapshot PID differs from lifecycle logger PID")
    if pid is None:
        return "single_process", None, errors
    if type(pid) is not int or pid <= 0:
        errors.append("PID must be a positive integer when reported")
        return f"invalid_pid_at_line_{line_number}", pid, errors
    return f"pid:{pid}", pid, errors


def validate_worker(worker):
    state = worker["snapshot"]
    errors = list(worker["identity_errors"])
    required = COUNTERS + (RESERVATIONS if worker["source_format"] == "java" else ())
    for name in required:
        if name not in state:
            errors.append(f"missing required count {name}")
        elif not nonnegative_integer(state[name]):
            errors.append(f"{name} must be a nonnegative integer")
    for name in RESERVATIONS + OPTIONAL_COUNTERS:
        if name in state and name not in required and not nonnegative_integer(state[name]):
            errors.append(f"{name} must be a nonnegative integer")

    admission = ("admission_candidates", "admitted", "admission_rejected", "admission_undecided")
    if all(nonnegative_integer(state.get(name)) for name in admission):
        if state["admission_candidates"] != sum(state[name] for name in admission[1:]):
            errors.append("admission identity violated: candidates != admitted + rejected + undecided")
    terminal = ("admitted", "client_succeeded", "client_failed", "abandoned_unknown", "outstanding")
    if all(nonnegative_integer(state.get(name)) for name in terminal):
        if state["admitted"] != sum(state[name] for name in terminal[1:]):
            errors.append("terminal identity violated: admitted != succeeded + failed + unknown + outstanding")

    for name in ZERO_FIELDS:
        if name in state and nonnegative_integer(state[name]) and state[name] != 0:
            errors.append(f"{name} must be zero at final drain (observed {state[name]})")
    for name in ("client_failed", "abandoned_unknown"):
        if nonnegative_integer(state.get(name)) and state[name] != 0:
            errors.append(f"{name} must be zero for a successful benchmark run (observed {state[name]})")

    if worker["source_format"] == "java":
        for name, expected in (("producer_teardown_confirmed", True), ("drain_complete", True), ("drain_timed_out", False)):
            if state.get(name) is not expected:
                errors.append(f"{name} must be {str(expected).lower()}")
    else:
        if state.get("drain_result") != "settled":
            errors.append(f"drain_result must be settled (observed {state.get('drain_result')!r})")
        if worker["source_format"] != "node" or "teardown_confirmed" in state:
            if state.get("teardown_confirmed") is not True:
                errors.append("teardown_confirmed must be true")
    intake_flag, expected_closed = {
        "java": ("accepting", False), "node": ("accepting", False),
        "python_or_rust": ("closing", True), "go": ("intake_closed", True),
    }[worker["source_format"]]
    if state.get(intake_flag) is not expected_closed:
        errors.append(f"{intake_flag} must be {str(expected_closed).lower()} at final drain")
    if worker["lifecycle_event"] != "finished":
        errors.append(f"terminal lifecycle event is {worker['lifecycle_event']}")
    worker["errors"] = errors
    worker["passed"] = not errors
    del worker["identity_errors"]


def validate_lines(lines, expected_workers=1):
    errors = []
    workers = {}
    snapshots_seen = 0
    if type(expected_workers) is not int or expected_workers <= 0:
        errors.append("expected_workers must be a positive integer")
    for line_number, line in enumerate(lines, 1):
        try:
            parsed = parse_snapshot(line)
        except (ValueError, TypeError) as error:
            errors.append(f"line {line_number}: malformed terminal lifecycle evidence: {error}")
            continue
        if parsed is None:
            continue
        state, source_format, event, outer_pid = parsed
        snapshots_seen += 1
        identity, pid, identity_errors = worker_identity(state, outer_pid, line_number)
        previous = workers.get(identity)
        workers[identity] = {
            "worker_id": identity, "pid": pid, "source_format": source_format,
            "lifecycle_event": event, "line": line_number,
            "snapshots_seen": (previous["snapshots_seen"] if previous else 0) + 1,
            "snapshot": state, "identity_errors": identity_errors,
        }
        # Failed/watchdog events cannot be erased by a subsequent cosmetic log.
        if event in ("failed", "watchdog"):
            errors.append(f"line {line_number}: {identity} reported {event} lifecycle event")
    if not workers:
        errors.append("no final receiver drain snapshot found")
    if len(workers) != expected_workers:
        errors.append(f"expected {expected_workers} workers, observed {len(workers)}")
    if "single_process" in workers and expected_workers != 1:
        errors.append("PID-free evidence cannot establish multiple distinct workers")
    for worker in workers.values():
        validate_worker(worker)
        errors.extend(f"{worker['worker_id']}: {error}" for error in worker["errors"])

    aggregate = {}
    for name in COUNTERS + RESERVATIONS:
        values = [worker["snapshot"].get(name, 0 if name in RESERVATIONS else None) for worker in workers.values()]
        aggregate[name] = sum(values) if values and all(nonnegative_integer(value) for value in values) else None
    report = {
        "status": "pass" if not errors else "fail", "passed": not errors,
        "expected_workers": expected_workers, "observed_workers": len(workers),
        "snapshots_seen": snapshots_seen, "workers": list(workers.values()),
        "aggregate": aggregate,
        "aggregate_complete": bool(workers) and len(workers) == expected_workers and all(value is not None for value in aggregate.values()),
        "errors": errors,
        "scope": "closed intake, final receiver accounting, zero failed/unknown delivery and checked teardown; not full business conformance",
    }
    return report


def validate_log(path, expected_workers=1):
    try:
        with inputs.evidence_file(path).open(encoding="utf-8") as stream:
            report = validate_lines(stream, expected_workers)
    except (OSError, ValueError) as error:
        report = validate_lines([], expected_workers)
        report["errors"].append(f"cannot read lifecycle log: {error}")
    report["log_path"] = str(path)
    return report


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("log_path", type=inputs.evidence_file)
    parser.add_argument("--expected-workers", type=int, default=1,
                        help="actual process workers (Node/Python); default 1 for a single-process receiver")
    args = inputs.report_args(parser, argv, required=False)
    report = validate_log(args.log_path, args.expected_workers)
    payload = json.dumps(report, indent=2, allow_nan=False) + "\n"
    if args.output:
        try:
            args.output.write_text(payload, encoding="utf-8")
        except OSError as error:
            report["passed"] = False
            report["status"] = "fail"
            report["errors"].append(f"cannot write lifecycle report: {error}")
            payload = json.dumps(report, indent=2, allow_nan=False) + "\n"
    sys.stdout.write(payload)
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    sys.exit(main())
