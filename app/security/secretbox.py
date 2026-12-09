"""Seal small secrets (a community's mail passwords, a document store's token) for the
database, with AES-256-GCM and the deployment's SECRETS_ENCRYPTION_KEY.

Each sealed value is bound to the row it belongs to (`context`), so a sealed blob copied
onto another community's row doesn't open there.
"""

from __future__ import annotations

import base64
import binascii
import json
import os

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from app.config import base_settings

VERSION = "v1:"


class SecretsUnavailable(RuntimeError):
    """No key to seal or open secrets with, or a sealed value that doesn't open."""


def _key() -> bytes:
    raw = base_settings().secrets_encryption_key
    if not raw:
        raise SecretsUnavailable(
            "SECRETS_ENCRYPTION_KEY isn't set; it's needed to store a community's or a "
            "document store's own passwords and tokens (make one with "
            "python -m app.cli generate-key)"
        )
    try:
        key = base64.urlsafe_b64decode(raw)
    except (binascii.Error, ValueError) as exc:
        raise SecretsUnavailable("SECRETS_ENCRYPTION_KEY must be base64") from exc
    if len(key) != 32:
        raise SecretsUnavailable("SECRETS_ENCRYPTION_KEY must be 32 bytes, base64")
    return key


def available() -> bool:
    """Whether this deployment has a usable key, so secrets can be saved here."""
    try:
        _key()
    except SecretsUnavailable:
        return False
    return True


def seal(values: dict[str, str], context: str) -> str:
    if not values:
        return ""
    nonce = os.urandom(12)
    data = AESGCM(_key()).encrypt(nonce, json.dumps(values).encode(), context.encode())
    return VERSION + base64.urlsafe_b64encode(nonce + data).decode()


def unseal(blob: str | None, context: str) -> dict[str, str]:
    if not blob:
        return {}
    if not blob.startswith(VERSION):
        raise SecretsUnavailable("unknown sealed-secrets format")
    raw = base64.urlsafe_b64decode(blob[len(VERSION) :])
    try:
        data = AESGCM(_key()).decrypt(raw[:12], raw[12:], context.encode())
    except InvalidTag as exc:
        raise SecretsUnavailable(
            f"the secrets for {context} don't open with this SECRETS_ENCRYPTION_KEY"
        ) from exc
    return json.loads(data)
