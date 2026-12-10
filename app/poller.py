"""Background poller: job status every POLL_JOB_SECONDS, approval every APPROVAL_CHECK_SECONDS.

Polling never uses the last RESERVE calls of the per-minute budget, so a student
clicking Submit is never starved by background polling.
"""
from __future__ import annotations

import asyncio
import json
import logging
import time
from dataclasses import dataclass
from typing import Optional

from .store import Store, now_iso
from .synovai import SynovAIError

log = logging.getLogger(__name__)
RESERVE = 10
TICK_SECONDS = 5


def _ago(ts: Optional[float]) -> str:
    if ts is None:
        return ""
    secs = max(0, int(time.time() - ts))
    if secs < 60:
        return f"{secs}s ago"
    mins, rem = divmod(secs, 60)
    if mins < 60:
        return f"{mins}m {rem}s ago" if rem else f"{mins}m ago"
    hrs, mins = divmod(mins, 60)
    return f"{hrs}h {mins}m ago"


@dataclass
class PollerStatus:
    running: bool = False
    last_check_at: Optional[float] = None
    last_calls: int = 0
    last_error: str = ""
    last_error_at: Optional[float] = None

    def summary(self) -> dict:
        return {
            "running": self.running,
            "last_check_ago": _ago(self.last_check_at),
            "last_calls": self.last_calls,
            "last_error": self.last_error,
            "last_error_ago": _ago(self.last_error_at),
        }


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


async def poll_once(store: Store, bridge, job_every: float, approval_every: float,
                    status: Optional[PollerStatus] = None, *, respect_pause: bool = True) -> int:
    """Check due jobs and approvals. Each submission is checked with the client for the mode it was
    made in (simulated or real SynovAI), so switching modes never sends a test job to SynovAI."""
    calls = 0
    had_error = False
    if respect_pause and store.setting("poller_paused") == "1":
        if status is not None:
            status.last_check_at = time.time()
            status.last_calls = 0
        return 0
    live_blocked = bool(bridge.live_pause_reason()) if hasattr(bridge, "live_pause_reason") else False
    # Hybrid webhook reconciliation: when signed webhooks are active, back off automatic job polling
    # to a 5-minute reconciliation net (manual Sync runs now passes job_every=0 and runs immediately).
    effective_job_every = max(job_every, 300.0) if (job_every > 0 and store.setting("webhook_mode") == "1") else job_every
    now = time.time()
    for sub in store.due_job_polls(now - effective_job_every):
        mode = _mode(sub)
        if mode == "live" and live_blocked:
            continue
        client = bridge.client_for(mode)
        if client is None or client.limiter.available() <= RESERVE:
            continue  # no key for real runs right now, or that client's budget is used up
        try:
            job = await client.get_job(sub["job_id"], max_wait=0, source="poller_job", actor=sub["sso_email"])
            calls += 1
            apply_job(store, sub, job)
        except SynovAIError as exc:
            calls += 1
            had_error = True
            if status is not None:
                status.last_error = f"{exc.code}: {exc.message}"
                status.last_error_at = time.time()
            store.update(sub["id"], last_job_poll=time.time())
            log.warning("poll job for submission %s: %s", sub["id"], exc.code)
            if exc.http_status == 404:
                store.update(sub["id"], status="failed", error_code="job_not_found",
                             error_text="SynovAI no longer knows this job.", finished_at=now_iso())
    for sub in store.due_approval_checks(now - approval_every):
        mode = _mode(sub)
        if mode == "live" and live_blocked:
            continue
        client = bridge.client_for(mode)
        if client is None or client.limiter.available() <= RESERVE:
            continue
        email = sub["sso_email"]
        try:
            data = await client.get_projects(email, max_wait=0, source="poller_approval")
            calls += 1
        except SynovAIError as exc:
            calls += 1
            had_error = True
            if status is not None:
                status.last_error = f"{exc.code}: {exc.message}"
                status.last_error_at = time.time()
            log.warning("approval check for %s: %s", sub["id"], exc.code)
            store.mark_approval_checked(email, time.time(), mode)
            continue
        for p in data.get("projects") or []:
            if (p.get("group") or {}).get("locked"):
                store.approve_project(email, p.get("id"), mode)
        store.mark_approval_checked(email, time.time(), mode)
    if status is not None:
        status.last_check_at = time.time()
        status.last_calls = calls
        if calls > 0 and not had_error:
            status.last_error = ""
            status.last_error_at = None
    return calls


async def run_forever(store: Store, bridge, job_every: float, approval_every: float,
                      status: Optional[PollerStatus] = None) -> None:
    if status is not None:
        status.running = True
    try:
        while True:
            try:
                await poll_once(store, bridge, job_every, approval_every, status=status)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # keep the poller alive no matter what
                log.exception("poller error")
                if status is not None:
                    status.last_error = f"{type(exc).__name__}: {exc}"
                    status.last_error_at = time.time()
            await asyncio.sleep(TICK_SECONDS)
    finally:
        if status is not None:
            status.running = False
