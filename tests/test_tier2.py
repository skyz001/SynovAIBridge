"""Tier 2 read-only SynovAI features: toggleable Embed (#5), Lab Prep & GHS (#6),
Educational/Green Scoring (#7), Read-Only API key management, and Stockroom tab (#8).
"""
import csv
import io

from app.config import Settings
from tests.conftest import make_block
from tests.test_flow import login, paste, poll, sub_id
from tests.test_mode import PROF, STUDENT, env2, go_live  # noqa: F401


def _make_done_submission(c, app, clock, email=STUDENT, molecule="Benzocaine"):
    csrf = login(c, email)
    sid = sub_id(paste(c, csrf, make_block(molecule=molecule)))
    c.post(f"/confirm/{sid}", data={"route_steps": 4, "class_project": "mockproj001", "csrf": csrf})
    clock.t += 61
    poll(app)
    return sid, csrf


def test_read_key_not_in_repr():
    assert "myreadsecret" not in repr(Settings(synovai_read_key="myreadsecret"))


def test_tier2_feature_toggles_gate_admin_and_student_independently(env2):
    c, app, mock, real, keys, clock = env2
    sid, scsrf = _make_done_submission(c, app, clock)

    # Defaults: lab_prep & scored ON for both, embed OFF for both
    r = c.get(f"/status/{sid}")
    assert "Lab Prep &amp; PubChem GHS" in r.text and "Scoring Lens" in r.text
    assert "Interactive Tree" not in r.text
    assert c.post(f"/submissions/{sid}/embed", data={"csrf": scsrf}).status_code == 404
    assert c.get(f"/submissions/{sid}/lab-prep.json?route=1").status_code == 200
    assert c.get(f"/submissions/{sid}/scored.json?profile=educational").status_code == 200

    # Instructor enables embed + lab_prep for Admin ONLY, scored for Student ONLY
    pcsrf = login(c, PROF)
    r = c.post("/admin/tier2-features", data={
        "csrf": pcsrf,
        "feat_embed_admin": "1",
        "feat_embed_student": "",
        "feat_lab_prep_admin": "1",
        "feat_lab_prep_student": "",
        "feat_scored_admin": "",
        "feat_scored_student": "1",
    })
    assert "Saved feature toggles." in r.text
    assert app.state.store.setting("feat_embed_admin") == "1"
    assert app.state.store.setting("feat_embed_student") == "0"
    assert app.state.store.setting("feat_lab_prep_admin") == "1"
    assert app.state.store.setting("feat_lab_prep_student") == "0"
    assert app.state.store.setting("feat_scored_admin") == "0"
    assert app.state.store.setting("feat_scored_student") == "1"

    # Admin detail view sees embed + lab_prep, NOT scored
    r = c.get(f"/admin/submissions/{sid}")
    assert "Interactive Tree" in r.text and "Lab Prep &amp; PubChem GHS" in r.text
    assert "Scoring Lens" not in r.text
    emb = c.post(f"/submissions/{sid}/embed", data={"csrf": pcsrf}).json()
    assert emb["ok"] is True and emb["is_mock"] is True

    # Student status view sees ONLY scored; student gets 404 on embed and lab-prep
    scsrf = login(c, STUDENT)
    r = c.get(f"/status/{sid}")
    assert "Scoring Lens" in r.text
    assert "Interactive Tree" not in r.text and "Lab Prep &amp; PubChem GHS" not in r.text
    assert c.post(f"/submissions/{sid}/embed", data={"csrf": scsrf}).status_code == 404
    assert c.get(f"/submissions/{sid}/lab-prep.json?route=1").status_code == 404
    assert c.get(f"/submissions/{sid}/scored.json?profile=green").status_code == 200


def test_lab_prep_downloads_and_scored_filters(env2):
    c, app, mock, real, keys, clock = env2
    sid, _ = _make_done_submission(c, app, clock)

    # Lab Prep JSON + CSV + Markdown packet
    lp = c.get(f"/submissions/{sid}/lab-prep.json?route=2").json()
    assert lp["ok"] is True and lp["data"]["route_index"] == 2
    assert "PubChem GHS" in lp["data"]["hazards_markdown"]
    assert lp["data"]["shopping_list_enriched"]["solvents"]

    csv_resp = c.get(f"/submissions/{sid}/lab-prep.csv?route=1")
    assert csv_resp.status_code == 200 and "Acetic anhydride" in csv_resp.text
    md_resp = c.get(f"/submissions/{sid}/lab-prep.md?route=1")
    assert md_resp.status_code == 200 and "Bench Procedure" in md_resp.text and "PubChem GHS" in md_resp.text

    # Scoring Lens: green vs educational + hazard filter
    sc_green = c.get(f"/submissions/{sid}/scored.json?profile=green").json()
    assert sc_green["ok"] is True and sc_green["data"]["profile"]["id"] == "green"
    assert sc_green["data"]["ranked"][0]["originalRouteIndex"] == 1  # Route 2 wins on green

    sc_haz = c.get(f"/submissions/{sid}/scored.json?profile=educational&max_hazard=danger").json()
    assert len(sc_haz["data"]["excluded"]) == 1 and sc_haz["data"]["excluded"][0]["route_index"] == 2


def test_read_only_key_panel_lifecycle(env2):
    c, app, mock, real, keys, _ = env2
    pcsrf = login(c, PROF)

    r = c.post("/admin/synovai-read-key", data={"csrf": pcsrf, "key": "syn_ro_test_key_1234567890"})
    assert "ends in 7890" in r.text
    assert app.state.bridge.read_key() == "syn_ro_test_key_1234567890"

    r = c.post("/admin/synovai-read-key/check", data={"csrf": pcsrf})
    assert "SynovAI accepted the read-only key" in r.text

    r = c.post("/admin/synovai-read-key/clear", data={"csrf": pcsrf})
    assert "Read-only key removed" in r.text
    assert app.state.bridge.read_key() == ""


def test_stockroom_tab_convergence_and_csv_exports(env2):
    c, app, mock, real, keys, clock = env2
    sid1, _ = _make_done_submission(c, app, clock, molecule="Benzocaine")
    sid2, _ = _make_done_submission(c, app, clock, molecule="Acetaminophen")

    pcsrf = login(c, PROF)
    r = c.get("/admin/stockroom")
    assert r.status_code == 200 and "Class stockroom" in r.text
    assert "Benzocaine" in r.text and "Acetaminophen" in r.text

    # Run Library Convergence across both jobs
    r = c.post("/admin/stockroom/convergence", data={
        "csrf": pcsrf,
        "sub_ids": [str(sid1), str(sid2)],
        "min_fraction": "0.1",
        "scope": "finished",
    })
    assert "Analyzed 2 job(s):" in r.text and "shared precursor" in r.text

    # Export both convergence CSV and local starting-materials CSV
    c_csv = c.get("/admin/stockroom.csv?kind=convergence")
    assert c_csv.status_code == 200
    rows = list(csv.DictReader(io.StringIO(c_csv.text)))
    assert len(rows) >= 1 and rows[0]["smiles"]

    l_csv = c.get("/admin/stockroom.csv?kind=local&scope=finished")
    assert l_csv.status_code == 200
    lrows = list(csv.DictReader(io.StringIO(l_csv.text)))
    assert len(lrows) >= 1 and lrows[0]["project_count"]


def test_inline_health_json_and_admin_password_change(env2):
    c, app, mock, real, keys, _ = env2
    pcsrf = login(c, PROF)

    # Inline JSON health check (no redirect)
    r = c.post("/admin/synovai-health", data={"csrf": pcsrf, "next_url": "/admin"},
               headers={"Accept": "application/json"})
    assert r.status_code == 200
    body = r.json()
    assert body["ok"] is True and body["health"]["status"] == "ok" and "API ok" in body["message"]

    # Change personal admin password
    r = c.post("/admin/account/password", data={
        "csrf": pcsrf, "current_password": "", "new_password": "short", "confirm_password": "short",
    })
    assert "at least 8 characters" in r.text

    r = c.post("/admin/account/password", data={
        "csrf": pcsrf, "current_password": "", "new_password": "MyNewSecret#2026", "confirm_password": "MyNewSecret#2026",
    })
    assert "password has been updated" in r.text
    assert app.state.store.get_admin_password(PROF) is not None

    # Sign out and verify new password works while wrong case/old password fails
    c.post("/logout")
    r_bad = c.post("/login", data={"email": PROF, "password": "mynewsecret#2026"})
    assert r_bad.status_code == 400
    r_ok = c.post("/login", data={"email": PROF, "password": "MyNewSecret#2026"})
    assert "/choose" in str(r_ok.url)
    assert "Control Panel" in r_ok.text and "Student Project Submission" in r_ok.text

    # Regular students still land directly on /submit (and /choose redirects them to /submit)
    login(c, STUDENT)
    assert "/submit" in str(c.get("/choose").url)

