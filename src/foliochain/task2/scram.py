"""SCRAM-SHA-256 verifiers in Postgres' ``pg_authid`` format, computed on the host.

Role passwords reach Postgres only as ``ALTER ROLE … PASSWORD '<verifier>'``: the plaintext never leaves the host,
so it cannot end up in the server log, the WAL or anything else in the data volume. ``task2/Foliochain.Stack.ps1``
has the same computation for ``stack.ps1``; a test checks that both give the same verifier.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import secrets

ITERATIONS = 4096  # Postgres' default scram_iterations
SALT_BYTES = 16


def check_password(password: str) -> None:
    """Raise :class:`ValueError` unless the password is printable ASCII (where SASLprep changes nothing)."""
    if not password or any(not (" " <= char <= "~") for char in password):
        raise ValueError("a role password must be non-empty printable ASCII")


def scram_verifier(password: str, salt: bytes | None = None, iterations: int = ITERATIONS) -> str:
    """``SCRAM-SHA-256$<iterations>:<salt>$<StoredKey>:<ServerKey>`` (RFC 5802/7677, base64 parts)."""
    check_password(password)
    salt = secrets.token_bytes(SALT_BYTES) if salt is None else salt
    salted = hashlib.pbkdf2_hmac("sha256", password.encode("ascii"), salt, iterations)
    stored_key = hashlib.sha256(hmac.digest(salted, b"Client Key", "sha256")).digest()
    server_key = hmac.digest(salted, b"Server Key", "sha256")

    def b64(data: bytes) -> str:
        return base64.b64encode(data).decode("ascii")

    return f"SCRAM-SHA-256${iterations}:{b64(salt)}${b64(stored_key)}:{b64(server_key)}"


def alter_role_sql(passwords: dict[str, str]) -> str:
    """``ALTER ROLE`` statements that set each role's password as a fresh SCRAM verifier (for psql stdin)."""
    lines = []
    for role, password in passwords.items():
        if not role.replace("_", "").isalnum() or not role.isascii():
            raise ValueError(f"unexpected role name {role!r}")
        lines.append(f"ALTER ROLE {role} PASSWORD '{scram_verifier(password)}';")
    return "\n".join(lines) + "\n"
