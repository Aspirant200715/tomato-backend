import hashlib
import hmac

import pytest

from app.core.exceptions import AppError
from app.modules.payments.signing import compute_signature, sign_header, verify

SECRET = "whsec_unit"
BODY = b'{"id":"evt_1","type":"payment.succeeded","data":{"order_id":"x","amount":1}}'
NOW = 1_800_000_000


def test_signature_matches_spec():
    # v1 = hex HMAC-SHA256(secret, "<t>.<raw body>")
    expected = hmac.new(SECRET.encode(), f"{NOW}.".encode() + BODY, hashlib.sha256).hexdigest()
    assert compute_signature(SECRET, NOW, BODY) == expected
    assert sign_header(SECRET, BODY, NOW) == f"t={NOW},v1={expected}"


def test_valid_signature_passes():
    assert verify(sign_header(SECRET, BODY, NOW), BODY, SECRET, 300, now=NOW + 10) == NOW


def test_spaces_and_extra_v1_entries_are_tolerated():
    good = sign_header(SECRET, BODY, NOW).split(",")[1]
    header = f"t={NOW}, v1=deadbeef, {good}"
    assert verify(header, BODY, SECRET, 300, now=NOW)


@pytest.mark.parametrize(
    ("header", "code"),
    [
        (None, "SIGNATURE_MISSING"),
        ("", "SIGNATURE_MISSING"),
        ("garbage", "SIGNATURE_INVALID"),
        (f"t={NOW}", "SIGNATURE_INVALID"),
        ("v1=abc", "SIGNATURE_INVALID"),
        (f"t=abc,v1={'0' * 64}", "SIGNATURE_INVALID"),
        (f"t={NOW},v1={'0' * 64}", "SIGNATURE_INVALID"),
        (f"t={NOW},v1=ünïcode", "SIGNATURE_INVALID"),
    ],
)
def test_bad_headers(header, code):
    with pytest.raises(AppError) as exc:
        verify(header, BODY, SECRET, 300, now=NOW)
    assert exc.value.code == code
    assert exc.value.status_code == 401


def test_wrong_secret_and_tampered_body():
    with pytest.raises(AppError):
        verify(sign_header("other", BODY, NOW), BODY, SECRET, 300, now=NOW)
    with pytest.raises(AppError):
        verify(sign_header(SECRET, BODY, NOW), BODY.replace(b"1}", b"2}"), SECRET, 300, now=NOW)


def test_reserialised_body_fails():
    # Same JSON, different bytes: verification is over raw bytes, so this must fail.
    with pytest.raises(AppError):
        verify(sign_header(SECRET, BODY, NOW), BODY.replace(b":", b": "), SECRET, 300, now=NOW)


@pytest.mark.parametrize("offset", [-301, 301, -10_000])
def test_stale_or_future_timestamp(offset):
    with pytest.raises(AppError) as exc:
        verify(sign_header(SECRET, BODY, NOW + offset), BODY, SECRET, 300, now=NOW)
    assert exc.value.code == "SIGNATURE_EXPIRED"


def test_unconfigured_secret_rejects_everything():
    with pytest.raises(AppError) as exc:
        verify(sign_header("", BODY, NOW), BODY, "", 300, now=NOW)
    assert exc.value.status_code == 503
