"""Entra ID sign-in, with Microsoft's token and key endpoints faked by httpx.MockTransport."""
import json
import re
import time
from urllib.parse import parse_qs, urlparse

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi.testclient import TestClient

from app.config import Settings
from app.main import create_app

TENANT = "11111111-2222-3333-4444-555555555555"
CLIENT = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
ISSUER = f"https://login.microsoftonline.com/{TENANT}/v2.0"

KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
OTHER_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)


def jwk(key, kid):
    d = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(key.public_key()))
    d.update(kid=kid, use="sig", alg="RS256")
    return d


class FakeMicrosoft:
    """Plays login.microsoftonline.com. Set .claims / .sign_with / .token_status per test."""

    def __init__(self):
        self.claims = {}
        self.sign_with = KEY
        self.kid = "k1"
        self.token_status = 200
        self.token_requests = []
        self.jwks_calls = 0

    def handler(self, request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url.endswith("/discovery/v2.0/keys"):
            self.jwks_calls += 1
            return httpx.Response(200, json={"keys": [jwk(KEY, "k1")]})
        if url.endswith("/oauth2/v2.0/token"):
            form = {k: v[0] for k, v in parse_qs(request.content.decode()).items()}
            self.token_requests.append(form)
            if self.token_status != 200:
                return httpx.Response(self.token_status, json={"error": "invalid_grant",
                                                               "error_description": "AADSTS70008: expired"})
            now = int(time.time())
            claims = {"iss": ISSUER, "aud": CLIENT, "tid": TENANT, "sub": "abc", "iat": now,
                      "nbf": now, "exp": now + 3600, "nonce": self.nonce,
                      "preferred_username": "DoeJ@huntington.edu", **self.claims}
            claims = {k: v for k, v in claims.items() if v is not None}
            tok = jwt.encode(claims, self.sign_with, algorithm="RS256", headers={"kid": self.kid})
            return httpx.Response(200, json={"id_token": tok, "access_token": "x", "token_type": "Bearer"})
        return httpx.Response(404)


@pytest.fixture
def ms():
    return FakeMicrosoft()


@pytest.fixture
def client(tmp_path, ms):
    s = Settings(synovai_mode="mock", sso_mode="oidc", db_path=str(tmp_path / "t.db"),
                 session_secret="test-secret", instructor_emails=["prof@huntington.edu"],
                 entra_tenant_id=TENANT, entra_client_id=CLIENT, entra_client_secret="shh")
    s.validate()
    app = create_app(s, start_poller=False, entra_http=httpx.AsyncClient(transport=httpx.MockTransport(ms.handler)))
    with TestClient(app, follow_redirects=False) as c:
        yield c


def start(c, ms):
    r = c.get("/sso/start")
    assert r.status_code == 303
    loc = urlparse(r.headers["location"])
    q = {k: v[0] for k, v in parse_qs(loc.query).items()}
    assert loc.netloc == "login.microsoftonline.com" and loc.path == f"/{TENANT}/oauth2/v2.0/authorize"
    ms.nonce = q["nonce"]
    return q


def callback(c, **params):
    return c.get("/auth/callback", params=params)


def test_login_page_shows_sso_button_and_no_password_form(client):
    r = client.get("/login")
    assert "Sign in with Huntington SSO" in r.text and 'name="password"' not in r.text
    assert client.post("/login", data={"email": "x@huntington.edu"}).status_code == 404


def test_authorize_request(client, ms):
    q = start(client, ms)
    assert q["client_id"] == CLIENT and q["response_type"] == "code"
    assert set(q["scope"].split()) == {"openid", "email", "profile"}
    assert q["code_challenge_method"] == "S256" and len(q["code_challenge"]) == 43
    assert q["redirect_uri"] == "http://testserver/auth/callback"
    assert q["prompt"] == "select_account" and q["domain_hint"] == "huntington.edu"


def test_happy_path_signs_in_with_lowercased_email(client, ms):
    q = start(client, ms)
    r = callback(client, code="abc", state=q["state"])
    assert r.status_code == 303 and r.headers["location"] == "/submit"
    page = client.get("/submit")
    assert "doej@huntington.edu" in page.text
    sent = ms.token_requests[0]
    assert sent["code"] == "abc" and sent["client_secret"] == "shh" and sent["grant_type"] == "authorization_code"
    assert sent["redirect_uri"] == q["redirect_uri"]
    # PKCE: the verifier we send must hash to the challenge we sent earlier.
    import base64
    import hashlib
    digest = base64.urlsafe_b64encode(hashlib.sha256(sent["code_verifier"].encode()).digest()).rstrip(b"=")
    assert digest.decode() == q["code_challenge"]


def test_falls_back_to_email_then_upn(client, ms):
    ms.claims = {"preferred_username": None, "email": None, "upn": "smithk@huntington.edu"}
    q = start(client, ms)
    assert callback(client, code="c", state=q["state"]).status_code == 303
    assert "smithk@huntington.edu" in client.get("/submit").text


def test_rejects_other_domain(client, ms):
    ms.claims = {"preferred_username": "someone@gmail.com"}
    q = start(client, ms)
    r = callback(client, code="c", state=q["state"])
    assert r.status_code == 400 and "@huntington.edu" in r.text
    assert "Sign in" in client.get("/submit", follow_redirects=True).text


def test_rejects_no_email_claim(client, ms):
    ms.claims = {"preferred_username": None}
    q = start(client, ms)
    r = callback(client, code="c", state=q["state"])
    assert r.status_code == 400 and "share an email address" in r.text


def test_rejects_wrong_state(client, ms):
    start(client, ms)
    r = callback(client, code="c", state="forged")
    assert r.status_code == 400 and not ms.token_requests


def test_rejects_callback_without_start(client, ms):
    r = callback(client, code="c", state="x")
    assert r.status_code == 400 and "expired" in r.text


def test_state_cannot_be_replayed(client, ms):
    q = start(client, ms)
    assert callback(client, code="c", state=q["state"]).status_code == 303
    client.post("/logout")
    assert callback(client, code="c", state=q["state"]).status_code == 400


@pytest.mark.parametrize("claims,why", [
    ({"aud": "ffffffff-0000-0000-0000-000000000000"}, "audience"),
    ({"iss": "https://login.microsoftonline.com/99999999-0000-0000-0000-000000000000/v2.0"}, "issuer"),
    ({"tid": "99999999-0000-0000-0000-000000000000"}, "tenant"),
    ({"nonce": "wrong"}, "nonce"),
    ({"exp": int(time.time()) - 3600}, "expired"),
])
def test_rejects_bad_claims(client, ms, claims, why):
    ms.claims = claims
    q = start(client, ms)
    r = callback(client, code="c", state=q["state"])
    assert r.status_code == 400, why
    assert "Sign in" in client.get("/submit", follow_redirects=True).text


def test_rejects_token_signed_by_other_key(client, ms):
    ms.sign_with = OTHER_KEY
    q = start(client, ms)
    assert callback(client, code="c", state=q["state"]).status_code == 400


def test_rejects_unknown_key_id(client, ms):
    ms.kid = "not-a-real-kid"
    q = start(client, ms)
    assert callback(client, code="c", state=q["state"]).status_code == 400


def test_token_endpoint_error(client, ms):
    ms.token_status = 400
    q = start(client, ms)
    r = callback(client, code="c", state=q["state"])
    assert r.status_code == 400 and "refused" in r.text


def test_user_cancelled(client, ms):
    q = start(client, ms)
    r = callback(client, error="access_denied", error_description="user cancelled", state=q["state"])
    assert r.status_code == 400 and "cancelled" in r.text and not ms.token_requests


def test_keys_are_cached(client, ms):
    for _ in range(2):
        q = start(client, ms)
        assert callback(client, code="c", state=q["state"]).status_code == 303
    assert ms.jwks_calls == 1


def test_logout_ends_microsoft_session(client, ms):
    q = start(client, ms)
    callback(client, code="c", state=q["state"])
    r = client.post("/logout")
    assert r.status_code == 303
    loc = r.headers["location"]
    assert loc.startswith(f"https://login.microsoftonline.com/{TENANT}/oauth2/v2.0/logout")
    assert "post_logout_redirect_uri=http%3A%2F%2Ftestserver%2Flogin" in loc
    assert "Sign in" in client.get("/submit", follow_redirects=True).text


def test_instructor_via_sso(client, ms):
    ms.claims = {"preferred_username": "Prof@huntington.edu"}
    q = start(client, ms)
    callback(client, code="c", state=q["state"])
    assert client.get("/admin").status_code == 200


def test_configured_redirect_uri_is_used(tmp_path, ms):
    s = Settings(synovai_mode="mock", sso_mode="oidc", db_path=str(tmp_path / "t.db"), session_secret="x" * 20,
                 entra_tenant_id=TENANT, entra_client_id=CLIENT, entra_client_secret="shh",
                 entra_redirect_uri="https://bridge.example.edu/auth/callback")
    app = create_app(s, start_poller=False, entra_http=httpx.AsyncClient(transport=httpx.MockTransport(ms.handler)))
    with TestClient(app, follow_redirects=False) as c:
        loc = c.get("/sso/start").headers["location"]
    assert "redirect_uri=https%3A%2F%2Fbridge.example.edu%2Fauth%2Fcallback" in loc


@pytest.mark.parametrize("over,msg", [
    ({"entra_client_secret": ""}, "ENTRA_CLIENT_SECRET"),
    ({"entra_tenant_id": "huntington.edu"}, "GUID"),
    ({"entra_redirect_uri": "https://x/callback"}, "/auth/callback"),
    ({"session_secret": "change-me"}, "SESSION_SECRET"),
])
def test_config_validation(over, msg):
    base = dict(sso_mode="oidc", session_secret="x" * 20, entra_tenant_id=TENANT,
                entra_client_id=CLIENT, entra_client_secret="shh")
    base.update(over)
    with pytest.raises(RuntimeError, match=re.escape(msg)):
        Settings(**base).validate()


def test_dev_mode_has_no_sso_routes(settings):
    app = create_app(settings, start_poller=False)
    with TestClient(app) as c:
        assert c.get("/sso/start").status_code == 404
        assert c.get("/auth/callback").status_code == 404
