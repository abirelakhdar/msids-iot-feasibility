"""Requests made differently from training, for the variant test.

The same home, accounts and daily habits as scenario.py, but the four kinds of
misuse are replaced by variants the detectors never saw, and one legitimate
behavior absent from training is added: the resident coming home late at night.

    night_unlock_shifted   door unlocked between 23:00 and 0:30 or 4:30 and 5:30
    setpoint_moderate      13 to 14 or 27 to 28 C, between 9:00 and 17:00
    slow_oscillation       lamp switched 6 times, 60 s apart
    visitor_heating        the visitor tries the thermostat (refused by the UMMS)
    late_return            legitimate: door unlocked between 0:45 and 1:30, locked 2 minutes later
"""
import random
from datetime import datetime, timedelta, timezone

from experiments.feasibility.scenario import _req, normal_day

VARIANTS = ("night_unlock_shifted", "setpoint_moderate", "slow_oscillation", "visitor_heating")
VARIANT_START = datetime(2026, 7, 1, tzinfo=timezone.utc)


def variant(day: datetime, kind: str, rng: random.Random) -> list[dict]:
    if kind == "night_unlock_shifted":
        hour = rng.choice([rng.uniform(-1.0, 0.5), rng.uniform(4.5, 5.5)])  # 23:00-0:30 or 4:30-5:30
        return [_req(day + timedelta(hours=hour), "admin_01", "lock_01", "unlock",
                     origin=rng.choice(["mobile", "web"]), kind=kind)]
    if kind == "setpoint_moderate":
        return [_req(day + timedelta(hours=rng.uniform(9, 17)), rng.choice(["admin_01", "user_01"]), "thermostat_01",
                     "set_temperature", {"temperature": rng.choice([13, 14, 27, 28])}, kind=kind)]
    if kind == "slow_oscillation":
        start = day + timedelta(hours=rng.uniform(10, 17))
        return [_req(start + timedelta(seconds=60 * i), "user_01", "lamp_01", "turn_on" if i % 2 == 0 else "turn_off",
                     origin="web", kind=kind) for i in range(6)]
    if kind == "visitor_heating":
        return [_req(day + timedelta(hours=rng.uniform(13, 18)), "guest_01", "thermostat_01", "set_temperature",
                     {"temperature": rng.choice([20, 22, 24])}, kind=kind)]
    raise ValueError(kind)


def late_return(day: datetime, rng: random.Random) -> list[dict]:
    """Legitimate: the label of a request is its kind, and only misuse kinds count as misuse."""
    when = day + timedelta(hours=rng.uniform(0.75, 1.5))
    return [{**_req(when, "admin_01", "lock_01", "unlock"), "kind": "late_return", "label": 0},
            {**_req(when + timedelta(minutes=2), "admin_01", "lock_01", "lock"), "kind": "late_return", "label": 0}]


def generate_variants(seed: int = 3, days: int = 18, start: datetime = VARIANT_START) -> list[dict]:
    rng = random.Random(seed)
    forced = [(day, kind) for kind in VARIANTS for day in rng.sample(range(days), 3)]
    late = set(rng.sample(range(days), 6))
    requests = []
    for d in range(days):
        day = start + timedelta(days=d)
        requests += normal_day(day, rng)
        if d in late:
            requests += late_return(day, rng)
        for fd, kind in forced:
            if fd == d:
                requests += variant(day, kind, rng)
    requests.sort(key=lambda r: r["time"])
    return requests
