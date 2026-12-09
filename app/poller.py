"""Background poller: job status every POLL_JOB_SECONDS, approval every APPROVAL_CHECK_SECONDS.

Polling never uses the last RESERVE calls of the per-minute budget, so a student
clicking Submit is never starved by background polling.
"""
from __future__ import annotations

import asyncio
import json
import logging
import time

from .store import Store, now_iso
from .synovai import SynovAIError

log = logging.getLogger(__name__)
RESERVE = 10
TICK_SECONDS = 5


def apply_job(store: Store, sub: dict, job: dict) -> None:
    status = job.get("status")
    fields: dict = {"last_job_poll": time.time()}
    if job.get("view_url"):
        fields["view_url"] = job["view_url"]
    if status == "running":
        qp = job.get("queue_position")
        fields.update(status="queued" if qp else "running", queue_position=qp)
    elif status == "success":
        fields.update(status="done", queue_position=None, finished_at=now_iso())
        if job.get("result") is not None:
            fields["job_result"] = json.dumps(job["result"])
    elif status == "error":
        fields.update(status="failed", queue_position=None, finished_at=now_iso(),
                      error_code="run_error", error_text=job.get("error") or "The run did not finish.")
    store.update(sub["id"], **fields)


def _mode(sub: dict) -> str:
    return sub.get("run_mode") or "mock"


async def poll_once(store: Store, bridge, job_every: float, approval_every: float) -> int:
    """Check due jobs and approvals. Each submission is checked with the client for the mode it was
    made in (simulated or real SynovAI), so switching modes never sends a test job to SynovAI."""
    calls = 0
    now = time.time()
    for sub in store.due_job_polls(now - job_every):
        client = bridge.client_for(_mode(sub))
        if client is None or client.limiter.available() <= RESERVE:
            continue  # no key for real runs right now, or that client's budget is used up
        try:
            job = await client.get_job(sub["job_id"], max_wait=0)
            calls += 1
            apply_job(store, sub, job)
        except SynovAIError as exc:
            calls += 1
            store.update(sub["id"], last_job_poll=time.time())
            log.warning("poll job for submission %s: %s", sub["id"], exc.code)
            if exc.http_status == 404:
                store.update(sub["id"], status="failed", error_code="job_not_found",
                             error_text="SynovAI no longer knows this job.", finished_at=now_iso())
    for sub in store.due_approval_checks(now - approval_every):
        mode = _mode(sub)
        client = bridge.client_for(mode)
        if client is None or client.limiter.available() <= RESERVE:
            continue
        email = sub["sso_email"]
        try:
            data = await client.get_projects(email, max_wait=0)
            calls += 1
        except SynovAIError as exc:
            calls += 1
            log.warning("approval check for %s: %s", sub["id"], exc.code)
            store.mark_approval_checked(email, time.time(), mode)
            continue
        for p in data.get("projects") or []:
            if (p.get("group") or {}).get("locked"):
                store.approve_project(email, p.get("id"), mode)
        store.mark_approval_checked(email, time.time(), mode)
    return calls


async def run_forever(store: Store, bridge, job_every: float, approval_every: float) -> None:
    while True:
        try:
            await poll_once(store, bridge, job_every, approval_every)
        except asyncio.CancelledError:
            raise
        except Exception:  # keep the poller alive no matter what
            log.exception("poller error")
        await asyncio.sleep(TICK_SECONDS)
