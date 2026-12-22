"""One fixed comparison, with a fresh receiver and Kafka for each measurement."""
from collections.abc import Callable
from dataclasses import dataclass


SERVICES = ("quarkus-receiver", "quarkus-receiver-native", "go-receiver", "rust-receiver",
            "python-receiver", "spring-receiver", "node-receiver")
RATE = 8000
MINUTES = 3


@dataclass(frozen=True)
class Trial:
    service: str
    stage: str = "sustained"
    rate: int = RATE
    minutes: int = MINUTES
    repeat: int = 1


def campaign_status(results):
    """COMPLETE means every receiver was scored, including any measured misses."""
    statuses = {row["status"] for row in results.values()}
    if set(results) != set(SERVICES) or not statuses <= {"PASS", "FAIL", "RECEIVER_HOLD"}:
        return "HOLD"
    return "PARTIAL" if "RECEIVER_HOLD" in statuses else "COMPLETE"


def campaign(run: Callable[[Trial], str]) -> dict:
    """Continue past isolated drops. Stop on shared failures or unknown evidence."""
    report = {service: {"status": "NOT_RUN"} for service in SERVICES}
    for service in SERVICES:
        status = run(Trial(service))
        if status not in ("PASS", "FAIL", "RECEIVER_HOLD"):
            report[service]["status"] = "HOLD"
            break
        report[service]["status"] = status
    return report
