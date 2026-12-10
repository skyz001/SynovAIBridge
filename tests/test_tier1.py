"""Tier 1 SynovAI integrations: engine health, rate-limit headers, student allowance,
execute metadata (desalting/sweep), multi-route comparison data, and dropped-job recovery.
"""
import asyncio
import json

from app.synovai import MockBackend, RateLimiter, SynovAIClient
from tests.conftest import make_block
from tests.test_flow import login, paste, poll, sub_id
from tests.test_mode import PROF, STUDENT, env2, go_live  # noqa: F401


def test_health_check_and_rate_limit_headers(env2):
    c, app, mock, real, keys, _ = env2
    pcsrf = login(c, PROF)

    # Check health in Test mode (hits mock, never touches live backend)
    r = c.post("/admin/synovai-health", data={"csrf": pcsrf, "next_url": "/admin/traffic"})
    assert "SynovAI health (mock): API ok" in r.text
    assert "HEALTHY" in c.get("/admin").text
    assert len(real.calls) == 0

    # Traffic JSON carries health snapshot and SynovAI-reported rate-limit headers
    data = c.get("/admin/traffic.json?scope=all").json()
    assert data["synovai_health"]["ok"] is True
    assert data["rate_limit"]["remote_limit"] == 60
    assert data["rate_limit"]["remote_remaining"] is not None

    # Switch to publish mode and verify health check hits real backend and respects kill switch
    pcsrf = go_live(c)
    r = c.post("/admin/synovai-health", data={"csrf": pcsrf, "next_url": "/admin/traffic"})
    assert "SynovAI health (live): API ok" in r.text
    assert ("GET", "/health") in real.calls

    c.post("/admin/synovai-pause", data={"csrf": pcsrf, "paused": "1", "next_url": "/admin/traffic"})
    calls_before = len(real.calls)
    r = c.post("/admin/synovai-health", data={"csrf": pcsrf, "next_url": "/admin/traffic"})
    assert "paused" in r.text.lower()
    assert len(real.calls) == calls_before


def test_student_allowance_on_demand_without_unsolicited_calls(env2):
    c, app, mock, real, keys, _ = env2
    pcsrf = go_live(c)
    c.post("/admin/pilot", data={"csrf": pcsrf, "add": STUDENT})

    # Visiting /submit makes 0 SynovAI calls
    csrf = login(c, STUDENT)
    assert len(real.calls) == 0
    r = c.get("/submit")
    assert "Check my SynovAI allowance" in r.text

    # Clicking Check my SynovAI allowance makes 1 call and displays project brief + runs left
    r = c.post("/submit/allowance", data={"csrf": csrf})
    assert len(real.calls) == 1
    assert "Enrolled" in r.text and "Project 1: plan a route" in r.text
    assert "Choose a drug-like target" in r.text
    assert "SuperSample" in r.text or "route" in r.text


def test_desalted_notice_sweep_metadata_and_route_compare(env2):
    c, app, mock, real, keys, clock = env2
    csrf = login(c, STUDENT)
    # Salt SMILES triggers desalted metadata in MockBackend
    salt_block = make_block(molecule="Aniline hydrochloride", smiles="Nc1ccccc1.Cl")
    r = paste(c, csrf, salt_block)
    sid = sub_id(r)
    r = c.post(f"/confirm/{sid}", data={"route_steps": 4, "class_project": "mockproj001", "csrf": csrf})
    assert "Counter-ion stripped before running" in r.text
    assert "permutations" in r.text

    clock.t += 61
    poll(app)
    r = c.get(f"/status/{sid}")
    assert "route-matrix" in r.text and "route-compare-data" in r.text
    assert "Route 1" in r.text and "Route 2" in r.text

    # Instructor detail page also shows desalted notice + compare UI
    login(c, PROF)
    r = c.get(f"/admin/submissions/{sid}")
    assert "SynovAI stripped salt/counter-ion" in r.text
    assert "route-matrix" in r.text


def test_dropped_job_recovery_via_find_job(env2):
    c, app, mock, real, keys, clock = env2
    csrf = login(c, STUDENT)
    # Create one real mock job, then detach its job_id to simulate a dropped POST /execute response
    sid = sub_id(paste(c, csrf, make_block()))
    c.post(f"/confirm/{sid}", data={"route_steps": 4, "class_project": "mockproj001", "csrf": csrf})
    lost_jid = app.state.store.get(sid)["job_id"]
    app.state.store.update(sid, status="submit_unknown", job_id=None, error_code="network_error",
                           error_text="Connection dropped.")

    pcsrf = login(c, PROF)
    r = c.post(f"/admin/submissions/{sid}/find-job", data={"csrf": pcsrf})
    assert "Found 1 unlinked SynovAI job(s)" in r.text
    assert lost_jid in r.text

    # One-click Link attaches the job back
    r = c.post(f"/admin/submissions/{sid}/link-job", data={"csrf": pcsrf, "job_id": lost_jid})
    assert "Linked." in r.text
    assert app.state.store.get(sid)["job_id"] == lost_jid
    assert app.state.store.get(sid)["status"] == "running"


def test_live_rate_limit_header_syncs_limiter_only_in_live_mode():
    mock = MockBackend()
    live_lim = RateLimiter(60)
    live_client = SynovAIClient(mock, live_lim, mode="live")
    # Inject a custom limit header via a tiny wrapper backend
    class _HdrBackend:
        async def request(self, method, path, params=None, json=None):
            resp = await mock.request(method, path, params=params, json=json)
            resp.headers["x-ratelimit-limit"] = "45"
            resp.headers["x-ratelimit-remaining"] = "44"
            return resp

    live_client.backend = _HdrBackend()
    asyncio.run(live_client.health())
    assert live_client.remote_limit == 45
    assert live_client.remote_remaining == 44
    assert live_lim.per_minute == 45

    # Mock mode preserves explicitly tuned limiter.per_minute
    mock_lim = RateLimiter(12)
    mock_client = SynovAIClient(_HdrBackend(), mock_lim, mode="mock")
    asyncio.run(mock_client.health())
    assert mock_client.remote_limit == 45
    assert mock_lim.per_minute == 12
