"""Load-capacity and replication test.

    python -m experiments.feasibility.load

Needs Docker, the keys of make_certs.py and the models of train.py and
train_sgms.py; it starts and stops docker-compose.load.yml itself. Four
configurations, each on a fresh stack: 1, 2 and 3 copies of the IDMS with the SVM,
and 1 copy with no detector as a reference for the rest of the path.

30 synthetic homes (scenario.py, seeds 101 to 130, each its own schedule) each have
their three accounts, which log in before the first rate. Requests are sent open
loop: at a fixed average rate, at random (exponential) intervals, whether or not
earlier ones have been answered, each home's requests in their order. The sending
is shared by 4 client processes, each with a quarter of the homes and of the rate
(together still random arrivals at the full rate), so that one client process
does not become the limit; each keeps at most 64 connections, as a front proxy
would, so that a growing queue does not turn into a storm of new TLS connections. Rates of 25 to 400 requests per second, 5 seconds of
warm-up then 30 measured seconds each; a configuration stops after the first rate
at which fewer than 80% of the requests are answered or p99 exceeds 5 seconds.
Latency is counted from the time a request was due to be sent, so that a late
client does not hide queueing. Recorded per rate: requests answered per second,
median, p95 and p99, refusals because a service did not answer (503, fail-closed),
other errors, how late the clients sent, their CPU, CPU and memory of every
container, and how many of the traces the SGMS received.

The limit of a configuration is the highest rate at which at least 95% of the
offered rate is answered, p99 stays under 1 second and errors (503 included) stay
under 1%.

Writes results/load/summary.json and results/load/requests.csv.
"""
import asyncio
import csv
import json
import multiprocessing
import os
import platform
import random
import ssl
import statistics
import subprocess
import time
from collections import Counter
from pathlib import Path

import httpx

from experiments.feasibility.run import Sampler, percentile
from experiments.feasibility.scenario import TEST_START, generate

URL = "https://127.0.0.1:8500"
SGMS = "https://127.0.0.1:8504"
COMPOSE = ["docker", "compose", "-f", "docker-compose.load.yml"]
KEYS = Path(__file__).parent / "tls"
OUT = Path(os.getenv("LOAD_OUT", "results/load"))
HOMES = [f"h{seed}" for seed in range(101, 131)]
DAYS = 150
RATES = [25, 50, 100, 150, 200, 300, 400]
WARM_UP, MEASURED = 5.0, 30.0
DRAIN = 15.0  # seconds allowed for the last answers of a rate
CLIENTS = 4
CONNECTIONS = 64  # per client process
CONFIGURATIONS = [("svm", 1), ("svm", 2), ("svm", 3), ("none", 1)]
# LOAD_CONFIGS="none:1,none:1" runs only these (repeats of one configuration)
if os.getenv("LOAD_CONFIGS"):
    CONFIGURATIONS = [(d, int(c)) for d, c in (x.split(":") for x in os.environ["LOAD_CONFIGS"].split(","))]


class LoadSampler(Sampler):
    def run(self):
        while not self.stop.is_set():
            out = subprocess.run(["docker", "stats", "--no-stream", "--format", "{{json .}}"],
                                 capture_output=True, text=True).stdout
            for line in out.splitlines():
                row = json.loads(line)
                if not row["Name"].startswith("msids-load-"):
                    continue
                service = row["Name"].removeprefix("msids-load-").rsplit("-", 1)[0]
                used = row["MemUsage"].split("/")[0].strip()
                value, unit = float(used[:-3]), used[-3:]
                self.samples[service].append(
                    (float(row["CPUPerc"].rstrip("%")), value * {"KiB": 1 / 1024, "MiB": 1, "GiB": 1024}[unit]))


def workload(homes: list[str]):
    """The given homes in turn, each home's requests in their order."""
    requests = {home: generate(seed=int(home[1:]), days=DAYS, start=TEST_START, misuse_rate=0, every_kind=True)
                for home in homes}
    position = {home: 0 for home in homes}
    while any(position[h] < len(requests[h]) for h in homes):
        for home in homes:
            if position[home] < len(requests[home]):
                yield home, requests[home][position[home]]
                position[home] += 1


def start(detector: str, copies: int) -> None:
    services = ["gateway", "umms", "dcms", "sgms"] + ["idms", "idms2", "idms3"][:copies]
    urls = ",".join(f"https://{name}:8001" for name in ["idms", "idms2", "idms3"][:copies])
    env = {**os.environ, "LOAD_DETECTOR": detector, "IDMS_URLS": urls}
    subprocess.run([*COMPOSE, "down", "--remove-orphans"], check=True, capture_output=True)
    subprocess.run([*COMPOSE, "up", "-d", "--build", *services], check=True, capture_output=True, env=env)


def tls() -> ssl.SSLContext:
    return ssl.create_default_context(cafile=KEYS / "ca.pem")


def wait_up(url: str, seconds: float = 120) -> None:
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        try:
            if httpx.get(f"{url}/health", verify=tls()).status_code == 200:
                return
        except httpx.HTTPError:
            pass
        time.sleep(0.5)
    raise SystemExit(f"{url} did not start")


# -- one client process ------------------------------------------------------------

async def log_in(client: httpx.AsyncClient, homes: list[str]) -> dict[str, dict]:
    passwords = json.loads((KEYS / "accounts.json").read_text(encoding="utf-8"))
    headers = {}
    for home in homes:
        for account, password in passwords.items():
            user = f"{home}/{account}"
            reply = await client.post("/login", json={"user_id": user, "password": password})
            reply.raise_for_status()
            headers[user] = {"Authorization": "Bearer " + reply.json()["token"]}
    return headers


async def one_rate(client, headers, stream, rate: float, seed: int, begin_wall: float) -> dict:
    rng = random.Random(seed)
    # requests beyond the connections wait here, not in the connection pool
    slots = asyncio.Semaphore(CONNECTIONS)
    rows, tasks = [], []
    await asyncio.sleep(max(0.0, begin_wall - time.time()))
    begin = due = time.perf_counter()

    async def send(due_at: float, home: str, req: dict, measured: bool):
        sent = time.perf_counter()
        body = {k: req[k] for k in ("device_id", "action", "payload", "origin")}
        try:
            async with slots:
                response = await client.post("/request", json=body, headers={
                    **headers[f'{home}/{req["user_id"]}'], "X-Sim-Time": req["time"].isoformat()})
            status = response.status_code
        except httpx.HTTPError as error:
            status = type(error).__name__
        except asyncio.CancelledError:
            status = "no answer"  # still waiting when the rate's drain time ran out
        if measured:
            rows.append({"due_s": round(due_at - begin, 4), "late_ms": round((sent - due_at) * 1000, 2),
                         "milliseconds": round((time.perf_counter() - due_at) * 1000, 2), "status": status})

    cpu_before, wall_before = time.process_time(), time.perf_counter()
    while True:
        due += rng.expovariate(rate)
        if due - begin >= WARM_UP + MEASURED:
            break
        delay = due - time.perf_counter()
        if delay > 0:
            await asyncio.sleep(delay)
        home, req = next(stream)
        tasks.append(asyncio.create_task(send(due, home, req, due - begin >= WARM_UP)))
    await asyncio.wait(tasks, timeout=DRAIN)
    for task in tasks:
        task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)
    cpu = (time.process_time() - cpu_before) / (time.perf_counter() - wall_before) * 100
    return {"rows": rows, "cpu_percent": round(cpu, 1)}


def client_process(index: int, connection) -> None:
    homes = HOMES[index::CLIENTS]

    async def serve():
        # 64 connections per process, as a front proxy would keep: further requests
        # wait for one, and the wait counts in their latency.
        limits = httpx.Limits(max_connections=CONNECTIONS, max_keepalive_connections=CONNECTIONS)
        timeout = httpx.Timeout(10, pool=None)
        async with httpx.AsyncClient(base_url=URL, verify=tls(), timeout=timeout, limits=limits) as client:
            headers = await log_in(client, homes)
            stream = workload(homes)
            connection.send("ready")
            while True:
                command = connection.recv()
                if command is None:
                    return
                rate, seed, begin_wall = command
                connection.send(await one_rate(client, headers, stream, rate, seed, begin_wall))

    asyncio.run(serve())


# -- the test -------------------------------------------------------------------------

def describe(rows: list[dict], rate: float, client_cpu: list[float], samples, sgms_received: int) -> dict:
    answered = [r for r in rows if isinstance(r["status"], int) and r["status"] < 500]
    errors = len(rows) - len(answered)
    times = [r["milliseconds"] for r in answered]
    summary = {
        "offered_per_s": rate,
        "sent": len(rows),
        "answered_per_s": round(len(answered) / MEASURED, 1),
        "answered_share_of_offered": round(len(answered) / (rate * MEASURED), 3),
        "statuses": dict(Counter(str(r["status"]) for r in rows)),
        "refused_503": sum(r["status"] == 503 for r in rows),
        "errors_share": round(errors / max(1, len(rows)), 4),
        "latency_ms": {"median": round(statistics.median(times), 1), "p95": round(percentile(times, 0.95), 1),
                       "p99": round(percentile(times, 0.99), 1)} if times else None,
        "client_late_ms_p99": round(percentile([r["late_ms"] for r in rows], 0.99), 1) if rows else None,
        "client_cpu_percent_of_one_core": client_cpu,
        "sgms_received_during_rate": sgms_received,
        "containers": {s: {"cpu_percent_mean": round(statistics.mean(v[0] for v in values), 1),
                           "cpu_percent_max": round(max(v[0] for v in values), 1),
                           "memory_mib_max": round(max(v[1] for v in values), 1)}
                       for s, values in sorted(samples.items())},
    }
    summary["within_limit"] = bool(times) and (summary["answered_share_of_offered"] >= 0.95
                                               and summary["latency_ms"]["p99"] < 1000
                                               and summary["errors_share"] < 0.01)
    summary["fallen_behind"] = not times or summary["answered_share_of_offered"] < 0.80 \
        or summary["latency_ms"]["p99"] > 5000
    return summary


def sgms_received() -> int:
    return httpx.get(f"{SGMS}/stats", verify=tls(), timeout=10).json()["received"]


def configuration(detector: str, copies: int, all_rows: list, before_rate=None) -> dict:
    start(detector, copies)
    wait_up(URL)
    wait_up(SGMS)
    pipes, processes = [], []
    for index in range(CLIENTS):
        ours, theirs = multiprocessing.Pipe()
        process = multiprocessing.Process(target=client_process, args=(index, theirs), daemon=True)
        process.start()
        pipes.append(ours)
        processes.append(process)
    for pipe in pipes:
        assert pipe.recv() == "ready"
    levels = []
    for number, rate in enumerate(RATES):
        check = before_rate() if before_rate else None  # speed check of the laptop
        before = sgms_received()
        sampler = LoadSampler()
        sampler.start()
        begin_wall = time.time() + 1.0
        for index, pipe in enumerate(pipes):
            pipe.send((rate / CLIENTS, 1000 * number + index, begin_wall))
        replies = [pipe.recv() for pipe in pipes]
        sampler.stop.set()
        sampler.join()
        rows = [row for reply in replies for row in reply["rows"]]
        for row in rows:
            row.update(detector=detector, copies=copies, rate=rate)
        all_rows += rows
        level = describe(rows, rate, [reply["cpu_percent"] for reply in replies], sampler.samples,
                         sgms_received() - before)
        if check is not None:
            level["speed_check"] = check
        levels.append(level)
        print(detector, copies, rate, level["answered_per_s"], level["latency_ms"], level["statuses"],
              "sgms", level["sgms_received_during_rate"], flush=True)
        if level["fallen_behind"]:
            break
        time.sleep(3)  # let queues drain between rates
    for pipe in pipes:
        pipe.send(None)
    for process in processes:
        process.join(timeout=30)
    within = [level["offered_per_s"] for level in levels if level["within_limit"]]
    return {"detector": detector, "idms_copies": copies, "levels": levels,
            "limit_per_s": max(within) if within else None}


def main() -> None:
    all_rows, results = [], []
    for detector, copies in CONFIGURATIONS:
        results.append(configuration(detector, copies, all_rows))
    subprocess.run([*COMPOSE, "down", "--remove-orphans"], check=True, capture_output=True)
    summary = {"machine": {"system": platform.platform(), "logical_cpus": os.cpu_count(),
                           "python": platform.python_version()},
               "homes": len(HOMES), "days_per_home": DAYS, "rates": RATES, "client_processes": CLIENTS,
               "seconds": {"warm_up": WARM_UP, "measured": MEASURED, "drain": DRAIN}, "gateway_workers": 4,
               "configurations": results}
    OUT.mkdir(parents=True, exist_ok=True)
    (OUT / "summary.json").write_text(json.dumps(summary, indent=1), encoding="utf-8")
    with (OUT / "requests.csv").open("w", newline="", encoding="utf-8") as file:
        writer = csv.DictWriter(file, fieldnames=["detector", "copies", "rate", "due_s", "late_ms", "milliseconds",
                                                  "status"])
        writer.writeheader()
        writer.writerows(all_rows)
    print(json.dumps([{k: r[k] for k in ("detector", "idms_copies", "limit_per_s")} for r in results], indent=1))


if __name__ == "__main__":
    main()
