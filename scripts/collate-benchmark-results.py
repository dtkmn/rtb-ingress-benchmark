#!/usr/bin/env python3
from __future__ import annotations

import csv
from datetime import datetime
import json
import math
import re
import statistics
import sys
from collections import defaultdict
from functools import lru_cache
from pathlib import Path


RUN_FILE_RE = re.compile(r"^(?P<service>.+)-run-(?P<run>\d+)-summary\.json$")
ANSI_ESCAPE_RE = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")
DIR_TIMESTAMP_RE = re.compile(r"^(?P<stamp>\d{8}-\d{6})$")
PRIMARY_RESULT_KEY = "http_reqs_per_stack_cpu_avg_core_avg"
RAW_THROUGHPUT_KEY = "http_reqs_rate_avg"
DATA_ERRORS = (OSError, ValueError, KeyError, IndexError, TypeError, AttributeError, OverflowError)
MODE_COMPARISON_META_KEYS = (
    "cpu_method",
    "git_sha",
    "git_dirty",
    "uname",
    "quarkus_platform_version",
    "quarkus_receiver_platform_version",
    "services",
    "repeats",
    "benchmark_preset",
    "fairness_profile",
    "python_rust_confirm_parity_enforced",
    "vus",
    "rate",
    "duration",
    "warmup_duration",
    "lmt_percent",
    "blocked_ip_percent",
    "http_server_workers",
    "default_receiver_parallelism",
    "go_max_procs",
    "quarkus_http_io_threads",
    "kafka_linger_ms",
    "kafka_batch_bytes",
    "kafka_request_timeout_ms",
    "kafka_retries",
    "kafka_retry_backoff_ms",
    "kafka_topic",
    "kafka_topic_partitions",
    "kafka_topic_replication_factor",
    "kafka_topic_min_isr",
    "kafka_topic_retention_ms",
    "kafka_topic_max_message_bytes",
    "kafka_broker_num_network_threads",
    "kafka_broker_num_io_threads",
    "kafka_socket_request_max_bytes",
    "receiver_cpus",
    "receiver_memory",
    "receiver_cpuset",
    "kafka_cpus",
    "kafka_memory",
    "kafka_cpuset",
)


def load_meta(meta_path: Path) -> dict[str, str]:
    meta: dict[str, str] = {}
    if not meta_path.exists():
        return meta

    for line in meta_path.read_text().splitlines():
        if "=" in line:
            key, value = line.split("=", 1)
            meta[key.strip()] = value.strip()
    return meta


def metric_value(metrics: dict, name: str, key: str, default: float = 0.0) -> float:
    metric = metrics.get(name, {})
    values = metric.get("values", metric)
    value = values.get(key, default)
    if value is None:
        return default
    return float(value)


def rate_metric_value(metrics: dict, name: str, default: float = 0.0) -> float:
    # Legacy --summary-export uses `value`; handleSummary uses `values.rate`.
    metric = metrics.get(name, {})
    values = metric.get("values", metric)
    for key in ("rate", "value"):
        value = values.get(key)
        if value is not None:
            return float(value)
    return default


def parse_percent(raw: str) -> float:
    value = float(raw.strip().removesuffix("%"))
    if not math.isfinite(value) or value < 0:
        raise ValueError(f"Invalid CPU percentage: {raw!r}")
    return value


def parse_bytes(raw: str) -> float:
    units = {
        "b": 1,
        "kb": 1000,
        "mb": 1000**2,
        "gb": 1000**3,
        "tb": 1000**4,
        "kib": 1024,
        "mib": 1024**2,
        "gib": 1024**3,
        "tib": 1024**4,
    }

    raw = raw.strip()
    match = re.match(r"^(?P<value>[0-9]+(?:\.[0-9]+)?)\s*(?P<unit>[A-Za-z]+)?$", raw)
    if not match:
        raise ValueError(f"Cannot parse byte quantity: {raw!r}")

    value = float(match.group("value"))
    unit = (match.group("unit") or "b").lower()
    return value * units[unit]


def parse_mem_usage(raw: str) -> tuple[float, float]:
    usage, limit = [part.strip() for part in raw.split("/", 1)]
    return parse_bytes(usage), parse_bytes(limit)


def safe_ratio(numerator: float, denominator: float) -> float | None:
    if denominator <= 0:
        return None
    return numerator / denominator


def format_percent(value: float | int | None, digits: int = 2) -> str:
    if value is None:
        return "n/a"
    return f"{float(value) * 100:.{digits}f}%"


def parse_timestamp(raw: str | None, fallback_dir_name: str = "") -> datetime | None:
    if raw:
        try:
            return datetime.fromisoformat(raw)
        except ValueError:
            pass

    match = DIR_TIMESTAMP_RE.match(fallback_dir_name)
    if not match:
        return None

    try:
        return datetime.strptime(match.group("stamp"), "%Y%m%d-%H%M%S")
    except ValueError:
        return None


def cpuset_cpu_count(raw: str) -> int:
    total = 0
    for chunk in raw.split(","):
        chunk = chunk.strip()
        if not chunk:
            continue
        if "-" in chunk:
            start, end = chunk.split("-", 1)
            total += int(end) - int(start) + 1
        else:
            total += 1
    return total


def cpu_limit_cores(host_config: dict) -> float | None:
    limits: list[float] = []

    nano_cpus = int(host_config.get("NanoCpus", 0) or 0)
    if nano_cpus > 0:
        limits.append(nano_cpus / 1_000_000_000)

    cpu_quota = int(host_config.get("CpuQuota", 0) or 0)
    cpu_period = int(host_config.get("CpuPeriod", 0) or 0)
    if cpu_quota > 0 and cpu_period > 0:
        limits.append(cpu_quota / cpu_period)

    cpuset = (host_config.get("CpusetCpus") or "").strip()
    if cpuset:
        cpuset_count = cpuset_cpu_count(cpuset)
        if cpuset_count > 0:
            limits.append(float(cpuset_count))

    if not limits:
        return None

    return min(limits)


@lru_cache(maxsize=None)
def inspect_limits(inspect_path: Path) -> dict[str, float]:
    if not inspect_path.exists():
        return {}

    payload = json.loads(inspect_path.read_text())
    if not payload:
        return {}

    host_config = payload[0].get("HostConfig", {})
    limits: dict[str, float] = {}

    cpu_limit = cpu_limit_cores(host_config)
    if cpu_limit is not None:
        limits["cpu_limit_cores"] = cpu_limit

    mem_limit = float(host_config.get("Memory", 0) or 0)
    if mem_limit > 0:
        limits["mem_limit_bytes"] = mem_limit

    return limits


def summarize_stats(stats_path: Path, *, sustained: bool = False) -> dict[str, float]:
    if not stats_path.exists():
        return {}

    cpu_values: list[float] = []
    mem_values: list[float] = []
    mem_limits: list[float] = []
    pids_values: list[int] = []

    cleaned = ANSI_ESCAPE_RE.sub("", stats_path.read_text())
    decoder = json.JSONDecoder()
    index = 0

    while index < len(cleaned):
        if cleaned[index].isspace():
            index += 1
            continue
        record, index = decoder.raw_decode(cleaned, index)
        cpu_values.append(parse_percent(record["CPUPerc"]))
        mem_usage, mem_limit = parse_mem_usage(record["MemUsage"])
        mem_values.append(mem_usage)
        mem_limits.append(mem_limit)
        pids_values.append(int(record["PIDs"]))

    if not cpu_values:
        return {}

    stats = {
        "cpu_avg_pct": statistics.fmean(cpu_values),
        "cpu_max_pct": max(cpu_values),
        "mem_avg_bytes": statistics.fmean(mem_values),
        "mem_max_bytes": max(mem_values),
        "mem_limit_bytes": max(mem_limits),
        "pids_max": max(pids_values),
    }
    if sustained:
        stats.update(mem_first_bytes=mem_values[0], mem_last_bytes=mem_values[-1], mem_samples=len(mem_values))
    return stats


def cpu_window(prefix: Path, container_id: str) -> dict[str, float]:
    """Measure CPU consumed between the pre-load and settled Docker reads."""
    def counter(edge):
        sample = json.loads(Path(f"{prefix}-{edge}.json").read_text())
        # Docker reports up to nine fractional digits. Python 3.10 expects six.
        stamp = re.sub(r"\.(\d+)", lambda m: "." + m[1][:6].ljust(6, "0"), sample["read"])
        timestamp = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
        ns = sample["cpu_stats"]["cpu_usage"]["total_usage"]
        if (sample["id"] != container_id or timestamp.tzinfo is None
                or type(ns) is not int or ns < 0):
            raise ValueError(f"Invalid CPU counter or container identity at {edge}")
        return timestamp, ns

    start, before = counter("start")
    end, after = counter("end")
    elapsed = (end - start).total_seconds()
    if elapsed <= 0 or after < before:
        raise ValueError("Stale or reset Docker CPU counters")
    seconds = (after - before) / 1e9
    return {"cpu_seconds": seconds, "cpu_window_seconds": elapsed, "cpu_avg_pct": 100 * seconds / elapsed}


def settled_counts(directory: Path, service: str, run: int | str) -> dict:
    """Read one settled observation per process. Shared registries omit the PID."""
    window = f"run-{run:02d}" if isinstance(run, int) else run
    states = json.loads((directory / f"{service}-{window}-settled.json").read_text())
    runtime = json.loads((directory / f"{service}-runtime.json").read_text())
    pids = [worker["runtime"]["pid"] for worker in runtime]
    if len(pids) == 1 and service not in ("python-receiver", "node-receiver"):
        pids = [None]
    counts = {}
    for state in states:
        pid = state.get("pid")
        if pid not in pids or pid in counts:
            raise ValueError(f"{service} unexpected worker in run {run}")
        accepted = state["admitted"]
        complete = state["client_succeeded"]
        if (type(accepted) is not int or type(complete) is not int or accepted < 0 or accepted != complete
                or state["admission_candidates"] != accepted
                or any(state[k] != 0 for k in ("client_failed", "abandoned_unknown", "outstanding",
                                               "admission_rejected", "admission_undecided", "preparation_rejected",
                                               "preparation_count", "outstanding_bytes"))):
            raise ValueError(f"{service} failed or unsettled deliveries in run {run}")
        counts[pid] = accepted  # Equal to client_succeeded at every settled boundary.
    if not counts or len(counts) != len(pids):
        raise ValueError(f"{service} missing worker in run {run}")
    return counts


def add_derived_metrics(row: dict[str, float | int | str], components: tuple[str, ...]) -> None:
    reqs = float(row["http_reqs_rate"])

    def throughput_per(key: str, denominator: float) -> None:
        ratio = safe_ratio(reqs, denominator)
        if ratio is not None:
            row[f"http_reqs_per_{key}"] = ratio

    for component in components:
        for stat in ("avg", "max"):
            key = f"{component}_cpu_{stat}"
            if f"{key}_pct" in row:
                row[f"{key}_cores"] = float(row[f"{key}_pct"]) / 100
        throughput_per(f"{component}_cpu_limit", float(row.get(f"{component}_cpu_limit_cores", 0)))
        throughput_per(f"{component}_mem_limit_gib", float(row.get(f"{component}_mem_limit_bytes", 0)) / 1024**3)

    # A measured zero contributes to a total. A missing component leaves it unknown.
    for metric in ("cpu_avg_cores", "mem_avg_bytes", "cpu_seconds"):
        keys = [f"{component}_{metric}" for component in components]
        if all(key in row for key in keys):
            row[f"stack_{metric}"] = sum(float(row[key]) for key in keys)

    for scope in ("receiver", "stack"):
        if f"{scope}_cpu_seconds" in row:
            # k6's rate excludes settlement. Charge the complete counter delta.
            value = safe_ratio(float(row["http_reqs_count"]), float(row[f"{scope}_cpu_seconds"]))
            if value is not None:
                row[f"http_reqs_per_{scope}_cpu_avg_core"] = value
        else:
            throughput_per(f"{scope}_cpu_avg_core", float(row.get(f"{scope}_cpu_avg_cores", 0)))
        throughput_per(f"{scope}_mem_avg_gib", float(row.get(f"{scope}_mem_avg_bytes", 0)) / 1024**3)


def add_duration_percentiles(row: dict[str, float | int | str], metrics: dict) -> None:
    duration_metric = metrics.get("http_req_duration", {})
    duration_values = duration_metric.get("values", duration_metric)
    for percentile, stat in (("p50", "med"), ("p99", "p(99)")):
        value = duration_values.get(stat)
        if value is not None:
            row[f"http_req_duration_{percentile}_ms"] = float(value)


def check_matrix(files: list[Path], meta: dict[str, str]) -> None:
    services = meta.get("services", "").split()
    repeats = meta.get("repeats", "")
    if not services or not re.fullmatch(r"[1-9][0-9]{0,9}", repeats):
        raise ValueError("run-meta.txt requires services and positive repeats")
    mode = meta.get("delivery_mode")
    if mode and (mode == "http-only") != (kafka_enabled_label(meta) == "false"):
        raise ValueError("run-meta.txt delivery_mode conflicts with kafka_enabled")

    remaining = {path.name for path in files}
    for service in services:
        for run in range(1, int(repeats) + 1):
            name = f"{service}-run-{run:02d}-summary.json"
            if name not in remaining:
                raise ValueError(f"Missing k6 summary: {name}")
            remaining.remove(name)
    if remaining:
        raise ValueError(f"Unexpected k6 summary: {min(remaining)}")


def run_metrics(results_dir: Path, matrix: dict[str, str] | None = None):
    files = sorted(results_dir.glob("*-run-*-summary.json"))
    if matrix:
        check_matrix(files, matrix)
    for summary_file in files:
        match = RUN_FILE_RE.match(summary_file.name)
        if not match:
            continue
        try:
            metrics = json.loads(summary_file.read_text())["metrics"]
            if matrix:
                for key in ("count", "rate"):
                    value = metric_value(metrics, "http_reqs", key, math.nan)
                    if not math.isfinite(value) or value < 0:
                        raise ValueError(f"missing or invalid http_reqs.{key}")
        except DATA_ERRORS as error:
            raise ValueError(f"Invalid k6 summary {summary_file.name}: {error}") from error
        yield match["service"], int(match["run"]), metrics


def dropped_iterations(metrics: dict) -> int | None:
    metric = metrics.get("dropped_iterations", {})
    count = metric.get("values", metric).get("count")
    return int(count) if count is not None else None


def schedule_shortfall_limit(planned: float, initial_rate: int, final_rate: int, first_ms: int) -> float:
    # k6 starts the scenario clock before activating VUs, then schedules its first
    # iteration one interarrival later. Allow 1 ms for clock resolution. Never
    # credit more than 20 ms (0.2% of the final hold), even after a long stall.
    startup_ms = min(20, max(0, first_ms - 1000 / initial_rate + 1))
    # The deadline can exclude the arrival exactly at the endpoint. A ramp can
    # also give a fractional nominal volume, so round the remaining volume once.
    minimum = math.ceil(planned - startup_ms * final_rate / 1000) - 1
    return planned - minimum


def traffic_rows(directory: Path, meta: dict[str, str]) -> list[dict]:
    """Group by request start. Dropped iterations never enter a k6 VU, so only report them per run."""
    if (not re.fullmatch(r"[1-9]\d{0,8}(,[1-9]\d{0,8}){5}", meta["traffic_rates"])
            or meta["duration"] != "90s" or meta["rate"] != "0" or meta["vus"]
            or meta["warmup_rate"] != meta["traffic_rates"].split(",")[0]
            or not 0 < int(meta["preallocated_vus"]) <= int(meta["max_vus"])):
        raise ValueError("Invalid variable traffic settings in run-meta.txt")
    rates = [int(rate) for rate in meta["traffic_rates"].split(",")]
    phases = [(15, rates[0], rates[0])]
    for previous, target in zip(rates, rates[1:]):
        phases.extend([(5, previous, target), (10, target, target)])
    planned = sum(seconds * (initial + target) / 2 for seconds, initial, target in phases)

    rows = []
    for service, run, metrics in run_metrics(directory, meta):
        def count(metric, key="count"):
            value = metric_value(metrics, metric, key, math.nan)
            if not value.is_integer() or value < 0:
                raise ValueError(f"{service} run {run} missing or invalid {metric}.{key}")
            return int(value)

        dropped = count("dropped_iterations")
        starts = count("traffic_starts")
        schedule_delta = starts + dropped - planned
        first_ms = last_ms = None
        shortfall_limit = 1  # Older summaries have no timing evidence for additional credit.
        if "traffic_start_ms" in metrics or "traffic_timing" in meta or meta.get("workload") == "level4":
            first_ms = count("traffic_start_ms", "min")
            last_ms = count("traffic_start_ms", "max")
            # k6's HTTP rate covers the entire run, including graceful completion.
            http_rate = metric_value(metrics, "http_reqs", "rate")
            if http_rate <= 0:
                raise ValueError(f"{service} run {run} invalid http_reqs.rate")
            elapsed_ms = 1000 * count("http_reqs") / http_rate
            if first_ms > last_ms or last_ms > elapsed_ms + 1:
                raise ValueError(f"{service} run {run} invalid traffic_start_ms range")
            if elapsed_ms + 1 < 90_000:
                raise ValueError(f"{service} run {run} incomplete traffic window")
            shortfall_limit = schedule_shortfall_limit(planned, rates[0], rates[-1], first_ms)
        start = 0
        for index, (seconds, initial, target) in enumerate(phases, 1):
            tag = f"{{phase:{index}_{target}}}"
            started = count("traffic_starts" + tag)
            valid = count("valid_responses" + tag, "passes")
            errors = count("valid_responses" + tag, "fails")
            accepted = count("accepted_responses" + tag)
            unavailable = count("http_503" + tag)
            if accepted > valid or unavailable > errors or valid + errors > started:
                raise ValueError(f"{service} run {run} inconsistent response counts for {tag}")
            row = dict(service=service, run=run, phase=index, start_s=start, end_s=start + seconds,
                       from_rps=initial, to_rps=target, started=started, started_rps=started / seconds,
                       http_200=accepted, http_204=valid - accepted, http_503=unavailable,
                       other_errors=errors - unavailable, unfinished=started - valid - errors,
                       run_dropped_iterations=dropped, run_schedule_delta=schedule_delta,
                       run_first_start_ms=first_ms, run_last_start_ms=last_ms,
                       run_shortfall_limit=shortfall_limit)
            if valid + errors:
                for p in (95, 99):
                    latency = metric_value(metrics, "http_req_duration" + tag, f"p({p})", math.nan)
                    if not math.isfinite(latency) or latency < 0:
                        raise ValueError(f"{service} run {run} missing or invalid p{p} for {tag}")
                    row[f"p{p}_ms"] = latency
            rows.append(row)
            start += seconds
        window = rows[-len(phases):]
        if (sum(r["started"] for r in window) != starts
                or count("iterations") != starts
                or sum(r["http_200"] for r in window) != count("accepted_responses")
                or sum(r["started"] - r["unfinished"] for r in window) != count("http_reqs")):
            raise ValueError(f"{service} run {run} phase totals disagree with k6")
    return rows


def level4_accepted(metrics: dict, label: str) -> int:
    """Require every iteration to complete exactly one successful, unfiltered request."""
    requests = metric_value(metrics, "http_reqs", "count", math.nan)
    if (not requests.is_integer() or requests <= 0
            or metric_value(metrics, "vus_max", "value") != 400
            or metric_value(metrics, "iterations", "count") != requests
            or metric_value(metrics, "accepted_responses", "count") != requests
            or metric_value(metrics, "filtered_responses", "count") != 0
            or rate_metric_value(metrics, "http_req_failed", math.nan) != 0
            or any(metric_value(metrics, key, "passes") != requests
                   or metric_value(metrics, key, "fails", math.nan) != 0
                   for key in ("valid_responses", "checks"))):
        raise ValueError(f"{label} requires 400 VUs and all requests accepted without errors or filtering")
    return int(requests)


def level4_warmup(directory: Path, service: str) -> int:
    metrics = json.loads((directory / f"{service}-warmup.json").read_text())["metrics"]
    requests = level4_accepted(metrics, f"{service} qualifying warm-up")
    rate = metric_value(metrics, "http_reqs", "rate")
    # k6 omits the drop counter for a constant-rate warm-up with no reported drops.
    if (not 2970 <= rate <= 3030 or not 9.9 <= requests / rate <= 10.1
            or metric_value(metrics, "dropped_iterations", "count") != 0):
        raise ValueError(f"{service} qualifying warm-up missed the Level 4 rate, duration or drop limit")
    return requests


def qualified_start(directory: Path, service: str, before: dict) -> int:
    """Keep cold conditioning separate from the required 3,000/s warm-up."""
    condition = json.loads((directory / f"{service}-condition.json").read_text())["metrics"]
    settled = settled_counts(directory, service, "condition")
    if (sum(settled.values()) != metric_value(condition, "accepted_responses", "count", math.nan)
            or settled.keys() != before.keys() or any(before[p] < settled[p] for p in settled)):
        raise ValueError(f"{service} conditioning does not match admissions")
    return sum(settled.values()) + level4_warmup(directory, service)


def validate_traffic(directory: Path, meta: dict[str, str], *, calibration: bool = False) -> None:
    # Preserve the diagnostic even when overload fails the clean-delivery checks below.
    phases = traffic_rows(directory, meta)
    write_csv(directory / "traffic.csv", phases, preserve_order=True)
    print(f"Variable traffic by request start: {directory / 'traffic.csv'}")
    if any(r["run_dropped_iterations"] or not r["started"] or r["unfinished"]
           or r["http_503"] or r["other_errors"] for r in phases):
        raise ValueError("Variable traffic had dropped, missing, unfinished or failed requests. See traffic.csv")
    if any(not -r["run_shortfall_limit"] <= r["run_schedule_delta"] <= 0 for r in phases):
        raise ValueError("Variable traffic volume disagrees with the schedule. See traffic.csv")
    # Responses can drain later, but starts must span the scheduled holds.
    for row in phases:
        if row["end_s"] != 90 or row["run_last_start_ms"] is None:
            continue
        earliest_last = 90_000 - 1000 / row["to_rps"] - 1
        if row["run_first_start_ms"] >= 15_000 or not earliest_last <= row["run_last_start_ms"] <= 90_001:
            raise ValueError("Variable traffic starts disagree with the 90s window. See traffic.csv")

    if meta.get("workload") != "level4":
        return
    if (meta["traffic_rates"] != "3000,3000,3000,4500,3000,3000"
            or meta["preallocated_vus"] != "400" or meta["max_vus"] != "400"
            or meta["warmup_duration"] != "10s" or meta["warmup_count"] != ("1" if calibration else "2")):
        raise ValueError("Invalid Level 4 workload settings in run-meta.txt")
    for row in phases:
        if calibration or row["phase"] in (7, 11):
            planned = (row["end_s"] - row["start_s"]) * (row["from_rps"] + row["to_rps"]) / 2
            if abs(row["started"] - planned) > planned * 0.01:
                raise ValueError(f"{row['service']} run {row['run']} phase {row['phase']} outside 1% of plan")
    for service, run, metrics in run_metrics(directory, meta):
        level4_accepted(metrics, f"{service} run {run}")


def validate_calibration(directory: Path) -> None:
    """Check the Level 4 counting responder workload without receiver or Kafka CPU samples."""
    try:
        meta = load_meta(directory / "run-meta.txt")
        if (meta["workload"] != "level4" or meta["services"] != "calibration" or meta["repeats"] != "1"
                or meta["delivery_mode"] != "http-only" or meta["kafka_enabled"] != "false"):
            raise ValueError("Invalid Level 4 calibration metadata")
        validate_traffic(directory, meta, calibration=True)
        level4_warmup(directory, "calibration")
    except DATA_ERRORS as error:
        raise ValueError(f"Cannot validate calibration: {error}") from error


def service_run_rows(results_dir: Path, meta: dict[str, str] | None = None) -> list[dict[str, float | int | str]]:
    rows: list[dict[str, float | int | str]] = []
    if meta is None:
        meta = load_meta(results_dir / "run-meta.txt")
    # Historical offline summaries can lack a matrix declaration.
    matrix = meta if "services" in meta or "repeats" in meta else None
    components = ("receiver",) if kafka_enabled_label(meta) == "false" else ("receiver", "kafka")
    counters = meta.get("cpu_method") == "counter-through-settlement"
    sustained = meta.get("workload") in ("sustained", "go-kafka")
    controlled = sustained or meta.get("workload") == "level4"
    if controlled and (not counters or meta.get("delivery_mode") != "confirm"):
        raise ValueError("Controlled workloads require confirm mode and CPU counters through settlement")

    for service, run, metrics in run_metrics(results_dir, matrix):
        if ("traffic_starts" in metrics) != (sustained or "traffic_rates" in meta):
            raise ValueError(f"{service} run {run} traffic profile disagrees with run-meta.txt")
        row: dict[str, float | int | str] = {
            "service": service,
            "run": run,
            "http_reqs_count": metric_value(metrics, "http_reqs", "count"),
            "http_reqs_rate": metric_value(metrics, "http_reqs", "rate"),
            "http_req_failed_rate": rate_metric_value(metrics, "http_req_failed"),
            "checks_rate": rate_metric_value(metrics, "checks"),
            "valid_responses_rate": rate_metric_value(metrics, "valid_responses"),
            "accepted_responses": metric_value(metrics, "accepted_responses", "count"),
            "filtered_responses": metric_value(metrics, "filtered_responses", "count"),
            "http_req_duration_avg_ms": metric_value(metrics, "http_req_duration", "avg"),
            "http_req_duration_p90_ms": metric_value(metrics, "http_req_duration", "p(90)"),
            "http_req_duration_p95_ms": metric_value(metrics, "http_req_duration", "p(95)"),
            "http_req_duration_max_ms": metric_value(metrics, "http_req_duration", "max"),
        }

        add_duration_percentiles(row, metrics)
        if (count := dropped_iterations(metrics)) is not None:
            row["dropped_iterations"] = count

        if counters:
            if row["http_reqs_count"] <= 0 or row["http_reqs_rate"] <= 0:
                raise ValueError(f"{service} run {run} has no measured requests")
            load_seconds = row["http_reqs_count"] / row["http_reqs_rate"]
            if meta.get("benchmark_preset") == "strict-1" and row["filtered_responses"] != 0:
                raise ValueError(f"{service} run {run} filtered requests in the standard workload")
            before = settled_counts(results_dir, service, run - 1)
            after = settled_counts(results_dir, service, run)
            admitted = sum(after.values()) - sum(before.values())
            expected = row["accepted_responses"] if "kafka" in components else 0
            if run == 1:
                warmup = 0
                if controlled:
                    warmup = qualified_start(results_dir, service, before)
                elif "kafka" in components and meta["warmup_duration"] != "0s":
                    warm = json.loads((results_dir / f"{service}-warmup.json").read_text())["metrics"]
                    warmup = metric_value(warm, "accepted_responses", "count")
                if sum(before.values()) != warmup:
                    raise ValueError(f"{service} warm-up does not match admissions")
            if (before.keys() != after.keys() or any(after[p] < before[p] for p in before)
                    or admitted != expected or row["accepted_responses"] + row["filtered_responses"] != row["http_reqs_count"]):
                raise ValueError(f"{service} run {run} HTTP and delivery counts disagree")
            row.update(admitted=admitted, client_succeeded=admitted)
            if run == int(meta["repeats"]):
                drain = json.loads((results_dir / f"{service}-drain.json").read_text())
                if (not drain["passed"] or not drain["aggregate_complete"]
                        or drain["aggregate"]["client_succeeded"] != sum(after.values())):
                    raise ValueError(f"{service} final drain differs from the last settled window")

        for component in components:
            target = service if component == "receiver" else "kafka"
            limits = inspect_limits(results_dir / f"{target}-container-inspect.json")
            path = results_dir / f"{service}-run-{run:02d}-{component}-stats.ndjson"
            try:
                stats = summarize_stats(path, sustained=sustained)
                if matrix and not stats:
                    raise ValueError("no Docker samples")
                if counters:
                    inspection = json.loads((results_dir / f"{target}-container-inspect.json").read_text())[0]
                    stats.update(cpu_window(results_dir / f"{service}-run-{run:02d}-{component}", inspection["Id"]))
                    if stats["cpu_window_seconds"] + 0.001 < load_seconds:
                        raise ValueError("CPU counters do not cover the k6 request window")
            except DATA_ERRORS as error:
                raise ValueError(f"Invalid or missing telemetry {path.name}: {error}") from error
            for key, value in (limits | stats).items():
                row[f"{component}_{key}"] = value

        add_derived_metrics(row, components)
        if matrix and "http_reqs_per_stack_cpu_avg_core" not in row:
            raise ValueError(f"No positive stack CPU measurement for {service} run {run:02d}. "
                             f"Check {service}-run-{run:02d}-receiver-stats.ndjson"
                             + (" and Kafka samples" if "kafka" in components else ""))
        rows.append(row)

    return rows


def aggregate_rows(rows: list[dict[str, float | int | str]]) -> list[dict[str, float | int | str]]:
    grouped: dict[str, list[dict[str, float | int | str]]] = defaultdict(list)
    for row in rows:
        grouped[str(row["service"])].append(row)

    aggregates: list[dict[str, float | int | str]] = []
    for service, service_rows in sorted(grouped.items()):
        aggregate: dict[str, float | int | str] = {
            "service": service,
            "runs": len(service_rows),
        }

        numeric_keys = sorted(
            {
                key
                for row in service_rows
                for key, value in row.items()
                if key not in {"service", "run"} and isinstance(value, (int, float))
            }
        )

        for key in numeric_keys:
            values = [float(row[key]) for row in service_rows if key in row]
            aggregate[f"{key}_avg"] = statistics.fmean(values)
            aggregate[f"{key}_max"] = max(values)
            aggregate[f"{key}_min"] = min(values)

        aggregates.append(aggregate)

    return aggregates


def load_summary_rows(results_dir: Path, meta: dict[str, str]) -> list[dict[str, float | int | str]]:
    summary_path = results_dir / "summary.json"
    if "services" in meta or "repeats" in meta:
        # Timed files may predate a failed drain. Require a completed report
        # and check the original samples before using a saved ranking.
        payload = json.loads(summary_path.read_text())
        expected = sorted((name, int(meta["repeats"])) for name in meta["services"].split())
        saved = sorted((row["service"], row["runs"]) for row in payload["summary"])
        if payload.get("meta") != meta or saved != expected:
            raise ValueError("Saved summary differs from declared matrix")
        return aggregate_rows(service_run_rows(results_dir, meta))
    if summary_path.exists():
        payload = json.loads(summary_path.read_text())
        summary_rows = payload.get("summary")
        if isinstance(summary_rows, list):
            # Older reports omitted drops. Recover only that counter from saved k6 output.
            missing = {r["service"]: r for r in summary_rows if "dropped_iterations_max" not in r}
            if missing:
                for service, _, metrics in run_metrics(results_dir):
                    if service in missing and (count := dropped_iterations(metrics)) is not None:
                        row = missing[service]
                        row["dropped_iterations_max"] = max(row.get("dropped_iterations_max", 0), count)
            return summary_rows

    return aggregate_rows(service_run_rows(results_dir))


def numeric_value(row: dict[str, float | int | str], key: str) -> float:
    value = row.get(key)
    if value in (None, ""):
        return 0.0
    return float(value)


def primary_result_sort_key(row: dict[str, float | int | str]) -> tuple[float, float]:
    return (
        numeric_value(row, PRIMARY_RESULT_KEY),
        numeric_value(row, RAW_THROUGHPUT_KEY),
    )


def normalized_uname_for_comparison(raw: str) -> str:
    parts = raw.split()
    if len(parts) <= 2:
        return raw
    return " ".join([parts[0], *parts[2:]])


def mode_priority(current_mode: str, candidate_mode: str) -> int | None:
    if current_mode == candidate_mode:
        return None

    if current_mode == "http-only":
        if candidate_mode == "confirm":
            return 0
        if candidate_mode != "http-only":
            return 1
        return None

    if candidate_mode == "http-only":
        return 0

    return None


def meta_matches_for_mode_comparison(current_meta: dict[str, str], candidate_meta: dict[str, str]) -> bool:
    if "traffic_rates" in current_meta or "traffic_rates" in candidate_meta:
        return False
    if current_meta.get("git_dirty", "").strip().lower() != "false":
        return False
    if candidate_meta.get("git_dirty", "").strip().lower() != "false":
        return False

    for key in MODE_COMPARISON_META_KEYS:
        current_value = current_meta.get(key, "")
        candidate_value = candidate_meta.get(key, "")
        if key == "uname":
            current_value = normalized_uname_for_comparison(current_value)
            candidate_value = normalized_uname_for_comparison(candidate_value)
        if current_value != candidate_value:
            return False
    return True


def build_mode_comparison(
    results_dir: Path, meta: dict[str, str], rows: list[dict[str, float | int | str]]
) -> dict[str, object] | None:
    current_mode = meta.get("delivery_mode", "")
    current_priority_mode = current_mode or "unknown"
    current_timestamp = parse_timestamp(meta.get("timestamp"), results_dir.name)
    if meta.get("git_dirty", "").strip().lower() != "false":
        return None

    current_services = [
        str(row["service"])
        for row in sorted(rows, key=primary_result_sort_key, reverse=True)
    ]

    candidates = []
    for candidate_dir in results_dir.parent.iterdir():
        if candidate_dir == results_dir or not candidate_dir.is_dir():
            continue

        try:
            candidate_meta = load_meta(candidate_dir / "run-meta.txt")
        except (OSError, ValueError):
            continue
        if not candidate_meta:
            continue

        priority = mode_priority(current_priority_mode, candidate_meta.get("delivery_mode", ""))
        if priority is None:
            continue

        if not meta_matches_for_mode_comparison(meta, candidate_meta):
            continue

        candidate_timestamp = parse_timestamp(candidate_meta.get("timestamp"), candidate_dir.name)
        timestamp_delta = float("inf")
        if current_timestamp is not None and candidate_timestamp is not None:
            try:
                timestamp_delta = abs((candidate_timestamp - current_timestamp).total_seconds())
            except TypeError:  # Cannot compare naive and timezone-aware timestamps.
                continue

        candidates.append((priority, timestamp_delta, candidate_dir, candidate_meta))

    for _, _, matched_dir, matched_meta in sorted(candidates):
        try:
            matched_rows = load_summary_rows(matched_dir, matched_meta)
            if matched_rows:
                break
        except DATA_ERRORS:
            continue
    else:
        return None

    current_by_service = {str(row["service"]): row for row in rows}
    matched_by_service = {str(row["service"]): row for row in matched_rows}

    if current_mode == "http-only":
        http_only_dir = results_dir
        http_only_rows = current_by_service
        kafka_dir = matched_dir
        kafka_meta = matched_meta
        kafka_rows = matched_by_service
    else:
        http_only_dir = matched_dir
        http_only_rows = matched_by_service
        kafka_dir = results_dir
        kafka_meta = meta
        kafka_rows = current_by_service

    http_only_rank = {
        service: rank
        for rank, service in enumerate(
            sorted(http_only_rows, key=lambda service: primary_result_sort_key(http_only_rows[service]), reverse=True),
            start=1,
        )
    }
    kafka_rank = {
        service: rank
        for rank, service in enumerate(
            sorted(kafka_rows, key=lambda service: primary_result_sort_key(kafka_rows[service]), reverse=True),
            start=1,
        )
    }

    comparison_rows: list[dict[str, float | str]] = []
    for service in current_services:
        if service not in http_only_rows or service not in kafka_rows:
            continue

        http_only_row = http_only_rows[service]
        kafka_row = kafka_rows[service]
        http_only_avg_ms = numeric_value(http_only_row, "http_req_duration_avg_ms_avg")
        kafka_avg_ms = numeric_value(kafka_row, "http_req_duration_avg_ms_avg")
        http_only_reqs = numeric_value(http_only_row, "http_reqs_rate_avg")
        kafka_reqs = numeric_value(kafka_row, "http_reqs_rate_avg")
        http_only_cpu_efficiency = numeric_value(http_only_row, PRIMARY_RESULT_KEY)
        kafka_cpu_efficiency = numeric_value(kafka_row, PRIMARY_RESULT_KEY)
        throughput_retained = safe_ratio(kafka_reqs, http_only_reqs)
        throughput_lost = None if throughput_retained is None else 1 - throughput_retained

        comparison_rows.append(
            {
                "service": service,
                "http_only_rank": http_only_rank.get(service, 0),
                "kafka_mode_rank": kafka_rank.get(service, 0),
                "http_only_req_s_avg": http_only_reqs,
                "http_only_dropped_iterations_max": http_only_row.get("dropped_iterations_max"),
                "http_only_reqs_per_stack_cpu_avg_core": http_only_cpu_efficiency,
                "http_only_avg_ms": http_only_avg_ms,
                "kafka_delivery_mode": kafka_meta.get("delivery_mode", "unknown"),
                "kafka_req_s_avg": kafka_reqs,
                "kafka_dropped_iterations_max": kafka_row.get("dropped_iterations_max"),
                "kafka_reqs_per_stack_cpu_avg_core": kafka_cpu_efficiency,
                "kafka_avg_ms": kafka_avg_ms,
                "estimated_added_kafka_latency_ms": kafka_avg_ms - http_only_avg_ms,
                "latency_multiplier_vs_http_only": safe_ratio(kafka_avg_ms, http_only_avg_ms),
                "throughput_retained_vs_http_only": throughput_retained,
                "throughput_lost_vs_http_only": throughput_lost,
                "throughput_ratio_http_only_vs_kafka": safe_ratio(http_only_reqs, kafka_reqs),
            }
        )

    if not comparison_rows:
        return None

    return {
        "matched_results_dir": str(matched_dir),
        "matched_results_name": matched_dir.name,
        "matched_delivery_mode": matched_meta.get("delivery_mode", "unknown"),
        "http_only_results_dir": str(http_only_dir),
        "http_only_results_name": http_only_dir.name,
        "kafka_results_dir": str(kafka_dir),
        "kafka_results_name": kafka_dir.name,
        "kafka_delivery_mode": kafka_meta.get("delivery_mode", "unknown"),
        "match_keys": list(MODE_COMPARISON_META_KEYS),
        "rows": comparison_rows,
    }


def write_csv(path: Path, rows: list[dict[str, float | int | str]], *, preserve_order: bool = False) -> None:
    if not rows:
        return

    fieldnames = list(dict.fromkeys(key for row in rows for key in row))
    if not preserve_order:
        fieldnames.sort()
    with path.open("w", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(rows)


def format_float(value: float | int | None, digits: int = 2) -> str:
    if value is None:
        return "n/a"
    return f"{float(value):.{digits}f}"


def format_bytes_in_mib(value: float | int | None) -> str:
    if value is None:
        return "n/a"
    return f"{float(value) / (1024**2):.2f}"


def kafka_enabled_label(meta: dict[str, str]) -> str:
    if "kafka_enabled" in meta:
        return meta["kafka_enabled"]
    return "false" if meta.get("delivery_mode") == "http-only" else "true"


def write_summary_markdown(
    path: Path,
    meta: dict[str, str],
    rows: list[dict[str, float | int | str]],
    mode_comparison: dict[str, object] | None = None,
) -> None:
    if not rows:
        return

    sorted_rows = sorted(rows, key=primary_result_sort_key, reverse=True)
    lines = [
        "# Benchmark Summary",
        "",
        f"- benchmark preset: {meta.get('benchmark_preset', 'unknown')}",
        f"- delivery mode: {meta.get('delivery_mode', 'unknown')}",
        f"- fairness profile: {meta.get('fairness_profile', 'unknown')}",
    ]
    if "git_dirty" in meta:
        lines.append(f"- git dirty: {meta.get('git_dirty')}")
    if meta.get("quarkus_platform_version"):
        lines.append(f"- Quarkus platform: {meta.get('quarkus_platform_version')}")
    lines.extend(
        [
            f"- kafka enabled: {kafka_enabled_label(meta)}",
            f"- kafka acks: {meta.get('kafka_acks', 'unknown')}",
            f"- kafka topic: {meta.get('kafka_topic', 'unknown')} ({meta.get('kafka_topic_partitions', 'unknown')} partitions, rf {meta.get('kafka_topic_replication_factor', 'unknown')}, min ISR {meta.get('kafka_topic_min_isr', 'unknown')})",
            f"- kafka producer tuning: linger {meta.get('kafka_linger_ms', 'unknown')} ms, batch {meta.get('kafka_batch_bytes', 'unknown')} bytes, request timeout {meta.get('kafka_request_timeout_ms', 'unknown')} ms, retry backoff {meta.get('kafka_retry_backoff_ms', 'unknown')} ms, retries {meta.get('kafka_retries', 'unknown')} when supported",
            f"- services: {meta.get('services', 'unknown')}",
            f"- workload: {meta.get('vus', 'unknown')} VUs for {meta.get('duration', 'unknown')} (warmup {meta.get('warmup_duration', 'unknown')})",
            f"- receiver budget: {meta.get('receiver_cpus', 'unknown')} CPU / {meta.get('receiver_memory', 'unknown')}",
            f"- kafka budget: {meta.get('kafka_cpus', 'unknown')} CPU / {meta.get('kafka_memory', 'unknown')}",
        ]
    )

    for row in sorted_rows:
        dropped = row.get("dropped_iterations_max", 0)
        if dropped > 0:
            lines.append(f"- **Warning** k6 dropped iterations for `{row['service']}` (max per run = {dropped:.0f}).")

    if mode_comparison:
        mode = mode_comparison["matched_delivery_mode"]
        prefix = "http_only" if mode == "http-only" else "kafka"
        for row in mode_comparison["rows"]:
            dropped = row.get(f"{prefix}_dropped_iterations_max")
            if dropped:
                lines.append(f"- **Warning** k6 dropped iterations for `{row['service']}` in the matched `{mode}` run (max per run = {dropped:.0f}).")

    current_mode = meta.get("delivery_mode", "unknown")
    if meta.get("cpu_method") == "counter-through-settlement":
        lines.extend([
            "", "## Work per measurement window", "",
            "Averages exclude warm-up. CPU seconds cover k6 through receiver settlement for the receiver "
            "and, where enabled, Kafka. Efficiency divides requests by these CPU seconds.",
            "Client completions track the configured acknowledgement policy. With acks=0 they do not prove broker receipt.",
            "", "| Service | HTTP 200 | Admitted | Client completions | Stack CPU seconds |",
            "|---|---:|---:|---:|---:|",
        ])
        for row in sorted_rows:
            lines.append(f"| {row['service']} | {row['accepted_responses_avg']:.2f} | {row['admitted_avg']:.2f} "
                         f"| {row['client_succeeded_avg']:.2f} | {row['stack_cpu_seconds_avg']:.3f} |")
    if current_mode == "http-only":
        lines.extend(
            [
                "",
                "- interpretation: `http-only` isolates request parsing, validation, filtering, and response handling without Kafka.",
            ]
        )
    else:
        lines.extend(
            [
                "",
                f"- interpretation: `{current_mode}` ranks combined HTTP + Kafka client behavior by CPU-normalized capacity, not pure framework speed.",
                "- interpretation: use the matched `http-only` delta section below to see how much throughput each service retained once Kafka was in the path.",
            ]
        )
        if mode_comparison is None:
            lines.append("- interpretation: no compatible matched `http-only` run was found for this summary, so raw req/s is easier to misread.")

    lines.extend(
        [
            "",
            "## Capacity Efficiency Ranking",
            "",
            "- primary result: `req/s / measured stack avg core` ranks cost-efficient capacity by observed CPU use.",
            "- raw `req/s avg` is a throughput sanity check, not the primary ranking.",
            "- p95/p99 latency and non-2xx/non-204 responses are veto metrics; an efficient result with bad tail latency or errors is not a win.",
            "",
            "| rank | service | runs | req/s / measured stack avg core | req/s avg | p50 avg (ms) | p95 avg (ms) | p99 avg (ms) | failed requests | req/s / measured stack avg GiB | req/s / receiver CPU limit | req/s / receiver GiB limit |",
            "|---:|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
        ]
    )

    for rank, row in enumerate(sorted_rows, start=1):
        lines.append(
            "| {rank} | {service} | {runs} | {stack_cpu_avg} | {reqs} | {p50} | {p95} | {p99} | {failed} | {stack_mem_avg} | {receiver_cpu_limit} | {receiver_mem_limit} |".format(
                rank=rank,
                service=row["service"],
                runs=int(row["runs"]),
                stack_cpu_avg=format_float(row.get("http_reqs_per_stack_cpu_avg_core_avg")),
                reqs=format_float(row.get("http_reqs_rate_avg")),
                p50=format_float(row.get("http_req_duration_p50_ms_avg")),
                p95=format_float(row.get("http_req_duration_p95_ms_avg")),
                p99=format_float(row.get("http_req_duration_p99_ms_avg")),
                failed=format_percent(row.get("http_req_failed_rate_avg")),
                stack_mem_avg=format_float(row.get("http_reqs_per_stack_mem_avg_gib_avg")),
                receiver_cpu_limit=format_float(row.get("http_reqs_per_receiver_cpu_limit_avg")),
                receiver_mem_limit=format_float(row.get("http_reqs_per_receiver_mem_limit_gib_avg")),
            )
        )

    lines.extend(
        [
            "",
            "## Resource Footprint",
            "",
            "- `docker stats` CPU percentages are per-core. On a 2 CPU container, `200%` means both CPUs were effectively saturated, so values above `100%` are expected.",
            "",
            "| service | receiver cpu avg % | receiver cpu max % | receiver mem avg MiB | receiver mem max MiB | kafka cpu max % | kafka mem max MiB |",
            "|---|---:|---:|---:|---:|---:|---:|",
        ]
    )

    for row in sorted_rows:
        lines.append(
            "| {service} | {receiver_cpu_avg} | {receiver_cpu_max} | {receiver_mem_avg} | {receiver_mem_max} | {kafka_cpu_max} | {kafka_mem_max} |".format(
                service=row["service"],
                receiver_cpu_avg=format_float(row.get("receiver_cpu_avg_pct_avg")),
                receiver_cpu_max=format_float(row.get("receiver_cpu_max_pct_max")),
                receiver_mem_avg=format_bytes_in_mib(row.get("receiver_mem_avg_bytes_avg")),
                receiver_mem_max=format_bytes_in_mib(row.get("receiver_mem_max_bytes_max")),
                kafka_cpu_max=format_float(row.get("kafka_cpu_max_pct_max")),
                kafka_mem_max=format_bytes_in_mib(row.get("kafka_mem_max_bytes_max")),
            )
        )

    if mode_comparison is not None:
        comparison_rows = mode_comparison.get("rows", [])
        if isinstance(comparison_rows, list) and comparison_rows:
            lines.extend(
                [
                    "",
                    "## Matched HTTP vs Kafka Delta",
                    "",
                    f"- matched comparison run: {mode_comparison.get('matched_results_name', 'unknown')} ({mode_comparison.get('matched_delivery_mode', 'unknown')})",
                    "- comparison basis: clean git state, same git SHA, Quarkus platform, normalized OS/kernel signature, workload, budgets, concurrency, and shared Kafka producer tuning",
                    "- read this table before inferring framework quality from `enqueue` or `confirm` rankings.",
                    "",
                    "| service | http-only efficiency rank | current efficiency rank | http-only req/s/core | kafka mode | kafka req/s/core | http-only req/s avg | kafka req/s avg | throughput retained vs http-only | throughput lost vs http-only | est. added Kafka latency (ms) | latency x vs http-only |",
                    "|---|---:|---:|---:|---|---:|---:|---:|---:|---:|---:|---:|",
                ]
            )

            for row in comparison_rows:
                lines.append(
                    "| {service} | {http_only_rank} | {kafka_mode_rank} | {http_only_efficiency} | {kafka_delivery_mode} | {kafka_efficiency} | {http_only_req_s_avg} | {kafka_req_s_avg} | {throughput_retained} | {throughput_lost} | {added_latency} | {latency_multiplier} |".format(
                        service=row["service"],
                        http_only_rank=int(row.get("http_only_rank", 0)),
                        kafka_mode_rank=int(row.get("kafka_mode_rank", 0)),
                        http_only_efficiency=format_float(row.get("http_only_reqs_per_stack_cpu_avg_core")),
                        kafka_efficiency=format_float(row.get("kafka_reqs_per_stack_cpu_avg_core")),
                        http_only_req_s_avg=format_float(row.get("http_only_req_s_avg")),
                        kafka_delivery_mode=row.get("kafka_delivery_mode", "unknown"),
                        kafka_req_s_avg=format_float(row.get("kafka_req_s_avg")),
                        throughput_retained=format_percent(row.get("throughput_retained_vs_http_only")),
                        throughput_lost=format_percent(row.get("throughput_lost_vs_http_only")),
                        added_latency=format_float(row.get("estimated_added_kafka_latency_ms")),
                        latency_multiplier=format_float(row.get("latency_multiplier_vs_http_only")),
                    )
                )

    path.write_text("\n".join(lines) + "\n")


def main() -> int:
    calibration = sys.argv[1:2] == ["--calibration"]
    warmup = sys.argv[1:2] == ["--check-warmup"]
    if len(sys.argv) != (3 if calibration or warmup else 2):
        print("usage: collate-benchmark-results.py [--calibration|--check-warmup] <results-dir>", file=sys.stderr)
        return 1

    results_dir = Path(sys.argv[-1]).resolve()
    try:
        if calibration:
            validate_calibration(results_dir)
            return 0
        meta = load_meta(results_dir / "run-meta.txt")
        if warmup:
            service, = meta["services"].split()
            before = settled_counts(results_dir, service, 0)
            if sum(before.values()) != qualified_start(results_dir, service, before):
                raise ValueError(f"{service} warm-up does not match admissions")
            return 0
        if "traffic_rates" in meta or meta.get("workload") == "level4":
            validate_traffic(results_dir, meta)
        rows = service_run_rows(results_dir, meta)
    except DATA_ERRORS as error:
        print(f"Cannot validate benchmark results in {results_dir}: {error}", file=sys.stderr)
        return 1
    if "traffic_rates" in meta or meta.get("workload") in ("sustained", "go-kafka"):
        # Offered traffic fixes the rate. Do not create a capacity leaderboard or site snapshot.
        write_csv(results_dir / "runs.csv", rows)
        return 0
    aggregates = aggregate_rows(rows)
    mode_comparison = build_mode_comparison(results_dir, meta, aggregates)

    write_csv(results_dir / "runs.csv", rows)
    write_csv(results_dir / "summary.csv", aggregates)
    comparison_csv_path = results_dir / "mode-comparison.csv"
    wrote_comparison_csv = False
    if mode_comparison is not None:
        comparison_rows = mode_comparison.get("rows")
        if isinstance(comparison_rows, list):
            write_csv(comparison_csv_path, comparison_rows)
            wrote_comparison_csv = True
    if not wrote_comparison_csv:
        comparison_csv_path.unlink(missing_ok=True)
    write_summary_markdown(results_dir / "summary.md", meta, aggregates, mode_comparison)

    payload = {
        "meta": meta,
        "runs": rows,
        "summary": aggregates,
        "mode_comparison": mode_comparison,
    }
    (results_dir / "summary.json").write_text(json.dumps(payload, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
