"""Ed25519 request signing and verification for the External Review Protocol."""

from __future__ import annotations

import base64
import secrets
from collections.abc import Awaitable, Callable, Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import (
    Ed25519PrivateKey,
    Ed25519PublicKey,
)

from .external_review_contract import (
    HEADER_KEY_ID,
    HEADER_NONCE,
    HEADER_PROTOCOL,
    HEADER_SENDER,
    HEADER_SIGNATURE,
    HEADER_TIMESTAMP,
    MAX_TIMESTAMP_SKEW_SECONDS,
    PROTOCOL_HEADER,
    SIGNATURE_PREFIX,
    ReviewHeaders,
    signing_payload,
)

# Returns True when the nonce is used for the first time; raises NonceStoreUnavailable otherwise.
NonceConsumer = Callable[[str, str, str], Awaitable[bool]]
KeyRing = Mapping[str, Mapping[str, Ed25519PublicKey]]


class NonceStoreUnavailable(RuntimeError):
    """Redis could not record the nonce; the request fails with 503 and no process-local fallback."""


class SignatureError(ValueError):
    """A request failed authentication and is rejected with 401."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


def generate_nonce() -> str:
    return base64.urlsafe_b64encode(secrets.token_bytes(32)).rstrip(b"=").decode("ascii")


def unix_timestamp(now: datetime | None = None) -> str:
    return str(int((now or datetime.now(UTC)).timestamp()))


def load_private_key(material: str) -> Ed25519PrivateKey:
    """Load an Ed25519 key from literal PEM text or from an absolute path to a PEM file."""

    key = serialization.load_pem_private_key(_key_bytes(material), password=None)
    if not isinstance(key, Ed25519PrivateKey):
        raise ValueError("external_review_signing_key_must_be_ed25519")
    return key


def load_public_key(material: str) -> Ed25519PublicKey:
    key = serialization.load_pem_public_key(_key_bytes(material))
    if not isinstance(key, Ed25519PublicKey):
        raise ValueError("external_review_signing_key_must_be_ed25519")
    return key


def public_bytes(key: Ed25519PublicKey) -> bytes:
    return key.public_bytes(
        encoding=serialization.Encoding.Raw, format=serialization.PublicFormat.Raw
    )


def sign(
    private_key: Ed25519PrivateKey,
    method: str,
    path: str,
    timestamp: str,
    nonce: str,
    body: bytes,
) -> str:
    signature = private_key.sign(signing_payload(method, path, timestamp, nonce, body))
    return SIGNATURE_PREFIX + base64.urlsafe_b64encode(signature).rstrip(b"=").decode("ascii")


def build_headers(
    *,
    key_id: str,
    sender: str,
    private_key: Ed25519PrivateKey,
    method: str,
    path: str,
    body: bytes,
    timestamp: str | None = None,
    nonce: str | None = None,
) -> dict[str, str]:
    stamp = timestamp or unix_timestamp()
    value = nonce or generate_nonce()
    return {
        HEADER_PROTOCOL: PROTOCOL_HEADER,
        HEADER_SENDER: sender,
        HEADER_KEY_ID: key_id,
        HEADER_TIMESTAMP: stamp,
        HEADER_NONCE: value,
        HEADER_SIGNATURE: sign(private_key, method, path, stamp, value, body),
    }


async def verify_request(
    *,
    headers: Mapping[str, Any] | ReviewHeaders,
    method: str,
    path: str,
    body: bytes,
    senders: KeyRing,
    consume_nonce: NonceConsumer | None,
    now: datetime | None = None,
) -> ReviewHeaders:
    """Authenticate one request and consume its nonce; every failure raises SignatureError."""

    try:
        parsed = (
            headers
            if isinstance(headers, ReviewHeaders)
            else ReviewHeaders.from_headers(
                {str(key): str(value) for key, value in headers.items()}
            )
        )
    except ValueError as exc:
        raise SignatureError(
            "review_headers_invalid", "Signature headers are missing or malformed"
        ) from exc
    if parsed.protocol != PROTOCOL_HEADER:
        raise SignatureError("review_protocol_unsupported", "Unsupported review protocol version")
    keys = senders.get(parsed.sender)
    public_key = keys.get(parsed.key_id) if keys else None
    if public_key is None:
        raise SignatureError("review_key_unknown", "Sender or key is not registered")
    moment = now or datetime.now(UTC)
    if abs(int(parsed.timestamp) - int(moment.timestamp())) > MAX_TIMESTAMP_SKEW_SECONDS:
        raise SignatureError(
            "review_timestamp_skewed", "Request timestamp is outside the allowed window"
        )
    try:
        public_key.verify(
            _signature_bytes(parsed.signature),
            signing_payload(method, path, parsed.timestamp, parsed.nonce, body),
        )
    except (InvalidSignature, ValueError) as exc:
        raise SignatureError(
            "review_signature_invalid", "Request signature does not match"
        ) from exc
    if consume_nonce is not None and not await consume_nonce(
        parsed.sender, parsed.key_id, parsed.nonce
    ):
        raise SignatureError("review_nonce_replayed", "Request nonce was already used")
    return parsed


def _signature_bytes(value: str) -> bytes:
    token = value[len(SIGNATURE_PREFIX) :]
    return base64.urlsafe_b64decode(token + "=" * (-len(token) % 4))


def _key_bytes(material: str) -> bytes:
    text = material.strip()
    if "-----BEGIN" in text:
        return text.replace("\\n", "\n").encode("utf-8")
    path = Path(text)
    if not path.is_absolute():
        raise ValueError("external_review_signing_key_path_must_be_absolute")
    return path.read_bytes()
