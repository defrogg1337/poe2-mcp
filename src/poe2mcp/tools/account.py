"""Account tools (POESESSID). The session id is write-only: no tool ever returns it, and no
tool accepts it either — a tool argument lands in the model transcript and client logs (A04-1).
The only way to store it is the private terminal login: `uv run python -m poe2mcp.cli login`."""

from __future__ import annotations

import httpx

from poe2mcp import http
from poe2mcp.account import api, session

# httpx transport errors (connect failure, timeout) are not OSError (A30-1).
_ERRORS = (api.AccountError, session.SessionError, http.HttpError, http.CircuitOpen,
           http.SourceDisabled, httpx.HTTPError, OSError)


LOGIN_HELP = (
    "1) Log in on https://www.pathofexile.com in your browser. 2) Open DevTools (F12) → "
    "Application/Storage → Cookies → https://www.pathofexile.com → copy the value of POESESSID "
    "(32 hex characters). 3) In a terminal in the project folder run: "
    "uv run python -m poe2mcp.cli login  — it asks for the value without echoing it and stores it "
    "in the OS keyring (Windows Credential Manager / macOS Keychain / Secret Service). Do not paste the cookie into a chat. It is a full session: "
    "never share it; logging out on the website invalidates it."
)


def _err(e: Exception) -> dict:
    msg = str(e) or type(e).__name__
    out = {"ok": False, "error": msg[:300]}
    if isinstance(e, (http.HttpError, http.CircuitOpen, http.SourceDisabled, httpx.HTTPError,
                      OSError)):
        out["error"] = f"{type(e).__name__}: {msg}"[:300]
        out["hint"] = "network/source problem, not a bad argument: retry later"
    return out


def register(mcp) -> None:
    @mcp.tool()
    async def account_login(account_name: str | None = None) -> dict:
        """Check the login made in a terminal (the session cookie is never passed to a tool).
        Not logged in -> how_to_login: the user runs `uv run python -m poe2mcp.cli login`
        themselves; never ask for the cookie in chat. Logged in -> verifies it (1 request).
        account_name ("Name#1234", optional): stored only if the verification succeeds."""
        try:
            stored = session.has_session()
        except session.SessionError as e:
            return _err(e)
        if not stored:
            return {"ok": False, "logged_in": False, "how_to_login": LOGIN_HELP}
        previous = api.account_name()
        if account_name is not None:
            api.set_account_name(account_name)
        try:
            chars = await api.list_characters()
        except _ERRORS as e:
            # Keep the session: a private profile, a wrong account name or a maintenance page
            # also end up here (A12-5); only the user decides to log out.
            if account_name is not None:
                api.set_account_name(previous)
            return {**_err(e), "logged_in": True,
                    "hint": "session kept. If it expired, run the terminal login again; "
                            "a wrong account_name or a private profile gives the same error"}
        return {"ok": True, "logged_in": True, "characters": len(chars),
                "account_name": api.account_name()}

    @mcp.tool()
    def account_status() -> dict:
        """Whether a POESESSID is stored (no request, value never shown) and the account name."""
        try:
            stored = session.has_session()
        except session.SessionError as e:
            return _err(e)
        out = {"logged_in": stored, "account_name": api.account_name(),
               "note": "validity is only checked by account_login/account_characters"}
        if not stored:
            out["how_to_login"] = LOGIN_HELP
        return out

    @mcp.tool()
    async def account_characters() -> dict:
        """PoE2 characters of the logged-in account: name, class, level, league."""
        try:
            chars = await api.list_characters()
        except _ERRORS as e:
            return _err(e)
        return {"ok": True, "characters": chars, "source": "pathofexile.com character-window"}

    @mcp.tool()
    async def account_character(name: str, detail: bool = False) -> dict:
        """One character: class, level, league, items per slot, skills, passive count.
        detail: item mods. 2 requests (~10 s with the budget)."""
        try:
            char = await api.get_character(name)
        except _ERRORS as e:
            return _err(e)
        return {"ok": True, **api.character_summary(char, detail),
                "source": "pathofexile.com character-window"}

    @mcp.tool()
    def account_logout() -> dict:
        """Delete the stored POESESSID from the credential store."""
        try:
            removed = session.clear()
        except session.SessionError as e:
            return _err(e)
        return {"ok": True, "removed": removed}
