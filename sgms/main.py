"""Security Guard Microservice, minimal version.

Receives every finished trace from the gateway, after the user has had the answer,
checks the gateway's signature, adds the trace to its account's window and scores
the window with that account's Isolation Forest. A window the model finds unusual
raises an alert, and so does a window whose counts are above the highest the
account showed in training. When allowed to respond, the SGMS then asks the UMMS to suspend
the account; otherwise it only records the alert.
"""
import os
import pickle
import threading
from pathlib import Path

import httpx
from fastapi import FastAPI, HTTPException
from pydantic import BaseModel

from sgms.windows import COUNTS, FEATURES, AccountWindows, account_of
from shared.trace_schema import ExecutionTrace

MODELS = Path(os.getenv("SGMS_MODELS", "experiments/feasibility/models/sgms.pkl"))
VERIFY_KEY = os.getenv("TRACE_VERIFY_KEY")
UMMS_URL = os.getenv("UMMS_URL", "http://localhost:8003")
SIMULATION_MODE = os.getenv("SIMULATION_MODE") == "1"


class Switch(BaseModel):
    on: bool


class State:
    def __init__(self) -> None:
        saved = pickle.loads(MODELS.read_bytes()) if MODELS.exists() else {}
        self.models = saved.get("models", {})
        self.limits = saved.get("limits", {})
        self.verify_key = None
        if VERIFY_KEY:
            from shared.signing import public_key
            self.verify_key = public_key(VERIFY_KEY)
        self.respond = os.getenv("SGMS_RESPOND") == "1"
        self.lock = threading.Lock()
        self.clear()

    def clear(self) -> None:
        self.windows = AccountWindows()
        self.alerts: list[dict] = []
        self.suspended: set[str] = set()
        self.received = self.rejected = 0


state = State()
app = FastAPI(title="SGMS")


@app.get("/health")
def health():
    return {"status": "ok", "accounts_modelled": sorted(state.models), "respond": state.respond}


@app.post("/traces")
def receive(trace: ExecutionTrace):
    if state.verify_key is not None:
        from shared.signing import signature_valid
        if not signature_valid(trace, state.verify_key):
            with state.lock:
                state.received += 1
                state.rejected += 1
            return {"accepted": False, "reason": "trace signature invalid"}
    record = trace.model_dump(mode="json")
    with state.lock:
        state.received += 1
        numbers, window = state.windows.add(record)
        account = account_of(record)
        model = state.models.get(account)
        if model is None:
            return {"accepted": True, "alert": False, "reason": "no model for this account"}
        score = float(model.decision_function([numbers])[0])
        limits = state.limits.get(account, {})
        above = [name for name in COUNTS if name in limits and numbers[FEATURES.index(name)] > limits[name]]
        if score >= 0 and not above:
            return {"accepted": True, "alert": False}
        user = trace.context.user_id
        alert = {"trace_id": trace.trace_id, "user_id": user, "home_id": trace.context.home_id,
                 "timestamp": record["timestamp"], "score": round(score, 4), "forest": score < 0,
                 "above_training": above, "window": window, "numbers": [round(n, 4) for n in numbers]}
        state.alerts.append(alert)
        act = state.respond and user not in state.suspended
        if act:
            state.suspended.add(user)
    if act:
        httpx.post(f"{UMMS_URL}/suspend", json={"user_id": user, "reason": "SGMS alert"}, timeout=5)
    return {"accepted": True, "alert": True, "suspended": act}


@app.get("/alerts")
def alerts():
    return {"received": state.received, "rejected": state.rejected, "alerts": state.alerts}


@app.get("/stats")
def stats():
    return {"received": state.received, "rejected": state.rejected, "alerts": len(state.alerts)}


@app.post("/respond")
def respond(choice: Switch):
    if not SIMULATION_MODE:
        raise HTTPException(status_code=403, detail="only in simulation mode")
    state.respond = choice.on
    return {"respond": state.respond}


@app.post("/reset")
def reset():
    if not SIMULATION_MODE:
        raise HTTPException(status_code=403, detail="reset is only available in simulation mode")
    with state.lock:
        state.clear()
    return {"status": "cleared"}
