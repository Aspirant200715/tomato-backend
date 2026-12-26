"""HMAC-SHA256 webhook signatures: X-Signature: t=<unix seconds>,v1=<hex>.

The signed message is the timestamp, a dot, then the *exact raw request bytes*. The body is
never parsed and re-serialised before verification, because that changes the bytes.
"""

import hashlib
import hmac
import time

from app.core.exceptions import AppError, Unauthorized


class SignatureError(Unauthorized):
    code = "SIGNATURE_INVALID"
    message = "Webhook signature is invalid."


def compute_signature(secret: str, timestamp: int, raw_body: bytes) -> str:
    message = str(timestamp).encode() + b"." + raw_body
    return hmac.new(secret.encode(), message, hashlib.sha256).hexdigest()


def sign_header(secret: str, raw_body: bytes, timestamp: int | None = None) -> str:
    """Build a header the way the provider does (used by tests and the simulator)."""
    t = int(time.time()) if timestamp is None else timestamp
    return f"t={t},v1={compute_signature(secret, t, raw_body)}"


def _parse(header: str) -> tuple[int, list[str]]:
    timestamp: int | None = None
    signatures: list[str] = []
    for part in header.split(","):
        key, sep, value = part.strip().partition("=")
        if not sep:
            continue
        if key == "t" and value.isdigit():
            timestamp = int(value)
        elif key == "v1" and value:
            signatures.append(value.strip().lower())
    if timestamp is None or not signatures:
        raise SignatureError("Signature header must look like t=<unix>,v1=<hex>.")
    return timestamp, signatures


def verify(
    header: str | None,
    raw_body: bytes,
    secret: str,
    tolerance_seconds: int,
    now: float | None = None,
) -> int:
    """Return the signed timestamp, or raise. Order of checks: present, parseable, fresh, valid."""
    if not secret:
        raise AppError(
            "Webhook secret is not configured.", code="WEBHOOK_NOT_CONFIGURED", status_code=503
        )
    if not header:
        raise SignatureError("X-Signature header is missing.", code="SIGNATURE_MISSING")
    timestamp, candidates = _parse(header)
    # Server clock only: a stale timestamp is a replay, a far-future one is forged.
    current = time.time() if now is None else now
    if abs(current - timestamp) > tolerance_seconds:
        raise SignatureError(
            "Webhook timestamp is outside the allowed window.",
            code="SIGNATURE_EXPIRED",
            details={"tolerance_seconds": tolerance_seconds},
        )
    expected = compute_signature(secret, timestamp, raw_body)
    # compare_digest: constant time, so the signature cannot be guessed byte by byte.
    if not any(hmac.compare_digest(expected.encode(), c.encode()) for c in candidates):
        raise SignatureError()
    return timestamp
