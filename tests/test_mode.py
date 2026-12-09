"""Test mode / publish mode switch and the SynovAI class key in the control panel."""
import logging
import re
import secrets
import sqlite3

import pytest
from fastapi.testclient import TestClient

from app.main import create_app
from app.secretbox import SecretBox
from app.synovai import MockBackend
from tests.conftest import NAMES, make_block, rdkit_resolver
from tests.test_flow import Clock, login, paste, poll, sub_id

PROF = "prof@huntington.edu"
STUDENT = "jdoe@huntington.edu"


def fake_key() -> str:
    return "syn_" + secrets.token_urlsafe(30)


@pytest.fixture
def env2(settings):
    """App with a simulator for test mode and a second simulator standing in for the real SynovAI."""
    clock = Clock()
    mock = MockBackend(job_seconds=60, clock=clock)
    real = MockBackend(job_seconds=60, clock=clock)
    keys = []

    def factory(key):
        keys.append(key)
        return real

    app = create_app(settings, mock_backend=mock, name_resolver=rdkit_resolver(NAMES), start_poller=False,
                     live_backend_factory=factory)
    app.state.store.set_setting("run_tool", "predict_route")
    with TestClient(app, follow_redirects=True) as c:
        yield c, app, mock, real, keys, clock


def save_key(c, csrf, key):
    return c.post("/admin/synovai-key", data={"csrf": csrf, "key": key})


def set_mode(c, csrf, mode, confirm="1"):
    return c.post("/admin/mode", data={"csrf": csrf, "mode": mode, "confirm": confirm})


def go_live(c, key=None):
    csrf = login(c, PROF)
    save_key(c, csrf, key or fake_key())
    r = set_mode(c, csrf, "live")
    assert "Publish mode is on" in r.text
    return csrf


# ---------------------------------------------------------------- encryption
def test_secretbox_round_trip_and_wrong_secret():
    key = fake_key()
    box = SecretBox("one-long-server-secret")
    token = box.encrypt(key)
    assert key not in token and box.decrypt(token) == key
    assert SecretBox("another-server-secret").decrypt(token) is None
    assert box.decrypt(token[:-4] + "AAAA") is None  # tampered


# ---------------------------------------------------------------- key handling
def test_key_saved_encrypted_and_never_shown(env2, settings, caplog):
    c, app, *_ = env2
    caplog.set_level(logging.DEBUG)
    key = fake_key()
    csrf = login(c, PROF)
    r = save_key(c, csrf, "  " + key + "\n")
    assert f"ends in {key[-4:]}" in r.text and key not in r.text
    assert app.state.bridge.class_key() == key

    page = c.get("/admin")
    assert key not in page.text and f"••••{key[-4:]}" in page.text
    assert 'name="key"' in page.text and "value=" not in re.search(r'<input type="password"[^>]*>', page.text).group(0)
    assert page.headers["cache-control"] == "no-store"
    assert key not in c.get("/admin/audit").text

    raw = open(settings.db_path, "rb").read()
    con = sqlite3.connect(settings.db_path)
    dump = "\n".join(con.iterdump())
    assert key not in dump and key.encode() not in raw
    assert key not in caplog.text


def test_key_needs_admin_and_csrf(env2):
    c, app, *_ = env2
    csrf = login(c, STUDENT)
    assert save_key(c, csrf, fake_key()).status_code == 403
    assert set_mode(c, csrf, "live").status_code == 403
    login(c, PROF)
    assert save_key(c, "wrong", fake_key()).status_code == 400
    assert app.state.store.get_secret("synovai_class_key") is None


def test_rejects_junk_key(env2):
    c, app, *_ = env2
    csrf = login(c, PROF)
    assert "look like a SynovAI class key" in save_key(c, csrf, "too short").text
    assert "look like a SynovAI class key" in save_key(c, csrf, "has spaces in the middle of it ok").text
    assert app.state.store.get_secret("synovai_class_key") is None


def test_replace_and_clear_key(env2):
    c, app, *_ = env2
    csrf = login(c, PROF)
    first, second = fake_key(), fake_key()
    save_key(c, csrf, first)
    r = save_key(c, csrf, second)
    assert app.state.bridge.class_key() == second and "Replace key" in r.text
    actions = [e["action"] for e in app.state.store.audit_entries()]
    assert actions[:2] == ["replace_key", "save_key"]
    r = c.post("/admin/synovai-key/clear", data={"csrf": csrf})
    assert "Key removed" in r.text and app.state.bridge.class_key() == ""


def test_env_key_wins(env2, settings):
    c, app, *_ = env2
    env_key = fake_key()
    settings.synovai_class_key = env_key
    csrf = login(c, PROF)
    r = save_key(c, csrf, fake_key())
    assert "server's environment" in r.text and app.state.store.get_secret("synovai_class_key") is None
    page = c.get("/admin")
    assert f"••••{env_key[-4:]}" in page.text and env_key not in page.text and 'name="key"' not in page.text
    assert app.state.bridge.class_key() == env_key


def test_check_key(env2):
    c, app, mock, real, keys, _ = env2
    key = fake_key()
    csrf = login(c, PROF)
    save_key(c, csrf, key)
    r = c.post("/admin/synovai-key/check", data={"csrf": csrf})
    assert "SynovAI accepted the key" in r.text
    assert keys == [key] and real.calls == [("GET", "/class/projects")] and mock.calls == []


# ---------------------------------------------------------------- mode switch
def test_publish_needs_key_and_confirmation(env2):
    c, app, *_ = env2
    csrf = login(c, PROF)
    assert "Save the SynovAI class key first" in set_mode(c, csrf, "live").text
    save_key(c, csrf, fake_key())
    assert "Tick the box" in set_mode(c, csrf, "live", confirm="").text
    assert app.state.bridge.mode == "mock"
    assert "Publish mode is on" in set_mode(c, csrf, "live").text
    assert app.state.bridge.mode == "live"
    assert "set_mode" in [e["action"] for e in app.state.store.audit_entries()]


def test_banner_and_test_controls_follow_mode(env2):
    c, app, *_ = env2
    login(c, PROF)
    assert "runs are simulated" in c.get("/submit").text and c.get("/dev/mock").status_code == 200
    csrf = go_live(c)
    page = c.get("/submit").text
    assert "runs go to the real SynovAI" in page and "test controls" not in page
    assert c.get("/dev/mock").status_code == 404
    assert c.get("/health").json()["synovai_mode"] == "live"
    set_mode(c, csrf, "mock")
    assert app.state.bridge.mode == "mock" and c.get("/dev/mock").status_code == 200


def test_runs_go_to_the_side_they_were_made_on(env2):
    c, app, mock, real, keys, clock = env2
    csrf = login(c, STUDENT)
    test_sid = sub_id(paste(c, csrf, make_block()))
    c.post(f"/confirm/{test_sid}", data={"route_steps": 4, "class_project": "mockproj001", "csrf": csrf})
    assert len(mock.jobs) == 1 and real.calls == []

    clock.t += 1
    pcsrf = go_live(c)
    c.post("/admin/pilot", data={"csrf": pcsrf, "add": STUDENT})
    csrf = login(c, STUDENT)
    live_sid = sub_id(paste(c, csrf, make_block()))
    c.post(f"/confirm/{live_sid}", data={"route_steps": 4, "class_project": "mockproj001", "csrf": csrf})
    store = app.state.store
    assert store.get(test_sid)["run_mode"] == "mock" and store.get(live_sid)["run_mode"] == "live"
    assert len(real.jobs) == 1 and len(mock.jobs) == 1

    clock.t += 62
    poll(app)  # each run is checked where it was made
    assert store.get(test_sid)["status"] == "done" and store.get(live_sid)["status"] == "done"
    assert "simulated run from test mode" in c.get(f"/status/{test_sid}").text
    assert "simulated run" not in c.get(f"/status/{live_sid}").text


def test_draft_from_other_mode_must_be_pasted_again(env2):
    c, app, mock, real, *_ = env2
    pcsrf = login(c, PROF)
    sid = sub_id(paste(c, pcsrf, make_block(email=PROF)))
    pcsrf = go_live(c)  # signing in again keeps the draft
    r = c.post(f"/confirm/{sid}", data={"route_steps": 4, "class_project": "mockproj001", "csrf": pcsrf})
    assert r.status_code == 409 and "switched between test mode and publish mode" in r.text
    assert app.state.store.get(sid)["status"] == "cancelled"
    assert mock.jobs == {} and real.jobs == {}


def test_clearing_key_in_publish_mode_returns_to_test(env2):
    c, app, *_ = env2
    csrf = go_live(c)
    r = c.post("/admin/synovai-key/clear", data={"csrf": csrf})
    assert "back in test mode" in r.text and app.state.bridge.mode == "mock"


def test_changed_secret_falls_back_to_test_mode(settings, tmp_path):
    key = fake_key()
    app = create_app(settings, mock_backend=MockBackend(), start_poller=False,
                     live_backend_factory=lambda k: MockBackend())
    with TestClient(app, follow_redirects=True) as c:
        go_live(c, key)
    settings.session_secret = "a-different-secret"
    app = create_app(settings, mock_backend=MockBackend(), start_poller=False,
                     live_backend_factory=lambda k: MockBackend())
    with TestClient(app, follow_redirects=True) as c:
        bridge = app.state.bridge
        assert bridge.chosen_mode == "live" and bridge.mode == "mock" and bridge.live_blocked
        login(c, PROF)
        page = c.get("/admin").text
        assert "can't be unlocked" in page and key[-4:] not in page


def test_kek_overrides_session_secret(settings):
    settings.key_encryption_key = "k" * 32
    app = create_app(settings, mock_backend=MockBackend(), start_poller=False)
    assert app.state.bridge.kek_source == "KEY_ENCRYPTION_KEY"


# ---------------------------------------------------------------- sign-in in publish mode
def test_publish_mode_test_signin_only_for_invited(env2):
    c, app, *_ = env2
    pcsrf = go_live(c)
    other = "asmith@huntington.edu"
    r = c.post("/login", data={"email": other})
    assert r.status_code == 400 and "invited emails" in r.text

    assert c.post("/login", data={"email": STUDENT}).status_code == 400  # fine in test mode, not now
    pcsrf = login(c, PROF)
    c.post("/admin/pilot", data={"csrf": pcsrf, "add": f"{other}, {STUDENT}"})
    assert c.post("/login", data={"email": other}).status_code == 200

    # removing someone signs them out at their next page
    login(c, STUDENT)
    login_prof = TestClient(app, follow_redirects=True)
    pc = login(login_prof, PROF)
    login_prof.post("/admin/pilot", data={"csrf": pc, "remove": STUDENT})
    assert "Sign in" in c.get("/submit").text and "Submit your project molecule" not in c.get("/submit").text


def test_signed_in_student_is_signed_out_when_publishing(env2):
    c, app, *_ = env2
    student = TestClient(app, follow_redirects=True)
    login(student, STUDENT)
    assert "Submit your project molecule" in student.get("/submit").text
    go_live(c)
    assert "Submit your project molecule" not in student.get("/submit").text
