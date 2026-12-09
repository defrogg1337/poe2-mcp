"""POESESSID storage.

A POESESSID is full access to the user's PoE account, so it lives only in the OS credential
store (Windows Credential Manager through `keyring`): never in a file, DB, log line, exception
message or tool result. Validation is local (format only) — nothing is sent to the network here.
"""

from __future__ import annotations

import re

import keyring
from keyring.errors import KeyringError, PasswordDeleteError

SERVICE = "poe2mcp"
USERNAME = "POESESSID"
_FORMAT = re.compile(r"[0-9a-f]{32}")


class SessionError(RuntimeError):
    """Storage/format problem. Messages never contain the secret."""


def is_valid_format(value: str) -> bool:
    return bool(_FORMAT.fullmatch(value.strip().lower()))


def set_poesessid(value: str) -> None:
    value = (value or "").strip().lower()
    if not _FORMAT.fullmatch(value):
        raise SessionError("POESESSID must be exactly 32 hexadecimal characters "
                           "(copy the cookie value from pathofexile.com, nothing else)")
    try:
        keyring.set_password(SERVICE, USERNAME, value)
    except KeyringError as e:
        raise SessionError(f"could not store POESESSID in the credential store: {type(e).__name__}") from None


def get_poesessid() -> str | None:
    """For poe2mcp.account.api only — callers must never echo the result."""
    try:
        value = keyring.get_password(SERVICE, USERNAME)
    except KeyringError as e:
        raise SessionError(f"could not read the credential store: {type(e).__name__}") from None
    return value or None


def has_session() -> bool:
    return get_poesessid() is not None


def clear() -> bool:
    """Delete the stored POESESSID. True if one was stored."""
    try:
        if keyring.get_password(SERVICE, USERNAME) is None:
            return False
        keyring.delete_password(SERVICE, USERNAME)
        return True
    except PasswordDeleteError:
        return False
    except KeyringError as e:
        raise SessionError(f"could not delete from the credential store: {type(e).__name__}") from None
