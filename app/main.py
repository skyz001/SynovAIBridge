"""SynovAIBridge web app: sign in -> paste -> check -> confirm -> submit -> status."""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from functools import lru_cache
from pathlib import Path
from typing import Optional
from urllib.parse import quote

from fastapi import FastAPI, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.concurrency import run_in_threadpool
from starlette.middleware.sessions import SessionMiddleware

from . import admin, auth, chem, explain, poller
from .entra import EntraClient, EntraConfig, SSOError
from .config import Settings, load_settings
from .mode import MODE_LABELS, Bridge
from .parse import ParseError, parse_block
from .store import Store, now_iso
from .synovai import (
    FAILURE_MODES, FAILURE_MODE_LABELS, OUTCOME_STATUSES, OUTCOME_STATUS_LABELS,
    RUN_TOOLS, SCORING_PROFILES, SCORING_PROFILE_IDS, TOOL_LABELS, MockBackend, SynovAIError,
)

log = logging.getLogger("synovaibridge")
TEMPLATES = Jinja2Templates(directory=str(Path(__file__).parent / "templates"))
TEMPLATES.env.filters["chemname"] = lambda smi: explain.name_of(smi or "") or explain.formula_of(smi or "")
TEMPLATES.env.filters["molview_url"] = lambda smi: "https://molview.org/?smiles=" + quote(smi or "", safe="")


def _asset_version() -> str:
    h = hashlib.sha256()
    sdir = Path(__file__).parent / "static"
    for name in ("tokens.css", "console.css", "brand-icon.svg", "brand-icon-topbar.svg"):
        p = sdir / name
        if p.exists():
            h.update(p.read_bytes())
    return h.hexdigest()[:10]


ASSET_V = _asset_version()

STATUS_LABELS = {
    "draft": "Not submitted yet",
    "submitting": "Sending to SynovAI…",
    "queued": "Queued",
    "running": "Running",
    "done": "Done: awaiting instructor review",
    "failed": "Run failed",
    "refused": "Not accepted by SynovAI",
    "submit_unknown": "Unclear whether it was sent",
    "approved": "Approved by instructor",
    "cancelled": "Cancelled",
    "void": "Voided by instructor",
}

# What happens to a draft when POST /execute fails with this code.
RETRY_CODES = {"class_busy", "engine_busy", "rate_limit_exceeded", "bridge_busy", "models_unavailable",
               "submit_failed", "class_project_required", "lengths_not_allowed",
               "synovai_paused", "synovai_daily_limit"}
STUDENT_HINTS = {
    "student_not_enrolled": "Your email isn't enrolled in the SynovAI class. Ask your instructor to add you.",
    "project_closed": "The project isn't open for runs right now.",
    "project_locked": "Your group's route has already been approved, so no more runs are needed.",
    "run_limit_reached": "You (or your group) have used all available runs.",
    "run_type_not_allowed": "This class doesn't allow this SynovAI run method. Tell your instructor.",
    "dangerous_target": "SynovAI's safety check refused this molecule. Choose another target with the bot.",
    "compound_blocked": "This molecule is on SynovAI's block list. Choose another target with the bot.",
    "invalid_smiles": "SynovAI couldn't read the structure. Ask the bot for a corrected block.",
    "addon_inactive": "The SynovAI class add-on is switched off or outside its dates. Tell your instructor.",
    "key_inactive": "The bridge's SynovAI access is not active. Tell your instructor.",
    "class_key_scope": "The bridge's SynovAI access is misconfigured. Tell your instructor.",
    "synovai_paused": "SynovAI requests are temporarily paused by the instructor. Please check back shortly.",
    "synovai_daily_limit": "The class's daily SynovAI request safety cap has been reached. Tell your instructor.",
}


def create_app(settings: Optional[Settings] = None, *, mock_backend: Optional[MockBackend] = None,
               name_resolver=None, start_poller: bool = True, entra_http=None,
               live_backend_factory=None) -> FastAPI:
    settings = settings or load_settings()
    store = Store(settings.db_path)
    # The simulator always exists: test runs made before a switch to publish mode still finish.
    mock = mock_backend or MockBackend(job_seconds=settings.mock_job_seconds,
                                       allowed_lengths=settings.mock_allowed_lengths,
                                       runs_per_student=settings.mock_runs_per_student,
                                       super_sample_per_student=settings.mock_super_sample_per_student)
    bridge = Bridge(settings, store, mock, live_backend_factory)
    poller_status = poller.PollerStatus()
    entra = None
    if settings.sso_mode == "oidc":
        entra = EntraClient(EntraConfig(tenant_id=settings.entra_tenant_id, client_id=settings.entra_client_id,
                                        client_secret=settings.entra_client_secret,
                                        allowed_domain=settings.student_email_domain,
                                        email_claims=tuple(settings.entra_email_claims)), http=entra_http)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        task = None
        if start_poller:
            task = asyncio.create_task(poller.run_forever(store, bridge, settings.poll_job_seconds,
                                                          settings.approval_check_seconds, status=poller_status))
        log.info("SynovAIBridge started: mode=%s, sign-in=%s", bridge.mode, settings.sso_mode)
        if bridge.live_blocked:
            log.warning("Publish mode is chosen but there is no usable SynovAI key; running in test mode")
        yield
        if task:
            task.cancel()
        await bridge.aclose()
        if entra:
            await entra.aclose()

    app = FastAPI(title="SynovAIBridge", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    app.mount("/static", StaticFiles(directory=str(Path(__file__).parent / "static")), name="static")
    app.add_middleware(SessionMiddleware, secret_key=settings.session_secret, same_site="lax",
                       https_only=settings.public or settings.synovai_mode == "live", max_age=8 * 3600)
    app.state.settings, app.state.store, app.state.bridge = settings, store, bridge
    app.state.mock = mock
    app.state.poller_status = poller_status
    login_limiter = auth.LoginLimiter()
    app.state.login_limiter = login_limiter

    def render(request: Request, name: str, status_code: int = 200, **ctx):
        ctx.setdefault("panel", store.get_settings())
        mode = bridge.mode
        ctx.update(mode=mode, mode_label=MODE_LABELS[mode], live_blocked=bridge.live_blocked,
                   tool_labels=TOOL_LABELS, scoring_profiles=SCORING_PROFILES,
                   outcome_statuses=OUTCOME_STATUSES, outcome_status_labels=OUTCOME_STATUS_LABELS,
                   failure_modes=FAILURE_MODES, failure_mode_labels=FAILURE_MODE_LABELS,
                   has_read_key=bool(bridge.read_key()))
        ctx.update(request=request, email=auth.current_email(request), settings=settings,
                   is_instructor=auth.is_instructor(request), labels=STATUS_LABELS,
                   asset_v=ASSET_V,
                   csrf=auth.csrf_token(request) if auth.current_email(request) else "")
        return TEMPLATES.TemplateResponse(request, name, ctx, status_code=status_code)

    def own(request: Request, sub_id: int) -> dict:
        email = auth.require_email(request)
        sub = store.get(sub_id)
        if not sub or (sub["sso_email"] != email and not auth.is_instructor(request)):
            raise HTTPException(404, "Submission not found")
        return sub

    # ------------------------------------------------------------ pages
    @app.get("/health")
    async def health():
        return JSONResponse({"ok": True, "synovai_mode": bridge.mode, "sso_mode": settings.sso_mode,
                             "calls_available_this_minute": bridge.client.limiter.available()})

    @app.get("/", response_class=HTMLResponse)
    async def home(request: Request):
        if not auth.current_email(request):
            return RedirectResponse("/login", 303)
        return RedirectResponse("/choose" if auth.is_instructor(request) else "/start", 303)

    @app.get("/start", response_class=HTMLResponse)
    async def student_welcome(request: Request):
        email = auth.require_email(request)
        subs = store.for_email(email)
        return render(request, "welcome.html", subs=subs)

    @app.get("/choose", response_class=HTMLResponse)
    async def choose_page(request: Request):
        auth.require_email(request)
        if not auth.is_instructor(request):
            return RedirectResponse("/start", 303)
        counts = store.status_counts()
        active_n = sum(counts.get(s, 0) for s in ("submitting", "queued", "running"))
        attn_ids = {s["id"] for s in store.search(status="attention", limit=50)} | {
            s["id"] for s in store.search(flagged=True, limit=50)
        }
        return render(
            request, "choose.html",
            active_count=active_n,
            attention_count=len(attn_ids),
            total_count=sum(n for s, n in counts.items() if s not in ("draft", "cancelled")),
        )

    @app.get("/login", response_class=HTMLResponse)
    async def login_page(request: Request):
        return render(request, "login.html", error=None)

    @app.post("/login", response_class=HTMLResponse)
    async def login(request: Request, email: str = Form(""), password: str = Form("")):
        if settings.sso_mode not in ("dev", "codes"):
            raise HTTPException(404)
        email = email.strip().lower()
        ip = request.client.host if request.client else ""
        limiter = app.state.login_limiter
        if limiter.is_limited(ip, email):
            return render(request, "login.html", 429,
                          error="Too many failed sign-in attempts. Please wait a few minutes and try again.")
        code_sig = ""
        pw_sig = ""
        if settings.sso_mode == "codes":
            err, code_sig, pw_sig = auth.codes_login_error(app, email, password)
        else:
            err, pw_sig = auth.dev_login_check(app, email, password, auth.test_login_allowed(app))
        if err:
            limiter.record_failure(ip, email)
            await asyncio.sleep(1)  # slow down password guessing
            return render(request, "login.html", 400, error=err)
        limiter.clear_email(email)
        auth.sign_in(request, email, code_sig=code_sig, pw_sig=pw_sig)
        return RedirectResponse("/choose" if auth.is_instructor(request) else "/start", 303)

    @app.get("/sso/start")
    async def sso_start(request: Request):
        if not entra:
            raise HTTPException(404)
        redirect_uri = settings.entra_redirect_uri or str(request.url_for("auth_callback"))
        return RedirectResponse(entra.start(request.session, redirect_uri), 303)

    @app.get("/auth/callback", name="auth_callback", response_class=HTMLResponse)
    async def auth_callback(request: Request):
        if not entra:
            raise HTTPException(404)
        try:
            email = await entra.finish(request.session, dict(request.query_params))
        except SSOError as exc:
            log.warning("SSO sign-in failed: %s", exc.detail)
            return render(request, "login.html", 400, error=exc.message)
        auth.sign_in(request, email)
        log.info("SSO sign-in: %s", email)
        return RedirectResponse("/choose" if auth.is_instructor(request) else "/start", 303)

    @app.post("/logout")
    async def logout(request: Request):
        request.session.clear()
        if entra:
            # Also end the Microsoft session, so the next person on a shared computer starts clean.
            return RedirectResponse(entra.logout_redirect(str(request.url_for("login_page"))), 303)
        return RedirectResponse("/login", 303)

    @app.get("/submit", response_class=HTMLResponse)
    async def submit_page(request: Request):
        email = auth.require_email(request)
        panel = store.get_settings()
        subs = store.for_email(email)
        allowance = _allowance_view(bridge, subs, email, _run_tool(panel.get("run_tool")))
        return render(request, "submit.html", errors=[], pasted="", subs=subs,
                      allowance=allowance, msg=request.session.pop("flash", ""))

    @app.post("/submit/allowance")
    async def check_allowance(request: Request, csrf: str = Form("")):
        email = auth.require_email(request)
        auth.check_csrf(request, csrf)
        mode = bridge.mode
        client = bridge.client_for(mode)
        if client is None:
            request.session["flash"] = "SynovAI isn't connected right now."
            return RedirectResponse("/submit", 303)
        if client.limiter.available() <= poller.RESERVE:
            request.session["flash"] = "SynovAI is busy right now. Try checking again in a moment."
            return RedirectResponse("/submit", 303)
        try:
            pre = await client.get_projects(email, max_wait=0, source="student_allowance")
        except SynovAIError as exc:
            bridge.set_allowance(mode, email, {
                "_error_code": exc.code,
                "_error_text": STUDENT_HINTS.get(exc.code, exc.message),
                "_checked_at": now_iso(),
            })
            return RedirectResponse("/submit", 303)
        pre["_checked_at"] = now_iso()
        bridge.set_allowance(mode, email, pre)
        return RedirectResponse("/submit", 303)

    @app.post("/submit", response_class=HTMLResponse)
    async def submit(request: Request, block: str = Form(""), csrf: str = Form("")):
        email = auth.require_email(request)
        auth.check_csrf(request, csrf)
        panel = store.get_settings()
        tool = _run_tool(panel.get("run_tool"))

        def fail(errors, code=400):
            subs = store.for_email(email)
            return render(request, "submit.html", code, errors=errors, pasted=block, subs=subs,
                          allowance=_allowance_view(bridge, subs, email, tool), msg="")

        if panel["submissions_open"] != "1":
            return fail([panel["closed_message"]], 409)
        try:
            sub = parse_block(block, settings.student_email_domain)
        except ParseError as exc:
            return fail(exc.errors)
        if sub.student_email and sub.student_email != email:
            return fail([f"The block is for {sub.student_email}, but you're signed in as {email}. "
                         "You can only submit your own block. If the bot got your email wrong, "
                         "ask for a new block or remove the STUDENT_EMAIL line."])

        result = await run_in_threadpool(chem.check, sub.smiles, sub.molecule_name, settings.name_check,
                                         name_resolver, auto_fix=True)
        if not result.ok:
            return fail(result.errors)

        mode = bridge.mode
        try:
            pre = await bridge.client_for(mode).get_projects(email, source="submit_precheck")
        except SynovAIError as exc:
            if exc.code == "student_not_enrolled":
                bridge.set_allowance(mode, email, {
                    "_error_code": exc.code,
                    "_error_text": STUDENT_HINTS.get(exc.code, exc.message),
                    "_checked_at": now_iso(),
                })
            return fail([STUDENT_HINTS.get(exc.code, exc.message)])
        bridge.set_allowance(mode, email, {**pre, "_checked_at": now_iso()})
        expected_group = store.get_student_group(email) or panel["current_group"]
        errors, warnings, projects = check_precheck(pre, expected_group, sub.route_steps,
                                                    panel["group_mismatch"], tool=tool)
        if errors:
            return fail(errors)

        sub_id = store.create_draft(
            sso_email=email, block_email=sub.student_email, block_group=sub.group, run_mode=mode,
            run_tool=tool, bridge_group=expected_group,
            synovai_group=(projects[0].get("group") or {}).get("name"),
            molecule_name=sub.molecule_name, smiles=sub.smiles,
            canonical_smiles=result.canonical_smiles, inchikey=result.inchikey, formula=result.formula,
            name_check=result.name_check, route_steps=sub.route_steps, rationale=sub.rationale,
            transcript=sub.transcript, raw_block=sub.raw_block,
            warnings="\n".join(result.warnings + warnings), precheck=json.dumps(pre),
        )
        return RedirectResponse(f"/confirm/{sub_id}", 303)

    @app.get("/confirm/{sub_id}", response_class=HTMLResponse)
    async def confirm_page(request: Request, sub_id: int):
        sub = own(request, sub_id)
        if sub["status"] != "draft":
            return RedirectResponse(f"/status/{sub_id}", 303)
        panel = store.get_settings()
        return render(request, "confirm.html", **confirm_ctx(sub, panel.get("super_sample_lengths", "")), error=None)

    @app.post("/confirm/{sub_id}", response_class=HTMLResponse)
    async def confirm(request: Request, sub_id: int, route_steps: Optional[int] = Form(None),
                      class_project: str = Form(""), csrf: str = Form("")):
        sub = own(request, sub_id)
        auth.check_csrf(request, csrf)
        if sub["sso_email"] != auth.current_email(request):
            raise HTTPException(403, "Only the student can submit their own block.")
        panel = store.get_settings()
        ctx = confirm_ctx(sub, panel.get("super_sample_lengths", ""))
        if panel["submissions_open"] != "1":
            return render(request, "confirm.html", 409, **ctx, error=panel["closed_message"])
        if (sub.get("run_mode") or "mock") != bridge.mode:
            # Pasted before the instructor switched between test and publish mode: the projects and
            # run counts on this page came from the other side, so start again.
            store.update(sub_id, status="cancelled")
            return render(request, "submit.html", 409, pasted=sub["raw_block"], subs=store.for_email(sub["sso_email"]),
                          allowance=None, msg="",
                          errors=["The bridge switched between test mode and publish mode after you pasted "
                                  "this block. Nothing was sent. Press Check block again to continue."])
        tool = sub.get("run_tool") or "predict_route"
        if tool != _run_tool(panel.get("run_tool")):
            store.update(sub_id, status="cancelled")
            return render(request, "submit.html", 409, pasted=sub["raw_block"], subs=store.for_email(sub["sso_email"]),
                          allowance=None, msg="",
                          errors=["The instructor changed the SynovAI run method after you pasted this block. "
                                  "Nothing was sent. Press Check my submission again to continue."])
        selected_lengths: list[int] = []
        if tool == "super_sample":
            selected_lengths = ctx["sweep_lengths"]
            steps_to_store = sub["route_steps"]
        else:
            if route_steps is None or route_steps not in ctx["allowed_lengths"]:
                return render(request, "confirm.html", 400, **ctx, error="Choose one of the allowed route lengths.")
            steps_to_store = route_steps
        proj = next((p for p in ctx["projects"] if p["id"] == class_project), None)
        if proj is None:
            return render(request, "confirm.html", 400, **ctx, error="Choose a project.")
        if not store.claim_for_submit(sub_id):
            return RedirectResponse(f"/status/{sub_id}", 303)

        store.update(sub_id, route_steps=steps_to_store,
                     lengths=",".join(map(str, selected_lengths)) if selected_lengths else None,
                     class_project=proj["id"], project_title=proj.get("title"),
                     synovai_group=(proj.get("group") or {}).get("name"))
        try:
            acc = await bridge.client_for(sub.get("run_mode")).execute(
                email=sub["sso_email"], class_project=proj["id"],
                name=sub["molecule_name"], smiles=sub["canonical_smiles"] or sub["smiles"],
                num_steps=None if tool == "super_sample" else steps_to_store,
                tool=tool, lengths=selected_lengths if tool == "super_sample" else None,
                source="submit_execute",
            )
        except SynovAIError as exc:
            log.info("submit %s refused: %s", sub_id, exc.code)
            if exc.code == "network_error":
                store.update(sub_id, status="submit_unknown", error_code=exc.code,
                             error_text="The connection to SynovAI dropped while sending. Check your SynovAI "
                                        "project before trying again, so you don't use a second run.")
                return RedirectResponse(f"/status/{sub_id}", 303)
            hint = STUDENT_HINTS.get(exc.code, "")
            msg = f"{exc.message} {hint}".strip()
            if exc.code in RETRY_CODES:
                store.update(sub_id, status="draft")
                if exc.retry_after:
                    msg += f" Try again in about {int(exc.retry_after) + 1} seconds."
                return render(request, "confirm.html", 409,
                              **confirm_ctx(store.get(sub_id), panel.get("super_sample_lengths", "")), error=msg)
            store.update(sub_id, status="refused", error_code=exc.code, error_text=msg, finished_at=now_iso())
            return RedirectResponse(f"/status/{sub_id}", 303)

        exec_meta = {k: acc[k] for k in ("desalted", "grid_size", "sweeping", "schema_version") if acc.get(k) is not None}
        store.update(sub_id, status="queued" if acc.get("queue_position") else "running",
                     job_id=acc.get("job_id"), view_url=acc.get("view_url"), project_url=acc.get("project_url"),
                     queue_position=acc.get("queue_position"), submitted_at=now_iso(),
                     execute_meta=json.dumps(exec_meta) if exec_meta else None)
        bridge.clear_allowance(sub.get("run_mode") or "mock", sub["sso_email"])
        return RedirectResponse(f"/status/{sub_id}", 303)

    @app.post("/cancel/{sub_id}")
    async def cancel(request: Request, sub_id: int, csrf: str = Form("")):
        own(request, sub_id)
        auth.check_csrf(request, csrf)
        store._exec("UPDATE submissions SET status='cancelled' WHERE id=? AND status='draft'", (sub_id,))
        return RedirectResponse("/submit", 303)

    @app.get("/status/{sub_id}", response_class=HTMLResponse)
    async def status_page(request: Request, sub_id: int):
        sub = own(request, sub_id)
        if sub["status"] == "draft":
            return RedirectResponse(f"/confirm/{sub_id}", 303)
        # This page only reads the database; the background poller talks to SynovAI.
        routes = explain.parse_result(sub.get("job_result")) if sub["status"] in ("done", "approved") else None
        exec_meta = _parse_json(sub.get("execute_meta"))
        outcomes = store.list_outcomes(sub_id=sub_id) if sub["status"] in ("done", "approved") else []
        return render(request, "status.html", sub=sub, routes=routes, exec_meta=exec_meta,
                      outcomes=outcomes, msg=request.session.pop("flash", ""),
                      elapsed=elapsed_text(sub.get("submitted_at")))

    @app.get("/mol.svg")
    async def mol_image(request: Request, s: str = ""):
        """Structure drawing for the route explainer. Signed-in users only; drawn locally with RDKit."""
        auth.require_email(request)
        svg = _mol_svg_cached(s[:600])
        if svg is None:
            raise HTTPException(404, "Unreadable structure")
        return Response(svg, media_type="image/svg+xml", headers={"Cache-Control": "private, max-age=86400"})

    # ------------------------------------------------------------ Tier 2 read-only SynovAI endpoints (toggleable)
    def _tier2_ready(request: Request, sub: dict, feat: str):
        adm_on = store.setting(f"feat_{feat}_admin") == "1"
        stu_on = store.setting(f"feat_{feat}_student") == "1"
        allowed = (adm_on or stu_on) if auth.is_instructor(request) else stu_on
        if not allowed:
            raise HTTPException(404, "This feature is turned off.")
        if sub["status"] not in ("done", "approved") or not sub.get("job_id"):
            return None, None, "Routes must be completed in SynovAI before using this tool."
        run_mode = sub.get("run_mode") or "mock"
        client = bridge.read_client_for(run_mode)
        if client is None:
            return None, run_mode, (
                "No SynovAI read-only API key is configured. An instructor can add one under "
                "Overview → SynovAI read-only key (or set SYNOVAI_READ_KEY)."
            )
        return client, run_mode, ""

    @app.post("/submissions/{sub_id}/embed")
    async def submission_embed(request: Request, sub_id: int, csrf: str = Form("")):
        sub = own(request, sub_id)
        auth.check_csrf(request, csrf)
        actor = auth.current_email(request) or ""
        client, run_mode, err_msg = _tier2_ready(request, sub, "embed")
        if err_msg:
            return JSONResponse({"ok": False, "error": err_msg}, status_code=400, headers={"Cache-Control": "no-store"})
        try:
            resp = await client.create_embed(sub["job_id"], expires_in_seconds=3600,
                                             source="tier2_embed", actor=actor)
        except SynovAIError as exc:
            return JSONResponse({"ok": False, "error": exc.message, "code": exc.code},
                                status_code=502 if exc.http_status >= 500 else 400,
                                headers={"Cache-Control": "no-store"})
        # Never log embed_url (the query token authorizes access to this job).
        return JSONResponse({
            "ok": True,
            "embed_url": resp.get("embed_url") or "",
            "expires_at": resp.get("expires_at") or "",
            "is_mock": run_mode == "mock",
        }, headers={"Cache-Control": "no-store"})

    async def _fetch_lab_prep(request: Request, sub: dict, route: int, actor: str) -> tuple[Optional[dict], str]:
        client, run_mode, err_msg = _tier2_ready(request, sub, "lab_prep")
        if err_msg:
            return None, err_msg
        route = max(1, min(200, int(route)))
        ckey = ("lab_prep", run_mode, sub["job_id"], route)
        cached = bridge.get_tier2_cache(ckey, max_age=600.0)
        if cached is not None:
            return cached, ""
        try:
            resp = await client.get_lab_prep(sub["job_id"], route=route, source="tier2_lab_prep", actor=actor)
        except SynovAIError as exc:
            return None, exc.message
        data = resp.get("data") if isinstance(resp.get("data"), dict) else resp
        data = dict(data)
        # Enrich shopping list entries with common names/formulas while preserving original SMILES.
        raw_shop = data.get("shopping_list") if isinstance(data.get("shopping_list"), dict) else {}
        enriched_shop = {}
        for cat in ("reagents", "solvents", "catalysts"):
            items = []
            for entry in raw_shop.get(cat) or []:
                if isinstance(entry, str):
                    items.append(explain.chem_label(entry))
                elif isinstance(entry, dict):
                    smi = entry.get("smiles") or ""
                    lab = explain.chem_label(smi) if smi else {"smiles": "", "name": "", "formula": ""}
                    items.append({
                        "smiles": smi,
                        "name": entry.get("name") or lab["name"],
                        "formula": entry.get("formula") or lab["formula"],
                    })
            enriched_shop[cat] = items
        data["shopping_list_enriched"] = enriched_shop
        bridge.set_tier2_cache(ckey, data)
        return data, ""

    @app.get("/submissions/{sub_id}/lab-prep.json")
    async def submission_lab_prep_json(request: Request, sub_id: int, route: int = 1):
        sub = own(request, sub_id)
        actor = auth.current_email(request) or ""
        data, err_msg = await _fetch_lab_prep(request, sub, route, actor)
        if err_msg:
            return JSONResponse({"ok": False, "error": err_msg}, status_code=400, headers={"Cache-Control": "no-store"})
        return JSONResponse({"ok": True, "data": data}, headers={"Cache-Control": "no-store"})

    @app.get("/submissions/{sub_id}/lab-prep.csv")
    async def submission_lab_prep_csv(request: Request, sub_id: int, route: int = 1):
        sub = own(request, sub_id)
        actor = auth.current_email(request) or ""
        data, err_msg = await _fetch_lab_prep(request, sub, route, actor)
        if err_msg:
            raise HTTPException(400, err_msg)
        csv_body = str(data.get("reagent_csv") or "")
        fname = f"lab-prep-sub{sub_id}-route{max(1, int(route))}.csv"
        return Response(csv_body, media_type="text/csv; charset=utf-8",
                        headers={"Content-Disposition": f'attachment; filename="{fname}"', "Cache-Control": "no-store"})

    @app.get("/submissions/{sub_id}/lab-prep.md")
    async def submission_lab_prep_md(request: Request, sub_id: int, route: int = 1):
        sub = own(request, sub_id)
        actor = auth.current_email(request) or ""
        data, err_msg = await _fetch_lab_prep(request, sub, route, actor)
        if err_msg:
            raise HTTPException(400, err_msg)
        parts = [
            f"# Lab Prep Packet — {sub['molecule_name']} (Submission #{sub_id}, Route {data.get('route_index', route)})",
            f"Target SMILES: `{data.get('target_smiles') or sub.get('canonical_smiles') or sub['smiles']}`",
            "",
            "---",
            "## Bench Procedure",
            str(data.get("procedure_markdown") or "_No procedure returned._"),
            "",
            "---",
            str(data.get("hazards_markdown") or "## Hazards\n_No hazard sheet returned._"),
            "",
            "---",
            "## Green Chemistry Summary",
            str(data.get("green_summary_markdown") or "_No green summary returned._"),
        ]
        fname = f"lab-prep-sub{sub_id}-route{max(1, int(route))}.md"
        return Response("\n".join(parts) + "\n", media_type="text/markdown; charset=utf-8",
                        headers={"Content-Disposition": f'attachment; filename="{fname}"', "Cache-Control": "no-store"})

    @app.get("/submissions/{sub_id}/scored.json")
    async def submission_scored_json(request: Request, sub_id: int, profile: str = "educational",
                                     exclude_reaction_type: str = "", max_hazard: str = ""):
        sub = own(request, sub_id)
        actor = auth.current_email(request) or ""
        client, run_mode, err_msg = _tier2_ready(request, sub, "scored")
        if err_msg:
            return JSONResponse({"ok": False, "error": err_msg}, status_code=400, headers={"Cache-Control": "no-store"})
        prof = profile if profile in SCORING_PROFILE_IDS else "educational"
        haz = max_hazard if max_hazard in ("warning", "danger") else ""
        excl = [x.strip() for x in exclude_reaction_type.split(",") if x.strip()][:10]
        ckey = ("scored", run_mode, sub["job_id"], prof, tuple(excl), haz)
        cached = bridge.get_tier2_cache(ckey, max_age=600.0)
        if cached is not None:
            return JSONResponse({"ok": True, "data": cached}, headers={"Cache-Control": "no-store"})
        try:
            resp = await client.get_scored(sub["job_id"], profile=prof, exclude_reaction_type=excl,
                                           max_hazard=haz, source="tier2_scored", actor=actor)
        except SynovAIError as exc:
            return JSONResponse({"ok": False, "error": exc.message, "code": exc.code},
                                status_code=502 if exc.http_status >= 500 else 400,
                                headers={"Cache-Control": "no-store"})
        data = resp.get("data") if isinstance(resp.get("data"), dict) else resp
        bridge.set_tier2_cache(ckey, data)
        return JSONResponse({"ok": True, "data": data}, headers={"Cache-Control": "no-store"})

    # ------------------------------------------------------------ Post-Lab Outcome Logger (Tier 3)
    @app.post("/submissions/{sub_id}/outcomes")
    async def log_outcome(request: Request, sub_id: int, csrf: str = Form(""),
                          route_number: int = Form(1), status: str = Form("RAN_SUCCESS"),
                          yield_pct: str = Form(""), failure_mode: str = Form("NONE"),
                          failed_at_step: str = Form(""), reagents: str = Form(""),
                          solvent: str = Form(""), temperature: str = Form(""),
                          time_text: str = Form(""), notes: str = Form(""),
                          next_url: str = Form("")):
        sub = own(request, sub_id)
        auth.check_csrf(request, csrf)
        actor = auth.current_email(request) or ""
        is_adm = auth.is_instructor(request)
        adm_on = store.setting("feat_outcomes_admin") == "1"
        stu_on = store.setting("feat_outcomes_student") == "1"
        if not ((adm_on or stu_on) if is_adm else stu_on):
            raise HTTPException(404, "Lab outcome logging is turned off.")
        dest = (f"/admin/submissions/{sub_id}" if (is_adm and next_url.startswith("/admin")) else f"/status/{sub_id}")
        if sub["status"] not in ("done", "approved"):
            request.session["flash"] = "Outcomes can be logged once routes have finished."
            return RedirectResponse(dest, 303)
        st_code = status if status in OUTCOME_STATUS_LABELS else "RAN_SUCCESS"
        fm_code = failure_mode if failure_mode in FAILURE_MODE_LABELS else "NONE"
        yp: Optional[float] = None
        if yield_pct.strip():
            try:
                yp = max(0.0, min(100.0, float(yield_pct.strip())))
            except ValueError:
                yp = None
        fstep: Optional[int] = None
        if failed_at_step.strip().isdigit():
            fstep = max(0, int(failed_at_step.strip()))
        cond = {k: v.strip()[:200] for k, v in (
            ("reagents", reagents), ("solvent", solvent),
            ("temperature", temperature), ("time", time_text),
        ) if v.strip()}
        route_idx_zero = max(0, int(route_number) - 1)
        oid = store.create_outcome(
            sub_id=sub_id, sso_email=actor, route_index=route_idx_zero, status=st_code,
            yield_pct=yp, failure_mode=fm_code, failed_at_step=fstep,
            conditions=json.dumps(cond), notes=notes.strip()[:2000],
        )
        # Attempt automatic SynovAI flywheel sync when an instructor key (or mock client) is available.
        sync_note = "Saved locally."
        run_mode = sub.get("run_mode") or "mock"
        client = bridge.read_client_for(run_mode) if sub.get("job_id") else None
        if client is not None and (run_mode == "mock" or not bridge.live_pause_reason()):
            payload_item = _outcome_to_synovai(store.get_outcome(oid))
            try:
                await client.submit_outcomes([payload_item], source="outcome_log", actor=actor)
                store.mark_outcome_synced(oid)
                sync_note = "Saved and synced to SynovAI."
            except SynovAIError as exc:
                store.mark_outcome_synced(oid, error=f"{exc.code}: {exc.message}")
                sync_note = "Saved locally (SynovAI sync can be retried by your instructor)."
        request.session["flash"] = f"Bench outcome logged for Route {route_idx_zero + 1}. {sync_note}"
        return RedirectResponse(dest + "#outcomes", 303)

    # ------------------------------------------------------------ Signed SynovAI Webhook Receiver
    @app.post("/webhooks/synovai")
    async def synovai_webhook(request: Request):
        raw = await request.body()
        sig = (request.headers.get("x-synovai-signature") or "").strip()
        event_hdr = (request.headers.get("x-synovai-event") or "").strip()
        secret = bridge.webhook_secret()
        if not secret:
            store.log_webhook_delivery(event=event_hdr or "unknown", verified=False,
                                       handled="rejected", detail="no webhook secret configured")
            return JSONResponse({"ok": False, "error": "webhook_not_configured"}, status_code=401)
        expected = "sha256=" + hmac.new(secret.encode("utf-8"), raw, hashlib.sha256).hexdigest()
        if not sig or not hmac.compare_digest(expected, sig):
            store.log_webhook_delivery(event=event_hdr or "unknown", verified=False,
                                       handled="rejected", detail="invalid HMAC signature")
            return JSONResponse({"ok": False, "error": "invalid_signature"}, status_code=401)
        try:
            body = json.loads(raw.decode("utf-8")) if raw else {}
        except ValueError:
            store.log_webhook_delivery(event=event_hdr or "unknown", verified=True,
                                       handled="bad_json", detail="malformed JSON body")
            return JSONResponse({"ok": False, "error": "invalid_json"}, status_code=400)
        event = event_hdr or str(body.get("event") or body.get("type") or "unknown")
        data = body.get("data") if isinstance(body.get("data"), dict) else body
        job_id = str(data.get("job_id") or data.get("task_id") or body.get("job_id") or body.get("task_id") or "")

        if event in ("task.completed", "task.failed") and job_id:
            sub = store.get_by_job_id(job_id)
            if not sub:
                store.log_webhook_delivery(event=event, job_id=job_id, verified=True,
                                           handled="ignored", detail="job not tracked in this bridge")
                return JSONResponse({"ok": True, "handled": "ignored"})
            if sub["status"] in ("done", "approved", "failed", "void", "cancelled"):
                store.log_webhook_delivery(event=event, job_id=job_id, verified=True,
                                           handled="duplicate", detail=f"sub #{sub['id']} already {sub['status']}")
                return JSONResponse({"ok": True, "handled": "duplicate"})
            client = bridge.client_for(sub.get("run_mode"))
            if client is None:
                store.log_webhook_delivery(event=event, job_id=job_id, verified=True,
                                           handled="deferred", detail="no client available to fetch job result")
                return JSONResponse({"ok": True, "handled": "deferred"})
            try:
                job = await client.get_job(job_id, max_wait=10.0, source="webhook_fetch", actor=sub["sso_email"])
                poller.apply_job(store, sub, job)
                store.log_webhook_delivery(event=event, job_id=job_id, verified=True,
                                           handled="applied", detail=f"sub #{sub['id']} -> {job.get('status')}")
                return JSONResponse({"ok": True, "handled": "applied", "status": job.get("status")})
            except SynovAIError as exc:
                # Return 200 so SynovAI does not deactivate the endpoint on transient fetch errors;
                # reconciliation poller will catch it cleanly.
                store.log_webhook_delivery(event=event, job_id=job_id, verified=True,
                                           handled="fetch_error", detail=f"{exc.code}: {exc.message}")
                return JSONResponse({"ok": True, "handled": "fetch_error"})

        store.log_webhook_delivery(event=event, job_id=job_id, verified=True,
                                   handled="logged", detail="acknowledged")
        return JSONResponse({"ok": True, "handled": "logged"})

    admin.add_routes(app, store=store, bridge=bridge, settings=settings, render=render, svg=_svg,
                     poller_status=poller_status, labels=STATUS_LABELS)

    # ------------------------------------------------------------ test-mode helpers (gone in publish mode)
    def require_test_mode(request: Request) -> None:
        auth.require_email(request)
        if not bridge.mock:
            raise HTTPException(404)

    @app.get("/dev/mock", response_class=HTMLResponse)
    async def mock_page(request: Request):
        require_test_mode(request)
        return render(request, "mock.html", mock=mock)

    @app.post("/dev/mock/approve")
    async def mock_approve(request: Request, email: str = Form(...), csrf: str = Form("")):
        require_test_mode(request)
        auth.check_csrf(request, csrf)
        mock.approve(email.strip().lower())
        return RedirectResponse("/dev/mock", 303)

    @app.post("/dev/mock/poll")
    async def mock_poll(request: Request, csrf: str = Form("")):
        require_test_mode(request)
        auth.check_csrf(request, csrf)
        await poller.poll_once(store, bridge, 0, 0, status=poller_status)
        return RedirectResponse("/dev/mock", 303)

    return app


# ---------------------------------------------------------------- helpers
def _run_tool(val: Optional[str]) -> str:
    return val if val in RUN_TOOLS else "predict_route"


def open_projects(pre: dict, tool: str = "predict_route") -> list[dict]:
    return [p for p in pre.get("projects") or []
            if (p.get("runs_left") or {}).get(tool) is not None]


def check_precheck(pre: dict, current_group: str, route_steps: int,
                   mismatch: str = "warn", tool: str = "predict_route") -> tuple[list[str], list[str], list[dict]]:
    """current_group is the submitting group set in the control panel (not the block's GROUP)."""
    errors: list[str] = []
    warnings: list[str] = []
    tool_name = "SuperSample runs" if tool == "super_sample" else "route predictions"
    if tool not in (pre.get("run_types") or ["predict_route"]):
        return [f"This SynovAI class doesn't allow {tool_name}. Tell your instructor."], [], []
    projs = open_projects(pre, tool)
    if not projs:
        return [f"No SynovAI project is open for {tool_name} right now."], [], []
    unlocked = [p for p in projs if not (p.get("group") or {}).get("locked")]
    if not unlocked:
        return ["Your group's route has already been approved by the instructor, so no more runs are needed."], [], []
    usable = [p for p in unlocked if (p["runs_left"].get(tool) or 0) > 0]
    if not usable:
        run_label = "SuperSample" if tool == "super_sample" else "route-prediction"
        return [f"You (or your group) have no {run_label} runs left."], [], []
    syn_group = (usable[0].get("group") or {}).get("name") or ""
    if syn_group and current_group and _norm(syn_group) != _norm(current_group):
        if mismatch == "block":
            return [f"Only {current_group} is submitting right now, but SynovAI has you in {syn_group}. "
                    "Ask your instructor if this is wrong."], [], []
        warnings.append(f"The class is submitting for {current_group}, but SynovAI has you in {syn_group}. "
                        f"SynovAI files the run under {syn_group}. Tell your instructor if that looks wrong.")
    allowed = pre.get("allowed_lengths") or list(range(2, 9))
    if tool != "super_sample" and route_steps not in allowed:
        warnings.append(f"Route length {route_steps} isn't allowed in this class. Pick one of "
                        f"{', '.join(map(str, allowed))} below.")
    return errors, warnings, usable


def resolve_sweep_lengths(allowed_lengths: list[int], configured: str = "") -> list[int]:
    """Lengths SuperSample will sweep: instructor setting intersected with SynovAI's allowed lengths."""
    if configured:
        picked = []
        for part in configured.replace(" ", ",").split(","):
            if part.strip().isdigit():
                n = int(part.strip())
                if n in allowed_lengths and n not in picked:
                    picked.append(n)
        if picked:
            return sorted(picked)
    return list(allowed_lengths)


def elapsed_text(iso_ts: Optional[str]) -> str:
    """Human-readable time elapsed since an ISO UTC timestamp."""
    if not iso_ts:
        return ""
    try:
        dt = datetime.strptime(iso_ts, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    except ValueError:
        return ""
    secs = max(0, int((datetime.now(timezone.utc) - dt).total_seconds()))
    if secs < 60:
        return "less than a minute"
    mins = secs // 60
    if mins < 60:
        return "1 minute" if mins == 1 else f"{mins} minutes"
    hrs, rem = divmod(mins, 60)
    return f"{hrs} hr {rem} min" if rem else f"{hrs} hr"


def confirm_ctx(sub: dict, super_sample_lengths: str = "") -> dict:
    pre = json.loads(sub["precheck"] or "{}")
    tool = sub.get("run_tool") or "predict_route"
    allowed = pre.get("allowed_lengths") or list(range(2, 9))
    # Group is not re-checked here; the paste step already applied the panel's group rule.
    _, _, projects = check_precheck(pre, "", sub["route_steps"], tool=tool)
    default_steps = sub["route_steps"] if sub["route_steps"] in allowed else min(allowed, key=lambda n: abs(n - sub["route_steps"]))
    return dict(sub=sub, svg=_svg(sub), allowed_lengths=allowed, projects=projects,
                default_steps=default_steps, run_tool=tool,
                sweep_lengths=resolve_sweep_lengths(allowed, super_sample_lengths),
                class_name=(pre.get("class") or {}).get("name", ""),
                warnings=[w for w in (sub["warnings"] or "").split("\n") if w])


def _svg(sub: dict) -> str:
    from rdkit import Chem
    mol = Chem.MolFromSmiles(sub["canonical_smiles"] or sub["smiles"])
    return chem.mol_svg(mol) if mol else ""


@lru_cache(maxsize=1024)
def _mol_svg_cached(smiles: str) -> Optional[str]:
    from rdkit import Chem
    mol = Chem.MolFromSmiles(smiles) if smiles else None
    if mol is None:
        return None
    return chem.mol_svg(mol, 220, 160, background=True)


def _norm(s: str) -> str:
    return " ".join(s.lower().split())


def _parse_json(raw: Optional[str]) -> dict:
    if not raw:
        return {}
    try:
        v = json.loads(raw)
        return v if isinstance(v, dict) else {}
    except ValueError:
        return {}


def _outcome_to_synovai(row: dict) -> dict:
    """Convert a stored lab_outcomes row into a SynovAI POST /outcomes item (0-based route_index)."""
    item: dict = {
        "task_id": row["job_id"],
        "route_index": int(row["route_index"]),
        "status": row["status"],
        "failure_mode": row.get("failure_mode") or "NONE",
        "external_id": f"synovaibridge-outcome-{row['id']}",
    }
    if row.get("yield_pct") is not None:
        item["yield_pct"] = float(row["yield_pct"])
    if row.get("failed_at_step") is not None:
        item["failed_at_step"] = int(row["failed_at_step"])
    cond = _parse_json(row.get("conditions"))
    if row.get("notes"):
        cond["notes"] = row["notes"]
    if cond:
        item["conditions"] = cond
    return item


def _allowance_view(bridge: Bridge, subs: list[dict], email: str, tool: str) -> Optional[dict]:
    """Build a display snapshot of the student's SynovAI allowance from cache or prior precheck (0 API calls)."""
    mode = bridge.mode
    data = bridge.get_allowance(mode, email)
    source = "live_check"
    if data is None:
        # Fall back to the most recent precheck stored for this mode, if the student has not consumed a run since.
        for s in subs:
            if (s.get("run_mode") or "mock") == mode and s.get("precheck"):
                if s.get("status") in ("draft", "cancelled", "refused"):
                    parsed = _parse_json(s["precheck"])
                    if parsed:
                        data = parsed
                        source = "recent_check"
                break
    if not data:
        return None
    if data.get("_error_code"):
        return {
            "ok": False,
            "code": data["_error_code"],
            "error": data.get("_error_text") or "Unable to verify SynovAI enrollment.",
            "checked_at": data.get("_checked_at") or "",
            "source": source,
        }
    projects = []
    for p in data.get("projects") or []:
        rl = p.get("runs_left") or {}
        grp = p.get("group") or {}
        projects.append({
            "id": p.get("id") or "",
            "title": p.get("title") or "Untitled project",
            "brief": p.get("brief") or "",
            "due_at": (p.get("due_at") or "")[:10],
            "group_name": grp.get("name") or "",
            "locked": bool(grp.get("locked")),
            "runs_left_active": rl.get(tool),
            "runs_left_ss": rl.get("super_sample"),
            "runs_left_pr": rl.get("predict_route"),
        })
    return {
        "ok": True,
        "class_name": (data.get("class") or {}).get("name") or "",
        "allowed_lengths": data.get("allowed_lengths") or [],
        "run_types": data.get("run_types") or [],
        "closes_at": (data.get("closes_at") or "")[:10],
        "projects": projects,
        "active_tool": tool,
        "checked_at": data.get("_checked_at") or "",
        "source": source,
    }


def get_app() -> FastAPI:
    """Entry point: uvicorn app.main:get_app --factory"""
    return create_app()
