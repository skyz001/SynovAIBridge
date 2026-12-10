"""SynovAI traffic monitor, emergency kill switch, poller pause, and 24-hour live call cap."""
import csv
import io

from tests.conftest import make_block
from tests.test_flow import login, paste, poll, sub_id
from tests.test_mode import PROF, STUDENT, env2, go_live  # noqa: F401


def test_traffic_logged_and_kill_switch_blocks_all_live_calls(env2):
    c, app, mock, real, keys, clock = env2
    pcsrf = go_live(c)
    c.post("/admin/pilot", data={"csrf": pcsrf, "add": STUDENT})

    # Normal live submission logs precheck + execute
    csrf = login(c, STUDENT)
    sid = sub_id(paste(c, csrf, make_block()))
    c.post(f"/confirm/{sid}", data={"route_steps": 4, "class_project": "mockproj001", "csrf": csrf})
    assert len(real.calls) == 2
    rows = app.state.store.recent_synovai_requests(live_only=True)
    assert [r["source"] for r in rows][:2] == ["submit_execute", "submit_precheck"]

    # Engage Emergency Kill Switch
    pcsrf = login(c, PROF)
    r = c.post("/admin/synovai-pause", data={"csrf": pcsrf, "paused": "1", "next_url": "/admin/traffic"})
    assert "EMERGENCY PAUSE ON" in r.text and app.state.store.setting("synovai_paused") == "1"

    calls_before = len(real.calls)
    # 1. Admin Check key is blocked
    r = c.post("/admin/synovai-key/check", data={"csrf": pcsrf})
    assert "paused" in r.text.lower()
    # 2. Background poller skips live jobs cleanly
    clock.t += 61
    poll(app)
    # 3. Student paste pre-check is blocked
    csrf = login(c, STUDENT)
    r = paste(c, csrf, make_block())
    assert r.status_code == 400 and "paused" in r.text.lower()
    # No calls should reach the live backend while paused
    assert len(real.calls) == calls_before

    # Resume live traffic
    pcsrf = login(c, PROF)
    c.post("/admin/synovai-pause", data={"csrf": pcsrf, "paused": "0"})
    assert app.state.store.setting("synovai_paused") == "0"
    poll(app)
    assert len(real.calls) > calls_before
    assert app.state.store.get(sid)["status"] == "done"


def test_poller_pause_stops_background_polling_only(env2):
    c, app, mock, real, keys, clock = env2
    pcsrf = go_live(c)
    c.post("/admin/pilot", data={"csrf": pcsrf, "add": STUDENT})
    c.post("/admin/poller-pause", data={"csrf": pcsrf, "paused": "1"})

    # Manual student submit still works
    csrf = login(c, STUDENT)
    sid = sub_id(paste(c, csrf, make_block()))
    c.post(f"/confirm/{sid}", data={"route_steps": 4, "class_project": "mockproj001", "csrf": csrf})
    calls_after_submit = len(real.calls)

    # Automatic poller does nothing while poller_paused=1
    clock.t += 61
    poll(app)
    assert len(real.calls) == calls_after_submit

    # Manual admin "Check now" still works
    pcsrf = login(c, PROF)
    c.post("/admin/poll-now", data={"csrf": pcsrf})
    assert len(real.calls) > calls_after_submit
    assert app.state.store.get(sid)["status"] == "done"


def test_daily_call_cap_blocks_live_traffic_and_json_csv_endpoints(env2):
    c, app, mock, real, keys, _ = env2
    pcsrf = go_live(c)
    c.post("/admin/pilot", data={"csrf": pcsrf, "add": STUDENT})
    c.post("/admin/traffic-limit", data={"csrf": pcsrf, "daily_limit": "1"})

    # First live call succeeds (1/1)
    csrf = login(c, STUDENT)
    r = paste(c, csrf, make_block())
    assert "/confirm/" in str(r.url)
    sid = sub_id(r)
    assert len(real.calls) == 1

    # Second live call (confirm -> POST /execute) hits cap; draft stays retryable and nothing reaches real
    r = c.post(f"/confirm/{sid}", data={"route_steps": 4, "class_project": "mockproj001", "csrf": csrf})
    assert r.status_code == 409 and "daily" in r.text.lower()
    assert len(real.calls) == 1
    assert app.state.store.get(sid)["status"] == "draft"

    # Admin JSON and CSV endpoints work and require admin
    assert c.get("/admin/traffic.json").status_code == 403
    login(c, PROF)
    data = c.get("/admin/traffic.json?scope=live").json()
    assert data["live_stats"]["last_24h"] == 1 and data["daily_limit"] == 1 and data["pause_reason"]
    csv_resp = c.get("/admin/traffic.csv?scope=live")
    assert csv_resp.status_code == 200
    rows = list(csv.DictReader(io.StringIO(csv_resp.text)))
    assert any(r["source"] == "submit_precheck" for r in rows)
