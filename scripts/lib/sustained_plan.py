"""One fixed comparison, with a fresh receiver and Kafka for each measurement."""
from collections.abc import Callable
from dataclasses import dataclass


SERVICES = ("quarkus-receiver", "quarkus-receiver-native", "go-receiver", "rust-receiver",
            "python-receiver", "spring-receiver", "node-receiver")
H2O_ONLY = ("c-h2o-receiver",)
RATE = 8000
MINUTES = 3


@dataclass(frozen=True)
class Trial:
    service: str
    stage: str = "sustained"
    rate: int = RATE
    minutes: int = MINUTES
    repeat: int = 1


def campaign_status(results, *, services=SERVICES):
    """COMPLETE means every receiver was scored, including any measured misses."""
    statuses = {row["status"] for row in results.values()}
    if (services not in (SERVICES, H2O_ONLY) or set(results) != set(services)
            or not statuses <= {"PASS", "FAIL", "RECEIVER_HOLD"}):
        return "HOLD"
    return "PARTIAL" if "RECEIVER_HOLD" in statuses else "COMPLETE"


def campaign(run: Callable[[Trial], str], *, services=SERVICES) -> dict:
    """Continue past isolated drops. Stop on shared failures or unknown evidence."""
    report = {service: {"status": "NOT_RUN"} for service in services}
    for service in services:
        status = run(Trial(service))
        if status not in ("PASS", "FAIL", "RECEIVER_HOLD"):
            report[service]["status"] = "HOLD"
            break
        report[service]["status"] = status
    return report
