"""Per-student access codes (SSO_MODE=codes) and login rate limiting."""
import re
import sqlite3

import pytest
from fastapi.testclient import TestClient

from app import auth
from app.config import Settings
from app.main import create_app
from app.synovai import MockBackend
from tests.conftest import NAMES, rdkit_resolver

PROF = "prof@huntington.edu"
ADMIN_PW = "instructor-secret-pw"
S1 = "jdoe@huntington.edu"
S2 = "asmith@huntington.edu"


@pytest.fixture
def codes_app(tmp_path):
    s = Settings(
        synovai_mode="mock", sso_mode="codes", db_path=str(tmp_path / "t.db"),
        session_secret="a-long-session-secret", instructor_emails=[PROF],
        admin_login_password=ADMIN_PW, name_check="warn",
    )
    s.validate()
    app = create_app(s, mock_backend=MockBackend(), name_resolver=rdkit_resolver(NAMES), start_poller=False)
    with TestClient(app, follow_redirects=True) as c:
        yield c, app, s


def login(c, email, password):
    return c.post("/login", data={"email": email, "password": password})


def csrf_of(html: str) -> str:
    return re.search(r'name="csrf" value="([^"]+)"', html).group(1)


def extract_generated(html: str) -> dict[str, str]:
    return dict(re.findall(r'data-email="([^"]+)" data-code="([^"]+)"', html))


def test_code_generation_hashing_and_normalization():
    code = auth.generate_access_code()
    assert re.fullmatch(r"[A-HJ-NP-Z2-9]{4}-[A-HJ-NP-Z2-9]{4}", code)
    h = auth.hash_access_code(code)
    assert code not in h
    assert auth.verify_access_code(code, h)
    assert auth.verify_access_code(code.lower().replace("-", " "), h)
    assert not auth.verify_access_code("AAAA-BBBB", h)


def test_admin_generates_hashed_codes_and_student_signs_in(codes_app):
    c, app, s = codes_app
    # Instructor signs in with ADMIN_LOGIN_PASSWORD -> lands on /choose
    r = login(c, PROF, ADMIN_PW)
    assert r.status_code == 200 and "/choose" in str(r.url) and "Control Panel" in r.text
    csrf = csrf_of(r.text)

    # Generate codes for two students
    r = c.post("/admin/codes/generate", data={"csrf": csrf, "emails": f"{S1}\n{S2}, {S1}"})
    assert r.status_code == 200 and r.headers["cache-control"] == "no-store"
    gen = extract_generated(r.text)
    assert set(gen) == {S1, S2}

    # Plaintext codes are never stored in SQLite or audit log
    raw = open(s.db_path, "rb").read()
    con = sqlite3.connect(s.db_path)
    dump = "\n".join(con.iterdump())
    con.close()
    for code in gen.values():
        assert code.encode() not in raw and code not in dump
    assert all(code not in c.get("/admin/audit").text for code in gen.values())

    # Student cannot use admin password or another student's code
    student = TestClient(app, follow_redirects=True)
    assert login(student, S1, ADMIN_PW).status_code == 400
    assert login(student, S1, gen[S2]).status_code == 400

    # Student signs in with their own code (case- and dash-insensitive) -> lands on /start
    r = login(student, S1, gen[S1].lower().replace("-", ""))
    assert r.status_code == 200 and "/start" in str(r.url) and "Start your synthesis project" in r.text
    assert app.state.store.get_access_code(S1)["last_used_at"] is not None

    # Resetting the code immediately invalidates the student's existing session
    r = c.post("/admin/codes/reset", data={"csrf": csrf, "email": S1})
    new_code = extract_generated(r.text)[S1]
    assert new_code != gen[S1]
    assert "Sign in" in student.get("/submit").text
    assert login(student, S1, gen[S1]).status_code == 400
    assert login(student, S1, new_code).status_code == 200

    # Revoking the code immediately signs the student out
    c.post("/admin/codes/revoke", data={"csrf": csrf, "email": S1})
    assert "Sign in" in student.get("/submit").text


def test_login_rate_limiter_blocks_brute_force(codes_app):
    c, app, _ = codes_app
    app.state.login_limiter = auth.LoginLimiter(window_seconds=600, max_per_ip=10, max_per_email=3)
    for _ in range(3):
        assert login(c, S1, "WRONG-CODE").status_code == 400
    r = login(c, S1, "WRONG-CODE")
    assert r.status_code == 429 and "Too many failed sign-in attempts" in r.text


def test_config_validation_for_codes():
    with pytest.raises(RuntimeError, match="SESSION_SECRET"):
        Settings(sso_mode="codes", session_secret="change-me", admin_login_password="longpassword").validate()
    with pytest.raises(RuntimeError, match="ADMIN_LOGIN_PASSWORD"):
        Settings(sso_mode="codes", session_secret="a-long-secret").validate()
    Settings(sso_mode="codes", session_secret="a-long-secret", admin_login_password="longpassword").validate()
