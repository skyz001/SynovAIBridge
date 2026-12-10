"""Instructor control panel."""
import csv
import io
import re

from tests.conftest import make_block
from tests.test_flow import env, login, paste, poll, sub_id  # noqa: F401  (env is a fixture)

PROF = "prof@huntington.edu"


def submit(c, csrf, **kw):
    sid = sub_id(paste(c, csrf, make_block(**kw)))
    c.post(f"/confirm/{sid}", data={"route_steps": 4, "class_project": "mockproj001", "csrf": csrf})
    return sid


def save_settings(c, csrf, **kw):
    data = {"csrf": csrf, "current_group": "Group 1", "submissions_open": "1",
            "closed_message": "Paused for now.", "group_mismatch": "warn"}
    data.update(kw)
    return c.post("/admin/settings", data=data)


def test_block_without_group_uses_panel_group(env):
    c, app, *_ = env
    csrf = login(c)
    sid = submit(c, csrf, group=None)
    s = app.state.store.get(sid)
    assert s["bridge_group"] == "Group 1" and s["block_group"] == "" and s["status"] == "queued"


def test_panel_group_wins_over_block_group(env):
    c, app, *_ = env
    pcsrf = login(c, PROF)
    save_settings(c, pcsrf, current_group="Group 2")
    csrf = login(c, "jdoe-group2@huntington.edu")
    r = paste(c, csrf, make_block(email="jdoe-group2@huntington.edu", group="Group 7"))
    assert "Group 7" not in r.text  # the block's group is ignored for students
    s = app.state.store.get(sub_id(r))
    assert s["bridge_group"] == "Group 2" and s["block_group"] == "Group 7"


def test_group_mismatch_warns_or_blocks(env):
    c, app, *_ = env
    pcsrf = login(c, PROF)
    save_settings(c, pcsrf, current_group="Group 1")
    csrf = login(c, "kim-group2@huntington.edu")
    r = paste(c, csrf, make_block(email="kim-group2@huntington.edu"))
    assert "/confirm/" in str(r.url) and "SynovAI has you in Group 2" in r.text

    pcsrf = login(c, PROF)
    save_settings(c, pcsrf, group_mismatch="block")
    csrf = login(c, "kim-group2@huntington.edu")
    r = paste(c, csrf, make_block(email="kim-group2@huntington.edu"))
    assert r.status_code == 400 and "Only Group 1 is submitting" in r.text


def test_pause_stops_paste_and_confirm(env):
    c, app, mock, _ = env
    csrf = login(c)
    sid = sub_id(paste(c, csrf, make_block()))  # draft made while open
    pcsrf = login(c, PROF)
    save_settings(c, pcsrf, submissions_open="0", closed_message="Back on Monday.")
    csrf = login(c)
    assert "Back on Monday." in c.get("/submit").text
    r = paste(c, csrf, make_block())
    assert r.status_code == 409 and "Back on Monday." in r.text
    r = c.post(f"/confirm/{sid}", data={"route_steps": 4, "class_project": "mockproj001", "csrf": csrf})
    assert r.status_code == 409 and ("POST", "/execute") not in mock.calls
    audit = app.state.store.audit_entries()
    assert audit[0]["action"] == "settings" and "submissions_open" in audit[0]["detail"]


def test_list_filters_search_and_csv(env):
    c, app, mock, clock = env
    csrf = login(c)
    a = submit(c, csrf)
    b = submit(c, csrf, name="failrun", smiles="CCO")
    clock.t += 61
    poll(app)
    login(c, PROF)
    r = c.get("/admin/submissions")
    assert f"/admin/submissions/{a}" in r.text and f"/admin/submissions/{b}" in r.text
    r = c.get("/admin/submissions?status=attention")
    assert f"/admin/submissions/{b}" in r.text and f">{a}</a>" not in r.text
    r = c.get("/admin/submissions?q=procaine")
    assert f">{a}</a>" in r.text and f">{b}</a>" not in r.text
    r = c.get("/admin/submissions.csv?status=finished")
    rows = list(csv.DictReader(io.StringIO(r.text)))
    assert r.headers["content-type"].startswith("text/csv")
    assert [int(x["id"]) for x in rows] == [a] and "Maybe a local anesthetic" in rows[0]["transcript"]
    assert rows[0]["bridge_group"] == "Group 1"


def test_csv_blocks_formula_injection(env):
    c, app, *_ = env
    csrf = login(c)
    sid = submit(c, csrf)
    app.state.store.update(sid, rationale="=HYPERLINK(\"http://x\")")
    login(c, PROF)
    rows = list(csv.DictReader(io.StringIO(c.get("/admin/submissions.csv").text)))
    assert rows[0]["rationale"].startswith("'=")


def test_detail_note_flag_and_audit(env):
    c, app, *_ = env
    csrf = login(c)
    sid = submit(c, csrf)
    pcsrf = login(c, PROF)
    r = c.get(f"/admin/submissions/{sid}")
    assert 'class="turn STUDENT"' in r.text and "It has an ester" in r.text and "<svg" in r.text
    r = c.post(f"/admin/submissions/{sid}/note", data={"csrf": pcsrf, "note": "Check stereo", "flagged": "1"})
    assert "Saved." in r.text and "Check stereo" in r.text
    assert f"/admin/submissions/{sid}" in c.get("/admin/submissions?flagged=1").text
    csrf = login(c)
    assert "Check stereo" not in c.get(f"/status/{sid}").text
    assert c.post(f"/admin/submissions/{sid}/note", data={"csrf": csrf, "note": "x"}).status_code == 403


def test_refresh_now_and_result_saved(env):
    c, app, mock, clock = env
    csrf = login(c)
    sid = submit(c, csrf)
    clock.t += 61
    pcsrf = login(c, PROF)
    r = c.post(f"/admin/submissions/{sid}/refresh", data={"csrf": pcsrf})
    assert "SynovAI says success" in r.text and "Routes returned" in r.text
    assert app.state.store.get(sid)["job_result"]


def test_submit_unknown_link_job_and_void(env):
    c, app, mock, clock = env
    csrf = login(c)
    a = submit(c, csrf)
    real_job = app.state.store.get(a)["job_id"]
    app.state.store.update(a, status="submit_unknown", job_id=None, error_code="network_error",
                           error_text="dropped")
    b = sub_id(paste(c, csrf, make_block()))
    c.post(f"/confirm/{b}", data={"route_steps": 4, "class_project": "mockproj001", "csrf": csrf})
    app.state.store.update(b, status="submit_unknown", job_id=None)

    pcsrf = login(c, PROF)
    r = c.post(f"/admin/submissions/{a}/link-job",
               data={"csrf": pcsrf, "job_id": f"https://platform.synovai.net/tasks/{real_job}"})
    assert "Linked." in r.text
    s = app.state.store.get(a)
    assert s["status"] == "running" and s["job_id"] == real_job
    clock.t += 61
    poll(app)
    assert app.state.store.get(a)["status"] == "done"

    r = c.post(f"/admin/submissions/{b}/void", data={"csrf": pcsrf, "reason": "Not in SynovAI"})
    assert app.state.store.get(b)["status"] == "void"
    # a running/done submission cannot be voided
    c.post(f"/admin/submissions/{a}/void", data={"csrf": pcsrf})
    assert app.state.store.get(a)["status"] == "done"
    actions = [e["action"] for e in app.state.store.audit_entries()]
    assert "link_job" in actions and "void" in actions


def test_students_page_and_dashboard(env):
    c, app, *_ = env
    csrf = login(c)
    submit(c, csrf)
    pcsrf = login(c, PROF)
    r = c.get("/admin/students")
    assert "jdoe@huntington.edu" in r.text
    r = c.get("/admin")
    assert "Control panel" in r.text and "Group 1" in r.text and "Calls left this minute" in r.text
    assert "SYNOVAI_CLASS_KEY" not in r.text


def test_add_and_remove_admin(env):
    c, app, *_ = env
    pcsrf = login(c, PROF)
    c.post("/admin/admins", data={"csrf": pcsrf, "add": "TA@huntington.edu"})
    login(c, "ta@huntington.edu")
    assert c.get("/admin").status_code == 200
    pcsrf = login(c, PROF)
    c.post("/admin/admins", data={"csrf": pcsrf, "remove": "ta@huntington.edu"})
    login(c, "ta@huntington.edu")
    assert c.get("/admin").status_code == 403


def test_settings_persist_in_database(settings):
    from app.store import Store
    s1 = Store(settings.db_path)
    s1.set_setting("current_group", "Group 3")
    assert Store(settings.db_path).setting("current_group") == "Group 3"


def test_old_database_is_migrated(tmp_path):
    import sqlite3
    from app.store import SCHEMA, Store
    path = str(tmp_path / "old.db")
    con = sqlite3.connect(path)
    con.executescript(SCHEMA.split("CREATE TABLE IF NOT EXISTS settings")[0])
    con.close()
    st = Store(path)
    cols = {r[1] for r in st._exec("PRAGMA table_info(submissions)")}
    assert {"bridge_group", "admin_note", "flagged", "job_result", "run_tool", "lengths"} <= cols


def test_admin_toggle_run_tool_and_draft_guard(env):
    c, app, mock, _ = env
    pcsrf = login(c, PROF)
    # Switch from predict_route -> super_sample
    r = c.post("/admin/run-tool", data={"csrf": pcsrf, "run_tool": "super_sample"})
    assert "SuperSample" in r.text and app.state.store.setting("run_tool") == "super_sample"
    assert app.state.store.audit_entries()[0]["action"] == "set_run_tool"

    # Draft pasted under super_sample is cancelled if admin switches back before confirm
    csrf = login(c)
    sid = sub_id(paste(c, csrf, make_block()))
    pcsrf = login(c, PROF)
    c.post("/admin/run-tool", data={"csrf": pcsrf, "run_tool": "predict_route"})
    csrf = login(c)
    r = c.post(f"/confirm/{sid}", data={"class_project": "mockproj001", "csrf": csrf})
    assert r.status_code == 409 and "changed the SynovAI run method" in r.text
    assert app.state.store.get(sid)["status"] == "cancelled" and mock.jobs == {}


def test_backup_hide_test_and_purge(env, tmp_path):
    import sqlite3
    c, app, *_ = env
    csrf = login(c)
    a = submit(c, csrf)
    b = submit(c, csrf, name="aspirin", smiles="CC(=O)Oc1ccccc1C(=O)O")
    # Mark submission b as a live run to test filtering and test-only purge
    app.state.store.update(b, run_mode="live")

    pcsrf = login(c, PROF)
    # Hide test runs filters submissions, CSV, and students
    r = c.get("/admin/submissions?hide_test=1")
    assert f"/admin/submissions/{b}" in r.text and f"/admin/submissions/{a}" not in r.text
    rows = list(csv.DictReader(io.StringIO(c.get("/admin/submissions.csv?hide_test=1").text)))
    assert [int(x["id"]) for x in rows] == [b]

    # SQLite backup returns a valid database containing both submissions
    bak = c.get("/admin/backup.db")
    assert bak.status_code == 200 and bak.content.startswith(b"SQLite format 3\x00")
    assert bak.headers["cache-control"] == "no-store"
    bak_path = tmp_path / "downloaded.db"
    bak_path.write_bytes(bak.content)
    con = sqlite3.connect(str(bak_path))
    ids = {r[0] for r in con.execute("SELECT id FROM submissions")}
    con.close()
    assert {a, b} <= ids

    # Poller status updates on poll-now
    c.post("/admin/poll-now", data={"csrf": pcsrf})
    assert app.state.poller_status.last_check_at is not None
    assert "Background poller" in c.get("/admin").text

    # Purge test-mode runs removes only test submission a
    c.post("/admin/purge-test", data={"csrf": pcsrf})  # missing confirm -> no-op
    assert app.state.store.get(a) is not None
    c.post("/admin/purge-test", data={"csrf": pcsrf, "confirm": "1"})
    assert app.state.store.get(a) is None and app.state.store.get(b) is not None

    # Purge all requires both checkbox and DELETE
    c.post("/admin/purge-all", data={"csrf": pcsrf, "confirm": "1", "confirm_text": "nope"})
    assert app.state.store.get(b) is not None
    c.post("/admin/purge-all", data={"csrf": pcsrf, "confirm": "1", "confirm_text": "DELETE"})
    assert app.state.store.count_all_submissions() == 0
    actions = [e["action"] for e in app.state.store.audit_entries()]
    assert {"export_db", "purge_test", "purge_all"} <= set(actions)


def test_per_student_group_assignment(env):
    c, app, *_ = env
    pcsrf = login(c, PROF)
    c.post("/admin/settings", data={"csrf": pcsrf, "current_group": "Group 1", "group_mismatch": "block"})
    c.post("/admin/students/group", data={"csrf": pcsrf, "email": "group2student@huntington.edu", "group": "Group 2"})
    assert app.state.store.get_student_group("group2student@huntington.edu") == "Group 2"

    # Student assigned to Group 2 matches SynovAI's Group 2 even though class default is Group 1
    csrf = login(c, "group2student@huntington.edu")
    r = paste(c, csrf, make_block(email=None, group=None))
    assert "/confirm/" in str(r.url)
    sid = sub_id(r)
    assert app.state.store.get(sid)["bridge_group"] == "Group 2"


def test_db_persistent_flag():
    from app.config import Settings
    assert Settings().db_persistent  # local runs never warn
    s = Settings(public=True, db_path="/app/bridge.db")
    assert not s.db_persistent
    s = Settings(public=True, db_path="/data/bridge.db", volume_mount_path="/data")
    assert s.db_persistent
