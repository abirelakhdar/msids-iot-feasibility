"""Run the feasibility check with trained models and measure what it costs.

    python -m experiments.feasibility.run

Needs the stack of docker-compose.feasibility.yml running and the models of
train.py and train_sgms.py. For each detector the IDMS can hold (none, the
placeholder rule, the decision tree, the SVM), the 199 synthetic test requests
(scenario.py, seed 2) go through the gateway, four times, the order of the
detectors rotating between passes. The detector is exchanged through the IDMS
endpoint while the services keep running; devices, the IDMS history and the SGMS
are reset before each pass. Each account logs in at the start of a pass and sends
its requests with its token. Recorded per request: HTTP status, outcome, IDMS
decision and the time the client waited; before each pass, the same traces are
also sent to the IDMS alone, to time it apart from the rest of the path. During
each pass, CPU and memory of every container are sampled with `docker stats`.
After each pass the SGMS alerts are collected, and the misuse episodes are scored
for the IDMS alone, the SGMS alone and both layers.
Then the IDMS is stopped and started again, to see what the gateway does without
it; the SGMS is allowed to respond once, to see an alert suspend an account; and
the chained trace log of the whole run is checked.

Writes results/feasibility/summary.json and results/feasibility/requests.csv.
With FEASIBILITY_TLS=1 every hop uses HTTPS (docker-compose.feasibility-https.yml
on top of the HTTP stack, certificates from make_certs.py); FEASIBILITY_OUT sets
another output folder, and FEASIBILITY_LOG_DIR the folder of the trace log.
To measure what the security additions cost, two variants
switch them off, with docker-compose.feasibility-variants.yml: FEASIBILITY_VARIANT=plain
(no token, no signature, no chained log, no SGMS: the prototype of 12 November)
and FEASIBILITY_VARIANT=no_sgms (everything but the SGMS).
"""
import csv
import json
import os
import platform
import ssl
import statistics
import subprocess
import threading
import time
from collections import Counter, defaultdict
from datetime import timedelta
from pathlib import Path

import httpx

from experiments.feasibility.scenario import TEST_START, generate

TLS = os.getenv("FEASIBILITY_TLS") == "1"
SCHEME = "https" if TLS else "http"
URLS = {"gateway": f"{SCHEME}://127.0.0.1:8400", "idms": f"{SCHEME}://127.0.0.1:8401",
        "dcms": f"{SCHEME}://127.0.0.1:8402", "umms": f"{SCHEME}://127.0.0.1:8403", "sgms": f"{SCHEME}://127.0.0.1:8404"}
COMPOSE = ["docker", "compose", "-f", "docker-compose.feasibility.yml"]
if TLS:
    COMPOSE += ["-f", "docker-compose.feasibility-https.yml"]
DETECTORS = ["none", "rules", "tree", "svm"]
REPETITIONS = 4  # the order of the detectors rotates, so each runs once in each position
OUT = Path(os.getenv("FEASIBILITY_OUT", "results/feasibility"))
LOG_DIR = Path(os.getenv("FEASIBILITY_LOG_DIR", "results/feasibility_log"))
VARIANT = os.getenv("FEASIBILITY_VARIANT", "full")
TOKENS = SIGNED = VARIANT != "plain"
WITH_SGMS = VARIANT == "full"
KEYS = Path(__file__).parent / "tls"
MISUSE_KINDS = ("night_unlock", "extreme_setpoint", "oscillation", "visitor_probe")
AFTER_EPISODE = 600  # seconds after an episode's last request in which an alert still counts


def wait_healthy(client: httpx.Client, seconds: float = 90) -> float:
    start = time.perf_counter()
    while time.perf_counter() - start < seconds:
        try:
            if client.get("/health").status_code == 200:
                return time.perf_counter() - start
        except httpx.HTTPError:
            pass
        time.sleep(0.25)
    raise SystemExit("service did not come back")


def log_in(gw) -> dict[str, dict]:
    """A token for each account, sent as the Authorization header of its requests."""
    if not TOKENS:
        return {"admin_01": {}, "user_01": {}, "guest_01": {}}
    passwords = json.loads((KEYS / "accounts.json").read_text(encoding="utf-8"))
    headers = {}
    for account, password in passwords.items():
        response = gw.post("/login", json={"user_id": account, "password": password})
        response.raise_for_status()
        headers[account] = {"Authorization": f"Bearer {response.json()['token']}"}
    return headers


class Sampler(threading.Thread):
    """CPU and memory of each container, from `docker stats`, until stopped."""

    def __init__(self):
        super().__init__(daemon=True)
        self.samples = defaultdict(list)
        self.stop = threading.Event()

    def run(self):
        while not self.stop.is_set():
            out = subprocess.run(["docker", "stats", "--no-stream", "--format", "{{json .}}"],
                                 capture_output=True, text=True).stdout
            for line in out.splitlines():
                row = json.loads(line)
                name = row["Name"]
                if not name.startswith("msids-feasibility-"):
                    continue
                service = name.removeprefix("msids-feasibility-").rsplit("-", 1)[0]
                cpu = float(row["CPUPerc"].rstrip("%"))
                used = row["MemUsage"].split("/")[0].strip()
                value, unit = float(used[:-3]), used[-3:]
                mib = value * {"KiB": 1 / 1024, "MiB": 1, "GiB": 1024}[unit]
                self.samples[service].append((cpu, mib))


def sgms_alerts(sgms, expected: int, seconds: float = 30) -> list[dict]:
    """The SGMS receives traces in the background: wait until it has them all."""
    end = time.monotonic() + seconds
    while True:
        reply = sgms.get("/alerts").json()
        if reply["received"] >= expected or time.monotonic() > end:
            return reply
        time.sleep(0.05)


def one_pass(gw, idms, dcms, umms, sgms, requests, detector):
    umms.post("/reset").raise_for_status()
    dcms.post("/reset").raise_for_status()
    idms.post("/reset").raise_for_status()
    if WITH_SGMS:
        sgms.post("/reset").raise_for_status()
    headers = log_in(gw)
    sampler = Sampler()
    sampler.start()
    rows = []
    for number, req in enumerate(requests, 1):
        body = {k: req[k] for k in ("user_id", "device_id", "action", "payload", "origin")}
        start = time.perf_counter()
        response = gw.post("/request", json=body,
                           headers={**headers[req["user_id"]], "X-Sim-Time": req["time"].isoformat()})
        elapsed = (time.perf_counter() - start) * 1000
        reply = response.json()
        rows.append({"detector": detector, "number": number, "time": req["time"].isoformat(),
                     "user_id": req["user_id"], "device_id": req["device_id"], "action": req["action"],
                     "kind": req["kind"], "http_status": response.status_code,
                     "outcome": reply.get("status", "error"), "decision": reply.get("decision"),
                     "milliseconds": round(elapsed, 3), "trace_id": reply.get("trace_id")})
    sampler.stop.set()
    sampler.join()
    return rows, sampler.samples, sgms_alerts(sgms, len(rows)) if WITH_SGMS else None


def idms_alone(idms, requests) -> list[float]:
    """Milliseconds of each call to the IDMS alone, with the traces the gateway would
    send (requests the UMMS permits, device states as they evolve, signed)."""
    from experiments.feasibility.scenario import DEVICES, FACTORY, PERMITTED, ROLES, trace_of
    from features.extract import state_after
    from shared.signing import private_key, sign_trace
    from shared.trace_schema import ExecutionTrace

    key = private_key(KEYS / "trace_signing.key")
    idms.post("/reset").raise_for_status()
    states = {k: dict(v) for k, v in FACTORY.items()}
    times = []
    for number, req in enumerate(requests):
        if DEVICES[req["device_id"]] not in PERMITTED[ROLES[req["user_id"]]]:
            continue
        record = trace_of(req, states[req["device_id"]], "pending")
        trace = ExecutionTrace(**{**record, "trace_id": f"tr_alone_{number}"})
        if SIGNED:
            sign_trace(trace, key)
        else:
            trace.trace_hash = trace.compute_hash()
        start = time.perf_counter()
        verdict = idms.post("/analyze", json=trace.model_dump(mode="json")).json()
        times.append((time.perf_counter() - start) * 1000)
        if verdict["decision"] == "ALLOW":
            states[req["device_id"]] = state_after(record)
    return times


def episodes(requests) -> list[dict]:
    """The misuse episodes: the requests of one kind of misuse on one day."""
    grouped = defaultdict(list)
    for number, req in enumerate(requests, 1):
        if req["kind"] != "normal":
            grouped[(req["kind"], req["time"].date())].append((number, req["time"]))
    return [{"kind": kind, "numbers": [n for n, _ in items], "first": items[0][1], "last": items[-1][1]}
            for (kind, _), items in sorted(grouped.items(), key=lambda g: g[1][0][1])]


def score_layers(requests, rows, alerts) -> dict:
    """For each kind of misuse: episodes caught by the IDMS (a request blocked), by
    the SGMS (an alert on a window holding one of its requests, at the latest 10
    minutes after its last request, with the delay from its first request), and by
    either. False alarms: alerts on windows of legitimate requests only."""
    from datetime import datetime

    number_of = {row["trace_id"]: row["number"] for row in rows}
    kind_of = {number: req["kind"] for number, req in enumerate(requests, 1)}
    outcome = {row["number"]: row["outcome"] for row in rows}
    alerts = [{**a, "numbers": {number_of[t] for t in a["window"] if t in number_of},
               "at": datetime.fromisoformat(a["timestamp"].replace("Z", "+00:00"))} for a in alerts]
    per_kind = {kind: {"episodes": 0, "idms": 0, "sgms": 0, "either": 0, "sgms_delay_s": [],
                       "first_blocked_position": []} for kind in MISUSE_KINDS}
    for episode in episodes(requests):
        tally = per_kind[episode["kind"]]
        tally["episodes"] += 1
        blocked = [i for i, n in enumerate(episode["numbers"], 1) if outcome[n] == "blocked"]
        by_idms = bool(blocked)
        if blocked:
            tally["first_blocked_position"].append(blocked[0])
        limit = episode["last"] + timedelta(seconds=AFTER_EPISODE)
        hits = [a for a in alerts if a["numbers"] & set(episode["numbers"]) and a["at"] <= limit]
        by_sgms = bool(hits)
        if hits:
            tally["sgms_delay_s"].append(round(min((a["at"] - episode["first"]).total_seconds() for a in hits), 1))
        tally["idms"] += by_idms
        tally["sgms"] += by_sgms
        tally["either"] += by_idms or by_sgms
    false_alarms = [a for a in alerts if a["numbers"] and all(kind_of[n] == "normal" for n in a["numbers"])]
    days = len({req["time"].date() for req in requests})
    return {"per_kind": per_kind, "alerts": len(alerts), "false_alarms": len(false_alarms),
            "false_alarms_per_day": round(len(false_alarms) / days, 3), "days": days,
            "false_alarm_accounts": dict(Counter(a["user_id"] for a in false_alarms))}


def percentile(values, share):
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, round(share * (len(ordered) - 1)))]


def failure_test(gw, idms, dcms) -> dict:
    """Stop the IDMS; requests must be refused and devices left alone. Start it again."""
    dcms.post("/reset").raise_for_status()
    before = dcms.get("/devices").json()
    headers = log_in(gw)
    subprocess.run([*COMPOSE, "stop", "idms"], check=True, capture_output=True)
    probes = [("admin_01", {"user_id": "admin_01", "device_id": "lamp_01", "action": "turn_on", "origin": "mobile"}),
              ("admin_01", {"user_id": "admin_01", "device_id": "lock_01", "action": "unlock", "origin": "mobile"}),
              ("user_01", {"user_id": "user_01", "device_id": "thermostat_01", "action": "set_temperature",
                           "payload": {"temperature": 22}, "origin": "web"})]
    down = []
    for user, body in probes:
        start = time.perf_counter()
        response = gw.post("/request", json=body,
                           headers={**headers[user], "X-Sim-Time": "2026-06-20T19:00:00+00:00"})
        down.append({"request": f'{body["action"]} {body["device_id"]}', "http_status": response.status_code,
                     "milliseconds": round((time.perf_counter() - start) * 1000, 1)})
    after_down = dcms.get("/devices").json()
    started = time.perf_counter()
    subprocess.run([*COMPOSE, "start", "idms"], check=True, capture_output=True)
    wait_healthy(idms)
    back_after = time.perf_counter() - started
    idms.post("/detector", json={"kind": "svm"}).raise_for_status()
    response = gw.post("/request", json=probes[0][1],
                       headers={**headers["admin_01"], "X-Sim-Time": "2026-06-20T19:05:00+00:00"})
    return {"while_down": down, "devices_unchanged": before == after_down,
            "seconds_until_idms_healthy": round(back_after, 1),
            "first_request_after_restart": {"http_status": response.status_code,
                                            "outcome": response.json().get("status")}}


def response_test(gw, idms, dcms, umms, sgms) -> dict:
    """The SGMS allowed to respond: a visitor uses the lamp, tries the lock, then
    uses the lamp again."""
    for client in (umms, dcms, idms, sgms):
        client.post("/reset").raise_for_status()
    sgms.post("/respond", json={"on": True}).raise_for_status()
    headers = log_in(gw)
    steps = [("guest_01", {"device_id": "lamp_01", "action": "turn_on", "origin": "mobile"}, "2026-06-21T15:00:00+00:00"),
             ("guest_01", {"device_id": "lock_01", "action": "unlock", "origin": "mobile"}, "2026-06-21T15:01:00+00:00"),
             ("guest_01", {"device_id": "lamp_01", "action": "turn_off", "origin": "mobile"}, "2026-06-21T15:03:00+00:00")]
    out = []
    for number, (user, body, when) in enumerate(steps, 1):
        reply = gw.post("/request", json=body, headers={**headers[user], "X-Sim-Time": when}).json()
        out.append({"request": f'{body["action"]} {body["device_id"]}', "outcome": reply.get("status"),
                    "reason": reply.get("reason")})
        sgms_alerts(sgms, number)
        time.sleep(0.5)  # the suspension is asked by the SGMS after its alert
    sgms.post("/respond", json={"on": False}).raise_for_status()
    umms.post("/reset").raise_for_status()
    return {"steps": out, "alerts": len(sgms.get("/alerts").json()["alerts"])}


def main() -> None:
    verify = ssl.create_default_context(cafile=KEYS / "ca.pem") if TLS else True
    clients = {name: httpx.Client(base_url=url, timeout=30, verify=verify) for name, url in URLS.items()}
    gw, idms, dcms, umms, sgms = (clients[name] for name in ("gateway", "idms", "dcms", "umms", "sgms"))
    for client in clients.values():
        wait_healthy(client)
    requests = generate(seed=2, days=18, start=TEST_START, misuse_rate=0, every_kind=True)
    # one request through the whole path before measuring
    headers = log_in(gw)
    for detector in DETECTORS:
        idms.post("/detector", json={"kind": detector}).raise_for_status()
        dcms.post("/reset"); idms.post("/reset")
        gw.post("/request", json={"user_id": "admin_01", "device_id": "lamp_01", "action": "read_status"},
                headers={**headers["admin_01"], "X-Sim-Time": "2026-05-31T12:00:00+00:00"})

    all_rows, stats, swaps, alone = [], defaultdict(lambda: defaultdict(list)), [], defaultdict(list)
    layers = defaultdict(list)
    for repetition in range(1, REPETITIONS + 1):
        shift = (repetition - 1) % len(DETECTORS)
        for detector in DETECTORS[shift:] + DETECTORS[:shift]:
            swap = idms.post("/detector", json={"kind": detector}).json()
            swaps.append({"to": detector, "seconds": swap["seconds"]})
            alone[detector] += idms_alone(idms, requests)
            rows, samples, sgms_reply = one_pass(gw, idms, dcms, umms, sgms, requests, detector)
            for row in rows:
                row["repetition"] = repetition
            all_rows += rows
            for service, values in samples.items():
                stats[detector][service] += values
            if WITH_SGMS:
                layers[detector].append({"received": sgms_reply["received"], "rejected": sgms_reply["rejected"],
                                         **score_layers(requests, rows, sgms_reply["alerts"])})

    summary = {"https": TLS, "machine": {"system": platform.platform(), "logical_cpus": os.cpu_count(),
                                         "python": platform.python_version()},
               "workload": {"requests": len(requests), "kinds": dict(Counter(r["kind"] for r in requests)),
                            "episodes": dict(Counter(e["kind"] for e in episodes(requests))),
                            "repetitions": REPETITIONS},
               "detectors": {}, "swaps": {"count": len(swaps),
                                          "max_seconds": round(max(s["seconds"] for s in swaps), 3)}}
    for detector in DETECTORS:
        rows = [r for r in all_rows if r["detector"] == detector]
        first = [r for r in rows if r["repetition"] == 1]
        times = [r["milliseconds"] for r in rows]
        same = all(
            [(r["outcome"]) for r in rows if r["repetition"] == k] == [r["outcome"] for r in first]
            for k in range(2, REPETITIONS + 1))
        by_kind = defaultdict(Counter)
        for r in first:
            by_kind[r["kind"]][r["outcome"]] += 1
        summary["detectors"][detector] = {
            "outcomes": dict(Counter(r["outcome"] for r in first)),
            "outcomes_by_kind": {k: dict(v) for k, v in by_kind.items()},
            "same_outcomes_in_every_repetition": same,
            "errors": sum(r["http_status"] >= 500 for r in rows),
            "latency_ms": {"median": round(statistics.median(times), 2), "p95": round(percentile(times, 0.95), 2),
                           "max": round(max(times), 2)},
            "idms_alone_ms": {"calls": len(alone[detector]), "median": round(statistics.median(alone[detector]), 2),
                              "p95": round(percentile(alone[detector], 0.95), 2)},
            "containers": {service: {"cpu_percent_mean": round(statistics.mean(v[0] for v in values), 2),
                                     "cpu_percent_max": round(max(v[0] for v in values), 2),
                                     "memory_mib_max": round(max(v[1] for v in values), 1)}
                           for service, values in sorted(stats[detector].items())},
            "layers": layers[detector][0] if WITH_SGMS else None,
            "same_sgms_alerts_in_every_repetition": all(
                p == layers[detector][0] for p in layers[detector][1:]) if WITH_SGMS else None,
        }
    base = summary["detectors"]["none"]["latency_ms"]["median"]
    for detector in DETECTORS:
        summary["detectors"][detector]["median_added_vs_none_ms"] = round(
            summary["detectors"][detector]["latency_ms"]["median"] - base, 2)
    summary["idms_failure"] = failure_test(gw, idms, dcms)
    summary["variant"] = VARIANT
    if WITH_SGMS:
        summary["sgms_response"] = response_test(gw, idms, dcms, umms, sgms)

    from experiments.feasibility.check_log import check
    from shared.signing import public_key
    if SIGNED:
        lines = (LOG_DIR / "traces.jsonl").read_text(encoding="utf-8").splitlines()
        problems = check(lines, public_key(KEYS / "trace_signing.pub"))
        summary["trace_log"] = {"lines": len(lines), "intact": not problems, "problems": problems[:5]}

    OUT.mkdir(parents=True, exist_ok=True)
    (OUT / "summary.json").write_text(json.dumps(summary, indent=1, default=str), encoding="utf-8")
    with (OUT / "requests.csv").open("w", newline="", encoding="utf-8") as file:
        writer = csv.DictWriter(file, fieldnames=list(all_rows[0]))
        writer.writeheader()
        writer.writerows(all_rows)
    print(json.dumps(summary, indent=1, default=str))


if __name__ == "__main__":
    main()
