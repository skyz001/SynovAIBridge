"""Tests for student landing page + BoodleBox link, standardized group dropdowns, Check All enrollment, and custom SVG icons."""
import re

from fastapi.testclient import TestClient

from app.main import create_app
from app.store import normalize_group
from app.synovai import MockBackend
from tests.conftest import NAMES, rdkit_resolver

PROF = "prof@huntington.edu"
STUDENT_OK = "jdoe@huntington.edu"
STUDENT_MISSING = "notenrolled@huntington.edu"


def login(c, email):
    r = c.post("/login", data={"email": email})
    assert r.status_code == 200
    return r, re.search(r'name="csrf" value="([^"]+)"', r.text).group(1)


def test_student_landing_and_editable_boodlebox_link(settings):
    app = create_app(settings, mock_backend=MockBackend(), name_resolver=rdkit_resolver(NAMES), start_poller=False)
    with TestClient(app, follow_redirects=True) as c:
        # Student lands on /start first after sign-in
        r, _ = login(c, STUDENT_OK)
        assert "/start" in str(r.url)
        assert "Chat with the BoodleBox Bot" in r.text
        assert "Go to Submission Page" in r.text
        assert "Open BoodleBox Bot" not in r.text  # not set yet

        # Instructor configures BoodleBox bot URL in control panel
        _, pcsrf = login(c, PROF)
        r_bad = c.post("/admin/settings", data={
            "csrf": pcsrf, "submissions_open": "1", "boodlebox_url": "javascript:alert(1)",
        })
        assert "must start with https://" in r_bad.text
        assert app.state.store.setting("boodlebox_url") == ""

        bot_url = "https://box.boodle.ai/a/@CH264Mentor"
        r_ok = c.post("/admin/settings", data={
            "csrf": pcsrf, "submissions_open": "1", "boodlebox_url": bot_url,
        })
        assert "Saved." in r_ok.text
        assert app.state.store.setting("boodlebox_url") == bot_url

        # Student now sees clickable BoodleBox button on /start and /submit
        r_st, _ = login(c, STUDENT_OK)
        assert "/start" in str(r_st.url)
        assert f'href="{bot_url}"' in r_st.text
        assert "Open BoodleBox Bot" in r_st.text
        assert f'href="{bot_url}"' in c.get("/submit").text


def test_group_normalization_and_dropdowns(settings):
    assert normalize_group("3") == "Group 3"
    assert normalize_group("group  2") == "Group 2"
    assert normalize_group("Group 1") == "Group 1"
    assert normalize_group("") == ""

    app = create_app(settings, mock_backend=MockBackend(), name_resolver=rdkit_resolver(NAMES), start_poller=False)
    with TestClient(app, follow_redirects=True) as c:
        _, pcsrf = login(c, PROF)
        # Bare number posted via form gets normalized cleanly
        c.post("/admin/students/group", data={"csrf": pcsrf, "email": STUDENT_OK, "group": "3"})
        assert app.state.store.get_student_group(STUDENT_OK) == "Group 3"

        # Dashboard and Students use <select> dropdowns and never print "Group: Group 3"
        dash = c.get("/admin").text
        assert '<select id="grp-input"' in dash
        st = c.get("/admin/students").text
        assert "Group: Group" not in st
        assert "Group 3 · edit" in st
        assert '<select id="roster-group"' in st


def test_check_all_enrollment_and_tooltips(settings):
    app = create_app(settings, mock_backend=MockBackend(), name_resolver=rdkit_resolver(NAMES), start_poller=False)
    with TestClient(app, follow_redirects=True) as c:
        _, pcsrf = login(c, PROF)
        # Put both an enrolled student and an unenrolled student on the roster
        c.post("/admin/codes/generate", data={"csrf": pcsrf, "emails": f"{STUDENT_OK}\n{STUDENT_MISSING}"})

        # Before running Check All, per-row Check SynovAI buttons are gone and status is Unchecked
        before = c.get("/admin/students").text
        assert "Check all SynovAI" in before
        assert "/admin/students/check\"" not in before
        assert "Unchecked" in before

        # Click Check all SynovAI
        r = c.post("/admin/students/check-all", data={"csrf": pcsrf})
        assert r.status_code == 200
        assert "Checked 2 student(s)" in r.text
        assert "1 enrolled, 1 not enrolled" in r.text
        assert "enroll-badge ok" in r.text
        assert "enroll-badge bad" in r.text
        assert "Enrolled in CH 264 Organic Chemistry II (mock)" in r.text
        assert "Not enrolled in SynovAI" in r.text


def test_custom_svg_icons_served(settings):
    app = create_app(settings, mock_backend=MockBackend(), name_resolver=rdkit_resolver(NAMES), start_poller=False)
    with TestClient(app, follow_redirects=True) as c:
        r1 = c.get("/static/brand-icon.svg")
        r2 = c.get("/static/brand-icon-topbar.svg")
        assert r1.status_code == 200 and "<svg" in r1.text and "prefers-color-scheme: dark" in r1.text
        assert r2.status_code == 200 and "<svg" in r2.text
        login_html = c.get("/login").text
        assert "/static/brand-icon.svg" in login_html
        assert "/static/brand-icon-topbar.svg" in login_html
