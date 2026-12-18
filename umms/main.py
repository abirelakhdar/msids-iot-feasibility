import hashlib
import hmac
import json
import os
import secrets
from datetime import datetime, timedelta, timezone
from pathlib import Path

import jwt
from fastapi import FastAPI, HTTPException
from pydantic import BaseModel


USERS = {
    "admin_01": "admin",
    "user_01": "user",
    "guest_01": "guest",
}

PERMISSIONS = {
    "admin": {"lamp", "thermostat", "lock"},
    "user": {"lamp", "thermostat"},
    "guest": {"lamp"},
}

# Login, off unless both files are given: test passwords
# of the three accounts, and the key the UMMS signs its tokens with. When the
# platform serves several homes, an account is written "<home>/<account>", e.g.
# "h101/admin_01"; in the prototype every home has the same three accounts and
# passwords.
ACCOUNTS_FILE = os.getenv("UMMS_ACCOUNTS")
TOKEN_KEY = os.getenv("UMMS_TOKEN_KEY")
TOKEN_MINUTES = 15
SIMULATION_MODE = os.getenv("SIMULATION_MODE") == "1"


def _scrypt(password: str, salt: bytes) -> bytes:
    return hashlib.scrypt(password.encode(), salt=salt, n=2**14, r=8, p=1)


def _load_passwords() -> dict[str, tuple[bytes, bytes]]:
    """Only a salted hash of each password is kept."""
    if not ACCOUNTS_FILE:
        return {}
    stored = {}
    for account, password in json.loads(Path(ACCOUNTS_FILE).read_text(encoding="utf-8")).items():
        salt = secrets.token_bytes(16)
        stored[account] = (salt, _scrypt(password, salt))
    return stored


PASSWORDS = _load_passwords()
SIGNING_KEY = Path(TOKEN_KEY).read_bytes() if TOKEN_KEY else None
# Accounts suspended at the SGMS's request: refused until an administrator acts.
SUSPENDED: set[str] = set()


class AuthRequest(BaseModel):
    user_id: str
    device_type: str
    action: str


class AuthResponse(BaseModel):
    allowed: bool
    user_role: str
    reason: str


class Login(BaseModel):
    user_id: str
    password: str


class Suspension(BaseModel):
    user_id: str
    reason: str


app = FastAPI(title="UMMS")


def split(user_id: str) -> tuple[str | None, str]:
    home, _, account = user_id.rpartition("/")
    return home or None, account


@app.get("/health")
def health():
    return {"status": "ok", "login": bool(PASSWORDS and SIGNING_KEY)}


@app.post("/login")
def login(req: Login):
    if not (PASSWORDS and SIGNING_KEY):
        raise HTTPException(status_code=503, detail="login is not configured")
    home, account = split(req.user_id)
    salt, expected = PASSWORDS.get(account, (b"", b""))
    if not expected or not hmac.compare_digest(_scrypt(req.password, salt), expected):
        raise HTTPException(status_code=401, detail="wrong account or password")
    now = datetime.now(timezone.utc)
    claims = {"sub": req.user_id, "home": home, "role": USERS[account],
              "iat": now, "exp": now + timedelta(minutes=TOKEN_MINUTES)}
    return {"token": jwt.encode(claims, SIGNING_KEY, algorithm="EdDSA"), "expires_in": TOKEN_MINUTES * 60}


@app.post("/authorize")
def authorize(req: AuthRequest) -> AuthResponse:
    role = USERS.get(split(req.user_id)[1])
    if role is None:
        return AuthResponse(allowed=False, user_role="unknown", reason="unknown user")

    if req.user_id in SUSPENDED:
        return AuthResponse(allowed=False, user_role=role, reason="account suspended")

    if req.device_type not in PERMISSIONS[role]:
        return AuthResponse(
            allowed=False,
            user_role=role,
            reason=f"role '{role}' may not control '{req.device_type}' devices",
        )

    return AuthResponse(allowed=True, user_role=role, reason="authorized")


@app.post("/suspend")
def suspend(req: Suspension):
    """Called by the SGMS when it raises an alert and is allowed to respond."""
    SUSPENDED.add(req.user_id)
    return {"suspended": sorted(SUSPENDED)}


@app.post("/reset")
def reset():
    if not SIMULATION_MODE:
        raise HTTPException(status_code=403, detail="reset is only available in simulation mode")
    SUSPENDED.clear()
    return {"suspended": []}
