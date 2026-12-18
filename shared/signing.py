"""Ed25519 keys and signatures for traces and tokens.

The gateway signs traces with its private key; the IDMS and the SGMS hold only the
public key. Keys are PEM files made by experiments/feasibility/make_certs.py and
given to each service by a path in its settings.
"""
import base64
import hashlib
from pathlib import Path

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey
from cryptography.hazmat.primitives.serialization import load_pem_private_key, load_pem_public_key

from shared.trace_schema import ExecutionTrace

GENESIS = "0" * 64  # the link of the first line of a trace log


def private_key(path: str | Path) -> Ed25519PrivateKey:
    return load_pem_private_key(Path(path).read_bytes(), password=None)


def public_key(path: str | Path) -> Ed25519PublicKey:
    return load_pem_public_key(Path(path).read_bytes())


def _sign(key: Ed25519PrivateKey, data: bytes) -> str:
    return base64.b64encode(key.sign(data)).decode()


def _valid(key: Ed25519PublicKey, signature: str | None, data: bytes) -> bool:
    if not signature:
        return False
    try:
        key.verify(base64.b64decode(signature), data)
        return True
    except (InvalidSignature, ValueError):
        return False


def sign_trace(trace: ExecutionTrace, key: Ed25519PrivateKey) -> None:
    trace.trace_hash = trace.compute_hash()
    trace.signature = _sign(key, trace.trace_hash.encode())


def signature_valid(trace: ExecutionTrace, key: Ed25519PublicKey) -> bool:
    """Checked against a hash recomputed here, never against the one carried."""
    return _valid(key, trace.signature, trace.compute_hash().encode())


def seal_trace(trace: ExecutionTrace, prev_hash: str, key: Ed25519PrivateKey) -> None:
    trace.prev_hash = prev_hash
    trace.seal = None
    trace.seal = _sign(key, trace.seal_body())


def seal_valid(trace: ExecutionTrace, key: Ed25519PublicKey) -> bool:
    return _valid(key, trace.seal, trace.seal_body())


def line_hash(line: str) -> str:
    return hashlib.sha256(line.encode()).hexdigest()
