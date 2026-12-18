import asyncio
import hashlib
import os
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx
import jwt
from fastapi import FastAPI, Header, HTTPException
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from shared.trace_schema import ExecutionTrace, TraceContext, TraceStatus, TraceTarget


UMMS_URL = os.getenv("UMMS_URL", "http://localhost:8003")
IDMS_URL = os.getenv("IDMS_URL", "http://localhost:8001")
# How long the gateway waits for the IDMS before refusing the request (fail
# closed). Unset: the client's default of 5 s, as in all earlier experiments.
IDMS_TIMEOUT = float(os.environ["IDMS_TIMEOUT"]) if os.getenv("IDMS_TIMEOUT") else None
DCMS_URL = os.getenv("DCMS_URL", "http://localhost:8002")
# "{pid}" in the path gives each worker process its own log, and its own chain.
TRACE_LOG = Path(os.getenv("TRACE_LOG", "data/traces.jsonl").replace("{pid}", str(os.getpid())))
# Dataset generation only: lets the simulator stamp traces with simulated time.
SIMULATION_MODE = os.getenv("SIMULATION_MODE") == "1"

# Each is off unless set, so that the stacks that made the
# stored dataset and the earlier measurements behave as before.
# Several copies of the IDMS: each home always goes to the same copy.
IDMS_URLS = [url for url in os.getenv("IDMS_URLS", "").split(",") if url] or [IDMS_URL]
# The SGMS receives every finished trace after the answer has been sent.
SGMS_URL = os.getenv("SGMS_URL")
# Traces waiting to reach the SGMS, per worker; beyond this, a trace is not sent
# and is counted, so that a slow SGMS cannot fill the gateway's memory.
SGMS_BACKLOG = int(os.getenv("SGMS_BACKLOG", "1000"))
# One sender per worker keeps the traces of a worker in order, as Kafka keeps the
# messages of one partition in order; the SGMS's windows rely on it.
SGMS_SENDERS = 1
# The gateway's private key: traces are signed, and the log is chained and sealed.
SIGNING_KEY_FILE = os.getenv("TRACE_SIGNING_KEY")
# The UMMS's public key: requests must then carry a token from /login, and the
# user and home are taken from it, no longer from the request.
TOKEN_KEY_FILE = os.getenv("TOKEN_VERIFY_KEY")
TOKEN_KEY = Path(TOKEN_KEY_FILE).read_bytes() if TOKEN_KEY_FILE else None


class DeviceRequest(BaseModel):
    user_id: str | None = None
    device_id: str
    action: str
    payload: dict[str, Any] | None = None
    origin: str | None = None
    home_id: str | None = None


class Login(BaseModel):
    user_id: str
    password: str


class TraceLog:
    """Appends finished traces. With a signing key, each line holds the hash of the
    line before it and the gateway's seal over both, so that changing, removing or
    reordering a stored trace breaks the chain, and rebuilding it needs the key."""

    def __init__(self, path: Path, key_file: str | None) -> None:
        self.path = path
        self.key = None
        self.last = None
        if key_file:
            from shared.signing import GENESIS, line_hash, private_key
            self.key = private_key(key_file)
            self.last = GENESIS
            if path.exists():
                lines = path.read_text(encoding="utf-8").splitlines()
                if lines:
                    self.last = line_hash(lines[-1])

    def sign(self, trace: ExecutionTrace) -> None:
        if self.key is None:
            trace.trace_hash = trace.compute_hash()
        else:
            from shared.signing import sign_trace
            sign_trace(trace, self.key)

    def append(self, trace: ExecutionTrace) -> None:
        if self.key is not None:
            from shared.signing import seal_trace
            seal_trace(trace, self.last, self.key)
        line = trace.to_json()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.path.open("a", encoding="utf-8") as f:
            f.write(line + "\n")
        if self.key is not None:
            from shared.signing import line_hash
            self.last = line_hash(line)


def idms_for(home: str | None) -> str:
    if home is None or len(IDMS_URLS) == 1:
        return IDMS_URLS[0]
    return IDMS_URLS[int(hashlib.sha256(home.encode()).hexdigest(), 16) % len(IDMS_URLS)]


@asynccontextmanager
async def lifespan(app: FastAPI):
    app.state.client = httpx.AsyncClient(timeout=5.0)
    # Connections of their own, so that traces for the SGMS never take those of
    # the request path, and a queue of their own, emptied by a few senders.
    app.state.sgms_client = httpx.AsyncClient(timeout=30.0)
    app.state.sgms_queue = asyncio.Queue(maxsize=SGMS_BACKLOG)
    senders = [asyncio.create_task(sgms_sender(app.state.sgms_queue))
               for _ in range(SGMS_SENDERS)] if SGMS_URL else []
    app.state.log = TraceLog(TRACE_LOG, SIGNING_KEY_FILE)
    yield
    for sender in senders:
        sender.cancel()
    await app.state.client.aclose()
    await app.state.sgms_client.aclose()


app = FastAPI(title="MS Gateway", lifespan=lifespan)


def trace_log() -> TraceLog:
    # tests point TRACE_LOG elsewhere after start-up
    if getattr(app.state, "log", None) is None or app.state.log.path != TRACE_LOG:
        app.state.log = TraceLog(TRACE_LOG, SIGNING_KEY_FILE)
    return app.state.log


def log_trace(trace: ExecutionTrace) -> None:
    trace_log().append(trace)


async def sgms_sender(queue: asyncio.Queue) -> None:
    """In the architecture the traces go through the EGMS and Kafka; in the
    prototype they are sent directly, one at a time by each sender."""
    while True:
        record = await queue.get()
        try:
            await app.state.sgms_client.post(f"{SGMS_URL}/traces", json=record)
        except httpx.HTTPError:
            pass  # the SGMS is not on the request path: its failure stops nothing


NOT_SENT = {"traces": 0}


def send_to_sgms(trace: ExecutionTrace) -> None:
    """Queued, not awaited: the answer, and the next request on the same
    connection, never wait for the SGMS. A full queue drops the trace."""
    try:
        app.state.sgms_queue.put_nowait(trace.model_dump(mode="json"))
    except asyncio.QueueFull:
        NOT_SENT["traces"] += 1


def finish(
    trace: ExecutionTrace,
    status: TraceStatus,
    http_status: int,
    reason: str,
    device: dict[str, Any] | None = None,
) -> JSONResponse:
    trace.status = status
    log_trace(trace)
    if SGMS_URL:
        send_to_sgms(trace)
    return JSONResponse(
        status_code=http_status,
        content={
            "trace_id": trace.trace_id,
            "status": trace.status,
            "decision": trace.decision,
            "reason": reason,
            "device": device,
        },
    )


@app.get("/health")
def health():
    return {"status": "ok", "simulation_mode": SIMULATION_MODE}


@app.post("/login")
async def login(req: Login):
    response = await app.state.client.post(f"{UMMS_URL}/login", json=req.model_dump())
    return JSONResponse(status_code=response.status_code, content=response.json())


def caller(req: DeviceRequest, authorization: str | None) -> tuple[str, str | None]:
    """The account and home of the request: from the token when tokens are
    required, otherwise as written in the request."""
    if TOKEN_KEY is None:
        if req.user_id is None:
            raise HTTPException(status_code=422, detail="user_id is required")
        return req.user_id, req.home_id
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="a token is required")
    try:
        claims = jwt.decode(authorization.removeprefix("Bearer "), TOKEN_KEY, algorithms=["EdDSA"])
    except jwt.PyJWTError:
        raise HTTPException(status_code=401, detail="invalid or expired token")
    if req.user_id is not None and req.user_id != claims["sub"]:
        raise HTTPException(status_code=403, detail="user_id does not match the token")
    return claims["sub"], claims.get("home")


@app.post("/request")
async def handle_request(req: DeviceRequest, x_sim_time: datetime | None = Header(default=None),
                         authorization: str | None = Header(default=None)):
    client: httpx.AsyncClient = app.state.client
    simulated = SIMULATION_MODE and x_sim_time is not None
    user_id, home = caller(req, authorization)
    where = {"params": {"home": home}} if home else {}

    try:
        found = await client.get(f"{DCMS_URL}/devices/{req.device_id}", **where)
        if found.status_code == 404:
            raise HTTPException(status_code=404, detail=f"unknown device '{req.device_id}'")
        found.raise_for_status()
        device = found.json()
        device_type = device["device_type"]

        auth = await client.post(
            f"{UMMS_URL}/authorize",
            json={"user_id": user_id, "device_type": device_type, "action": req.action},
        )
        auth.raise_for_status()
        auth = auth.json()

        trace = ExecutionTrace(
            trace_id=f"tr_{uuid.uuid4().hex}",
            timestamp=x_sim_time if simulated else datetime.now(timezone.utc),
            context=TraceContext(
                user_id=user_id,
                user_role=auth["user_role"],
                origin=req.origin,
                home_id=home,
            ),
            target=TraceTarget(
                service="DCMS",
                device_id=req.device_id,
                device_type=device_type,
            ),
            action=req.action,
            payload=req.payload,
            device_state=device.get("state"),
            status="pending",
        )
        trace_log().sign(trace)

        if not auth["allowed"]:
            return finish(trace, "denied", 403, auth["reason"])

        verdict = await client.post(f"{idms_for(home)}/analyze", json=trace.model_dump(mode="json"),
                                    **({"timeout": IDMS_TIMEOUT} if IDMS_TIMEOUT else {}))
        verdict.raise_for_status()
        verdict = verdict.json()
        trace.decision = verdict["decision"]

        if trace.decision != "ALLOW":
            return finish(trace, "blocked", 403, verdict["reason"])

        result = await client.post(
            f"{DCMS_URL}/devices/{req.device_id}/actions",
            json={"action": req.action, "payload": req.payload},
            **where,
        )
        if result.is_error:
            return finish(trace, "failed", result.status_code, result.json()["detail"])

        return finish(trace, "success", 200, verdict["reason"], device=result.json())
    except httpx.HTTPError as exc:
        raise HTTPException(status_code=503, detail=f"downstream service unavailable: {exc}")
