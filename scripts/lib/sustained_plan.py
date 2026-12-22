"""Plan sequential sustained-load trials. The caller starts a fresh receiver for each trial."""
from collections.abc import Callable
from dataclasses import asdict, dataclass


SERVICES = ("quarkus-receiver", "quarkus-receiver-native", "go-receiver", "rust-receiver")
SCOUT_RATES = (3000, 4500, 6000, 8000, 10000, 12500, 15000, 20000)


@dataclass(frozen=True)
class Trial:
    service: str
    stage: str
    rate: int
    minutes: int
    repeat: int


def campaign_status(results):
    statuses = {row["status"] for row in results.values()}
    if "HOLD" in statuses:
        return "HOLD"
    if statuses <= {"BRACKETED", "LOWER_BOUND", "UPPER_BOUND"}:
        return "COMPLETE"
    return "PARTIAL"


def campaign(run: Callable[[Trial], str]) -> dict:
    """Report observed bounds in requests/s. HOLD stops the whole campaign immediately.

    RECEIVER_HOLD retires only that receiver without scoring its trial. Missing
    evidence or ambiguous failures must return HOLD, even after a receiver hold.
    """
    report = {s: dict(status="HOLD", lower_rps=None, upper_rps=None, trials=[]) for s in SERVICES}
    lower, upper = {}, {}
    held = set()
    rounds = 0

    def order(active):
        nonlocal rounds
        services = [s for s in SERVICES if s in active and s not in held]
        if not services:
            return []
        offset = rounds % len(services)
        rounds += 1
        return services[offset:] + services[:offset]

    def measure(service, stage, rate, minutes, repeat=1):
        trial = Trial(service, stage, rate, minutes, repeat)
        result = run(trial)
        if result == "RECEIVER_HOLD":
            held.add(service)
            report[service]["status"] = result
        elif result not in ("PASS", "FAIL"):
            result = "HOLD"
        report[service]["trials"].append(dict(asdict(trial), result=result))
        return result

    def scout(stage, rates):
        for service in order(rates):
            result = measure(service, stage, rates[service], 3)
            if result == "HOLD":
                return False
            if result == "RECEIVER_HOLD":
                continue
            bounds = lower if result == "PASS" else upper
            bounds[service] = rates[service]
        return True

    for rate in SCOUT_RATES:
        if not scout("scout", {s: rate for s in SERVICES if s not in upper}):
            return report

    # Integer arithmetic keeps an exact 5% gap inside the stopping rule.
    while True:
        midpoints = {s: (lower[s] + upper[s]) // 2 for s in lower
                     if s not in held and s in upper and 20 * (upper[s] - lower[s]) > lower[s]}
        if not midpoints:
            break
        if not scout("refine", midpoints):
            return report

    # Repeat both sides even after a disagreement. A majority cannot establish a bound.
    passed, failed = set(lower), set(upper)
    for repeat in range(1, 4):
        for rates, expected, consistent in ((lower, "PASS", passed), (upper, "FAIL", failed)):
            for service in order(rates):
                result = measure(service, "confirm", rates[service], 10, repeat)
                if result == "HOLD":
                    return report
                if result != expected:
                    consistent.discard(service)
                if repeat == 3 and expected == "FAIL" and service in failed:
                    report[service]["upper_rps"] = upper[service]

    for service in SERVICES:
        if service not in held and service not in passed:
            baseline_failed = service not in lower and service in failed
            report[service]["status"] = "UPPER_BOUND" if baseline_failed else "INCONCLUSIVE"

    for service in order(passed):
        result = measure(service, "endurance", lower[service], 30)
        if result == "HOLD":
            return report
        if result == "RECEIVER_HOLD":
            continue
        row = report[service]
        if result == "FAIL":
            row["status"] = "ENDURANCE_FAILED"
            continue
        row["lower_rps"] = lower[service]
        if service not in upper:
            row["status"] = "LOWER_BOUND"
        elif service in failed:
            row["status"] = "BRACKETED"
        else:
            row["status"] = "INCONCLUSIVE"
    return report
