"""Huntington SSO through Microsoft Entra ID (OpenID Connect, authorization code flow + PKCE).

Flow:
  GET /sso/start      -> we store state, nonce and a PKCE verifier in the session cookie and send the
                         browser to Microsoft's sign-in page.
  GET /auth/callback  -> Microsoft sends the browser back with ?code=&state=. We check state, swap the
                         code for tokens (server to server, with the client secret and PKCE verifier),
                         check the ID token's signature and claims, and take the email from it.

Only the ID token is used. No Microsoft Graph calls, no access token is stored, nothing is kept
after the email is read.
"""
from __future__ import annotations

import base64
import hashlib
import secrets
import time
from dataclasses import dataclass
from typing import Optional
from urllib.parse import urlencode

import httpx
import jwt

AUTHORITY = "https://login.microsoftonline.com"
SCOPES = "openid email profile"
FLOW_KEY = "entra_flow"
FLOW_MAX_AGE = 10 * 60  # seconds a sign-in attempt may take
JWKS_TTL = 24 * 3600


class SSOError(Exception):
    """Sign-in failed. `message` is safe to show the student."""

    def __init__(self, message: str, detail: str = ""):
        super().__init__(message)
        self.message = message
        self.detail = detail  # for the server log only


@dataclass
class EntraConfig:
    tenant_id: str
    client_id: str
    client_secret: str
    allowed_domain: str = ""  # e.g. huntington.edu; empty = any domain in the tenant
    # Which ID-token claims hold the email, first match wins. preferred_username is the UPN
    # (admin-controlled); email is the mailbox address if IT has set the optional claim.
    email_claims: tuple[str, ...] = ("preferred_username", "email", "upn")

    @property
    def issuer(self) -> str:
        return f"{AUTHORITY}/{self.tenant_id}/v2.0"

    @property
    def authorize_url(self) -> str:
        return f"{AUTHORITY}/{self.tenant_id}/oauth2/v2.0/authorize"

    @property
    def token_url(self) -> str:
        return f"{AUTHORITY}/{self.tenant_id}/oauth2/v2.0/token"

    @property
    def jwks_url(self) -> str:
        return f"{AUTHORITY}/{self.tenant_id}/discovery/v2.0/keys"

    @property
    def logout_url(self) -> str:
        return f"{AUTHORITY}/{self.tenant_id}/oauth2/v2.0/logout"


def _b64url(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def pkce_pair() -> tuple[str, str]:
    verifier = _b64url(secrets.token_bytes(48))
    challenge = _b64url(hashlib.sha256(verifier.encode()).digest())
    return verifier, challenge


class EntraClient:
    def __init__(self, cfg: EntraConfig, http: Optional[httpx.AsyncClient] = None,
                 clock=time.time):
        self.cfg = cfg
        self._http = http or httpx.AsyncClient(timeout=15.0)
        self._clock = clock
        self._jwks: dict[str, jwt.PyJWK] = {}
        self._jwks_at = 0.0

    async def aclose(self) -> None:
        await self._http.aclose()

    # ---------------------------------------------------------------- step 1
    def start(self, session: dict, redirect_uri: str) -> str:
        """Remember this attempt in the session and return the Microsoft URL to send the browser to."""
        state, nonce = secrets.token_urlsafe(24), secrets.token_urlsafe(24)
        verifier, challenge = pkce_pair()
        session[FLOW_KEY] = {"state": state, "nonce": nonce, "verifier": verifier,
                             "redirect_uri": redirect_uri, "t": int(self._clock())}
        params = {
            "client_id": self.cfg.client_id,
            "response_type": "code",
            "redirect_uri": redirect_uri,
            "response_mode": "query",
            "scope": SCOPES,
            "state": state,
            "nonce": nonce,
            "code_challenge": challenge,
            "code_challenge_method": "S256",
            # Shared lab computers: always ask which account, so nobody lands in the last student's.
            "prompt": "select_account",
        }
        if self.cfg.allowed_domain:
            first_dom = self.cfg.allowed_domain.split(",")[0].strip().lstrip("@")
            if first_dom:
                params["domain_hint"] = first_dom
        return f"{self.cfg.authorize_url}?{urlencode(params)}"

    # ---------------------------------------------------------------- step 2
    async def finish(self, session: dict, query: dict) -> str:
        """Handle the callback. Returns the signed-in email (lowercase) or raises SSOError."""
        flow = session.pop(FLOW_KEY, None)
        if query.get("error"):
            raise SSOError("Microsoft sign-in was cancelled or refused. Please try again.",
                           f"{query.get('error')}: {query.get('error_description', '')[:300]}")
        if not flow:
            raise SSOError("Your sign-in attempt expired. Please try again.", "no flow in session")
        if self._clock() - flow.get("t", 0) > FLOW_MAX_AGE:
            raise SSOError("Your sign-in attempt expired. Please try again.", "flow too old")
        state = query.get("state", "")
        if not state or not secrets.compare_digest(state, flow["state"]):
            raise SSOError("Your sign-in attempt expired. Please try again.", "state mismatch")
        code = query.get("code")
        if not code:
            raise SSOError("Microsoft didn't return a sign-in code. Please try again.", "no code")

        id_token = await self._redeem(code, flow)
        claims = await self._validate(id_token, flow["nonce"])
        return self._email(claims)

    async def _redeem(self, code: str, flow: dict) -> str:
        try:
            r = await self._http.post(self.cfg.token_url, data={
                "client_id": self.cfg.client_id,
                "client_secret": self.cfg.client_secret,
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": flow["redirect_uri"],
                "code_verifier": flow["verifier"],
                "scope": SCOPES,
            }, headers={"Accept": "application/json"})
        except httpx.HTTPError as exc:
            raise SSOError("Couldn't reach Microsoft to finish sign-in. Please try again.", repr(exc))
        try:
            body = r.json()
        except ValueError:
            body = {}
        if r.status_code != 200 or "id_token" not in body:
            # Never log the response body wholesale: on success it holds tokens.
            raise SSOError("Microsoft refused the sign-in. Please try again, or tell your instructor.",
                           f"token endpoint {r.status_code}: {body.get('error', '')} "
                           f"{str(body.get('error_description', ''))[:300]}")
        return body["id_token"]

    async def _signing_key(self, kid: str) -> jwt.PyJWK:
        fresh = self._clock() - self._jwks_at < JWKS_TTL
        if kid not in self._jwks or not fresh:
            await self._load_jwks()
        if kid not in self._jwks:
            raise SSOError("Sign-in couldn't be verified. Please try again.", f"unknown signing key {kid}")
        return self._jwks[kid]

    async def _load_jwks(self) -> None:
        # Don't hammer Microsoft if someone sends tokens with made-up key ids.
        if self._jwks and self._clock() - self._jwks_at < 60:
            return
        try:
            r = await self._http.get(self.cfg.jwks_url)
            r.raise_for_status()
            keys = r.json().get("keys", [])
        except (httpx.HTTPError, ValueError) as exc:
            raise SSOError("Couldn't reach Microsoft to verify sign-in. Please try again.", repr(exc))
        loaded = {}
        for k in keys:
            if k.get("kid") and k.get("kty") == "RSA":
                try:
                    loaded[k["kid"]] = jwt.PyJWK(k, algorithm="RS256")
                except jwt.PyJWTError:
                    continue
        self._jwks, self._jwks_at = loaded, self._clock()

    async def _validate(self, id_token: str, nonce: str) -> dict:
        try:
            header = jwt.get_unverified_header(id_token)
        except jwt.PyJWTError as exc:
            raise SSOError("Sign-in couldn't be verified. Please try again.", f"bad token header: {exc}")
        if header.get("alg") != "RS256":
            raise SSOError("Sign-in couldn't be verified. Please try again.", f"alg {header.get('alg')}")
        key = await self._signing_key(header.get("kid", ""))
        try:
            claims = jwt.decode(id_token, key.key, algorithms=["RS256"], audience=self.cfg.client_id,
                                issuer=self.cfg.issuer, leeway=120,
                                options={"require": ["exp", "iat", "iss", "aud", "sub"]})
        except jwt.PyJWTError as exc:
            raise SSOError("Sign-in couldn't be verified. Please try again.", f"id_token: {exc}")
        if not secrets.compare_digest(str(claims.get("nonce", "")), nonce):
            raise SSOError("Sign-in couldn't be verified. Please try again.", "nonce mismatch")
        if claims.get("tid", "").lower() != self.cfg.tenant_id.lower():
            raise SSOError("Please sign in with your Huntington account.", f"tid {claims.get('tid')}")
        return claims

    def _email(self, claims: dict) -> str:
        for name in self.cfg.email_claims:
            value = str(claims.get(name) or "").strip().lower()
            if "@" in value:
                break
        else:
            raise SSOError("Your Microsoft account didn't share an email address. Tell your instructor.",
                           f"no email claim; claims present: {sorted(claims)}")
        doms = [d.strip().lower().lstrip("@") for d in (self.cfg.allowed_domain or "").split(",") if d.strip().lstrip("@")]
        if doms and not any(value.endswith("@" + d) for d in doms):
            allowed_txt = ", ".join("@" + d for d in doms)
            raise SSOError(f"Please sign in with your {allowed_txt} account.", f"wrong domain: {value}")
        return value

    def logout_redirect(self, post_logout_uri: str) -> str:
        return f"{self.cfg.logout_url}?{urlencode({'post_logout_redirect_uri': post_logout_uri})}"
