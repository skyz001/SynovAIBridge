"""Tier 3 SynovAI integrations: Post-Lab Outcome Logger (POST /outcomes + Lab outcomes tab),
In-Bridge Pipeline Stages (GET/POST stages, PATCH /jobs/{id}), and Signed Webhooks + Hybrid Poller.
"""
import csv
import hashlib
import hmac
import io
import json

from tests.conftest import make_block
from tests.test_flow import login, paste, poll, sub_id
from tests.test_mode import PROF, STUDENT, env2  # noqa: F401


def _make_sub(c, app, clock, finish=True):
    csrf = login(c, STUDENT)
    sid = sub_id(paste(c, csrf, make_block()))
    c.post(f"/confirm/{sid}", data={"route_steps": 4, "class_project": "mockproj001", "csrf": csrf})
    if finish:
        clock.t += 61
        poll(app)
    return sid, csrf


def test_post_lab_outcomes_log_sync_ledger_and_csv(env2):
    c, app, mock, real, keys, clock = env2
    sid, scsrf = _make_sub(c, app, clock, finish=True)

    # Student logs a bench outcome on /status/{sid} (Route 2 -> 0-based route_index=1 in SynovAI)
    r = c.post(f"/submissions/{sid}/outcomes", data={
        "csrf": scsrf, "route_number": "2", "status": "RAN_SUCCESS",
        "yield_pct": "74.5", "failure_mode": "NONE",
        "reagents": "Ac2O, H2SO4", "solvent": "ethanol", "temperature": "reflux 2h",
        "notes": "Clean crystals; mp and 1H NMR match literature.",
    })
    assert "Bench outcome logged for Route 2" in r.text
    assert "Clean crystals" in r.text
    assert len(mock.mock_outcomes) == 1
    assert mock.mock_outcomes[0]["route_index"] == 1
    assert mock.mock_outcomes[0]["status"] == "RAN_SUCCESS"
    assert mock.mock_outcomes[0]["yield_pct"] == 74.5

    # Admin sees it on 05 Lab outcomes tab and can export CSV
    pcsrf = login(c, PROF)
    r = c.get("/admin/outcomes")
    assert r.status_code == 200 and "Lab outcomes" in r.text and "Clean crystals" in r.text
    csv_r = c.get("/admin/outcomes.csv")
    assert csv_r.status_code == 200
    rows = list(csv.DictReader(io.StringIO(csv_r.text)))
    assert len(rows) == 1 and rows[0]["route_number"] == "2" and rows[0]["status"] == "RAN_SUCCESS"


def test_pipeline_stages_load_move_and_create(env2):
    c, app, mock, real, keys, clock = env2
    sid, _ = _make_sub(c, app, clock, finish=True)
    pcsrf = login(c, PROF)

    # Load stages via JSON endpoint
    st = c.get(f"/admin/submissions/{sid}/stages.json").json()
    assert st["ok"] is True and len(st["stages"]) >= 3

    # Create a custom stage
    r = c.post(f"/admin/submissions/{sid}/stages/create", data={
        "csrf": pcsrf, "project_id": "mockgroup", "name": "NMR verified", "requires_approval": "1",
    })
    assert "Added pipeline stage" in r.text
    assert any(s["name"] == "NMR verified" for s in mock.mock_stages)

    # Move job into a stage
    r = c.post(f"/admin/submissions/{sid}/stage", data={
        "csrf": pcsrf, "project_id": "mockgroup",
        "stage_id": "stg_approved_lab", "stage_name": "Approved for bench",
    })
    assert "Approved for bench" in r.text
    sub = app.state.store.get(sid)
    assert json.loads(sub["pipeline_stage"])["stage_id"] == "stg_approved_lab"
    assert mock.mock_job_stages[sub["job_id"]] == "stg_approved_lab"


def test_signed_webhook_verification_instant_apply_and_reconciliation(env2):
    c, app, mock, real, keys, clock = env2
    sid, _ = _make_sub(c, app, clock, finish=False)
    job_id = app.state.store.get(sid)["job_id"]
    pcsrf = login(c, PROF)

    # Register webhook -> saves encrypted secret & turns on webhook_mode=1 (5m reconciliation)
    r = c.post("/admin/webhooks/register", data={"csrf": pcsrf, "url": "https://bridge.example/webhooks/synovai"})
    assert "Webhook registered" in r.text
    assert app.state.store.setting("webhook_mode") == "1"
    secret = app.state.bridge.webhook_secret()
    assert secret.startswith("whsec_mock_")

    # Advance mock clock so the job is finished on SynovAI
    clock.t += 61

    # Bad signature is rejected with 401
    raw = json.dumps({"event": "task.completed", "data": {"job_id": job_id}}).encode("utf-8")
    r_bad = c.post("/webhooks/synovai", content=raw,
                   headers={"X-SynovAI-Event": "task.completed", "X-SynovAI-Signature": "sha256=deadbeef"})
    assert r_bad.status_code == 401

    # Valid HMAC-SHA256 signature immediately fetches and completes the submission
    sig = "sha256=" + hmac.new(secret.encode("utf-8"), raw, hashlib.sha256).hexdigest()
    r_ok = c.post("/webhooks/synovai", content=raw,
                  headers={"X-SynovAI-Event": "task.completed", "X-SynovAI-Signature": sig})
    assert r_ok.status_code == 200 and r_ok.json()["handled"] == "applied"
    assert app.state.store.get(sid)["status"] == "done"

    # Replayed delivery is idempotently ignored without re-fetching SynovAI
    calls_before = len(mock.calls)
    r_dup = c.post("/webhooks/synovai", content=raw,
                   headers={"X-SynovAI-Event": "task.completed", "X-SynovAI-Signature": sig})
    assert r_dup.status_code == 200 and r_dup.json()["handled"] == "duplicate"
    assert len(mock.calls) == calls_before

    # Self-test button & webhook deletion
    r_test = c.post("/admin/webhooks/test", data={"csrf": pcsrf})
    assert "Signed webhook test succeeded" in r_test.text

    r_del = c.post("/admin/webhooks/delete", data={"csrf": pcsrf})
    assert "Webhook removed" in r_del.text
    assert app.state.store.setting("webhook_mode") == "0"
    assert app.state.bridge.webhook_secret() == ""
