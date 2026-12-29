"""Signs webhooks the way the Standard Webhooks specification describes, so receivers can use its libraries.

https://github.com/standard-webhooks/standard-webhooks/blob/main/spec/standard-webhooks.md
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import secrets
import time

PREFIX = "whsec_"
#: Receivers should refuse anything older, so that a captured request can't be sent again later.
TOLERANCE = 300


class SignatureError(Exception):
    """The request did not come from the sender, was changed on the way, or is too old."""


def new_secret() -> str:
    return PREFIX + base64.b64encode(secrets.token_bytes(32)).decode()


def sign(secret: str, message_id: str, timestamp: int, body: bytes) -> str:
    key = base64.b64decode(secret.removeprefix(PREFIX))
    signed = f"{message_id}.{timestamp}.".encode() + body
    return "v1," + base64.b64encode(hmac.new(key, signed, hashlib.sha256).digest()).decode()


def headers(secret: str, message_id: str, body: bytes, now: int | None = None) -> dict[str, str]:
    timestamp = int(time.time()) if now is None else now
    return {
        "webhook-id": message_id,
        "webhook-timestamp": str(timestamp),
        "webhook-signature": sign(secret, message_id, timestamp, body),
    }


def verify(secret: str, received: dict[str, str], body: bytes, now: float | None = None) -> None:
    """What a receiver runs. Raises SignatureError unless the request is genuine and recent."""
    try:
        message_id = received["webhook-id"]
        timestamp = int(received["webhook-timestamp"])
        signatures = received["webhook-signature"].split()
    except (KeyError, ValueError) as error:
        raise SignatureError("a webhook header is missing or malformed") from error
    if abs((time.time() if now is None else now) - timestamp) > TOLERANCE:
        raise SignatureError("the request is too old, or its clock is wrong")
    try:
        expected = sign(secret, message_id, timestamp, body)
    except binascii.Error as error:
        raise SignatureError("the secret is not valid") from error
    # compare_digest takes the same time however much matches, so an attacker can't guess it byte by byte.
    if not any(hmac.compare_digest(expected.encode(), s.encode()) for s in signatures):
        raise SignatureError("the signature does not match")
