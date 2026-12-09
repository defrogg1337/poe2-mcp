"""POESESSID storage through keyring with an in-memory / failing backend (never the real vault)."""

import keyring
import pytest
from keyring.backend import KeyringBackend
from keyring.backends import fail

from poe2mcp.account import session

SID = "0123456789abcdef0123456789ABCDEF"


class MemoryKeyring(KeyringBackend):
    priority = 1

    def __init__(self):
        super().__init__()
        self.store = {}

    def get_password(self, service, username):
        return self.store.get((service, username))

    def set_password(self, service, username, password):
        self.store[(service, username)] = password

    def delete_password(self, service, username):
        from keyring.errors import PasswordDeleteError
        if (service, username) not in self.store:
            raise PasswordDeleteError("missing")
        del self.store[(service, username)]


@pytest.fixture
def memkr():
    old = keyring.get_keyring()
    kr = MemoryKeyring()
    keyring.set_keyring(kr)
    yield kr
    keyring.set_keyring(old)


def test_roundtrip_and_clear(memkr):
    assert not session.has_session()
    session.set_poesessid(f"  {SID}\n")
    assert memkr.store[("poe2mcp", "POESESSID")] == SID.lower()
    assert session.get_poesessid() == SID.lower()
    assert session.has_session()
    assert session.clear() is True
    assert session.clear() is False
    assert session.get_poesessid() is None


@pytest.mark.parametrize("bad", ["", "abc", SID + "0", "g" * 32, "POESESSID=" + SID])
def test_invalid_format_rejected_without_echo(memkr, bad):
    with pytest.raises(session.SessionError) as ei:
        session.set_poesessid(bad)
    if bad:
        assert bad not in str(ei.value)
    assert memkr.store == {}


def test_failing_backend_message_has_no_secret():
    old = keyring.get_keyring()
    keyring.set_keyring(fail.Keyring())
    try:
        with pytest.raises(session.SessionError) as ei:
            session.set_poesessid(SID)
        assert SID.lower() not in str(ei.value) and SID not in str(ei.value)
        assert ei.value.__cause__ is None and ei.value.__suppress_context__
        with pytest.raises(session.SessionError):
            session.get_poesessid()
    finally:
        keyring.set_keyring(old)


def test_is_valid_format():
    assert session.is_valid_format(SID)
    assert not session.is_valid_format(SID[:-1])
