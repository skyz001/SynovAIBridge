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
            if resp.status >= 400 or (code and body.get("status") not in ("success", "accepted", "ok")):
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
