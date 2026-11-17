"""Matt's sign-in for the otherwise public site.

One person, one shared password (``SITE_PASSWORD``) and a signing key
(``SESSION_SECRET``). A session cookie is ``<expiry>.<HMAC>``: it carries no
secret value, and changing either variable invalidates every session.
Login stays OFF unless both are set and the password is at least 16 characters.
"""
from __future__ import annotations

import hashlib
import hmac
import os
import sys
import threading
import time

COOKIE = "ta_session"
SESSION_SECONDS = 30 * 86400
OWNER_PATHS = frozenset({"/runs", "/api/runs"})
OWNER_PREFIX = "/api/runs/"            # /api/runs/<id>/log
MIN_PASSWORD_LEN = 16
WRONG_PAUSE_SECONDS = 1.0
LOCK_WAIT_SECONDS = 5.0       # a queued guess gives up after this long: no pile-up

# ONE lock for every password check, held across the pause after a wrong
# answer: however many connections guess at once, they get ~1 guess a second.
_CHECK_LOCK = threading.Lock()


def _password() -> str:
    return os.environ.get("SITE_PASSWORD", "")


def _secret() -> str:
    return os.environ.get("SESSION_SECRET", "")


def configured() -> bool:
    """True when both variables are set and the password is long enough."""
    pw = _password()
    return bool(pw) and len(pw) >= MIN_PASSWORD_LEN and bool(_secret())


def warn_if_weak() -> str | None:
    """Plain startup warning when a too-short password has disabled login."""
    pw = _password()
    if pw and len(pw) < MIN_PASSWORD_LEN:
        msg = ("SITE_PASSWORD is shorter than 16 characters — the Runs page "
               "is disabled until it is longer")
        print(msg, file=sys.stderr)
        return msg
    return None


def is_owner_path(path: str) -> bool:
    return path in OWNER_PATHS or path.startswith(OWNER_PREFIX)


def password_ok(given: str) -> bool:
    return hmac.compare_digest(given.encode("utf-8"), _password().encode("utf-8"))


def check_login(given: str) -> str:
    """``"ok"``, ``"wrong"`` or ``"busy"``. The comparison only ever happens while
    holding the lock, and a wrong answer pauses while holding it. A request that
    cannot get the lock within LOCK_WAIT_SECONDS compares nothing and is told
    ``"busy"``, so an attacker cannot queue up threads that outlast the attack."""
    if not _CHECK_LOCK.acquire(timeout=LOCK_WAIT_SECONDS):
        return "busy"
    try:
        if password_ok(given):
            return "ok"
        time.sleep(WRONG_PAUSE_SECONDS)
        return "wrong"
    finally:
        _CHECK_LOCK.release()


def _key() -> bytes:
    return hashlib.sha256((_secret() + "\0" + _password()).encode("utf-8")).digest()


def _sign(expiry: str) -> str:
    return hmac.new(_key(), expiry.encode("ascii"), hashlib.sha256).hexdigest()


def make_token(now: float) -> str:
    expiry = str(int(now) + SESSION_SECONDS)
    return f"{expiry}.{_sign(expiry)}"


def token_ok(token: str | None, now: float) -> bool:
    if not token or not configured():
        return False
    parts = token.split(".")
    if len(parts) != 2 or not parts[0].isascii() or not parts[0].isdigit():
        return False
    expiry, sig = parts
    if not hmac.compare_digest(sig.encode("utf-8"), _sign(expiry).encode("ascii")):
        return False
    return int(expiry) > now


def cookie_header(token: str) -> str:
    return (f"{COOKIE}={token}; Path=/; Max-Age={SESSION_SECONDS}; "
            f"HttpOnly; Secure; SameSite=Lax")


def clear_cookie_header() -> str:
    return f"{COOKIE}=; Path=/; Max-Age=0; HttpOnly; Secure; SameSite=Lax"


def cookie_from(header: str | None) -> str | None:
    """The session token out of a Cookie request header, or None."""
    for part in (header or "").split(";"):
        name, _, value = part.strip().partition("=")
        if name == COOKIE:
            return value
    return None
