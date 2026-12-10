"""SynovAI class-key client (live or mock).

Class chatbot key endpoints:
  GET  /class/projects?on_behalf_of=<email>
  POST /execute            (tool=super_sample or tool=predict_route)
  GET  /jobs/{id}
  GET  /jobs               (metadata list of jobs submitted by this key)
  GET  /health             (unauthenticated platform health check)

The key is sent only in the Authorization header and never logged.
All calls go through one rate limiter so the whole class stays under the key's calls/min limit.
"""
from __future__ import annotations

import asyncio
import hashlib
import itertools
import logging
import time
from collections import deque
from dataclasses import dataclass, field
from typing import Any, Optional

import httpx

log = logging.getLogger(__name__)

RETRYABLE_429 = {"class_busy", "engine_busy", "rate_limit_exceeded"}
RUN_TOOLS = ("super_sample", "predict_route")
TOOL_LABELS = {
    "super_sample": "SuperSample",
    "predict_route": "Route prediction",
}
SCORING_PROFILES = (
    ("educational", "Educational"),
    ("green", "Green chemistry"),
    ("process", "Process"),
    ("medicinal", "Medicinal"),
    ("discovery", "Discovery"),
    ("materials", "Materials"),
    ("computational", "Computational"),
)
SCORING_PROFILE_IDS = {p[0] for p in SCORING_PROFILES}

OUTCOME_STATUSES = (
    ("RAN_SUCCESS", "Worked (isolated product)"),
    ("RAN_PARTIAL", "Partial / low yield"),
    ("FAILED", "Failed / did not work"),
    ("NOT_ATTEMPTED", "Not attempted"),
)
OUTCOME_STATUS_LABELS = dict(OUTCOME_STATUSES)

FAILURE_MODES = (
    ("NONE", "None"),
    ("NO_REACTION", "No reaction"),
    ("LOW_YIELD", "Low yield"),
    ("PURIFICATION_FAILED", "Purification failed"),
    ("SIDE_REACTION", "Side reaction / decomposition"),
    ("OTHER", "Other"),
)
FAILURE_MODE_LABELS = dict(FAILURE_MODES)

DEFAULT_WEBHOOK_EVENTS = ["task.completed", "task.failed", "outcome.logged"]


class SynovAIError(Exception):
    def __init__(self, code: str, message: str, http_status: int = 0,
                 retry_after: Optional[float] = None, body: Optional[dict] = None):
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message
        self.http_status = http_status
        self.retry_after = retry_after
        self.body = body or {}


# ---------------------------------------------------------------- rate limit
class RateLimiter:
    """Sliding 60 s window shared by every call this server makes."""

    def __init__(self, per_minute: int):
        self.per_minute = per_minute
        self.calls: deque[float] = deque()
        self.blocked_until = 0.0
        self._lock = asyncio.Lock()

    def _trim(self, now: float) -> None:
        while self.calls and now - self.calls[0] >= 60:
            self.calls.popleft()

    def available(self) -> int:
        now = time.monotonic()
        self._trim(now)
        if now < self.blocked_until:
            return 0
        return self.per_minute - len(self.calls)

    def block_for(self, seconds: float) -> None:
        self.blocked_until = max(self.blocked_until, time.monotonic() + seconds)

    async def acquire(self, max_wait: float) -> None:
        deadline = time.monotonic() + max_wait
        async with self._lock:
            while True:
                now = time.monotonic()
                self._trim(now)
                if now >= self.blocked_until and len(self.calls) < self.per_minute:
                    self.calls.append(now)
                    return
                wait = max(self.blocked_until - now, 60 - (now - self.calls[0]) if self.calls else 0, 0.05)
                if now + wait > deadline:
                    raise SynovAIError("bridge_busy", "SynovAI is busy right now. Please try again in a minute.",
                                       retry_after=wait)
                await asyncio.sleep(wait)


# ---------------------------------------------------------------- backends
@dataclass
class RawResponse:
    status: int
    headers: dict[str, str]
    body: dict[str, Any]


class LiveBackend:
    def __init__(self, base_url: str, key: str, timeout: float = 20.0):
        self._client = httpx.AsyncClient(
            base_url=base_url,
            headers={"Authorization": f"Bearer {key}", "Accept": "application/json"},
            timeout=timeout,
        )

    async def request(self, method: str, path: str, params=None, json=None) -> RawResponse:
        r = await self._client.request(method, path, params=params, json=json)
        try:
            body = r.json()
        except ValueError:
            body = {"code": "bad_response", "error": f"SynovAI returned a non-JSON response (HTTP {r.status_code})."}
        return RawResponse(r.status_code, {k.lower(): v for k, v in r.headers.items()}, body)

    async def aclose(self) -> None:
        await self._client.aclose()


# ---------------------------------------------------------------- client
class SynovAIClient:
    def __init__(self, backend, limiter: RateLimiter, *, mode: str = "live",
                 on_call=None, pause_check=None):
        self.backend = backend
        self.limiter = limiter
        self.mode = mode
        self._on_call = on_call
        self._pause_check = pause_check
        # Last X-RateLimit-* headers reported by SynovAI.
        self.remote_limit: Optional[int] = None
        self.remote_remaining: Optional[int] = None
        self.remote_reset: Optional[float] = None
        self.remote_updated_at: Optional[float] = None

    def _capture_rate_headers(self, headers: dict[str, str]) -> None:
        if not headers:
            return
        seen = False
        raw_lim = headers.get("x-ratelimit-limit")
        if raw_lim is not None:
            try:
                lim = int(float(raw_lim))
                if 1 <= lim <= 1000:
                    self.remote_limit = lim
                    if self.mode == "live":
                        self.limiter.per_minute = lim
                    seen = True
            except ValueError:
                pass
        raw_rem = headers.get("x-ratelimit-remaining")
        if raw_rem is not None:
            try:
                self.remote_remaining = max(0, int(float(raw_rem)))
                seen = True
            except ValueError:
                pass
        raw_rst = headers.get("x-ratelimit-reset")
        if raw_rst is not None:
            try:
                v = float(raw_rst)
                self.remote_reset = v if v > 1e9 else (time.time() + max(0.0, v))
                seen = True
            except ValueError:
                pass
        if seen:
            self.remote_updated_at = time.time()

    def rate_limit_snapshot(self) -> dict[str, Any]:
        now = time.time()
        reset_in = None
        if self.remote_reset is not None:
            rem_s = int(round(self.remote_reset - now))
            if rem_s > 0:
                reset_in = rem_s
        age_s = int(round(now - self.remote_updated_at)) if self.remote_updated_at is not None else None
        return {
            "local_available": self.limiter.available(),
            "local_limit": self.limiter.per_minute,
            "remote_limit": self.remote_limit,
            "remote_remaining": self.remote_remaining,
            "remote_reset_in": reset_in,
            "remote_age_s": age_s,
        }

    def _record(self, *, source: str, method: str, path: str, actor: str,
                status_code: int, ok: bool, duration_ms: int, detail: str = "") -> None:
        log.info("SYNOVAI_CALL mode=%s source=%s method=%s path=%s status=%s ok=%s ms=%d actor=%s detail=%s",
                 self.mode, source, method, path, status_code, ok, duration_ms, actor or "-", detail or "-")
        if self._on_call is not None:
            try:
                self._on_call(run_mode=self.mode, source=source, method=method, path=path,
                              actor=actor, status_code=status_code, ok=ok,
                              duration_ms=duration_ms, detail=detail)
            except Exception:
                log.exception("failed to record SynovAI traffic row")

    async def _call(self, method: str, path: str, *, params=None, json=None,
                    max_wait: float = 15.0, retries: int = 2,
                    source: str = "unknown", actor: str = "") -> dict:
        clean_path = path.split("?")[0]
        for attempt in itertools.count():
            if self._pause_check is not None:
                blocked = self._pause_check()
                if blocked:
                    bcode, bmsg = blocked
                    tag = "blocked_paused" if bcode == "synovai_paused" else "blocked_daily_limit"
                    self._record(source=source, method=method, path=clean_path, actor=actor,
                                 status_code=0, ok=False, duration_ms=0, detail=tag)
                    raise SynovAIError(bcode, bmsg)
            await self.limiter.acquire(max_wait)
            t0 = time.monotonic()
            try:
                resp = await self.backend.request(method, path, params=params, json=json)
            except httpx.HTTPError as exc:
                ms = int((time.monotonic() - t0) * 1000)
                self._record(source=source, method=method, path=clean_path, actor=actor,
                             status_code=0, ok=False, duration_ms=ms, detail=type(exc).__name__)
                # For POST /execute we can't know whether it ran, so never retry automatically.
                raise SynovAIError("network_error", f"Couldn't reach SynovAI ({type(exc).__name__}).") from exc

            ms = int((time.monotonic() - t0) * 1000)
            self._capture_rate_headers(resp.headers)
            body = resp.body if isinstance(resp.body, dict) else {}
            code = body.get("code")
            if resp.status == 429 or code in RETRYABLE_429:
                ra = _retry_after(resp.headers)
                self.limiter.block_for(ra)
                self._record(source=source, method=method, path=clean_path, actor=actor,
                             status_code=resp.status, ok=False, duration_ms=ms, detail=str(code or "429"))
                if attempt < retries and ra <= max_wait:
                    log.info("SynovAI %s; retrying %s %s in %.0fs", code, method, clean_path, ra)
                    await asyncio.sleep(ra)
                    continue
                raise SynovAIError(code or "rate_limit_exceeded",
                                   body.get("error") or "SynovAI is busy. Please try again shortly.",
                                   resp.status, retry_after=ra, body=body)
            if resp.status >= 400 or (code and body.get("status") not in ("success", "accepted", "ok", "pending_approval")):
                err_code = str(code or f"http_{resp.status}")
                self._record(source=source, method=method, path=clean_path, actor=actor,
                             status_code=resp.status, ok=False, duration_ms=ms, detail=err_code)
                raise SynovAIError(err_code,
                                   body.get("error") or f"SynovAI returned HTTP {resp.status}.",
                                   resp.status, body=body)
            ok_detail = str(body.get("status") or "")
            self._record(source=source, method=method, path=clean_path, actor=actor,
                         status_code=resp.status, ok=True, duration_ms=ms, detail=ok_detail)
            return body
        raise AssertionError("unreachable")

    async def health(self, max_wait: float = 5.0, *, source: str = "health_check", actor: str = "") -> dict:
        return await self._call("GET", "/health", max_wait=max_wait, retries=0, source=source, actor=actor)

    async def get_projects(self, email: str, max_wait: float = 15.0, *, source: str = "get_projects") -> dict:
        return await self._call("GET", "/class/projects", params={"on_behalf_of": email},
                                max_wait=max_wait, source=source, actor=email)

    async def list_jobs(self, *, limit: int = 50, status: Optional[str] = None,
                        max_wait: float = 15.0, source: str = "list_jobs", actor: str = "") -> dict:
        params: dict[str, Any] = {"limit": max(1, min(100, int(limit)))}
        if status in ("running", "success", "error"):
            params["status"] = status
        return await self._call("GET", "/jobs", params=params, max_wait=max_wait, retries=0,
                                source=source, actor=actor)

    async def execute(self, *, email: str, class_project: Optional[str], name: str,
                      smiles: str, num_steps: Optional[int] = None,
                      tool: str = "predict_route", lengths: Optional[list[int]] = None,
                      source: str = "submit_execute") -> dict:
        if tool == "super_sample":
            params: dict[str, Any] = {"smiles": smiles}
            if lengths:
                params["lengths"] = [int(n) for n in lengths]
        else:
            params = {"smiles": smiles, "num_steps": int(num_steps)}
        payload: dict[str, Any] = {
            "tool": tool,
            "on_behalf_of": email,
            "name": name[:120],
            "params": params,
        }
        if class_project:
            payload["class_project"] = class_project
        return await self._call("POST", "/execute", json=payload, max_wait=20.0,
                                source=source, actor=email)

    async def get_job(self, job_id: str, max_wait: float = 15.0, *,
                      source: str = "get_job", actor: str = "") -> dict:
        return await self._call("GET", f"/jobs/{job_id}", max_wait=max_wait, retries=0,
                                source=source, actor=actor)

    async def list_scoring_profiles(self, max_wait: float = 10.0, *,
                                    source: str = "admin_check_read_key", actor: str = "") -> dict:
        return await self._call("GET", "/scoring-profiles", max_wait=max_wait, retries=0,
                                source=source, actor=actor)

    async def create_embed(self, job_id: str, *, expires_in_seconds: int = 3600,
                           max_wait: float = 15.0, source: str = "tier2_embed", actor: str = "") -> dict:
        ttl = max(60, min(86400, int(expires_in_seconds)))
        return await self._call("POST", f"/jobs/{job_id}/embed", json={"expires_in_seconds": ttl},
                                max_wait=max_wait, retries=0, source=source, actor=actor)

    async def get_lab_prep(self, job_id: str, *, route: int = 1,
                           max_wait: float = 15.0, source: str = "tier2_lab_prep", actor: str = "") -> dict:
        return await self._call("GET", f"/jobs/{job_id}/lab-prep", params={"route": max(1, int(route))},
                                max_wait=max_wait, retries=0, source=source, actor=actor)

    async def get_scored(self, job_id: str, *, profile: str = "educational",
                         exclude_reaction_type: Optional[list[str]] = None,
                         max_hazard: str = "",
                         max_wait: float = 15.0, source: str = "tier2_scored", actor: str = "") -> dict:
        params: list[tuple[str, str]] = []
        if profile in SCORING_PROFILE_IDS:
            params.append(("profile", profile))
        if max_hazard in ("warning", "danger"):
            params.append(("max_hazard", max_hazard))
        for rxn in (exclude_reaction_type or []):
            r = rxn.strip()
            if r:
                params.append(("exclude_reaction_type", r))
        return await self._call("GET", f"/jobs/{job_id}/scored", params=params,
                                max_wait=max_wait, retries=0, source=source, actor=actor)

    async def library_convergence(self, job_ids: list[str], *, min_molecule_fraction: float = 0.1,
                                  max_wait: float = 20.0, source: str = "tier2_convergence", actor: str = "") -> dict:
        clean_ids = [j.strip() for j in job_ids if j and j.strip()][:100]
        frac = max(0.0, min(1.0, float(min_molecule_fraction)))
        return await self._call("POST", "/library-convergence",
                                json={"job_ids": clean_ids, "min_molecule_fraction": frac},
                                max_wait=max_wait, retries=0, source=source, actor=actor)

    async def submit_outcomes(self, outcomes: list[dict], *, max_wait: float = 20.0,
                              source: str = "tier3_outcomes", actor: str = "") -> dict:
        return await self._call("POST", "/outcomes", json={"outcomes": outcomes[:500]},
                                max_wait=max_wait, retries=0, source=source, actor=actor)

    async def list_projects(self, *, max_wait: float = 15.0,
                            source: str = "tier3_projects", actor: str = "") -> dict:
        return await self._call("GET", "/projects", max_wait=max_wait, retries=0, source=source, actor=actor)

    async def list_project_stages(self, project_id: str, *, max_wait: float = 15.0,
                                  source: str = "tier3_stages", actor: str = "") -> dict:
        return await self._call("GET", f"/projects/{project_id}/stages", max_wait=max_wait, retries=0,
                                source=source, actor=actor)

    async def create_project_stage(self, project_id: str, name: str, *, requires_approval: bool = False,
                                   color: Optional[str] = None, max_wait: float = 15.0,
                                   source: str = "tier3_create_stage", actor: str = "") -> dict:
        payload: dict[str, Any] = {"name": name[:80], "requires_approval": bool(requires_approval)}
        if color:
            payload["color"] = color
        return await self._call("POST", f"/projects/{project_id}/stages", json=payload,
                                max_wait=max_wait, retries=0, source=source, actor=actor)

    async def update_job(self, job_id: str, *, stage_id: Optional[str] = None,
                         project_id: Optional[str] = None, folder_id: Optional[str] = None,
                         clear_stage: bool = False, max_wait: float = 15.0,
                         source: str = "tier3_patch_job", actor: str = "") -> dict:
        payload: dict[str, Any] = {}
        if project_id is not None:
            payload["project_id"] = project_id
        if folder_id is not None:
            payload["folder_id"] = folder_id
        if clear_stage:
            payload["stage_id"] = None
        elif stage_id is not None:
            payload["stage_id"] = stage_id
        return await self._call("PATCH", f"/jobs/{job_id}", json=payload,
                                max_wait=max_wait, retries=0, source=source, actor=actor)

    async def list_webhooks(self, *, max_wait: float = 15.0,
                            source: str = "tier3_webhooks_list", actor: str = "") -> dict:
        return await self._call("GET", "/webhooks", max_wait=max_wait, retries=0, source=source, actor=actor)

    async def create_webhook(self, url: str, events: list[str], *, description: str = "SynovAIBridge",
                             max_wait: float = 15.0, source: str = "tier3_webhooks_create", actor: str = "") -> dict:
        return await self._call("POST", "/webhooks",
                                json={"url": url, "events": events, "description": description},
                                max_wait=max_wait, retries=0, source=source, actor=actor)

    async def delete_webhook(self, webhook_id: str, *, max_wait: float = 15.0,
                             source: str = "tier3_webhooks_delete", actor: str = "") -> dict:
        return await self._call("DELETE", f"/webhooks/{webhook_id}", max_wait=max_wait, retries=0,
                                source=source, actor=actor)

    async def aclose(self) -> None:
        if hasattr(self.backend, "aclose"):
            await self.backend.aclose()


def _retry_after(headers: dict[str, str]) -> float:
    for h in ("retry-after",):
        if h in headers:
            try:
                return max(1.0, float(headers[h]))
            except ValueError:
                pass
    if "x-ratelimit-reset" in headers:
        try:
            v = float(headers["x-ratelimit-reset"])
            # Could be epoch seconds or seconds-until-reset; handle both.
            return max(1.0, v - time.time() if v > 1e9 else v)
        except ValueError:
            pass
    return 10.0


# ---------------------------------------------------------------- mock
@dataclass
class _MockJob:
    id: str
    email: str
    name: str
    smiles: str
    num_steps: int
    project_id: str
    created: float
    fail: bool = False
    tool: str = "predict_route"
    lengths: list[int] = field(default_factory=list)


@dataclass
class MockBackend:
    """Simulated SynovAI responses for local testing (no connection to SynovAI). Behaviour triggers:

    - email containing 'notenrolled'          -> student_not_enrolled
    - molecule name containing 'blocked'      -> compound_blocked
    - molecule name containing 'dangerous'    -> dangerous_target
    - molecule name containing 'failrun'      -> job ends in error
    - molecule name containing 'busy'         -> first POST gets 429 class_busy (Retry-After 1)
    - email containing 'twoprojects'          -> two open projects (student must pick)
    - email containing 'group2' / 'group3'    -> SynovAI group 2 / 3 (default Group 1)
    Jobs: queued for the first third of MOCK_JOB_SECONDS, then running, then success.
    Approve a group from /dev/mock (or MockBackend.approve(email)).
    """

    job_seconds: int = 60
    allowed_lengths: list[int] = field(default_factory=lambda: [2, 4, 7])
    runs_per_student: int = 2
    super_sample_per_student: int = 1
    clock: Any = time.time
    runs_used: dict[str, int] = field(default_factory=dict)
    super_sample_used: dict[str, int] = field(default_factory=dict)
    locked_groups: set[str] = field(default_factory=set)
    jobs: dict[str, _MockJob] = field(default_factory=dict)
    calls: list[tuple[str, str]] = field(default_factory=list)
    _busy_once: set[str] = field(default_factory=set)
    mock_outcomes: list[dict] = field(default_factory=list)
    mock_stages: list[dict] = field(default_factory=lambda: [
        {"id": "stg_route_sel", "name": "Route selection", "kind": "ROUTE_SELECTION", "color": "#7c3aed", "position": 0, "requires_approval": False},
        {"id": "stg_safety_rev", "name": "Safety review", "kind": "CUSTOM", "color": "#f59e0b", "position": 1, "requires_approval": True},
        {"id": "stg_approved_lab", "name": "Approved for bench", "kind": "IN_LAB_QUEUE", "color": "#10b981", "position": 2, "requires_approval": False},
        {"id": "stg_completed", "name": "Bench completed", "kind": "CUSTOM", "color": "#3b82f6", "position": 3, "requires_approval": False},
    ])
    mock_job_stages: dict[str, Optional[str]] = field(default_factory=dict)
    mock_webhooks: dict[str, dict] = field(default_factory=dict)

    @staticmethod
    def group_of(email: str) -> str:
        # The real class puts everyone in Group 1. An email containing 'group2' or 'group3'
        # lands in that group, to try the control panel's group rule.
        for n in (2, 3):
            if f"group{n}" in email:
                return f"Group {n}"
        return "Group 1"

    def approve(self, email: str) -> None:
        self.locked_groups.add(self.group_of(email))

    def _projects(self, email: str) -> list[dict]:
        group = self.group_of(email)
        left = max(self.runs_per_student - self.runs_used.get(email, 0), 0)
        ss_left = max(self.super_sample_per_student - self.super_sample_used.get(email, 0), 0)
        projs = [{
            "id": "mockproj001", "title": "Project 1: plan a route",
            "brief": "Choose a drug-like target and plan a synthesis.", "target_smiles": None,
            "due_at": "2027-02-15T05:00:00.000Z", "group_work": True,
            "runs_left": {"predict_route": left, "super_sample": ss_left},
            "group": {"name": group, "locked": group in self.locked_groups},
        }]
        if "twoprojects" in email:
            projs.append({**projs[0], "id": "mockproj002", "title": "Project 2: alternative route",
                          "group": {"name": group, "locked": False}})
        return projs

    async def request(self, method: str, path: str, params=None, json=None) -> RawResponse:
        self.calls.append((method, path))
        rem = max(0, 60 - (len(self.calls) % 60))
        rl_headers = {
            "x-ratelimit-limit": "60",
            "x-ratelimit-remaining": str(rem),
            "x-ratelimit-reset": str(int(self.clock()) + 60),
        }
        ok = lambda b, s=200: RawResponse(s, dict(rl_headers), b)  # noqa: E731
        err = lambda s, code, msg, **kw: RawResponse(s, {**rl_headers, **kw.pop("headers", {})}, {"status": "error", "code": code, "error": msg, **kw})  # noqa: E731

        if method == "GET" and path == "/health":
            ts = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(self.clock()))
            return ok({"status": "ok", "database": "ok", "models": "ok", "timestamp": ts})

        if method == "GET" and path == "/class/projects":
            email = (params or {}).get("on_behalf_of", "")
            if "notenrolled" in email:
                return ok({"status": "error", "code": "student_not_enrolled",
                           "error": "This email is not enrolled in the SynovAI class."})
            return ok({"status": "success", "class": {"id": "mockclass", "name": "CH 264 Organic Chemistry II (mock)"},
                       "run_types": ["predict_route", "super_sample"], "allowed_lengths": self.allowed_lengths,
                       "closes_at": "2027-05-01T00:00:00.000Z", "projects": self._projects(email)})

        if method == "GET" and path == "/jobs":
            status_filter = (params or {}).get("status")
            limit = int((params or {}).get("limit") or 50)
            items = []
            for job in sorted(self.jobs.values(), key=lambda j: j.created, reverse=True):
                age = self.clock() - job.created
                st = "running" if age < self.job_seconds else ("error" if job.fail else "success")
                if status_filter and st != status_filter:
                    continue
                created_iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(job.created))
                updated_iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(job.created + min(age, self.job_seconds)))
                items.append({"job_id": job.id, "status": st, "batch_id": None,
                              "created_at": created_iso, "updated_at": updated_iso})
                if len(items) >= limit:
                    break
            return ok({"status": "ok", "data": {"jobs": items, "next_cursor": None}})

        if method == "POST" and path == "/execute":
            j = json or {}
            email, name = j.get("on_behalf_of", ""), j.get("name", "")
            tool = j.get("tool", "")
            params_ = j.get("params") or {}
            if tool not in RUN_TOOLS or not params_.get("smiles") or not email:
                return err(400, "invalid_request", "Missing tool, on_behalf_of or params.smiles.")
            if "notenrolled" in email:
                return err(404, "student_not_enrolled", "This email is not enrolled in the SynovAI class.")
            lname = name.lower()
            if "busy" in lname and email not in self._busy_once:
                self._busy_once.add(email)
                return err(429, "class_busy", "Too many class runs at once. Retry shortly.", headers={"retry-after": "1"})
            projs = self._projects(email)
            pid = j.get("class_project")
            if not pid:
                if len(projs) > 1:
                    return err(400, "class_project_required", "Several projects are open; choose one.",
                               projects=[{"id": p["id"], "title": p["title"]} for p in projs])
                pid = projs[0]["id"]
            proj = next((p for p in projs if p["id"] == pid), None)
            if proj is None:
                return err(400, "invalid_request", "Unknown class_project.")
            if proj["group"]["locked"]:
                return err(409, "project_locked", "Your group's route has already been approved by the teacher.")
            if tool == "super_sample":
                raw_lengths = params_.get("lengths")
                lengths = list(self.allowed_lengths) if raw_lengths is None else raw_lengths
                if not isinstance(lengths, list) or not lengths or any(n not in self.allowed_lengths for n in lengths):
                    return err(403, "lengths_not_allowed", f"lengths must be drawn from {self.allowed_lengths}.")
                steps = lengths[0]
            else:
                steps = params_.get("num_steps")
                lengths = []
                if steps not in self.allowed_lengths:
                    return err(403, "lengths_not_allowed", f"num_steps must be one of {self.allowed_lengths}.")
            if (proj["runs_left"].get(tool) or 0) <= 0:
                return err(422, "run_limit_reached", f"You have no {tool} runs left.", limit="student")
            if "dangerous" in lname:
                return err(403, "dangerous_target", "This target was refused by the SynovAI safety check.")
            if "blocked" in lname:
                return err(403, "compound_blocked", "This compound is on the SynovAI block list.")
            if tool == "super_sample":
                self.super_sample_used[email] = self.super_sample_used.get(email, 0) + 1
            else:
                self.runs_used[email] = self.runs_used.get(email, 0) + 1
            raw_smi = params_["smiles"]
            desalted = None
            run_smi = raw_smi
            if "." in raw_smi:
                parts = [p for p in raw_smi.split(".") if p]
                parent = max(parts, key=len)
                removed = [p for p in parts if p != parent]
                if removed:
                    run_smi = parent
                    desalted = {
                        "original_smiles": raw_smi,
                        "submitted_smiles": parent,
                        "removed": removed,
                        "neutralized": False,
                        "note": f"Counter-ion ({', '.join(removed)}) was stripped before running the parent structure.",
                    }
            jid = "mockjob" + hashlib.sha1(f"{email}{name}{tool}{self.clock()}{len(self.jobs)}".encode()).hexdigest()[:10]
            self.jobs[jid] = _MockJob(jid, email, name, run_smi, steps, pid, self.clock(),
                                      fail="failrun" in lname, tool=tool, lengths=lengths)
            acc: dict[str, Any] = {
                "status": "accepted", "job_id": jid, "poll_url": f"/api/v1/jobs/{jid}",
                "view_url": f"https://mock.synovai.invalid/tasks/{jid}",
                "project_url": "https://mock.synovai.invalid/projects/mockgroup",
                "queue_position": 2, "class_project": pid, "on_behalf_of": email,
                "tool": tool, "cost_usd": 0, "schema_version": "1.0",
            }
            if tool == "super_sample":
                acc["lengths"] = lengths
                acc["grid_size"] = len(lengths) * 8
                acc["sweeping"] = f"{', '.join(map(str, lengths))} steps · all precedence levels · deep search on and off"
            if desalted:
                acc["desalted"] = desalted
            return ok(acc, 202)

        if method == "GET" and path == "/scoring-profiles":
            return ok({
                "status": "ok",
                "data": {
                    "built_in": [{"id": pid, "name": pname} for pid, pname in SCORING_PROFILES],
                    "custom": [],
                },
            })

        if method == "POST" and path == "/outcomes":
            rows = (json or {}).get("outcomes") or []
            if not isinstance(rows, list) or not rows:
                return err(400, "invalid_request", "outcomes must be a non-empty list.")
            for row in rows:
                ext = row.get("external_id")
                if ext:
                    self.mock_outcomes = [o for o in self.mock_outcomes if o.get("external_id") != ext]
                self.mock_outcomes.append(dict(row))
            return ok({"status": "ok", "recorded": len(rows), "skipped": [], "errors": []})

        if method == "GET" and path == "/projects":
            return ok({
                "projects": [{"id": "mockgroup", "name": "CH 264 Group 1 (mock)", "role": "owner", "fileable": True}],
                "next_cursor": None,
            })

        if method == "GET" and path.startswith("/projects/") and path.endswith("/stages"):
            pid = path.split("/")[2]
            return ok({
                "project": {"id": pid, "name": f"CH 264 Project ({pid})", "role": "owner", "fileable": True},
                "stages": list(self.mock_stages),
            })

        if method == "POST" and path.startswith("/projects/") and path.endswith("/stages"):
            pid = path.split("/")[2]
            j = json or {}
            nm = (j.get("name") or "").strip()
            if not nm:
                return err(400, "invalid_request", "Stage name is required.")
            stg = {
                "id": f"stg_custom_{len(self.mock_stages) + 1}",
                "name": nm[:80],
                "kind": "CUSTOM",
                "color": j.get("color") or "#146082",
                "position": len(self.mock_stages),
                "requires_approval": bool(j.get("requires_approval")),
            }
            self.mock_stages.append(stg)
            return ok({"project_id": pid, "stage": stg}, 201)

        if method == "PATCH" and path.startswith("/jobs/"):
            jid = path.split("/")[2]
            if jid not in self.jobs and not jid.startswith("mockjob"):
                return err(404, "job_not_found", "Job not found")
            j = json or {}
            sid = j.get("stage_id")
            if sid is not None:
                stg = next((s for s in self.mock_stages if s["id"] == sid), None)
                if stg is None:
                    return err(404, "stage_not_found", "Stage not found in project.")
                if stg.get("requires_approval") and j.get("simulate_non_owner"):
                    return ok({"status": "pending_approval", "decision_id": f"dec_{jid[:8]}",
                               "decision": {"target_stage_id": sid}}, 202)
            self.mock_job_stages[jid] = sid
            return ok({"status": "ok", "data": {"job_id": jid, "project_id": "mockgroup",
                                                "folder_id": None, "stage_id": sid}})

        if method == "GET" and path == "/webhooks":
            eps = [{k: v for k, v in ep.items() if k != "secret"} for ep in self.mock_webhooks.values()]
            return ok({"status": "ok", "data": {"endpoints": eps, "supportedEvents": DEFAULT_WEBHOOK_EVENTS}})

        if method == "POST" and path == "/webhooks":
            j = json or {}
            url = (j.get("url") or "").strip()
            evts = j.get("events") or DEFAULT_WEBHOOK_EVENTS
            if not url.startswith("http"):
                return err(400, "invalid_request", "Valid callback URL required.")
            wid = "wh_mock_" + hashlib.sha1(f"{url}{self.clock()}{len(self.mock_webhooks)}".encode()).hexdigest()[:8]
            secret = "whsec_mock_" + hashlib.sha1(f"sec{wid}{self.clock()}".encode()).hexdigest()[:24]
            ep = {
                "id": wid, "url": url, "events": list(evts),
                "description": j.get("description") or "SynovAIBridge",
                "isActive": True,
                "createdAt": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(self.clock())),
                "secret": secret,
            }
            self.mock_webhooks[wid] = ep
            return ok({"status": "ok", "data": dict(ep)}, 201)

        if method == "DELETE" and path.startswith("/webhooks/"):
            wid = path.split("/")[2]
            if wid not in self.mock_webhooks:
                return err(404, "not_found", "Webhook not found")
            del self.mock_webhooks[wid]
            return ok({"status": "ok"})

        if method == "POST" and path == "/library-convergence":
            j = json or {}
            job_ids = [x for x in (j.get("job_ids") or []) if isinstance(x, str) and x.strip()]
            if not job_ids:
                return err(400, "invalid_request", "job_ids must contain at least one job id.")
            min_frac = float(j.get("min_molecule_fraction", 0.1))
            n_mols = len(job_ids)
            # Mock shared building blocks across the selected class jobs
            candidates = [
                ("CC(=O)OC(C)=O", min(n_mols, max(1, n_mols)), n_mols * 2, 1.5),
                ("CCO", min(n_mols, max(1, (n_mols + 1) // 2)), max(2, n_mols), 2.0),
                ("CC(=O)O", min(n_mols, max(1, (n_mols + 1) // 2)), max(1, n_mols), 2.3),
                ("Nc1ccccc1", min(n_mols, max(1, n_mols // 2)), max(1, n_mols // 2), 1.8),
            ]
            intermediates = []
            for smi, mc, rc, depth in candidates:
                frac = round(mc / n_mols, 3) if n_mols else 0.0
                if frac < min_frac:
                    continue
                entries = []
                for jid in job_ids[:mc]:
                    jb = self.jobs.get(jid)
                    entries.append({
                        "job_id": jid,
                        "target_smiles": jb.smiles if jb else "CCOC(=O)c1ccc(N)cc1",
                        "target_name": jb.name if jb else jid,
                    })
                intermediates.append({
                    "smiles": smi,
                    "molecule_count": mc,
                    "molecule_fraction": frac,
                    "route_count": rc,
                    "avg_depth": depth,
                    "entries": entries,
                })
            return ok({
                "status": "ok",
                "data": {
                    "molecule_count": n_mols,
                    "total_routes": n_mols * 2,
                    "intermediates": intermediates,
                },
            })

        if method == "POST" and path.startswith("/jobs/") and path.endswith("/embed"):
            jid = path.split("/")[2]
            if jid not in self.jobs and not jid.startswith("mockjob"):
                return err(404, "not_found", "Job not found")
            ttl = int((json or {}).get("expires_in_seconds") or 3600)
            exp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(self.clock() + ttl))
            return ok({
                "status": "ok",
                "embed_url": f"https://mock.synovai.invalid/embed/tasks/{jid}?t=mock_demo_token",
                "expires_at": exp,
            })

        if method == "GET" and path.startswith("/jobs/") and path.endswith("/lab-prep"):
            jid = path.split("/")[2]
            job = self.jobs.get(jid)
            if job is None and not jid.startswith("mockjob"):
                return err(404, "not_found", "Job not found")
            route_idx = int((params or {}).get("route") or 1)
            target = job.smiles if job else "CCOC(=O)c1ccc(N)cc1"
            return ok(_mock_lab_prep(jid, target, route_idx))

        if method == "GET" and path.startswith("/jobs/") and path.endswith("/scored"):
            jid = path.split("/")[2]
            job = self.jobs.get(jid)
            if job is None and not jid.startswith("mockjob"):
                return err(404, "not_found", "Job not found")
            plist = params if isinstance(params, list) else list((params or {}).items())
            profile = next((v for k, v in plist if k == "profile"), "educational")
            excl_rxns = [v.lower() for k, v in plist if k == "exclude_reaction_type"]
            max_haz = next((v for k, v in plist if k == "max_hazard"), "")
            return ok(_mock_scored(jid, profile, excl_rxns, max_haz))

        if method == "GET" and path.startswith("/jobs/"):
            job = self.jobs.get(path.rsplit("/", 1)[-1])
            if job is None:
                return err(404, "not_found", "Job not found")
            age = self.clock() - job.created
            view = f"https://mock.synovai.invalid/tasks/{job.id}"
            if age < self.job_seconds:
                qp = 1 if age < self.job_seconds / 3 else None
                return ok({"status": "running", "queue_position": qp, "view_url": view})
            if job.fail:
                return ok({"status": "error", "error": "No routes found for this target (mock).", "view_url": view})
            return ok({"status": "success", "view_url": view, "result": _mock_result(job.smiles)})

        return err(403, "class_key_scope", "This key can't call that endpoint.")


def _mock_lab_prep(job_id: str, target_smiles: str, route_idx: int) -> dict:
    if route_idx == 2:
        proc = (
            "## Step 1 — Fischer Esterification\n"
            "- Combine starting material (1.0 equiv) in ethanol with catalytic H2SO4 at reflux (2 h).\n"
            "- Monitor by TLC; neutralize with saturated NaHCO3 and extract into ethyl acetate.\n\n"
            "## Step 2 — N-Acetylation\n"
            "- Treat ester intermediate with acetic acid and triethylamine in ethyl acetate at room temperature.\n\n"
            "## Step 3 — Mild Hydrolysis\n"
            "- Stir with K2CO3 in MeOH/H2O (1:1) until TLC indicates complete conversion; recrystallize.\n"
        )
        csv_text = (
            "name,smiles,role,step\n"
            "Ethanol,CCO,solvent,1\n"
            "Sulfuric acid,O=S(=O)(O)O,reagent,1\n"
            "Triethylamine,CCN(CC)CC,reagent,2\n"
            "Ethyl acetate,CCOC(C)=O,solvent,2\n"
            "Potassium carbonate,O=C(O[K])O[K],reagent,3\n"
        )
        hazards = (
            "# Hazards: sourced GHS and supplier SDS (mock)\n\n"
            "| Hazard Class | H-Codes | Steps |\n"
            "| --- | --- | --- |\n"
            "| Flammable liquid | H225 | 1, 2 |\n"
            "| Skin corrosion | H314 | 1 |\n\n"
            "Coverage: 4 with record · 0 no record · 0 not looked up.\n\n"
            "## Ethanol\n"
            "- Steps: 1\n"
            "- Signal word: Danger\n"
            "- H225: Highly flammable liquid and vapor\n"
            "- Source: PubChem GHS Classification (https://pubchem.ncbi.nlm.nih.gov/compound/702)\n"
            "- SDS: Verify against the supplier SDS before lab work.\n\n"
            "## Sulfuric acid\n"
            "- Steps: 1\n"
            "- Signal word: Danger\n"
            "- H314: Causes severe skin burns and eye damage\n"
            "- Source: PubChem GHS Classification (https://pubchem.ncbi.nlm.nih.gov/compound/1118)\n"
            "- SDS: Verify against the supplier SDS before lab work.\n"
        )
        green = "Estimated Atom Economy: 68% · Teaching-lab solvent profile: Green/Amber (ethanol, ethyl acetate, water)."
        shopping = {"reagents": ["O=S(=O)(O)O", "CCN(CC)CC", "O=C(O[K])O[K]"], "solvents": ["CCO", "CCOC(C)=O", "CO", "O"], "catalysts": []}
        step_count = 3
    else:
        proc = (
            "## Step 1 — Acetylation (mock)\n"
            "- Dissolve starting material (1.0 equiv) in dichloromethane with pyridine (1.2 equiv) at 0 °C.\n"
            "- Add acetic anhydride (1.1 equiv) dropwise and stir 1 h while monitoring by TLC.\n\n"
            "## Step 2 — Alkaline Deprotection (mock)\n"
            "- Treat crude intermediate with aqueous NaOH in MeOH/H2O at room temperature (45 min).\n"
            "- Acidify gently, collect solid by vacuum filtration, and recrystallize from ethanol/water.\n"
        )
        csv_text = (
            "name,smiles,role,step\n"
            "Acetic anhydride,CC(=O)OC(C)=O,reagent,1\n"
            "Pyridine,c1ccncc1,reagent,1\n"
            "Dichloromethane,ClCCl,solvent,1\n"
            "Sodium hydroxide,O[Na],reagent,2\n"
            "Methanol,CO,solvent,2\n"
        )
        hazards = (
            "# Hazards: sourced GHS and supplier SDS (mock)\n\n"
            "| Hazard Class | H-Codes | Steps |\n"
            "| --- | --- | --- |\n"
            "| Corrosive / Flammable | H226, H314 | 1, 2 |\n"
            "| Suspected carcinogen | H351 | 1 |\n\n"
            "Coverage: 5 with record · 0 no record · 0 not looked up.\n\n"
            "## Acetic anhydride\n"
            "- Steps: 1\n"
            "- Signal word: Danger\n"
            "- H226: Flammable liquid and vapor; H314: Causes severe skin burns and eye damage\n"
            "- Source: PubChem GHS Classification (https://pubchem.ncbi.nlm.nih.gov/compound/7918)\n"
            "- SDS: Verify against the supplier SDS before lab work.\n\n"
            "## Dichloromethane\n"
            "- Steps: 1\n"
            "- Signal word: Warning\n"
            "- H351: Suspected of causing cancer (use fume hood; halogenated waste stream)\n"
            "- Source: PubChem GHS Classification (https://pubchem.ncbi.nlm.nih.gov/compound/6344)\n"
            "- SDS: Verify against the supplier SDS before lab work.\n"
        )
        green = "Estimated Atom Economy: 74% · Solvent alert: dichloromethane in Step 1 (consider ethyl acetate swap)."
        shopping = {"reagents": ["CC(=O)OC(C)=O", "c1ccncc1", "O[Na]"], "solvents": ["ClCCl", "CO", "O"], "catalysts": []}
        step_count = 2
    return {
        "status": "ok",
        "data": {
            "job_id": job_id,
            "route_index": route_idx,
            "target_smiles": target_smiles,
            "step_count": step_count,
            "procedure_markdown": proc,
            "reagent_csv": csv_text,
            "hazards_markdown": hazards,
            "green_summary_markdown": green,
            "shopping_list": shopping,
        },
    }


def _mock_scored(job_id: str, profile: str, excl_rxns: list[str], max_hazard: str) -> dict:
    pname = dict(SCORING_PROFILES).get(profile, profile.title())
    # Route 2 scores slightly higher on 'green' (no DCM), Route 1 scores higher on 'educational'/others
    r1_score = 7.4 if profile == "green" else 8.7
    r2_score = 8.6 if profile == "green" else 7.8
    r1 = {
        "originalRouteIndex": 0,
        "composite": r1_score,
        "compositeLabel": "good" if r1_score >= 8 else "moderate",
        "weakest_step": {"confidence": 8.0, "step_number": 1},
        "dimensions": [
            {"id": "route-confidence", "name": "Route Confidence", "score": 9.0, "confidence": "high",
             "details": "2 steps, all literature-precedented", "rationale": None},
            {"id": "teaching-feasibility", "name": "Teaching-Lab Feasibility", "score": 8.5, "confidence": "high",
             "details": "Standard glassware, room-temp/mild workup", "rationale": "Fits 6–8 week lab schedule cleanly."},
            {"id": "process-viability", "name": "Greenness & Solvents", "score": 6.4, "confidence": "moderate",
             "details": "Uses dichloromethane in Step 1 (amber/red solvent)", "rationale": "Halogenated solvent lowers green score."},
        ],
        "hazards": {
            "ghs": {"coverage": {"with_record": 5, "not_looked_up": 0}, "source": {"name": "PubChem", "url": "https://pubchem.ncbi.nlm.nih.gov/"}},
            "ghs_status": "looked-up",
            "note": "Sourced from PubChem GHS (mock). Verify against supplier SDS.",
        },
        "_rxns": "mockacetylation mockdeprotection",
        "_haz": "warning",
    }
    r2 = {
        "originalRouteIndex": 1,
        "composite": r2_score,
        "compositeLabel": "good" if r2_score >= 8 else "moderate",
        "weakest_step": {"confidence": 7.2, "step_number": 2},
        "dimensions": [
            {"id": "route-confidence", "name": "Route Confidence", "score": 7.5, "confidence": "moderate",
             "details": "3 steps, all literature-precedented", "rationale": None},
            {"id": "teaching-feasibility", "name": "Teaching-Lab Feasibility", "score": 8.1, "confidence": "high",
             "details": "Classic Fischer esterification + amidation", "rationale": "Strong OChem II teaching transformations."},
            {"id": "process-viability", "name": "Greenness & Solvents", "score": 8.9, "confidence": "high",
             "details": "Ethanol, ethyl acetate, and water (green solvents)", "rationale": "Avoids halogenated solvents."},
        ],
        "hazards": {
            "ghs": {"coverage": {"with_record": 4, "not_looked_up": 0}, "source": {"name": "PubChem", "url": "https://pubchem.ncbi.nlm.nih.gov/"}},
            "ghs_status": "looked-up",
            "note": "Sourced from PubChem GHS (mock). Verify against supplier SDS.",
        },
        "_rxns": "fischeresterification n-acetylation hydrolysis",
        "_haz": "danger",
    }
    ranked, excluded = [], []
    for item in (r1, r2):
        reasons = []
        for ex in excl_rxns:
            if ex in item["_rxns"]:
                reasons.append(f"Matched excluded reaction type '{ex}'")
        if max_hazard == "danger" and item["_haz"] == "danger":
            reasons.append("Contains GHS Danger reagent (H314 sulfuric acid)")
        elif max_hazard == "warning" and item["_haz"] in ("warning", "danger"):
            reasons.append("Contains GHS Warning/Danger reagent")
        clean = {k: v for k, v in item.items() if not k.startswith("_")}
        if reasons:
            excluded.append({"route_index": item["originalRouteIndex"] + 1, "reasons": reasons})
        else:
            ranked.append(clean)
    ranked.sort(key=lambda x: x["composite"], reverse=True)
    return {
        "status": "ok",
        "data": {
            "job_id": job_id,
            "profile": {"id": profile, "name": pname},
            "total_routes": 2,
            "ranked": ranked,
            "excluded": excluded,
        },
    }


def _mock_result(smiles: str) -> dict:
    """Made-up route trees in SynovAI's result shape (path_dicts / max_conf_idx), for the mock only.

    The chemistry is not real: the target is "made" from itself plus common reagents, so the
    route explainer and route comparison tools have realistic multi-route data in test mode.
    """
    def md(rxn, reagents, solvents, y, sd, sc=8, cf=9, refs=(101, 102)):
        return {"rxn_type": rxn, "est_yield": y, "std_yield": sd, "top_reagent": reagents,
                "top_solvent": solvents, "scalabilityindex": sc, "confidenceestimate": cf,
                "internal_reference_index": list(refs)}
    first = {"smiles": smiles, "children": [{"smiles": smiles}, {"smiles": "CC(=O)OC(C)=O"}],
             "reference_metadata": md("Mockacetylation", ["c1ccncc1"], ["ClCCl"], 85, 10, 8, 9, (101, 102))}
    route1 = {"smiles": smiles, "children": [first],
              "reference_metadata": md("Mockdeprotection", ["O[Na]"], ["CO", "O"], 90, 5, 8, 9, (204,)),
              "route_scores": {"average_confidence": 9.0, "no_reference_count": 0, "average_scalability": 8.0}}

    alt1 = {"smiles": smiles, "children": [{"smiles": smiles}, {"smiles": "CCO"}],
            "reference_metadata": md("Fischeresterification", ["O=S(=O)(O)O"], ["CCO"], 82, 8, 9, 7.5, (301,))}
    alt2 = {"smiles": smiles, "children": [alt1, {"smiles": "CC(=O)O"}],
            "reference_metadata": md("N-acetylation", ["CCN(CC)CC"], ["CCOC(C)=O"], 76, 9, 8, 7.2, (302, 303))}
    route2 = {"smiles": smiles, "children": [alt2],
              "reference_metadata": md("Hydrolysis", ["O=C(O[K])O[K]"], ["CO", "O"], 88, 6, 8, 7.8, (304,)),
              "route_scores": {"average_confidence": 7.5, "no_reference_count": 0, "average_scalability": 8.3}}
    return {"path_dicts": [route1, route2], "max_conf_idx": 0}
