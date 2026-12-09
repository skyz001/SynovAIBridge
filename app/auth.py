"""Sign-in. The student's email ALWAYS comes from here, never from the pasted block.

SSO_MODE=dev : a test login form where you type an email (plus TEST_LOGIN_PASSWORD if set).
               In publish mode (real SynovAI runs) it only accepts the admins, the pilot emails
               listed in the control panel and DEV_LOGIN_ALLOWED_EMAILS, because a shared password
               can't prove who a student is. Huntington SSO lifts that limit.
SSO_MODE=oidc: Huntington SSO through Microsoft Entra ID (see entra.py). Sets the same session
               keys as dev mode, with the email taken from the verified ID token.
"""
from __future__ import annotations

import secrets
from typing import Optional

from fastapi import HTTPException, Request

from .parse import EMAIL_RE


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
    return email


def admin_emails(app) -> tuple[set[str], set[str]]:
    """(fixed admins from INSTRUCTOR_EMAILS, admins added in the control panel)."""
    fixed = set(app.state.settings.instructor_emails)
    extra = {e.strip().lower() for e in app.state.store.setting("extra_admins").split(",") if e.strip()}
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


def sign_in(request: Request, email: str) -> None:
    request.session.clear()
    request.session["email"] = email.strip().lower()
    request.session["csrf"] = secrets.token_urlsafe(24)


def csrf_token(request: Request) -> str:
    tok = request.session.get("csrf")
    if not tok:
        tok = request.session["csrf"] = secrets.token_urlsafe(24)
    return tok


def check_csrf(request: Request, token: str) -> None:
    if not token or not secrets.compare_digest(token, request.session.get("csrf", "")):
        raise HTTPException(status_code=400, detail="Form expired. Go back, reload the page and try again.")
