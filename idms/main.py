import os
import threading
import time
from pathlib import Path

from fastapi import FastAPI, HTTPException
from pydantic import BaseModel

from features.extract import HomeHistory
from idms.detectors import Detector, load
from shared.trace_schema import ExecutionTrace


MODELS = Path(os.getenv("IDMS_MODELS", "models"))
SIMULATION_MODE = os.getenv("SIMULATION_MODE") == "1"
# The gateway's public key. When given, a trace without a
# valid signature of the gateway is rejected; otherwise the hash is checked, as before.
VERIFY_KEY = os.getenv("TRACE_VERIFY_KEY")


class Verdict(BaseModel):
    trace_id: str
    decision: str
    reason: str
    detector: str = "none"
    flagged: bool = False


class DetectorChoice(BaseModel):
    kind: str


class State:
    """The IDMS keeps the history of requests of each home it serves. A trace
    without a home belongs to the one default home, as in all earlier experiments."""

    def __init__(self) -> None:
        self.detector: Detector = load(os.getenv("IDMS_DETECTOR", "none"), MODELS)
        # Enforcing: a flagged request is rejected. Otherwise the IDMS only
        # observes: it says what it would have done and lets the request pass.
        self.enforce = os.getenv("IDMS_ENFORCE", "1") == "1"
        self.history = HomeHistory()  # the default home
        self.homes: dict[str, HomeHistory] = {}
        self.lock = threading.Lock()
        self.verify_key = None
        if VERIFY_KEY:
            from shared.signing import public_key
            self.verify_key = public_key(VERIFY_KEY)

    def history_of(self, home: str | None) -> HomeHistory:
        if home is None:
            return self.history
        if home not in self.homes:
            self.homes[home] = HomeHistory()
        return self.homes[home]


state = State()
app = FastAPI(title="IDMS")


@app.get("/health")
def health():
    return {"status": "ok", "detector": state.detector.name}


@app.post("/analyze")
def analyze(trace: ExecutionTrace) -> Verdict:
    if state.verify_key is not None:
        from shared.signing import signature_valid
        if not signature_valid(trace, state.verify_key):
            return Verdict(trace_id=trace.trace_id, decision="REJECT", reason="trace signature invalid")
    if trace.trace_hash != trace.compute_hash():
        return Verdict(trace_id=trace.trace_id, decision="REJECT", reason="trace hash mismatch")

    with state.lock:
        detector = state.detector
        if not detector.needs_features:
            flagged, reason = detector.decide({})
        else:
            record = trace.model_dump(mode="json")
            # The same feature code as for the stored dataset, on a request
            # whose outcome is not known yet.
            history = state.history_of(trace.context.home_id)
            row = {"timestamp": record["timestamp"], **history.features(record)}
            flagged, reason = detector.decide(row)
            # A rejected request does not reach the device; the history must
            # remember it as such.
            rejected = flagged and state.enforce
            history.update({**record, "status": "blocked" if rejected else "success"})
        rejected = flagged and state.enforce
    return Verdict(
        trace_id=trace.trace_id,
        decision="REJECT" if rejected else "ALLOW",
        reason=reason,
        detector=detector.name,
        flagged=flagged,
    )


@app.get("/detector")
def current_detector():
    return {"detector": state.detector.name}


@app.post("/detector")
def replace_detector(choice: DetectorChoice):
    """Exchange the detector while the service keeps running. The new one is
    loaded first; requests are answered by the old one until it is in place."""
    started = time.perf_counter()
    try:
        fresh = load(choice.kind, MODELS)
    except (ValueError, FileNotFoundError, ImportError) as error:
        # ImportError: the tree detector needs scikit-learn, which a slim
        # deployment may not have. The detector in place keeps answering.
        raise HTTPException(status_code=400, detail=str(error))
    with state.lock:
        previous, state.detector = state.detector.name, fresh
    return {"previous": previous, "detector": fresh.name, "seconds": time.perf_counter() - started}


@app.post("/reset")
def reset():
    if not SIMULATION_MODE:
        raise HTTPException(status_code=403, detail="reset is only available in simulation mode")
    with state.lock:
        state.history = HomeHistory()
        state.homes = {}
    return {"status": "history cleared"}
