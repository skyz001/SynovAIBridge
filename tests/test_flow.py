"""End-to-end through the web app with fake SSO and mock SynovAI."""
import asyncio
import re

import pytest
from fastapi.testclient import TestClient

from app import poller
from app.main import create_app
from app.synovai import MockBackend
from tests.conftest import NAMES, make_block, rdkit_resolver


class Clock:
    t = 1_000_000.0

    def __call__(self):
        return self.t


@pytest.fixture
def env(settings):
    clock = Clock()
    mock = MockBackend(job_seconds=60, allowed_lengths=[2, 4, 7], runs_per_student=2, clock=clock)
    app = create_app(settings, mock_backend=mock, name_resolver=rdkit_resolver(NAMES), start_poller=False)
    app.state.store.set_setting("run_tool", "predict_route")
    with TestClient(app, follow_redirects=True) as c:
        yield c, app, mock, clock


@pytest.fixture
def ss_env(settings):
    """App with default settings (SuperSample run method)."""
    clock = Clock()
    mock = MockBackend(job_seconds=60, allowed_lengths=[2, 4, 7], runs_per_student=2,
                       super_sample_per_student=1, clock=clock)
    app = create_app(settings, mock_backend=mock, name_resolver=rdkit_resolver(NAMES), start_poller=False)
    with TestClient(app, follow_redirects=True) as c:
        yield c, app, mock, clock


def login(c, email="jdoe@huntington.edu"):
    r = c.post("/login", data={"email": email})
    assert r.status_code == 200
    return re.search(r'name="csrf" value="([^"]+)"', r.text).group(1)


def paste(c, csrf, block):
    return c.post("/submit", data={"block": block, "csrf": csrf})


def sub_id(r):
    return int(re.search(r"/(?:confirm|status)/(\d+)", str(r.url)).group(1))


def poll(app):
    s = app.state
    asyncio.run(poller.poll_once(s.store, s.bridge, 0, 0))


def test_requires_login(env):
    c, *_ = env
    r = c.get("/submit")
    assert "Sign in" in r.text


def test_happy_path_to_approved(env):
    c, app, mock, clock = env
    csrf = login(c)
    r = paste(c, csrf, make_block())
    assert "/confirm/" in str(r.url) and "Submit to SynovAI" in r.text and "Matches name" in r.text
    sid = sub_id(r)
    assert mock.calls == [("GET", "/class/projects")]  # pre-check only, nothing submitted

    r = c.post(f"/confirm/{sid}", data={"route_steps": 4, "class_project": "mockproj001", "csrf": csrf})
    assert "/status/" in str(r.url) and "Queued" in r.text
    assert ("POST", "/execute") in mock.calls

    # double submit is a no-op
    c.post(f"/confirm/{sid}", data={"route_steps": 4, "class_project": "mockproj001", "csrf": csrf})
    assert len(mock.jobs) == 1

    clock.t += 30; poll(app)
    assert app.state.store.get(sid)["status"] == "running"
    clock.t += 31; poll(app)
    s = app.state.store.get(sid)
    assert s["status"] == "done" and s["view_url"]

    mock.approve("jdoe@huntington.edu"); poll(app)
    assert app.state.store.get(sid)["status"] == "approved"
    assert "Approved by instructor" in c.get(f"/status/{sid}").text


def test_email_must_match_sso(env):
    c, _, mock, _ = env
    csrf = login(c, "someoneelse@huntington.edu")
    r = paste(c, csrf, make_block())
    assert r.status_code == 400 and "only submit your own block" in r.text
    assert mock.calls == []


def test_block_without_student_email_uses_signed_in_email(env):
    c, app, mock, _ = env
    csrf = login(c, "jdoe@huntington.edu")
    r = paste(c, csrf, make_block(email=None))
    assert "/confirm/" in str(r.url)
    sid = sub_id(r)
    r = c.post(f"/confirm/{sid}", data={"route_steps": 4, "class_project": "mockproj001", "csrf": csrf})
    assert "/status/" in str(r.url)
    s = app.state.store.get(sid)
    assert s["sso_email"] == "jdoe@huntington.edu"
    assert s["block_email"] == ""
    assert ("POST", "/execute") in mock.calls
    assert next(iter(mock.jobs.values())).email == "jdoe@huntington.edu"


def test_parse_errors_shown_and_nothing_sent(env):
    c, _, mock, _ = env
    csrf = login(c)
    r = paste(c, csrf, make_block(steps="nine"))
    assert r.status_code == 400 and "ROUTE_STEPS" in r.text and mock.calls == []


def test_name_mismatch_blocks(env):
    c, _, mock, _ = env
    csrf = login(c)
    r = paste(c, csrf, make_block(name="aspirin"))
    assert r.status_code == 400 and "doesn&#39;t match the molecule name" in r.text and mock.calls == []


def test_not_enrolled(env):
    c, *_ = env
    csrf = login(c, "notenrolled@huntington.edu")
    r = paste(c, csrf, make_block(email="notenrolled@huntington.edu"))
    assert r.status_code == 400 and "isn&#39;t enrolled" in r.text


def test_disallowed_length_must_be_changed(env):
    c, _, mock, _ = env
    csrf = login(c)
    r = paste(c, csrf, make_block(steps="3"))
    assert "Route length 3 isn&#39;t allowed" in r.text
    sid = sub_id(r)
    r = c.post(f"/confirm/{sid}", data={"route_steps": 3, "class_project": "mockproj001", "csrf": csrf})
    assert r.status_code == 400 and ("POST", "/execute") not in mock.calls


def test_refused_by_safety(env):
    c, app, *_ = env
    csrf = login(c)
    r = paste(c, csrf, make_block(name="blocked thing", smiles="CCO"))
    sid = sub_id(r)
    r = c.post(f"/confirm/{sid}", data={"route_steps": 4, "class_project": "mockproj001", "csrf": csrf})
    assert "Not accepted by SynovAI" in r.text and "block list" in r.text
    assert app.state.store.get(sid)["status"] == "refused"


def test_busy_is_retried_automatically(env):
    c, app, mock, _ = env
    csrf = login(c)
    sid = sub_id(paste(c, csrf, make_block(name="busy molecule", smiles="CCO")))
    r = c.post(f"/confirm/{sid}", data={"route_steps": 4, "class_project": "mockproj001", "csrf": csrf})
    assert app.state.store.get(sid)["status"] == "queued"
    assert [x for x in mock.calls if x[0] == "POST"] == [("POST", "/execute")] * 2


def test_run_limit(env):
    c, app, mock, _ = env
    csrf = login(c)
    for _ in range(2):
        sid = sub_id(paste(c, csrf, make_block()))
        c.post(f"/confirm/{sid}", data={"route_steps": 4, "class_project": "mockproj001", "csrf": csrf})
    r = paste(c, csrf, make_block())
    assert r.status_code == 400 and "no route-prediction runs left" in r.text


def test_two_projects_student_picks(env):
    c, app, mock, _ = env
    email = "twoprojects@huntington.edu"
    csrf = login(c, email)
    r = paste(c, csrf, make_block(email=email))
    assert "<select name=\"class_project\"" in r.text
    sid = sub_id(r)
    c.post(f"/confirm/{sid}", data={"route_steps": 4, "class_project": "mockproj002", "csrf": csrf})
    assert app.state.store.get(sid)["class_project"] == "mockproj002"


def test_failed_run(env):
    c, app, mock, clock = env
    csrf = login(c)
    sid = sub_id(paste(c, csrf, make_block(name="failrun", smiles="CCO")))
    c.post(f"/confirm/{sid}", data={"route_steps": 4, "class_project": "mockproj001", "csrf": csrf})
    clock.t += 61; poll(app)
    s = app.state.store.get(sid)
    assert s["status"] == "failed" and "No routes" in s["error_text"]


def test_csrf_required(env):
    c, *_ = env
    login(c)
    r = c.post("/submit", data={"block": make_block(), "csrf": "wrong"})
    assert r.status_code == 400


def test_other_student_cannot_view(env):
    c, *_ = env
    csrf = login(c)
    sid = sub_id(paste(c, csrf, make_block()))
    login(c, "other@huntington.edu")
    assert c.get(f"/confirm/{sid}").status_code == 404


def test_instructor_sees_transcript(env):
    c, *_ = env
    csrf = login(c)
    sid = sub_id(paste(c, csrf, make_block()))
    c.post(f"/confirm/{sid}", data={"route_steps": 4, "class_project": "mockproj001", "csrf": csrf})
    assert c.get("/admin").status_code == 403
    assert c.get(f"/admin/submissions/{sid}").status_code == 403
    login(c, "prof@huntington.edu")
    r = c.get(f"/instructor/{sid}")  # old link still works
    assert "/admin/submissions/" in str(r.url)
    assert "Transcript" in r.text and "Maybe a local anesthetic" in r.text


def test_poller_leaves_reserve(env):
    c, app, mock, clock = env
    app.state.bridge.client.limiter.per_minute = 12  # only 2 above the reserve
    csrf = login(c)  # 0 calls
    sid = sub_id(paste(c, csrf, make_block()))  # 1
    c.post(f"/confirm/{sid}", data={"route_steps": 4, "class_project": "mockproj001", "csrf": csrf})  # 2
    before = len(mock.calls)
    poll(app)
    assert len(mock.calls) == before  # 12 - 2 = 10 available = reserve -> poller backs off


def test_key_not_in_repr():
    from app.config import Settings
    assert "supersecret" not in repr(Settings(synovai_class_key="supersecret"))


def test_test_password_required_when_set(settings):
    settings.test_login_password = "letmein123"
    app = create_app(settings, mock_backend=MockBackend(), start_poller=False)
    with TestClient(app, follow_redirects=True) as c:
        assert 'name="password"' in c.get("/login").text
        r = c.post("/login", data={"email": "jdoe@huntington.edu", "password": "nope"})
        assert r.status_code == 400 and "Wrong test password" in r.text
        r = c.post("/login", data={"email": "jdoe@huntington.edu", "password": "letmein123"})
        assert "/start" in str(r.url) and "Start your synthesis project" in r.text


def test_public_deploy_needs_password_and_secret(tmp_path):
    from app.config import Settings
    s = Settings(public=True, session_secret="change-me", db_path=str(tmp_path / "p.db"))
    with pytest.raises(RuntimeError, match="SESSION_SECRET"):
        s.validate()
    s.session_secret = "a-long-random-secret"
    with pytest.raises(RuntimeError, match="TEST_LOGIN_PASSWORD"):
        s.validate()
    s.test_login_password = "letmein123"
    s.validate()


def test_route_explainer_after_success(env):
    c, app, mock, clock = env
    csrf = login(c)
    sid = sub_id(paste(c, csrf, make_block()))
    c.post(f"/confirm/{sid}", data={"route_steps": 4, "class_project": "mockproj001", "csrf": csrf})
    assert "Routes from SynovAI" not in c.get(f"/status/{sid}").text  # nothing until the run is done
    clock.t += 61; poll(app)
    calls_before = len(mock.calls)
    r = c.get(f"/status/{sid}")
    assert "Routes from SynovAI" in r.text and "Step 1: Mock acetylation" in r.text
    assert "top pick" in r.text and "acetic anhydride" in r.text and "85% ± 10%" in r.text
    assert 'http-equiv="refresh"' not in r.text  # don't collapse routes the student opened
    assert len(mock.calls) == calls_before  # rendering never calls SynovAI
    img = c.get("/mol.svg", params={"s": "CCO"})
    assert img.status_code == 200 and img.headers["content-type"].startswith("image/svg+xml") and "<svg" in img.text
    assert c.get("/mol.svg", params={"s": "not a smiles(("}).status_code == 404
    mock.approve("jdoe@huntington.edu"); poll(app)
    assert "Routes from SynovAI" in c.get(f"/status/{sid}").text  # still shown once approved


def test_route_flags_shown_to_student_and_instructor(env):
    import json
    c, app, mock, clock = env
    csrf = login(c)
    sid = sub_id(paste(c, csrf, make_block()))
    route = {"smiles": "Nc1ccccc1", "children": [{"smiles": "O=[N+]([O-])c1ccccc1"}],
             "reference_metadata": {"rxn_type": "Nitrotoamino", "top_reagent": ["[Pd]"], "top_solvent": ["CO"],
                                    "est_yield": 90, "std_yield": 5}}
    app.state.store.update(sid, status="done", job_result=json.dumps({"path_dicts": [route], "max_conf_idx": 0}))
    r = c.get(f"/status/{sid}")
    assert "Hydrogen gas (catalytic hydrogenation)" in r.text and "Dr. Baker will review" in r.text
    assert "Nitro to amine reduction" in r.text
    login(c, "prof@huntington.edu")
    r = c.get(f"/admin/submissions/{sid}")
    assert "Routes from SynovAI" in r.text and "Hydrogen gas (catalytic hydrogenation)" in r.text


def test_mol_image_needs_login(env):
    c, app, mock, clock = env
    r = c.get("/mol.svg", params={"s": "CCO"}, follow_redirects=False)
    assert r.status_code in (303, 401, 403)


def test_super_sample_default_flow_and_limit(ss_env):
    c, app, mock, clock = ss_env
    assert app.state.store.setting("run_tool") == "super_sample"
    # Instructor restricts SuperSample sweep to 2 and 4 steps
    pcsrf = login(c, "prof@huntington.edu")
    c.post("/admin/run-tool", data={"csrf": pcsrf, "run_tool": "super_sample", "super_sample_lengths": "4, 2"})
    assert app.state.store.setting("super_sample_lengths") == "2,4"

    csrf = login(c)
    # Route length 3 is not in [2, 4, 7], but SuperSample sweeps instructor-configured lengths without warning.
    r = paste(c, csrf, make_block(steps="3"))
    assert "/confirm/" in str(r.url) and "SuperSample" in r.text and "1 SuperSample run(s) left" in r.text
    assert "2, 4 steps" in r.text and "isn&#39;t allowed" not in r.text
    assert "Open in MolView" in r.text and "Copy SMILES" in r.text
    sid = sub_id(r)

    # Submit SuperSample (server enforces configured lengths [2, 4])
    r = c.post(f"/confirm/{sid}", data={"class_project": "mockproj001", "csrf": csrf})
    assert "/status/" in str(r.url) and "SuperSample" in r.text and "2, 4 steps" in r.text
    assert "usually takes several minutes" in r.text and "elapsed:" in r.text
    assert "Open in MolView" in r.text and "Copy SMILES" in r.text
    job = next(iter(mock.jobs.values()))
    assert job.tool == "super_sample" and job.lengths == [2, 4]
    sub = app.state.store.get(sid)
    assert sub["run_tool"] == "super_sample" and sub["lengths"] == "2,4"

    # Only 1 SuperSample run allowed per student
    r = paste(c, csrf, make_block())
    assert r.status_code == 400 and "no SuperSample runs left" in r.text

    clock.t += 61
    poll(app)
    assert app.state.store.get(sid)["status"] == "done"
