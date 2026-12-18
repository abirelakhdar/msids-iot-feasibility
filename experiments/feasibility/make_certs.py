"""Certificates and keys for the feasibility check.

    python -m experiments.feasibility.make_certs

Writes, in experiments/feasibility/tls/, a test certificate authority (ca.pem) and
one server certificate (server.pem, server.key) signed by it, valid for the four
services by their names in the compose network and for 127.0.0.1, so that every
hop, from the client to the gateway and from the gateway to the UMMS, the IDMS and
the DCMS, is encrypted and verified. Also writes the signing keys:
the gateway's key pair for signing traces (trace_signing.key, given to the gateway
only; trace_signing.pub, to the IDMS and the SGMS), the UMMS's key pair for signing
tokens (token_signing.key to the UMMS, token_signing.pub to the gateway), and a
random test password for each account (accounts.json). Needs the openssl command.
For tests only: the keys are not protected and are not kept in the repository.
"""
import json
import secrets
import subprocess
from pathlib import Path

TLS = Path(__file__).parent / "tls"
NAMES = ["gateway", "umms", "idms", "idms2", "idms3", "dcms", "sgms", "localhost"]
ACCOUNTS = ["admin_01", "user_01", "guest_01"]


def openssl(*args: str) -> None:
    subprocess.run(["openssl", *args], check=True, capture_output=True)


def main() -> None:
    TLS.mkdir(exist_ok=True)
    ca_key, ca, key, csr, cert = (str(TLS / n) for n in ("ca.key", "ca.pem", "server.key", "server.csr", "server.pem"))
    ext = TLS / "server.ext"
    ext.write_text("subjectAltName=" + ",".join([f"DNS:{n}" for n in NAMES] + ["IP:127.0.0.1"]) + "\n"
                   "basicConstraints=CA:FALSE\nkeyUsage=digitalSignature,keyEncipherment\n"
                   "extendedKeyUsage=serverAuth\n", encoding="utf-8")
    openssl("req", "-x509", "-newkey", "rsa:2048", "-nodes", "-keyout", ca_key, "-out", ca, "-days", "30",
            "-subj", "/CN=MSIDS-IoT test CA", "-addext", "basicConstraints=critical,CA:TRUE",
            "-addext", "keyUsage=critical,keyCertSign,cRLSign")
    openssl("req", "-newkey", "rsa:2048", "-nodes", "-keyout", key, "-out", csr, "-subj", "/CN=msids-feasibility")
    openssl("x509", "-req", "-in", csr, "-CA", ca, "-CAkey", ca_key, "-CAcreateserial", "-out", cert,
            "-days", "30", "-extfile", str(ext))
    for name in ("trace_signing", "token_signing"):
        openssl("genpkey", "-algorithm", "ed25519", "-out", str(TLS / f"{name}.key"))
        openssl("pkey", "-in", str(TLS / f"{name}.key"), "-pubout", "-out", str(TLS / f"{name}.pub"))
    passwords = {account: secrets.token_urlsafe(12) for account in ACCOUNTS}
    (TLS / "accounts.json").write_text(json.dumps(passwords, indent=1), encoding="utf-8")
    print("wrote", TLS)


if __name__ == "__main__":
    main()
