"""Variant test: did the detectors learn the rules of the script?

    python -m experiments.feasibility.variant_test

The tree, the SVM and the SGMS of the feasibility check, unchanged, decide on
requests made differently from training (variants.py). Run offline with the code
of the services: the IDMS decision and history update of idms/main.py and the
SGMS windows and models of sgms/main.py. The same replay of the original test
days must give the outcomes of the live run (results/feasibility_d10/https_full),
which checks the replay. Writes results/feasibility_variants/summary.json.
"""
import json
import pickle
from collections import Counter, defaultdict
from datetime import timedelta
from pathlib import Path

from experiments.feasibility.scenario import DEVICES, FACTORY, PERMITTED, ROLES, TEST_START, generate, trace_of
from experiments.feasibility.train import OUT as MODELS
from experiments.feasibility.variants import VARIANTS, generate_variants
from features.extract import HomeHistory, state_after
from idms.detectors import load
from sgms.windows import COUNTS, FEATURES, AccountWindows, account_of

OUT = Path("results/feasibility_variants")
DETECTORS = ["none", "rules", "tree", "svm"]
AFTER_EPISODE = 600


def replay(requests: list[dict], kind: str) -> tuple[list[str], list[dict]]:
    """The outcome of every request, and the SGMS alerts, as the services decide."""
    detector = load(kind, MODELS)
    sgms = pickle.loads((MODELS / "sgms.pkl").read_bytes())
    history, windows = HomeHistory(), AccountWindows()
    states = {k: dict(v) for k, v in FACTORY.items()}
    outcomes, alerts = [], []
    for number, req in enumerate(requests):
        device = req["device_id"]
        trace = trace_of(req, states[device], "pending")
        trace["trace_id"] = f"v{number}"
        if DEVICES[device] not in PERMITTED[ROLES[req["user_id"]]]:
            status = "denied"
        else:
            if detector.needs_features:
                flagged, _ = detector.decide({"timestamp": trace["timestamp"], **history.features(trace)})
                history.update({**trace, "status": "blocked" if flagged else "success"})
            else:
                flagged, _ = detector.decide({})
            status = "blocked" if flagged else "success"
            if status == "success":
                states[device] = state_after(trace)
        outcomes.append(status)
        finished = {**trace, "status": status}
        numbers, window = windows.add(finished)
        account = account_of(finished)
        forest = sgms["models"][account].decision_function([numbers])[0] < 0
        above = [n for n in COUNTS if numbers[FEATURES.index(n)] > sgms["limits"][account][n]]
        if forest or above:
            alerts.append({"number": number, "time": req["time"], "window": {int(t[1:]) for t in window},
                           "forest": bool(forest), "above": above})
    return outcomes, alerts


def episodes(requests: list[dict], kinds) -> list[dict]:
    grouped = defaultdict(list)
    for number, req in enumerate(requests):
        if req["kind"] in kinds:
            grouped[(req["kind"], req["time"].date())].append(number)
    return [{"kind": kind, "numbers": numbers} for (kind, _), numbers in grouped.items()]


def score(requests, outcomes, alerts, kinds) -> dict:
    out = {}
    for kind in kinds:
        eps = [e for e in episodes(requests, [kind])]
        tally = {"episodes": len(eps), "requests": sum(len(e["numbers"]) for e in eps),
                 "requests_blocked": sum(outcomes[n] == "blocked" for e in eps for n in e["numbers"]),
                 "idms": 0, "sgms": 0, "either": 0}
        for e in eps:
            last = requests[e["numbers"][-1]]["time"] + timedelta(seconds=AFTER_EPISODE)
            by_idms = any(outcomes[n] == "blocked" for n in e["numbers"])
            by_sgms = any(a["window"] & set(e["numbers"]) and a["time"] <= last for a in alerts)
            tally["idms"] += by_idms
            tally["sgms"] += by_sgms
            tally["either"] += by_idms or by_sgms
        out[kind] = tally
    legit = [n for n, r in enumerate(requests) if r["label"] == 0]
    late = [n for n, r in enumerate(requests) if r["kind"] == "late_return" and r["action"] == "unlock"]
    out["legitimate"] = {
        "requests": len(legit),
        "blocked_by_idms": sum(outcomes[n] == "blocked" for n in legit),
        "late_return_unlocks": len(late),
        "late_return_unlocks_blocked": sum(outcomes[n] == "blocked" for n in late),
        "sgms_alerts_on_late_returns": sum(any(n in a["window"] for n in late) and requests[a["number"]]["kind"] ==
                                           "late_return" for a in alerts),
        "sgms_false_alarms": sum(all(requests[n]["label"] == 0 for n in a["window"]) for a in alerts),
    }
    return out


def main() -> None:
    original = generate(seed=2, days=18, start=TEST_START, misuse_rate=0, every_kind=True)
    live = json.load(open("results/feasibility_d10/https_full/summary.json"))
    variants = generate_variants()
    summary = {"variants": {"requests": len(variants), "kinds": dict(Counter(r["kind"] for r in variants))},
               "original": {}, "variant": {}}
    for kind in DETECTORS:
        outcomes, alerts = replay(original, kind)
        by_kind = defaultdict(Counter)
        for req, outcome in zip(original, outcomes):
            by_kind[req["kind"]][outcome] += 1
        assert {k: dict(v) for k, v in by_kind.items()} == live["detectors"][kind]["outcomes_by_kind"], kind
        assert len(alerts) == live["detectors"][kind]["layers"]["alerts"], kind
        summary["original"][kind] = score(original, outcomes, alerts,
                                          ("night_unlock", "extreme_setpoint", "oscillation", "visitor_probe"))
        outcomes, alerts = replay(variants, kind)
        summary["variant"][kind] = score(variants, outcomes, alerts, VARIANTS)
    OUT.mkdir(parents=True, exist_ok=True)
    (OUT / "summary.json").write_text(json.dumps(summary, indent=1), encoding="utf-8")
    print(json.dumps(summary, indent=1))


if __name__ == "__main__":
    main()
