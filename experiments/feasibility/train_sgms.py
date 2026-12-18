"""Train the minimal SGMS of the feasibility check.

    python -m experiments.feasibility.train_sgms

One Isolation Forest per account, on the windows of 60 normal days of the
synthetic home (scenario.py, seed 1, no misuse injected), without labels. The
traces are those the gateway would write: refused by the UMMS when the role does
not allow the device, executed otherwise. Default settings (100 trees), fixed
seed; the alarm threshold is set by contamination=0.01, so that 1% of the training
windows of each account would raise an alert. With each forest, the highest value
of each count seen for the account in training is kept: above it, the SGMS also
raises an alert. Nothing is tuned on the test days.
"""
import json
import pickle

from sklearn.ensemble import IsolationForest

from experiments.feasibility.scenario import DEVICES, FACTORY, PERMITTED, ROLES, TRAIN_START, generate, trace_of
from experiments.feasibility.train import OUT
from features.extract import state_after
from sgms.windows import COUNTS, FEATURES, AccountWindows, account_of

SEED, DAYS = 1, 60


def training_windows(requests: list[dict]) -> dict[str, list[list[float]]]:
    windows, states, rows = AccountWindows(), {k: dict(v) for k, v in FACTORY.items()}, {}
    for number, req in enumerate(requests):
        allowed = DEVICES[req["device_id"]] in PERMITTED[ROLES[req["user_id"]]]
        trace = trace_of(req, states[req["device_id"]], "success" if allowed else "denied")
        trace["trace_id"] = f"train_{number}"
        numbers, _ = windows.add(trace)
        rows.setdefault(account_of(trace), []).append(numbers)
        if allowed:
            states[req["device_id"]] = state_after(trace)
    return rows


def main() -> None:
    requests = generate(seed=SEED, days=DAYS, start=TRAIN_START, misuse_rate=0)
    assert all(r["label"] == 0 for r in requests)
    rows = training_windows(requests)
    models, limits, note = {}, {}, {"training": {"seed": SEED, "days": DAYS, "requests": len(requests)},
                        "features": FEATURES, "window_seconds": 600,
                        "model": "IsolationForest(n_estimators=100, contamination=0.01, random_state=0)",
                        "accounts": {}}
    for account, table in sorted(rows.items()):
        model = IsolationForest(n_estimators=100, contamination=0.01, random_state=0).fit(table)
        models[account] = model
        limits[account] = {name: max(row[FEATURES.index(name)] for row in table) for name in COUNTS}
        note["accounts"][account] = {"windows": len(table),
                                     "flagged_in_training": int((model.predict(table) == -1).sum()),
                                     "highest_counts": limits[account]}
    OUT.mkdir(parents=True, exist_ok=True)
    (OUT / "sgms.pkl").write_bytes(pickle.dumps({"features": FEATURES, "models": models, "limits": limits}))
    (OUT / "sgms_README.json").write_text(json.dumps(note, indent=1), encoding="utf-8")
    print(json.dumps(note, indent=1))


if __name__ == "__main__":
    main()
