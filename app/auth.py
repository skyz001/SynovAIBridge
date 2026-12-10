"""Sign-in. The student's email ALWAYS comes from here, never from the pasted block.

SSO_MODE=dev  : a test login form where you type an email (plus TEST_LOGIN_PASSWORD if set).
                In publish mode (real SynovAI runs) it only accepts the admins, the pilot emails
                listed in the control panel and DEV_LOGIN_ALLOWED_EMAILS, because a shared password
                can't prove who a student is.
SSO_MODE=codes: per-student personal access codes generated in /admin/codes and stored as salted
                PBKDF2-SHA256 hashes. Instructors can sign in with ADMIN_LOGIN_PASSWORD (or their own code).
                Works in publish mode for every rostered student, with no IT / Entra setup needed.
SSO_MODE=oidc : Huntington SSO through Microsoft Entra ID (see entra.py). Sets the same session
                keys, with the email taken from the verified ID token.
"""
from __future__ import annotations

import hashlib
import secrets
import time
from collections import deque
from typing import Optional

from fastapi import HTTPException, Request

from .parse import EMAIL_RE

# 32 unambiguous characters (no 0/O, 1/I/L) -> 8 chars = 40 bits of entropy (>1 trillion codes).
CODE_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"


def generate_access_code() -> str:
    chars = "".join(secrets.choice(CODE_ALPHABET) for _ in range(8))
    return f"{chars[:4]}-{chars[4:]}"


def normalize_access_code(code: str) -> str:
    return "".join(ch for ch in (code or "").upper() if ch.isalnum())


PBKDF2_ITERS = 310_000


def hash_access_code(code: str) -> str:
    norm = normalize_access_code(code)
    salt = secrets.token_bytes(16)
    dk = hashlib.pbkdf2_hmac("sha256", norm.encode("utf-8"), salt, PBKDF2_ITERS, dklen=32)
    return f"{salt.hex()}:{dk.hex()}"


def verify_access_code(code: str, stored: str) -> bool:
    try:
        salt_hex, dk_hex = stored.split(":", 1)
        salt = bytes.fromhex(salt_hex)
        expected = bytes.fromhex(dk_hex)
    except ValueError:
        return False
    norm = normalize_access_code(code)
    if not norm:
        return False
    actual = hashlib.pbkdf2_hmac("sha256", norm.encode("utf-8"), salt, PBKDF2_ITERS, dklen=32)
    return secrets.compare_digest(actual, expected)


def hash_password(password: str) -> str:
    """Salted PBKDF2-SHA256 hash for case-sensitive admin passwords."""
    salt = secrets.token_bytes(16)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, PBKDF2_ITERS, dklen=32)
    return f"{salt.hex()}:{dk.hex()}"


def verify_password(password: str, stored: str) -> bool:
    try:
        salt_hex, dk_hex = stored.split(":", 1)
        salt = bytes.fromhex(salt_hex)
        expected = bytes.fromhex(dk_hex)
    except ValueError:
        return False
    if not password:
        return False
    actual = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, PBKDF2_ITERS, dklen=32)
    return secrets.compare_digest(actual, expected)


class LoginLimiter:
    """In-memory sliding-window throttle for failed POST /login attempts (per IP and per email)."""

    def __init__(self, *, window_seconds: int = 600, max_per_ip: int = 15, max_per_email: int = 5):
        self.window = window_seconds
        self.max_per_ip = max_per_ip
        self.max_per_email = max_per_email
        self._by_ip: dict[str, deque[float]] = {}
        self._by_email: dict[str, deque[float]] = {}

    def _trim(self, bucket: dict[str, deque[float]], key: str, now: float) -> deque[float]:
        q = bucket.get(key)
        if not q:
            return deque()
        cutoff = now - self.window
        while q and q[0] < cutoff:
            q.popleft()
        if not q:
            bucket.pop(key, None)
        return q

    def is_limited(self, ip: str, email: str) -> bool:
        now = time.monotonic()
        if ip and len(self._trim(self._by_ip, ip, now)) >= self.max_per_ip:
            return True
        if email and len(self._trim(self._by_email, email, now)) >= self.max_per_email:
            return True
        return False

    def record_failure(self, ip: str, email: str) -> None:
        now = time.monotonic()
        for bucket, key in ((self._by_ip, ip), (self._by_email, email)):
            if not key:
                continue
            if len(bucket) > 5000 and key not in bucket:
                bucket.clear()
            q = self._trim(bucket, key, now)
            q.append(now)
            bucket[key] = q

    def clear_email(self, email: str) -> None:
        if email:
            self._by_email.pop(email, None)


def current_email(request: Request) -> Optional[str]:
    return request.session.get("email")


def require_email(request: Request) -> str:
    email = current_email(request)
    if not email:
        raise HTTPException(status_code=303, headers={"Location": "/login"})
    allowed = test_login_allowed(request.app)
    if allowed is not None and email not in allowed:
        # Signed in during test mode, but publish mode with the test sign-in only lets the pilot list in.
        request.session.clear()
        raise HTTPException(status_code=303, headers={"Location": "/login"})
    if request.app.state.settings.sso_mode == "codes" and not is_instructor(request):
        row = request.app.state.store.get_access_code(email)
        sig = request.session.get("code_sig", "")
        if not row or (sig and not secrets.compare_digest(sig, row["code_hash"][:16])):
            request.session.clear()
            raise HTTPException(status_code=303, headers={"Location": "/login"})
    if is_instructor(request):
        pw_row = request.app.state.store.get_admin_password(email)
        pw_sig = request.session.get("pw_sig", "")
        if pw_row and pw_sig and not secrets.compare_digest(pw_sig, pw_row["pw_hash"][:16]):
            request.session.clear()
            raise HTTPException(status_code=303, headers={"Location": "/login"})
    return email


def admin_emails(app) -> tuple[set[str], set[str]]:
    """(fixed admins from INSTRUCTOR_EMAILS, admins added in the control panel)."""
    fixed = set(app.state.settings.instructor_emails)
    extra = {e.strip().lower() for e in app.state.store.setting("extra_admins").split(",") if e.strip()} - fixed
    return fixed, extra


def is_instructor(request: Request) -> bool:
    email = current_email(request)
    if not email:
        return False
    fixed, extra = admin_emails(request.app)
    return email in fixed or email in extra


def pilot_emails(app) -> set[str]:
    return {e.strip().lower() for e in app.state.store.setting("pilot_emails").split(",") if e.strip()}


def test_login_allowed(app) -> Optional[set[str]]:
    """Who may use the test sign-in right now. None = anyone with the test password."""
    settings = app.state.settings
    if settings.sso_mode != "dev":
        return None
    env_list = set(settings.dev_login_allowed_emails)
    if app.state.bridge.mode == "live":
        fixed, extra = admin_emails(app)
        return env_list | fixed | extra | pilot_emails(app)
    return env_list or None


def dev_login_error(settings, email: str, password: str = "", allowed: Optional[set[str]] = None) -> Optional[str]:
    if settings.test_login_password and not secrets.compare_digest(
            password.encode(), settings.test_login_password.encode()):
        return "Wrong test password."
    if not EMAIL_RE.match(email):
        return "That doesn't look like an email address."
    if allowed is not None and email not in allowed:
        return "Only invited emails can use this sign-in right now. Ask your instructor to add you."
    return None


def verify_admin_current_password(app, email: str, password: str) -> bool:
    """Verify an instructor's current password (personal override if set, else server env password)."""
    pw_row = app.state.store.get_admin_password(email)
    if pw_row:
        return verify_password(password, pw_row["pw_hash"])
    settings = app.state.settings
    expected = (
        (settings.admin_login_password or settings.test_login_password)
        if settings.sso_mode == "codes"
        else settings.test_login_password
    )
    if not expected:
        return True  # dev mode with no password configured
    return secrets.compare_digest(password.encode("utf-8"), expected.encode("utf-8"))


def dev_login_check(app, email: str, password: str = "", allowed: Optional[set[str]] = None) -> tuple[Optional[str], str]:
    """Verify dev sign-in, honoring a per-admin personal password if set. Returns (error, pw_sig)."""
    if not EMAIL_RE.match(email):
        return "That doesn't look like an email address.", ""
    if allowed is not None and email not in allowed:
        return "Only invited emails can use this sign-in right now. Ask your instructor to add you.", ""
    fixed, extra = admin_emails(app)
    if email in fixed or email in extra:
        pw_row = app.state.store.get_admin_password(email)
        if pw_row:
            if verify_password(password, pw_row["pw_hash"]):
                return None, pw_row["pw_hash"][:16]
            return "Wrong password.", ""
    return dev_login_error(app.state.settings, email, password, allowed), ""


def codes_login_error(app, email: str, code: str) -> tuple[Optional[str], str, str]:
    """Verify email + personal access code (or instructor password). Returns (error, code_sig, pw_sig)."""
    if not EMAIL_RE.match(email):
        return "That doesn't look like an email address.", "", ""
    settings = app.state.settings
    fixed, extra = admin_emails(app)
    if email in fixed or email in extra:
        pw_row = app.state.store.get_admin_password(email)
        if pw_row:
            if verify_password(code, pw_row["pw_hash"]):
                return None, "", pw_row["pw_hash"][:16]
        else:
            admin_pw = settings.admin_login_password or settings.test_login_password
            if admin_pw and secrets.compare_digest(code.encode(), admin_pw.encode()):
                return None, "", ""
    row = app.state.store.get_access_code(email)
    if row and verify_access_code(code, row["code_hash"]):
        app.state.store.mark_access_code_used(email)
        return None, row["code_hash"][:16], ""
    return "Incorrect email or access code. Check the code from your instructor and try again.", "", ""


def sign_in(request: Request, email: str, *, code_sig: str = "", pw_sig: str = "") -> None:
    request.session.clear()
    request.session["email"] = email.strip().lower()
    request.session["csrf"] = secrets.token_urlsafe(24)
    if code_sig:
        request.session["code_sig"] = code_sig
    if pw_sig:
        request.session["pw_sig"] = pw_sig


def csrf_token(request: Request) -> str:
    tok = request.session.get("csrf")
    if not tok:
        tok = request.session["csrf"] = secrets.token_urlsafe(24)
    return tok


def check_csrf(request: Request, token: str) -> None:
    if not token or not secrets.compare_digest(token, request.session.get("csrf", "")):
        raise HTTPException(status_code=400, detail="Form expired. Go back, reload the page and try again.")
