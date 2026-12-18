import hashlib
import json
from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel


TraceStatus = Literal["pending", "success", "denied", "blocked", "failed"]

HASHED_FIELDS = {
    "trace_id",
    "timestamp",
    "context",
    "target",
    "action",
    "payload",
    "device_state",
}


# Added for the architecture paper. Each is left out of
# the hash and of the stored trace while it is not set, so traces without them,
# and the stored dataset, keep their form and their hash.
OPTIONAL = {"signature", "prev_hash", "seal"}


class TraceContext(BaseModel):
    user_id: str
    user_role: str
    origin: str | None = None
    # set only when the platform serves several homes
    home_id: str | None = None


class TraceTarget(BaseModel):
    service: str
    device_id: str
    device_type: str


class ExecutionTrace(BaseModel):
    trace_id: str
    timestamp: datetime
    source: str = "gateway"

    context: TraceContext
    target: TraceTarget

    action: str
    payload: dict[str, Any] | None = None
    device_state: dict[str, Any] | None = None
    status: TraceStatus

    decision: str | None = None
    trace_hash: str | None = None
    # Ed25519 signature by the gateway of the hash above: only the gateway can
    # make it, so a trace altered elsewhere is rejected even with a new hash.
    signature: str | None = None
    # The trace log: the hash of the previous line, and the gateway's signature
    # of this finished trace with that link (see seal_body).
    prev_hash: str | None = None
    seal: str | None = None

    def compute_hash(self) -> str:
        include: dict = {field: True for field in HASHED_FIELDS}
        if self.context.home_id is None:
            include["context"] = {"user_id": True, "user_role": True, "origin": True}
        body = self.model_dump_json(include=include)
        return hashlib.sha256(body.encode()).hexdigest()

    def _unset(self) -> dict:
        unset: dict = {field: True for field in OPTIONAL if getattr(self, field) is None}
        if self.context.home_id is None:
            unset["context"] = {"home_id": True}
        return unset

    def to_json(self) -> str:
        """The trace as stored, without the optional fields that are not set."""
        return self.model_dump_json(exclude=self._unset())

    def seal_body(self) -> bytes:
        """What the seal signs: the finished trace with its link, seal left out."""
        record = json.loads(self.to_json())
        record.pop("seal", None)
        return json.dumps(record, sort_keys=True, separators=(",", ":")).encode()
