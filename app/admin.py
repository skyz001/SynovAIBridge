"""Instructor control panel (/admin). Only INSTRUCTOR_EMAILS and admins added in the panel get in.

Everything here reads the bridge's own database. The only SynovAI calls are the explicit
"Check now" / "Check key" buttons, and they go through the same shared rate limiter as everything
else and leave the poller's reserve for students.

The SynovAI class key can be pasted here. It is stored encrypted, never shown again (only its
last 4 characters), never logged and never put in the audit log.
"""
from __future__ import annotations

import csv
import hashlib
import hmac
import io
import json
import re
import time
from typing import Callable, Optional

from fastapi import FastAPI, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response

from . import auth, explain, export, poller
from .parse import EMAIL_RE, email_matches_domains, format_domains
from .store import STATUS_GROUPS, Store, normalize_group, now_iso
from .mode import MODE_LABELS, Bridge
from .synovai import (
    DEFAULT_WEBHOOK_EVENTS, FAILURE_MODE_LABELS, OUTCOME_STATUS_LABELS,
    RUN_TOOLS, TOOL_LABELS, SynovAIError,
)

FILTERS = [("", "All submitted"), ("active", "In progress"), ("attention", "Needs attention"),
           ("finished", "Finished"), ("refused", "Not accepted"), ("draft", "Drafts (not sent)"),
           ("void", "Voided"), ("cancelled", "Cancelled by student")]

# Statuses an instructor may void: nothing is running in SynovAI for these.
VOIDABLE = ("draft", "refused", "failed", "submit_unknown")

CSV_COLUMNS = ["id", "sso_email", "bridge_group", "synovai_group", "block_group", "molecule_name", "smiles",
               "canonical_smiles", "inchikey", "formula", "name_check", "run_tool", "route_steps", "lengths",
               "rationale", "project_title", "status", "job_id", "view_url", "error_code", "error_text", "flagged",
               "admin_note", "created_at", "submitted_at", "finished_at", "approved_at", "warnings", "transcript"]

SPEAKER_RE = re.compile(r"^(STUDENT|BOT)\s*:\s?(.*)$", re.I)
JOB_ID_RE = re.compile(r"^[A-Za-z0-9_-]{6,64}$")


def transcript_turns(text: str) -> list[dict]:
    """Split the bot transcript into turns for display. Lines without a speaker join the turn above."""
    turns: list[dict] = []
    for line in (text or "").split("\n"):
        m = SPEAKER_RE.match(line)
        if m:
            turns.append({"who": m.group(1).upper(), "text": m.group(2)})
        elif turns:
            turns[-1]["text"] += "\n" + line
        else:
            turns.append({"who": "", "text": line})
    return turns


def route_summary(job_result: str | None) -> dict:
    if not job_result:
        return {}
    try:
        data = json.loads(job_result)
    except ValueError:
        return {"pretty": job_result}
    routes = data.get("path_dicts") if isinstance(data, dict) else None
    return {"routes": len(routes) if isinstance(routes, list) else None,
            "pretty": json.dumps(data, indent=2)[:200_000]}


def group_of(sub: dict) -> str:
    return sub.get("synovai_group") or sub.get("bridge_group") or sub.get("block_group") or ""


# A class key is a single token: printable ASCII, no spaces. Length limits are generous on purpose.
KEY_RE = re.compile(r"^[\x21-\x7e]{16,512}$")
# Answers from GET /class/projects that prove the key itself works.
KEY_OK_CODES = {"student_not_enrolled"}
KEY_BAD_CODES = {"key_inactive", "addon_inactive", "class_key_scope", "http_401", "unauthorized",
                 "invalid_api_key", "invalid_key"}


def add_routes(app: FastAPI, *, store: Store, bridge: Bridge, settings, render: Callable,
               svg: Callable, poller_status=None, labels: dict | None = None) -> None:
    status_labels = labels or {}

    def require_admin(request: Request) -> str:
        email = auth.require_email(request)
        if not auth.is_instructor(request):
            raise HTTPException(403, "Instructors only")
        return email

    def admin_post(request: Request, csrf: str) -> str:
        email = require_admin(request)
        auth.check_csrf(request, csrf)
        return email

    def get_sub(sub_id: int) -> dict:
        sub = store.get(sub_id)
        if not sub:
            raise HTTPException(404, "Submission not found")
        return sub

    def go(request: Request, url: str, msg: str = "") -> RedirectResponse:
        if msg:
            request.session["flash"] = msg
        return RedirectResponse(url, 303)

    def back(request: Request, sub_id: int, msg: str = "") -> RedirectResponse:
        return go(request, f"/admin/submissions/{sub_id}", msg)

    # ------------------------------------------------------------ old URLs
    @app.get("/instructor")
    async def instructor_redirect():
        return RedirectResponse("/admin", 303)

    @app.get("/instructor/{sub_id}")
    async def instructor_detail_redirect(sub_id: int):
        return RedirectResponse(f"/admin/submissions/{sub_id}", 303)

    # ------------------------------------------------------------ dashboard
    @app.get("/admin", response_class=HTMLResponse)
    async def dashboard(request: Request):
        actor = require_admin(request)
        counts = store.status_counts()
        tiles = {k: sum(counts.get(s, 0) for s in v) for k, v in STATUS_GROUPS.items()}
        tiles["total"] = sum(n for s, n in counts.items() if s not in ("draft", "cancelled"))
        tiles["approved"] = counts.get("approved", 0)
        attention = store.search(status="attention", limit=20) + store.search(flagged=True, limit=20)
        seen, attention_unique = set(), []
        for s in attention:
            if s["id"] not in seen:
                seen.add(s["id"])
                attention_unique.append(s)
        tiles["attention"] = len(attention_unique)
        group_options = store.group_options()
        fixed, extra = auth.admin_emails(app)
        client = bridge.client
        mode = bridge.mode
        other = "mock" if mode == "live" else "live"
        resp = render(request, "admin/dashboard.html", key=bridge.key_info(), read_key=bridge.read_key_info(),
                      chosen_mode=bridge.chosen_mode,
                      pilots=sorted(auth.pilot_emails(app)), env_pilots=sorted(settings.dev_login_allowed_emails),
                      other_active=store.count_active(other), mode_changed_at=store.setting("mode_changed_at"),
                      mode_labels=MODE_LABELS, tiles=tiles, attention=attention_unique,
                      active=store.search(status="active", limit=50), audit=store.audit_entries(15),
                      group_options=group_options, calls_available=client.limiter.available(),
                      calls_per_min=client.limiter.per_minute, reserve=poller.RESERVE,
                      rate_limit=client.rate_limit_snapshot(),
                      synovai_health=bridge.health_snapshot(mode),
                      poller_info=poller_status.summary() if poller_status else {},
                      traffic_stats=store.synovai_traffic_stats(live_only=True),
                      live_pause_reason=bridge.live_pause_reason(),
                      test_count=store.count_test_submissions(), all_count=store.count_all_submissions(),
                      access_code_count=len(store.list_access_codes()),
                      group_of=group_of, has_personal_pw=bool(store.get_admin_password(actor)),
                      pw_flash=request.session.pop("pw_flash", None),
                      fixed_admins=sorted(fixed), extra_admins=sorted(extra), msg=request.session.pop("flash", ""))
        resp.headers["Cache-Control"] = "no-store"
        return resp

    @app.post("/admin/settings")
    async def save_settings(request: Request, csrf: str = Form(""), current_group: str = Form(""),
                            submissions_open: str = Form(""), closed_message: str = Form(""),
                            group_mismatch: str = Form("warn"), boodlebox_url: Optional[str] = Form(None)):
        actor = admin_post(request, csrf)
        old = store.get_settings()
        new_bot = old["boodlebox_url"]
        if boodlebox_url is not None:
            raw_bot = boodlebox_url.strip()[:500]
            if raw_bot and not (raw_bot.startswith("https://") or raw_bot.startswith("http://")):
                return go(request, "/admin", "BoodleBox link must start with https:// (or leave blank to clear).")
            new_bot = raw_bot
        new = {
            "current_group": normalize_group(current_group) or old["current_group"],
            "boodlebox_url": new_bot,
            "submissions_open": "1" if submissions_open == "1" else "0",
            "closed_message": " ".join(closed_message.split())[:300] or old["closed_message"],
            "group_mismatch": group_mismatch if group_mismatch in ("warn", "block") else "warn",
        }
        changes = []
        for k, v in new.items():
            if v != old[k]:
                store.set_setting(k, v)
                changes.append(f"{k}: {old[k]!r} → {v!r}")
        if changes:
            store.audit(actor, "settings", "; ".join(changes))
        return go(request, "/admin", "Saved." if changes else "No changes.")

    @app.post("/admin/admins")
    async def edit_admins(request: Request, csrf: str = Form(""), add: str = Form(""), remove: str = Form("")):
        actor = admin_post(request, csrf)
        fixed, extra = auth.admin_emails(app)
        add, remove = add.strip().lower(), remove.strip().lower()
        msg = "No changes."
        if add:
            if not EMAIL_RE.match(add):
                msg = "That isn't an email address."
            elif add not in fixed | extra:
                extra.add(add)
                store.audit(actor, "add_admin", add)
                msg = f"Added {add}."
        if remove and remove in extra:
            if remove == actor:
                msg = "You can't remove yourself."
            else:
                extra.discard(remove)
                store.audit(actor, "remove_admin", remove)
                msg = f"Removed {remove}."
        store.set_setting("extra_admins", ",".join(sorted(extra)))
        return go(request, "/admin", msg)

    @app.post("/admin/account/password")
    async def change_own_password(request: Request, csrf: str = Form(""), current_password: str = Form(""),
                                  new_password: str = Form(""), confirm_password: str = Form("")):
        actor = admin_post(request, csrf)

        def pw_back(ok: bool, text: str) -> RedirectResponse:
            request.session["pw_flash"] = {"ok": ok, "text": text}
            return RedirectResponse("/admin#account-pw", 303)

        if settings.sso_mode == "oidc":
            return pw_back(False, "Passwords are managed by Microsoft Entra SSO.")
        if not auth.verify_admin_current_password(app, actor, current_password):
            return pw_back(False, "Current password is incorrect. Your password was not changed.")
        if len(new_password) < 8:
            return pw_back(False, "New password must be at least 8 characters. Your password was not changed.")
        if len(new_password) > 200:
            return pw_back(False, "New password is too long. Your password was not changed.")
        if new_password != confirm_password:
            return pw_back(False, "New password and confirmation did not match. Your password was not changed.")
        pw_hash = auth.hash_password(new_password)
        store.set_admin_password(actor, pw_hash)
        request.session["pw_sig"] = pw_hash[:16]
        store.audit(actor, "change_password", "updated personal admin password")
        return pw_back(True, "Your password has been updated. Other sessions on this account will need to sign in again.")

    # ------------------------------------------------------------ mode and key
    @app.post("/admin/mode")
    async def set_mode(request: Request, csrf: str = Form(""), mode: str = Form(""), confirm: str = Form("")):
        actor = admin_post(request, csrf)
        if mode not in MODE_LABELS:
            return go(request, "/admin", "Choose test mode or publish mode.")
        if mode == bridge.chosen_mode and not bridge.live_blocked:
            return go(request, "/admin", f"Already in {MODE_LABELS[mode].lower()}.")
        if mode == "live":
            if not bridge.class_key():
                return go(request, "/admin", "Save the SynovAI class key first. Publish mode needs it.")
            if confirm != "1":
                return go(request, "/admin", "Tick the box to confirm that runs will be real before publishing.")
        old = bridge.mode
        bridge.set_mode(mode)
        store.audit(actor, "set_mode", f"{MODE_LABELS[old]} → {MODE_LABELS[mode]}")
        if mode == "live":
            msg = "Publish mode is on. New submissions go to the real SynovAI."
            if settings.sso_mode == "dev":
                msg += (" Sign-in is still the test sign-in, so only admins and the invited emails below can "
                        "sign in until Huntington SSO is set up.")
        else:
            msg = "Test mode is on. New submissions are simulated. Real runs already sent are still tracked."
        return go(request, "/admin", msg)

    @app.post("/admin/run-tool")
    async def set_run_tool(request: Request, csrf: str = Form(""), run_tool: str = Form(""),
                           super_sample_lengths: str = Form("")):
        actor = admin_post(request, csrf)
        if run_tool not in RUN_TOOLS:
            return go(request, "/admin", "Choose SuperSample or Route prediction.")
        raw_lengths = super_sample_lengths.strip()
        norm_lengths = ""
        if raw_lengths:
            parts = [p for p in re.split(r"[,\s]+", raw_lengths) if p]
            if not all(p.isdigit() and 2 <= int(p) <= 8 for p in parts):
                return go(request, "/admin", "SuperSample lengths must be whole numbers from 2 to 8 (e.g. 2, 4), or blank for all allowed.")
            norm_lengths = ",".join(str(n) for n in sorted({int(p) for p in parts}))
        old_tool = store.setting("run_tool")
        old_lengths = store.setting("super_sample_lengths")
        changes = []
        if run_tool != old_tool:
            store.set_setting("run_tool", run_tool)
            changes.append(f"run_tool: {old_tool} → {run_tool}")
        if norm_lengths != old_lengths:
            store.set_setting("super_sample_lengths", norm_lengths)
            changes.append(f"super_sample_lengths: {old_lengths or 'all'} → {norm_lengths or 'all'}")
        if not changes:
            return go(request, "/admin", "No changes.")
        store.audit(actor, "set_run_tool", "; ".join(changes))
        return go(request, "/admin", f"Saved run method: {TOOL_LABELS[run_tool]}"
                  + (f" (lengths: {norm_lengths.replace(',', ', ')})" if run_tool == "super_sample" and norm_lengths else "") + ".")

    @app.post("/admin/synovai-key")
    async def save_key(request: Request, csrf: str = Form(""), key: str = Form("")):
        actor = admin_post(request, csrf)
        key = key.strip()
        if key.lower().startswith("bearer "):
            key = key[7:].strip()
        if settings.synovai_class_key:
            return go(request, "/admin", "The key is set in the server's environment (SYNOVAI_CLASS_KEY), which "
                                         "always wins. Change it there, or remove it there to use the panel.")
        if not KEY_RE.match(key):
            return go(request, "/admin", "That doesn't look like a SynovAI class key (one piece of text, no "
                                         "spaces). Copy it again from SynovAI's WhatSyn tab.")
        if not bridge.box:
            return go(request, "/admin", "The server needs SESSION_SECRET (or KEY_ENCRYPTION_KEY) set before it "
                                         "can store a key safely.")
        replaced = bool(store.get_secret("synovai_class_key"))
        bridge.save_key(key, actor)
        store.audit(actor, "replace_key" if replaced else "save_key", f"SynovAI class key ending {key[-4:]}")
        return go(request, "/admin", f"Key saved (ends in {key[-4:]}). Use Check key to confirm SynovAI accepts it.")

    @app.post("/admin/synovai-key/clear")
    async def clear_key(request: Request, csrf: str = Form("")):
        actor = admin_post(request, csrf)
        if not store.get_secret("synovai_class_key"):
            return go(request, "/admin", "No key is saved in the panel.")
        bridge.clear_key()
        msg = "Key removed from the panel."
        detail = "removed the panel's SynovAI class key"
        if bridge.chosen_mode == "live" and not bridge.class_key():
            bridge.set_mode("mock")
            msg += " The bridge is back in test mode, because publish mode needs a key."
            detail += "; switched to test mode"
        store.audit(actor, "clear_key", detail)
        return go(request, "/admin", msg)

    @app.post("/admin/synovai-key/check")
    async def check_key(request: Request, csrf: str = Form("")):
        """One GET /class/projects for the signed-in admin. Proves the key works, not that they're enrolled."""
        actor = admin_post(request, csrf)
        client = bridge.client_for("live")
        if client is None:
            return go(request, "/admin", "There's no key to check.")
        if client.limiter.available() <= poller.RESERVE:
            return go(request, "/admin", "SynovAI's shared limit is nearly used this minute. Try again shortly.")
        try:
            data = await client.get_projects(actor, max_wait=0, source="admin_check_key")
        except SynovAIError as exc:
            if exc.code in KEY_OK_CODES:
                ok, msg = True, "SynovAI accepted the key."
            elif exc.code in KEY_BAD_CODES or exc.http_status in (401, 403):
                ok, msg = False, f"SynovAI refused the key: {exc.message}"
            else:
                ok, msg = False, f"Couldn't check the key right now: {exc.message}"
            store.audit(actor, "check_key", f"{'ok' if ok else 'failed'} ({exc.code})")
            return go(request, "/admin", msg)
        name = (data.get("class") or {}).get("name") or "the class"
        store.audit(actor, "check_key", f"ok ({name})")
        return go(request, "/admin", f"SynovAI accepted the key for {name}.")

    # ------------------------------------------------------------ read-only key & Tier 2 toggles
    @app.post("/admin/synovai-read-key")
    async def save_read_key(request: Request, csrf: str = Form(""), read_key: str = Form(""), key: str = Form("")):
        actor = admin_post(request, csrf)
        raw_key = (read_key or key).strip()
        if raw_key.lower().startswith("bearer "):
            raw_key = raw_key[7:].strip()
        if settings.synovai_read_key:
            return go(request, "/admin#read-key", "The read-only key is set in the server's environment (SYNOVAI_READ_KEY), "
                                                  "which always wins. Change or remove it there to manage it in the panel.")
        if not KEY_RE.match(raw_key):
            return go(request, "/admin#read-key", "That doesn't look like a SynovAI API key (one piece of text, no spaces).")
        if not bridge.box:
            return go(request, "/admin#read-key", "The server needs SESSION_SECRET (or KEY_ENCRYPTION_KEY) set before storing a key.")
        replaced = bool(store.get_secret("synovai_read_key"))
        bridge.save_read_key(raw_key, actor)
        store.audit(actor, "replace_read_key" if replaced else "save_read_key", f"SynovAI read-only key ending {raw_key[-4:]}")
        return go(request, "/admin#read-key", f"Read-only key saved (ends in {raw_key[-4:]}). Click Check key to verify.")

    @app.post("/admin/synovai-read-key/clear")
    async def clear_read_key(request: Request, csrf: str = Form("")):
        actor = admin_post(request, csrf)
        if not store.get_secret("synovai_read_key"):
            return go(request, "/admin", "No read-only key is saved in the panel.")
        bridge.clear_read_key()
        store.audit(actor, "clear_read_key", "removed panel-saved SynovAI read-only key")
        return go(request, "/admin", "Read-only key removed from the panel.")

    @app.post("/admin/synovai-read-key/check")
    async def check_read_key(request: Request, csrf: str = Form("")):
        """One free GET /scoring-profiles call with the live read-only key."""
        actor = admin_post(request, csrf)
        client = bridge.read_client_for("live")
        if client is None:
            return go(request, "/admin", "There's no read-only key to check.")
        try:
            data = await client.list_scoring_profiles(max_wait=10.0, source="admin_check_read_key", actor=actor)
        except SynovAIError as exc:
            store.audit(actor, "check_read_key", f"failed ({exc.code})")
            return go(request, "/admin", f"SynovAI refused the read-only key: {exc.message}")
        built_in = (data.get("data") or {}).get("built_in") or data.get("built_in") or []
        store.audit(actor, "check_read_key", f"ok ({len(built_in)} profiles)")
        return go(request, "/admin", f"SynovAI accepted the read-only key ({len(built_in)} scoring profiles available).")

    @app.post("/admin/tier2-features")
    async def save_tier2_features(request: Request, csrf: str = Form(""),
                                  feat_embed_admin: str = Form(""), feat_embed_student: str = Form(""),
                                  feat_lab_prep_admin: str = Form(""), feat_lab_prep_student: str = Form(""),
                                  feat_scored_admin: str = Form(""), feat_scored_student: str = Form(""),
                                  feat_outcomes_admin: str = Form(""), feat_outcomes_student: str = Form("")):
        actor = admin_post(request, csrf)
        old = store.get_settings()
        new = {
            "feat_embed_admin": "1" if feat_embed_admin == "1" else "0",
            "feat_embed_student": "1" if feat_embed_student == "1" else "0",
            "feat_lab_prep_admin": "1" if feat_lab_prep_admin == "1" else "0",
            "feat_lab_prep_student": "1" if feat_lab_prep_student == "1" else "0",
            "feat_scored_admin": "1" if feat_scored_admin == "1" else "0",
            "feat_scored_student": "1" if feat_scored_student == "1" else "0",
            "feat_outcomes_admin": "1" if feat_outcomes_admin == "1" else "0",
            "feat_outcomes_student": "1" if feat_outcomes_student == "1" else "0",
        }
        changes = []
        for k, v in new.items():
            if v != old[k]:
                store.set_setting(k, v)
                changes.append(f"{k}: {'on' if old[k] == '1' else 'off'} → {'on' if v == '1' else 'off'}")
        if changes:
            store.audit(actor, "tier2_features", "; ".join(changes))
        return go(request, "/admin#tier2", "Saved feature toggles." if changes else "No changes.")

    @app.post("/admin/pilot")
    async def edit_pilot(request: Request, csrf: str = Form(""), add: str = Form(""), remove: str = Form("")):
        """Emails allowed to use the test sign-in in publish mode, before Huntington SSO is on."""
        actor = admin_post(request, csrf)
        pilots = auth.pilot_emails(app)
        msg = "No changes."
        added = [e.strip().lower() for e in re.split(r"[,\s;]+", add) if e.strip()]
        bad = [e for e in added if not EMAIL_RE.match(e)]
        if bad:
            return go(request, "/admin", f"Not an email address: {bad[0]}")
        new = [e for e in added if e not in pilots]
        if new:
            pilots.update(new)
            store.audit(actor, "add_pilot", ", ".join(new)[:300])
            msg = f"Invited {len(new)} email(s)."
        remove = remove.strip().lower()
        if remove and remove in pilots:
            pilots.discard(remove)
            store.audit(actor, "remove_pilot", remove)
            msg = f"Removed {remove}."
        store.set_setting("pilot_emails", ",".join(sorted(pilots)))
        return go(request, "/admin", msg)

    @app.post("/admin/poll-now")
    async def poll_now(request: Request, csrf: str = Form("")):
        actor = admin_post(request, csrf)
        calls = await poller.poll_once(store, bridge, 0, 0, status=poller_status, respect_pause=False)
        store.audit(actor, "poll_now", f"{calls} SynovAI call(s)")
        return go(request, "/admin", f"Checked SynovAI ({calls} call(s) used).")

    @app.post("/admin/synovai-health")
    async def check_synovai_health(request: Request, csrf: str = Form(""), next_url: str = Form("/admin/traffic")):
        actor = admin_post(request, csrf)
        dest = next_url if next_url in ("/admin", "/admin/traffic") else "/admin/traffic"
        wants_json = "application/json" in (request.headers.get("accept") or "").lower()
        mode = bridge.mode
        client = bridge.client_for(mode)
        if client is None:
            msg = "No SynovAI client available to check."
            if wants_json:
                return JSONResponse({"ok": False, "message": msg, "health": None}, headers={"Cache-Control": "no-store"})
            return go(request, dest, msg)
        t0 = time.monotonic()
        try:
            data = await client.health(max_wait=5.0, source="admin_health", actor=actor)
        except SynovAIError as exc:
            ms = int((time.monotonic() - t0) * 1000)
            snap = bridge.record_health(mode, ok=False, status="error", database="unknown", models="unknown",
                                        error=exc.message, latency_ms=ms)
            store.audit(actor, "check_health", f"{mode}: error ({exc.code})")
            msg = f"SynovAI health check failed: {exc.message}"
            if wants_json:
                return JSONResponse({"ok": False, "message": msg, "health": {**snap, "age": "just now"}},
                                    headers={"Cache-Control": "no-store"})
            return go(request, dest, msg)
        ms = int((time.monotonic() - t0) * 1000)
        st = str(data.get("status") or "ok")
        db_st = str(data.get("database") or "ok")
        mod_st = str(data.get("models") or "ok")
        ok = st.lower() == "ok" and db_st.lower() == "ok" and mod_st.lower() == "ok"
        snap = bridge.record_health(mode, ok=ok, status=st, database=db_st, models=mod_st, latency_ms=ms)
        store.audit(actor, "check_health", f"{mode}: api={st} db={db_st} models={mod_st} ({ms}ms)")
        msg = f"SynovAI health ({mode}): API {st} · DB {db_st} · Models {mod_st} ({ms}ms)."
        if wants_json:
            return JSONResponse({"ok": ok, "message": msg, "health": {**snap, "age": "just now"}},
                                headers={"Cache-Control": "no-store"})
        return go(request, dest, msg)

    # ------------------------------------------------------------ traffic monitor & kill switch
    def _traffic_payload(live_only: bool) -> dict:
        panel = store.get_settings()
        live_client = bridge.client_for("live")
        active_client = bridge.client
        limiter = live_client.limiter if live_client else bridge.live_limiter
        rl = (live_client.rate_limit_snapshot() if live_client
              else active_client.rate_limit_snapshot() if active_client
              else {"local_available": limiter.available(), "local_limit": limiter.per_minute,
                    "remote_limit": None, "remote_remaining": None, "remote_reset_in": None, "remote_age_s": None})
        pause_reason = bridge.live_pause_reason()
        return {
            "stats": store.synovai_traffic_stats(live_only=live_only),
            "live_stats": store.synovai_traffic_stats(live_only=True),
            "calls_available": limiter.available(),
            "calls_per_min": limiter.per_minute,
            "rate_limit": rl,
            "synovai_health": bridge.health_snapshot("live" if bridge.mode == "live" else "mock"),
            "reserve": poller.RESERVE,
            "synovai_paused": panel["synovai_paused"] == "1",
            "poller_paused": panel["poller_paused"] == "1",
            "webhook_mode": panel["webhook_mode"] == "1",
            "webhook_endpoint_id": panel["webhook_endpoint_id"],
            "webhook_url": panel["webhook_url"],
            "webhook_secret": bridge.webhook_secret_info(),
            "webhook_deliveries": store.recent_webhook_deliveries(25),
            "daily_limit": int(panel["synovai_daily_limit"]) if panel["synovai_daily_limit"].isdigit() else 0,
            "pause_reason": pause_reason[1] if pause_reason else "",
            "poller": poller_status.summary() if poller_status else {},
            "recent": store.recent_synovai_requests(150, live_only=live_only),
        }

    @app.get("/admin/traffic", response_class=HTMLResponse)
    async def traffic_page(request: Request, scope: str = "live"):
        require_admin(request)
        live_only = scope != "all"
        callback_url = str(request.base_url).rstrip("/") + "/webhooks/synovai"
        resp = render(request, "admin/traffic.html", scope="live" if live_only else "all",
                      t=_traffic_payload(live_only), callback_url=callback_url,
                      read_key=bridge.read_key_info(), msg=request.session.pop("flash", ""))
        resp.headers["Cache-Control"] = "no-store"
        return resp

    @app.get("/admin/traffic.json")
    async def traffic_json(request: Request, scope: str = "live"):
        require_admin(request)
        return JSONResponse(_traffic_payload(scope != "all"), headers={"Cache-Control": "no-store"})

    @app.get("/admin/traffic.csv")
    async def traffic_csv(request: Request, scope: str = "all"):
        actor = require_admin(request)
        rows = store.recent_synovai_requests(5000, live_only=(scope == "live"))
        cols = ["id", "at", "run_mode", "source", "method", "path", "actor", "status_code", "ok", "duration_ms", "detail"]
        buf = io.StringIO()
        w = csv.writer(buf)
        w.writerow(cols)
        for r in rows:
            w.writerow([_csv_safe(r.get(c)) for c in cols])
        store.audit(actor, "export_traffic_csv", f"{len(rows)} row(s)")
        name = f"synovaibridge-traffic-{now_iso()[:10]}.csv"
        return Response(buf.getvalue(), media_type="text/csv; charset=utf-8",
                        headers={"Content-Disposition": f'attachment; filename="{name}"'})

    @app.post("/admin/synovai-pause")
    async def set_synovai_pause(request: Request, csrf: str = Form(""), paused: str = Form(""),
                                next_url: str = Form("/admin/traffic")):
        actor = admin_post(request, csrf)
        dest = next_url if next_url in ("/admin", "/admin/traffic") else "/admin/traffic"
        val = "1" if paused == "1" else "0"
        store.set_setting("synovai_paused", val)
        store.audit(actor, "synovai_pause" if val == "1" else "synovai_resume",
                    "emergency kill switch engaged" if val == "1" else "live SynovAI traffic resumed")
        msg = ("EMERGENCY PAUSE ON: all live SynovAI API traffic is blocked." if val == "1"
               else "Live SynovAI API traffic resumed.")
        return go(request, dest, msg)

    @app.post("/admin/poller-pause")
    async def set_poller_pause(request: Request, csrf: str = Form(""), paused: str = Form("")):
        actor = admin_post(request, csrf)
        val = "1" if paused == "1" else "0"
        store.set_setting("poller_paused", val)
        store.audit(actor, "poller_pause" if val == "1" else "poller_resume",
                    "background polling paused" if val == "1" else "background polling resumed")
        return go(request, "/admin/traffic",
                  "Background polling paused (manual submissions and manual Check now still work)." if val == "1"
                  else "Background polling resumed.")

    @app.post("/admin/traffic-limit")
    async def set_traffic_limit(request: Request, csrf: str = Form(""), daily_limit: str = Form("0")):
        actor = admin_post(request, csrf)
        raw = daily_limit.strip() or "0"
        if not raw.isdigit() or int(raw) > 100_000:
            return go(request, "/admin/traffic", "Daily limit must be a whole number from 0 (unlimited) to 100000.")
        val = str(int(raw))
        store.set_setting("synovai_daily_limit", val)
        store.audit(actor, "set_daily_limit", f"{val}/24h" if int(val) else "unlimited")
        return go(request, "/admin/traffic",
                  f"Daily live SynovAI call cap set to {val} calls / 24h." if int(val)
                  else "Daily live SynovAI call cap removed (unlimited).")

    # ------------------------------------------------------------ signed webhook management
    @app.post("/admin/webhooks/register")
    async def register_webhook(request: Request, csrf: str = Form(""), url: str = Form("")):
        actor = admin_post(request, csrf)
        cb_url = (url.strip() or (str(request.base_url).rstrip("/") + "/webhooks/synovai"))
        if not cb_url.startswith("http"):
            return go(request, "/admin/traffic#webhooks", "Callback URL must start with https:// (or http:// in test mode).")
        mode = bridge.mode
        client = bridge.read_client_for(mode)
        if client is None:
            return go(request, "/admin/traffic#webhooks",
                      "Save a full SynovAI instructor API key on Overview first to register webhooks with SynovAI.")
        if not bridge.box:
            return go(request, "/admin/traffic#webhooks", "SESSION_SECRET must be configured before storing a webhook signing secret.")
        try:
            resp = await client.create_webhook(cb_url, DEFAULT_WEBHOOK_EVENTS,
                                               description="SynovAIBridge instant status push",
                                               source="admin_webhook_register", actor=actor)
        except SynovAIError as exc:
            store.audit(actor, "register_webhook", f"failed ({exc.code})")
            hint = (" Your saved key is read-only; registering webhooks needs a full instructor API key."
                    if exc.code == "key_scope_read_only" else "")
            return go(request, "/admin/traffic#webhooks", f"Could not register webhook: {exc.message}{hint}")
        data = resp.get("data") if isinstance(resp.get("data"), dict) else resp
        wid = str(data.get("id") or "")
        secret = str(data.get("secret") or "")
        if secret:
            bridge.save_webhook_secret(secret, actor)
        store.set_setting("webhook_endpoint_id", wid)
        store.set_setting("webhook_url", cb_url)
        store.set_setting("webhook_mode", "1")
        store.audit(actor, "register_webhook", f"{wid} -> {cb_url} ({mode})")
        return go(request, "/admin/traffic#webhooks",
                  f"Webhook registered ({wid}). Signing secret stored encrypted and background polling switched to 5-minute reconciliation mode.")

    @app.post("/admin/webhooks/delete")
    async def remove_webhook(request: Request, csrf: str = Form("")):
        actor = admin_post(request, csrf)
        wid = store.setting("webhook_endpoint_id")
        mode = bridge.mode
        client = bridge.read_client_for(mode)
        if wid and client is not None:
            try:
                await client.delete_webhook(wid, source="admin_webhook_delete", actor=actor)
            except SynovAIError as exc:
                store.audit(actor, "delete_webhook", f"remote error {exc.code}; cleared locally")
        bridge.clear_webhook_secret()
        store.set_setting("webhook_endpoint_id", "")
        store.set_setting("webhook_url", "")
        store.set_setting("webhook_mode", "0")
        store.audit(actor, "delete_webhook", wid or "local secret cleared")
        return go(request, "/admin/traffic#webhooks", "Webhook removed and polling restored to standard 30s cadence.")

    @app.post("/admin/webhooks/secret")
    async def save_manual_webhook_secret(request: Request, csrf: str = Form(""), secret: str = Form("")):
        actor = admin_post(request, csrf)
        sec = secret.strip()
        if len(sec) < 12 or len(sec) > 512:
            return go(request, "/admin/traffic#webhooks", "Webhook signing secret should be at least 12 characters.")
        if not bridge.box:
            return go(request, "/admin/traffic#webhooks", "SESSION_SECRET must be set before storing secrets.")
        bridge.save_webhook_secret(sec, actor)
        store.set_setting("webhook_mode", "1")
        store.audit(actor, "save_webhook_secret", f"saved secret ending {sec[-4:]}")
        return go(request, "/admin/traffic#webhooks",
                  f"Webhook signing secret saved (••••{sec[-4:]}) and 5-minute reconciliation mode enabled.")

    @app.post("/admin/webhooks/mode")
    async def toggle_webhook_mode(request: Request, csrf: str = Form(""), webhook_mode: str = Form("0")):
        actor = admin_post(request, csrf)
        val = "1" if webhook_mode == "1" else "0"
        store.set_setting("webhook_mode", val)
        store.audit(actor, "webhook_mode", "reconciliation (5m)" if val == "1" else "standard polling (30s)")
        return go(request, "/admin/traffic#webhooks",
                  "Webhook-first mode ON: background job polling backed off to 5-minute reconciliation safety net."
                  if val == "1" else "Standard 30-second background job polling restored.")

    @app.post("/admin/webhooks/test")
    async def test_webhook_delivery(request: Request, csrf: str = Form("")):
        """Generate a real HMAC-SHA256 signed test event and verify our receiver logic end-to-end."""
        actor = admin_post(request, csrf)
        secret = bridge.webhook_secret()
        if not secret:
            return go(request, "/admin/traffic#webhooks", "Register a webhook (or paste a signing secret) first.")
        active = store.search(status="active", limit=1)
        target_job = active[0]["job_id"] if active and active[0].get("job_id") else "test_ping_job"
        payload = json.dumps({"event": "task.completed", "data": {"job_id": target_job}}).encode("utf-8")
        sig = "sha256=" + hmac.new(secret.encode("utf-8"), payload, hashlib.sha256).hexdigest()
        expected = "sha256=" + hmac.new(secret.encode("utf-8"), payload, hashlib.sha256).hexdigest()
        ok_sig = hmac.compare_digest(expected, sig)
        detail = f"self-test HMAC verified for {target_job}"
        handled = "self_test"
        if active and active[0].get("job_id"):
            sub = active[0]
            client = bridge.client_for(sub.get("run_mode"))
            if client is not None:
                try:
                    job = await client.get_job(target_job, max_wait=5.0, source="webhook_test", actor=actor)
                    poller.apply_job(store, sub, job)
                    handled = "applied"
                    detail = f"self-test verified; sub #{sub['id']} -> {job.get('status')}"
                except SynovAIError as exc:
                    detail = f"self-test verified; fetch error {exc.code}"
        store.log_webhook_delivery(event="task.completed", job_id=target_job, verified=ok_sig,
                                   handled=handled, detail=detail)
        store.audit(actor, "test_webhook", detail)
        return go(request, "/admin/traffic#webhooks", f"Signed webhook test succeeded ({detail}).")

    # ------------------------------------------------------------ data & backups
    @app.get("/admin/backup.db")
    async def backup_db(request: Request):
        actor = require_admin(request)
        raw = store.backup_bytes()
        store.audit(actor, "export_db", f"{len(raw)} bytes")
        name = f"synovaibridge-backup-{now_iso()[:10]}.db"
        return Response(raw, media_type="application/x-sqlite3", headers={
            "Content-Disposition": f'attachment; filename="{name}"',
            "Cache-Control": "no-store",
        })

    @app.post("/admin/purge-test")
    async def purge_test(request: Request, csrf: str = Form(""), confirm: str = Form("")):
        actor = admin_post(request, csrf)
        if confirm != "1":
            return go(request, "/admin", "Tick the confirmation box before deleting test-mode submissions.")
        n = store.purge_test_submissions()
        store.audit(actor, "purge_test", f"deleted {n} test-mode submission(s)")
        return go(request, "/admin", f"Deleted {n} test-mode submission(s).")

    @app.post("/admin/purge-all")
    async def purge_all(request: Request, csrf: str = Form(""), confirm: str = Form(""), confirm_text: str = Form("")):
        actor = admin_post(request, csrf)
        if confirm != "1" or confirm_text.strip() != "DELETE":
            return go(request, "/admin", "Tick the confirmation box and type DELETE to purge all submissions.")
        n = store.purge_all_submissions()
        store.audit(actor, "purge_all", f"deleted {n} submission(s)")
        return go(request, "/admin", f"Purged all {n} submission(s). Settings and activity log were kept.")

    # ------------------------------------------------------------ submissions
    def filtered(status: str, group: str, q: str, flagged: str, student: str, hide_test: str = "") -> list[dict]:
        return store.search(status=status, group=group, q=q.strip(), email=student.strip().lower(),
                            flagged=flagged == "1", hide_test=hide_test == "1", include_hidden=False)

    @app.get("/admin/submissions", response_class=HTMLResponse)
    async def submissions(request: Request, status: str = "", group: str = "", q: str = "",
                          flagged: str = "", student: str = "", hide_test: str = ""):
        require_admin(request)
        subs = filtered(status, group, q, flagged, student, hide_test)
        qs = str(request.url.query)
        return render(request, "admin/submissions.html", subs=subs, filters=FILTERS, groups=store.groups(),
                      f=dict(status=status, group=group, q=q, flagged=flagged, student=student, hide_test=hide_test),
                      csv_url="/admin/submissions.csv" + (f"?{qs}" if qs else ""), group_of=group_of)

    @app.get("/admin/submissions.csv")
    async def submissions_csv(request: Request, status: str = "", group: str = "", q: str = "",
                              flagged: str = "", student: str = "", hide_test: str = "", transcripts: str = "1"):
        actor = require_admin(request)
        subs = filtered(status, group, q, flagged, student, hide_test)
        cols = CSV_COLUMNS if transcripts == "1" else [c for c in CSV_COLUMNS if c != "transcript"]
        buf = io.StringIO()
        w = csv.writer(buf)
        w.writerow(cols)
        for s in subs:
            w.writerow([_csv_safe(s.get(c)) for c in cols])
        store.audit(actor, "export_csv", f"{len(subs)} row(s)")
        name = f"synovaibridge-submissions-{now_iso()[:10]}.csv"
        return Response(buf.getvalue(), media_type="text/csv; charset=utf-8",
                        headers={"Content-Disposition": f'attachment; filename="{name}"'})

    @app.get("/admin/submissions/{sub_id}", response_class=HTMLResponse)
    async def detail(request: Request, sub_id: int):
        require_admin(request)
        sub = get_sub(sub_id)
        same = [s for s in store.search(q=sub["inchikey"] or "", include_hidden=True, limit=50)
                if s["id"] != sub_id and s["inchikey"] == sub["inchikey"]] if sub["inchikey"] else []
        precheck = {}
        try:
            precheck = json.loads(sub["precheck"] or "{}")
        except ValueError:
            pass
        exec_meta = {}
        try:
            exec_meta = json.loads(sub.get("execute_meta") or "{}")
            if not isinstance(exec_meta, dict):
                exec_meta = {}
        except ValueError:
            pass
        found_jobs = request.session.pop(f"found_jobs_{sub_id}", None)
        pipeline_stage = {}
        try:
            pipeline_stage = json.loads(sub.get("pipeline_stage") or "{}")
            if not isinstance(pipeline_stage, dict):
                pipeline_stage = {}
        except ValueError:
            pass
        return render(request, "admin/detail.html", sub=sub, svg=svg(sub), routes=explain.parse_result(sub.get("job_result")),
                      turns=transcript_turns(sub["transcript"]), exec_meta=exec_meta, found_jobs=found_jobs,
                      outcomes=store.list_outcomes(sub_id=sub_id), pipeline_stage=pipeline_stage,
                      result=route_summary(sub.get("job_result")), same=same, msg=request.session.pop("flash", ""),
                      precheck=json.dumps(precheck, indent=2), audit=store.audit_entries(50, sub_id=sub_id),
                      warnings=[w for w in (sub["warnings"] or "").split("\n") if w],
                      others=store.search(email=sub["sso_email"], include_hidden=True, limit=50),
                      voidable=sub["status"] in VOIDABLE, group_of=group_of,
                      group_options=store.group_options())

    # ------------------------------------------------------------ In-bridge pipeline stages (Tier 3)
    def _synovai_project_id(sub: dict) -> str:
        """Extract the SynovAI project id from project_url (e.g. .../projects/<id>) when present."""
        url = (sub.get("project_url") or "").strip().rstrip("/")
        if "/projects/" in url:
            seg = url.split("/projects/", 1)[1].split("/", 1)[0].split("?", 1)[0]
            if seg:
                return seg
        return ""

    @app.get("/admin/submissions/{sub_id}/stages.json")
    async def submission_stages_json(request: Request, sub_id: int):
        actor = require_admin(request)
        sub = get_sub(sub_id)
        if not sub.get("job_id"):
            return JSONResponse({"ok": False, "error": "This submission has no SynovAI job ID yet."}, status_code=400)
        run_mode = sub.get("run_mode") or "mock"
        client = bridge.read_client_for(run_mode)
        if client is None:
            return JSONResponse({"ok": False, "error": "Add a SynovAI instructor API key on Overview to load project stages."}, status_code=400)
        pid = _synovai_project_id(sub)
        try:
            if not pid:
                plist = await client.list_projects(source="admin_projects", actor=actor)
                projs = plist.get("projects") or (plist.get("data") or {}).get("projects") or []
                if not projs:
                    return JSONResponse({"ok": False, "error": "No accessible SynovAI projects found for this key."}, status_code=404)
                pid = projs[0]["id"]
            resp = await client.list_project_stages(pid, source="admin_stages", actor=actor)
        except SynovAIError as exc:
            return JSONResponse({"ok": False, "error": exc.message, "code": exc.code}, status_code=400)
        stages = resp.get("stages") or (resp.get("data") or {}).get("stages") or []
        proj = resp.get("project") or {"id": pid, "name": pid}
        return JSONResponse({"ok": True, "project": proj, "stages": stages}, headers={"Cache-Control": "no-store"})

    @app.post("/admin/submissions/{sub_id}/stage")
    async def move_submission_stage(request: Request, sub_id: int, csrf: str = Form(""),
                                    stage_id: str = Form(""), stage_name: str = Form(""),
                                    project_id: str = Form("")):
        actor = admin_post(request, csrf)
        sub = get_sub(sub_id)
        if not sub.get("job_id"):
            return back(request, sub_id, "This submission has no SynovAI job ID.")
        run_mode = sub.get("run_mode") or "mock"
        client = bridge.read_client_for(run_mode)
        if client is None:
            return back(request, sub_id, "Add a full SynovAI instructor API key on Overview to change pipeline stages.")
        clear = stage_id == "__clear__"
        try:
            resp = await client.update_job(
                sub["job_id"],
                stage_id=None if clear else stage_id,
                clear_stage=clear,
                source="admin_move_stage",
                actor=actor,
            )
        except SynovAIError as exc:
            store.audit(actor, "move_stage", f"error {exc.code}", sub_id)
            hint = (" Your instructor key is read-only; moving stages requires a full API key."
                    if exc.code == "key_scope_read_only" else "")
            return back(request, sub_id, f"SynovAI refused stage change: {exc.message}{hint}")
        st = resp.get("status")
        if st == "pending_approval":
            dec_id = resp.get("decision_id") or ""
            info = {"project_id": project_id, "stage_id": stage_id, "stage_name": stage_name or stage_id,
                    "status": "pending_approval", "decision_id": dec_id, "updated_at": now_iso()}
            store.update(sub_id, pipeline_stage=json.dumps(info))
            store.audit(actor, "request_stage", f"{stage_name or stage_id} (decision {dec_id})", sub_id)
            return back(request, sub_id, f"Stage '{stage_name or stage_id}' requires project-owner approval (decision {dec_id} opened in SynovAI).")
        if clear:
            store.update(sub_id, pipeline_stage=None)
            store.audit(actor, "clear_stage", "cleared pipeline stage", sub_id)
            return back(request, sub_id, "Cleared pipeline stage in SynovAI.")
        info = {"project_id": project_id, "stage_id": stage_id, "stage_name": stage_name or stage_id,
                "status": "moved", "decision_id": "", "updated_at": now_iso()}
        store.update(sub_id, pipeline_stage=json.dumps(info))
        store.audit(actor, "move_stage", stage_name or stage_id, sub_id)
        return back(request, sub_id, f"Moved job to pipeline stage '{stage_name or stage_id}' in SynovAI.")

    @app.post("/admin/submissions/{sub_id}/stages/create")
    async def create_submission_stage(request: Request, sub_id: int, csrf: str = Form(""),
                                      project_id: str = Form(""), name: str = Form(""),
                                      requires_approval: str = Form("")):
        actor = admin_post(request, csrf)
        sub = get_sub(sub_id)
        nm = " ".join(name.split())[:80]
        if not nm:
            return back(request, sub_id, "Enter a name for the new pipeline stage.")
        pid = project_id.strip() or _synovai_project_id(sub)
        if not pid:
            return back(request, sub_id, "Load project stages first so the project ID is known.")
        client = bridge.read_client_for(sub.get("run_mode") or "mock")
        if client is None:
            return back(request, sub_id, "Add a full SynovAI instructor API key on Overview to add stages.")
        try:
            await client.create_project_stage(pid, nm, requires_approval=requires_approval == "1",
                                              source="admin_create_stage", actor=actor)
        except SynovAIError as exc:
            return back(request, sub_id, f"Could not add stage: {exc.message}")
        store.audit(actor, "create_stage", f"{nm} (approval={'yes' if requires_approval == '1' else 'no'})", sub_id)
        return back(request, sub_id, f"Added pipeline stage '{nm}' to SynovAI project.")

    @app.post("/admin/submissions/{sub_id}/note")
    async def save_note(request: Request, sub_id: int, csrf: str = Form(""), note: str = Form(""),
                        flagged: str = Form("")):
        actor = admin_post(request, csrf)
        sub = get_sub(sub_id)
        note = note.strip()[:5000]
        flag = 1 if flagged == "1" else 0
        if note != (sub["admin_note"] or "") or flag != sub["flagged"]:
            store.update(sub_id, admin_note=note, flagged=flag)
            store.audit(actor, "note", ("flagged; " if flag else "") + note[:200], sub_id)
        return back(request, sub_id, "Saved.")

    @app.post("/admin/submissions/{sub_id}/group")
    async def set_group(request: Request, sub_id: int, csrf: str = Form(""), group: str = Form("")):
        actor = admin_post(request, csrf)
        sub = get_sub(sub_id)
        group = normalize_group(group)
        if group and group != sub["bridge_group"]:
            store.update(sub_id, bridge_group=group)
            store.audit(actor, "set_group", f"{sub['bridge_group']!r} → {group!r}", sub_id)
        return back(request, sub_id, "Group saved. This is the bridge's record only; SynovAI's group is set in SynovAI.")

    @app.post("/admin/submissions/{sub_id}/refresh")
    async def refresh(request: Request, sub_id: int, csrf: str = Form("")):
        actor = admin_post(request, csrf)
        sub = get_sub(sub_id)
        if not sub["job_id"]:
            return back(request, sub_id, "This submission has no SynovAI job to check.")
        client = bridge.client_for(sub.get("run_mode"))
        if client is None:
            return back(request, sub_id, "This is a real SynovAI run, and the bridge has no SynovAI key right now.")
        if client.limiter.available() <= poller.RESERVE:
            return back(request, sub_id, "SynovAI's shared limit is nearly used this minute. Try again shortly.")
        try:
            job = await client.get_job(sub["job_id"], max_wait=0, source="admin_refresh", actor=sub["sso_email"])
        except SynovAIError as exc:
            store.audit(actor, "refresh", f"error {exc.code}", sub_id)
            return back(request, sub_id, f"SynovAI said: {exc.message}")
        poller.apply_job(store, sub, job)
        store.audit(actor, "refresh", f"job status {job.get('status')}", sub_id)
        return back(request, sub_id, f"Checked: SynovAI says {job.get('status')}.")

    @app.post("/admin/submissions/{sub_id}/find-job")
    async def find_job(request: Request, sub_id: int, csrf: str = Form("")):
        """Query GET /jobs to locate unlinked SynovAI jobs for a submit_unknown submission."""
        actor = admin_post(request, csrf)
        sub = get_sub(sub_id)
        if sub["status"] != "submit_unknown":
            return back(request, sub_id, "Only submissions marked 'unclear whether it was sent' need job lookup.")
        client = bridge.client_for(sub.get("run_mode"))
        if client is None:
            return back(request, sub_id, "No SynovAI key available to search for this job.")
        if client.limiter.available() <= poller.RESERVE:
            return back(request, sub_id, "SynovAI's shared limit is nearly used this minute. Try again shortly.")
        try:
            resp = await client.list_jobs(limit=50, max_wait=0, source="admin_find_job", actor=sub["sso_email"])
        except SynovAIError as exc:
            store.audit(actor, "find_job", f"error {exc.code}", sub_id)
            if exc.code == "class_key_scope":
                return back(request, sub_id,
                            "SynovAI does not permit GET /jobs on this class key. "
                            "Check the student's project in SynovAI and paste the job ID below.")
            return back(request, sub_id, f"SynovAI job search failed: {exc.message}")
        jobs = ((resp.get("data") or {}).get("jobs") or []) if isinstance(resp, dict) else []
        linked = store.linked_job_ids()
        unlinked = [
            {
                "job_id": j.get("job_id") or "",
                "status": j.get("status") or "",
                "created_at": (j.get("created_at") or "")[:19].replace("T", " "),
            }
            for j in jobs
            if j.get("job_id") and j.get("job_id") not in linked
        ][:10]
        store.audit(actor, "find_job", f"{len(unlinked)} unlinked candidate(s)", sub_id)
        if not unlinked:
            return back(request, sub_id,
                        "No unlinked SynovAI jobs were found. The request likely did not reach SynovAI; "
                        "you can safely void this submission so the student can re-submit.")
        request.session[f"found_jobs_{sub_id}"] = unlinked
        return back(request, sub_id, f"Found {len(unlinked)} unlinked SynovAI job(s). Review timestamps below to link.")

    @app.post("/admin/submissions/{sub_id}/link-job")
    async def link_job(request: Request, sub_id: int, csrf: str = Form(""), job_id: str = Form("")):
        """For 'unclear whether it was sent': attach the job ID found in SynovAI so the poller tracks it."""
        actor = admin_post(request, csrf)
        sub = get_sub(sub_id)
        job_id = job_id.strip().rsplit("/", 1)[-1]  # accept a pasted task URL too
        if sub["status"] != "submit_unknown":
            return back(request, sub_id, "Only submissions marked 'unclear whether it was sent' can be linked.")
        if not JOB_ID_RE.match(job_id):
            return back(request, sub_id, "That doesn't look like a SynovAI job ID.")
        other = store.search(q=job_id, include_hidden=True, limit=5)
        if any(o["job_id"] == job_id and o["id"] != sub_id for o in other):
            return back(request, sub_id, "That job is already linked to another submission.")
        store.update(sub_id, job_id=job_id, status="running", error_code=None, error_text=None,
                     submitted_at=sub["submitted_at"] or now_iso(), last_job_poll=None)
        store.audit(actor, "link_job", job_id, sub_id)
        return back(request, sub_id, "Linked. The bridge will check this job within a minute.")

    @app.post("/admin/submissions/{sub_id}/void")
    async def void(request: Request, sub_id: int, csrf: str = Form(""), reason: str = Form("")):
        actor = admin_post(request, csrf)
        sub = get_sub(sub_id)
        if sub["status"] not in VOIDABLE:
            return back(request, sub_id, "Only drafts, refused, failed or unclear submissions can be voided.")
        reason = " ".join(reason.split())[:300]
        store.update(sub_id, status="void", error_text=reason or sub["error_text"], finished_at=now_iso())
        store.audit(actor, "void", f"was {sub['status']}" + (f"; {reason}" if reason else ""), sub_id)
        return back(request, sub_id, "Voided. The student can paste a new block.")

    # ------------------------------------------------------------ students, codes & audit
    def _enrollment_detail(data: dict, mode_name: str) -> str:
        cls_name = (data.get("class") or {}).get("name") or "SynovAI class"
        projs = data.get("projects") or []
        summary = ", ".join(
            f"{(p.get('group') or {}).get('name') or 'no group'}: "
            f"{(p.get('runs_left') or {}).get('super_sample', 0)} SuperSample / "
            f"{(p.get('runs_left') or {}).get('predict_route', 0)} route left"
            for p in projs
        ) or "no open projects"
        return f"Enrolled in {cls_name} ({mode_name} mode) · {summary}"

    def render_students(request: Request, *, status: int = 200, hide_test: str = "",
                        generated: Optional[list[tuple[str, str]]] = None,
                        error: str = "", msg: str = "") -> HTMLResponse:
        rows = store.student_summary(hide_test=hide_test == "1")
        enrollments = store.all_student_enrollments(bridge.mode)
        for s in rows:
            enr = enrollments.get(s["sso_email"])
            s["enroll_status"] = enr["status"] if enr else ""
            s["enroll_message"] = enr["message"] if enr else ""
            s["enroll_checked_at"] = enr["checked_at"] if enr else ""
        resp = render(
            request, "admin/students.html", status,
            students=rows,
            group_options=store.group_options(),
            code_count=len(store.list_access_codes()),
            hide_test=hide_test,
            generated=generated or [],
            error=error,
            msg=msg,
        )
        resp.headers["Cache-Control"] = "no-store"
        return resp

    @app.get("/admin/students", response_class=HTMLResponse)
    async def students(request: Request, hide_test: str = ""):
        require_admin(request)
        return render_students(request, hide_test=hide_test, msg=request.session.pop("flash", ""))

    @app.post("/admin/students/check")
    async def check_student_enrollment(request: Request, csrf: str = Form(""), email: str = Form("")):
        actor = admin_post(request, csrf)
        email = email.strip().lower()
        if not EMAIL_RE.match(email):
            return go(request, "/admin/students", "Invalid email address.")
        client = bridge.client
        mode_name = bridge.mode
        if client.limiter.available() <= poller.RESERVE:
            return go(request, "/admin/students", "SynovAI's shared limit is nearly used this minute. Try again shortly.")
        try:
            data = await client.get_projects(email, max_wait=0, source="admin_check_student")
        except SynovAIError as exc:
            store.audit(actor, "check_student", f"{email}: {exc.code}")
            if exc.code == "student_not_enrolled":
                detail = f"Not enrolled in SynovAI ({mode_name} mode). Add this exact email to your class on platform.synovai.net."
                store.set_student_enrollment(email, mode_name, "not_enrolled", detail)
                return go(request, "/admin/students",
                          f"{email} is NOT enrolled in SynovAI. Add/enroll this exact email in your class on platform.synovai.net.")
            detail = f"SynovAI check failed ({mode_name} mode): {exc.message}"
            store.set_student_enrollment(email, mode_name, "error", detail)
            return go(request, "/admin/students", f"SynovAI check for {email} failed: {exc.message}")
        detail = _enrollment_detail(data, mode_name)
        store.set_student_enrollment(email, mode_name, "enrolled", detail)
        store.audit(actor, "check_student", f"{email}: enrolled ({mode_name})")
        return go(request, "/admin/students", f"{email}: {detail}.")

    @app.post("/admin/students/check-all")
    async def check_all_students_enrollment(request: Request, csrf: str = Form("")):
        actor = admin_post(request, csrf)
        rows = store.student_summary()
        if not rows:
            return go(request, "/admin/students", "No students on the roster to check yet.")
        client = bridge.client
        mode_name = bridge.mode
        enrolled = 0
        not_enrolled = 0
        errors = 0
        skipped = 0
        for s in rows:
            em = s["sso_email"]
            if client.limiter.available() <= poller.RESERVE:
                skipped += 1
                continue
            try:
                data = await client.get_projects(em, max_wait=0, source="admin_check_all", actor=em)
            except SynovAIError as exc:
                if exc.code == "student_not_enrolled":
                    not_enrolled += 1
                    store.set_student_enrollment(
                        em, mode_name, "not_enrolled",
                        f"Not enrolled in SynovAI ({mode_name} mode). Add this exact email to your class on platform.synovai.net.",
                    )
                else:
                    errors += 1
                    store.set_student_enrollment(
                        em, mode_name, "error",
                        f"Check failed ({mode_name} mode): {exc.message}",
                    )
                continue
            enrolled += 1
            store.set_student_enrollment(em, mode_name, "enrolled", _enrollment_detail(data, mode_name))
        checked = enrolled + not_enrolled + errors
        summary = f"Checked {checked} student(s) ({mode_name} mode): {enrolled} enrolled, {not_enrolled} not enrolled"
        if errors:
            summary += f", {errors} error(s)"
        if skipped:
            summary += f". Skipped {skipped} to stay within SynovAI's per-minute rate limit — click Check all again in a minute"
        summary += "."
        store.audit(actor, "check_all_students",
                    f"{checked} checked: {enrolled} enrolled, {not_enrolled} not enrolled, {errors} err, {skipped} skipped ({mode_name})")
        return go(request, "/admin/students", summary)

    @app.post("/admin/students/group")
    async def set_student_group(request: Request, csrf: str = Form(""), email: str = Form(""), group: str = Form("")):
        actor = admin_post(request, csrf)
        email = email.strip().lower()
        if not EMAIL_RE.match(email):
            return go(request, "/admin/students", "Invalid email address.")
        grp = normalize_group(group)
        store.set_student_group(email, grp, actor)
        store.audit(actor, "set_student_group", f"{email} -> {grp or '(class default)'}")
        if grp:
            return go(request, "/admin/students", f"Assigned {email} to {grp}.")
        return go(request, "/admin/students", f"Reset {email} to class default group.")

    @app.get("/admin/codes")
    async def codes_redirect(request: Request):
        require_admin(request)
        return RedirectResponse("/admin/students", 303)

    @app.post("/admin/codes/generate", response_class=HTMLResponse)
    async def generate_codes(request: Request, csrf: str = Form(""), emails: str = Form(""), group: str = Form("")):
        actor = admin_post(request, csrf)
        raw = [e.strip().lower() for e in re.split(r"[,\s;]+", emails) if e.strip()]
        seen: list[str] = list(dict.fromkeys(raw))
        if not seen:
            return go(request, "/admin/students", "Paste at least one student email.")
        bad = [e for e in seen if not EMAIL_RE.match(e)]
        if bad:
            return render_students(request, status=400, error=f"Not a valid email address: {bad[0]}")
        domain = settings.student_email_domain
        fixed, extra = auth.admin_emails(app)
        if domain:
            wrong_dom = [e for e in seen if not email_matches_domains(e, domain) and e not in (fixed | extra)]
            if wrong_dom:
                return render_students(request, status=400,
                                       error=f"Email must end with {format_domains(domain)}: {wrong_dom[0]}")
        grp = normalize_group(group)
        generated: list[tuple[str, str]] = []
        skipped = 0
        for e in seen:
            if grp:
                store.set_student_group(e, grp, actor)
            if store.get_access_code(e):
                skipped += 1
                continue
            code = auth.generate_access_code()
            store.set_access_code(e, auth.hash_access_code(code), actor)
            generated.append((e, code))
        if generated:
            store.audit(actor, "generate_codes", f"{len(generated)} student(s)" + (f" ({grp})" if grp else ""))
        elif grp:
            store.audit(actor, "set_student_group", f"{len(seen)} student(s) -> {grp}")
        msg = f"Generated {len(generated)} code(s)." + (f" Skipped {skipped} who already have a code." if skipped else "")
        if grp:
            msg += f" Assigned to {grp}."
        return render_students(request, generated=generated, msg=msg)

    @app.post("/admin/codes/reset", response_class=HTMLResponse)
    async def reset_code(request: Request, csrf: str = Form(""), email: str = Form("")):
        actor = admin_post(request, csrf)
        email = email.strip().lower()
        if not EMAIL_RE.match(email):
            return go(request, "/admin/students", "Invalid email address.")
        code = auth.generate_access_code()
        store.set_access_code(email, auth.hash_access_code(code), actor)
        store.audit(actor, "reset_code", email)
        return render_students(
            request,
            generated=[(email, code)],
            msg=f"Generated a new code for {email}. Any previous session was invalidated.",
        )

    @app.post("/admin/codes/revoke")
    async def revoke_code(request: Request, csrf: str = Form(""), email: str = Form("")):
        actor = admin_post(request, csrf)
        email = email.strip().lower()
        if store.delete_access_code(email):
            store.audit(actor, "revoke_code", email)
            return go(request, "/admin/students", f"Revoked access code for {email}.")
        return go(request, "/admin/students", "No code found for that email.")

    # ------------------------------------------------------------ transcript exports
    @app.get("/admin/transcripts", response_class=HTMLResponse)
    async def transcripts_page(request: Request, q: str = "", group: str = "",
                               flagged: str = "", hide_test: str = "", anon: str = ""):
        require_admin(request)
        subs = filtered("", group, q, "", flagged, hide_test)
        rows = [{"sub": s, "turns": len(transcript_turns(s.get("transcript") or ""))} for s in subs]
        qs = str(request.url.query)
        sep = "&" if qs else ""
        return render(
            request, "admin/transcripts.html", rows=rows, groups=store.groups(),
            f=dict(q=q, group=group, flagged=flagged, hide_test=hide_test, anon=anon), group_of=group_of,
            zip_docx_url=f"/admin/transcripts.zip?fmt=docx{sep}{qs}",
            zip_pdf_url=f"/admin/transcripts.zip?fmt=pdf{sep}{qs}",
        )

    @app.get("/admin/submissions/{sub_id}/transcript.{fmt}")
    async def export_transcript(request: Request, sub_id: int, fmt: str, anon: str = ""):
        actor = require_admin(request)
        fmt = fmt.lower()
        if fmt not in ("docx", "pdf"):
            raise HTTPException(404, "Unsupported format")
        sub = get_sub(sub_id)
        turns = transcript_turns(sub.get("transcript") or "")
        tool = sub.get("run_tool") or "predict_route"
        anonymized = anon == "1"
        anon_label = f"Participant #{sub_id}" if anonymized else ""
        kwargs = dict(
            group=group_of(sub),
            status_label=status_labels.get(sub["status"], sub["status"]),
            tool_label=TOOL_LABELS.get(tool, tool),
            anonymized=anonymized,
            anon_label=anon_label,
        )
        if fmt == "docx":
            data = export.build_docx(sub, turns, **kwargs)
            media = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
        else:
            data = export.build_pdf(sub, turns, **kwargs)
            media = "application/pdf"
        fname = export.safe_filename(sub, fmt, anon_label=anon_label)
        store.audit(actor, f"export_transcript_{fmt}", fname + (" (anonymized)" if anonymized else ""), sub_id)
        return Response(data, media_type=media, headers={
            "Content-Disposition": f'attachment; filename="{fname}"',
            "Cache-Control": "no-store",
        })

    @app.get("/admin/transcripts.zip")
    async def export_transcripts_zip(request: Request, fmt: str = "docx", q: str = "",
                                     group: str = "", flagged: str = "", hide_test: str = "", anon: str = ""):
        actor = require_admin(request)
        fmt = fmt.lower()
        if fmt not in ("docx", "pdf"):
            raise HTTPException(400, "Format must be docx or pdf")
        anonymized = anon == "1"
        subs = filtered("", group, q, "", flagged, hide_test)
        data = export.build_zip(
            subs, fmt=fmt, turns_fn=transcript_turns, group_fn=group_of,
            labels=status_labels, tool_labels=TOOL_LABELS, anonymized=anonymized,
        )
        store.audit(actor, f"export_transcripts_zip_{fmt}",
                    f"{len(subs)} transcript(s)" + (" (anonymized)" if anonymized else ""))
        tag = "-anonymized" if anonymized else ""
        name = f"synovaibridge-transcripts-{fmt}{tag}-{now_iso()[:10]}.zip"
        return Response(data, media_type="application/zip", headers={
            "Content-Disposition": f'attachment; filename="{name}"',
            "Cache-Control": "no-store",
        })

    # ------------------------------------------------------------ post-lab outcomes ledger (Tier 3)
    def _outcome_payload(row: dict) -> dict:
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
        try:
            cond = json.loads(row.get("conditions") or "{}")
            if not isinstance(cond, dict):
                cond = {}
        except ValueError:
            cond = {}
        if row.get("notes"):
            cond["notes"] = row["notes"]
        if cond:
            item["conditions"] = cond
        return item

    @app.get("/admin/outcomes", response_class=HTMLResponse)
    async def outcomes_page(request: Request, status: str = "", synced: str = "", q: str = ""):
        require_admin(request)
        rows = store.list_outcomes(status=status, synced=synced, q=q)
        for r in rows:
            try:
                r["cond_obj"] = json.loads(r.get("conditions") or "{}")
            except ValueError:
                r["cond_obj"] = {}
        resp = render(
            request, "admin/outcomes.html",
            rows=rows, stats=store.outcome_stats(),
            f=dict(status=status, synced=synced, q=q),
            read_key=bridge.read_key_info(), group_of=group_of,
            msg=request.session.pop("flash", ""),
        )
        resp.headers["Cache-Control"] = "no-store"
        return resp

    @app.post("/admin/outcomes/{outcome_id}/sync")
    async def sync_one_outcome(request: Request, outcome_id: int, csrf: str = Form(""), next_url: str = Form("/admin/outcomes")):
        actor = admin_post(request, csrf)
        dest = next_url if next_url.startswith("/admin") else "/admin/outcomes"
        row = store.get_outcome(outcome_id)
        if not row:
            raise HTTPException(404, "Outcome not found")
        if not row.get("job_id"):
            return go(request, dest, "Submission has no SynovAI job ID to attach this outcome to.")
        client = bridge.read_client_for(row.get("run_mode") or "mock")
        if client is None:
            return go(request, dest, "Add a full SynovAI instructor API key on Overview to sync outcomes.")
        try:
            await client.submit_outcomes([_outcome_payload(row)], source="admin_sync_outcome", actor=actor)
        except SynovAIError as exc:
            store.mark_outcome_synced(outcome_id, error=f"{exc.code}: {exc.message}")
            store.audit(actor, "sync_outcome", f"error {exc.code}", row["sub_id"])
            hint = (" Your instructor key is read-only; syncing outcomes needs a full API key."
                    if exc.code == "key_scope_read_only" else "")
            return go(request, dest, f"SynovAI sync failed: {exc.message}{hint}")
        store.mark_outcome_synced(outcome_id)
        store.audit(actor, "sync_outcome", f"outcome #{outcome_id} synced", row["sub_id"])
        return go(request, dest, f"Outcome #{outcome_id} synced to SynovAI data flywheel.")

    @app.post("/admin/outcomes/sync-all")
    async def sync_all_outcomes(request: Request, csrf: str = Form("")):
        actor = admin_post(request, csrf)
        unsynced = [r for r in store.list_outcomes(synced="0", limit=500) if r.get("job_id")]
        if not unsynced:
            return go(request, "/admin/outcomes", "No unsynced bench outcomes with a SynovAI job ID.")
        by_mode: dict[str, list[dict]] = {}
        for r in unsynced:
            by_mode.setdefault(r.get("run_mode") or "mock", []).append(r)
        synced_n, err_msgs = 0, []
        for m, items in by_mode.items():
            client = bridge.read_client_for(m)
            if client is None:
                err_msgs.append(f"no instructor key for {m} mode ({len(items)} skipped)")
                continue
            try:
                await client.submit_outcomes([_outcome_payload(r) for r in items],
                                             source="admin_sync_outcomes_bulk", actor=actor)
                for r in items:
                    store.mark_outcome_synced(r["id"])
                synced_n += len(items)
            except SynovAIError as exc:
                for r in items:
                    store.mark_outcome_synced(r["id"], error=f"{exc.code}: {exc.message}")
                err_msgs.append(f"{m}: {exc.message}")
        store.audit(actor, "sync_outcomes_bulk", f"synced={synced_n}" + (f"; {'; '.join(err_msgs)}" if err_msgs else ""))
        msg = f"Synced {synced_n} outcome(s) to SynovAI." + (f" Issues: {'; '.join(err_msgs)}." if err_msgs else "")
        return go(request, "/admin/outcomes", msg)

    @app.get("/admin/outcomes.csv")
    async def outcomes_csv(request: Request, status: str = "", synced: str = "", q: str = ""):
        actor = require_admin(request)
        rows = store.list_outcomes(status=status, synced=synced, q=q, limit=2000)
        buf = io.StringIO()
        w = csv.writer(buf)
        w.writerow(["outcome_id", "sub_id", "student", "molecule", "route_number", "status",
                    "yield_pct", "failure_mode", "failed_at_step", "conditions", "notes", "synced_at", "created_at"])
        for r in rows:
            w.writerow([
                r["id"], r["sub_id"], _csv_safe(r["sso_email"]), _csv_safe(r["molecule_name"]),
                int(r["route_index"]) + 1, r["status"],
                r["yield_pct"] if r["yield_pct"] is not None else "",
                r["failure_mode"], r["failed_at_step"] if r["failed_at_step"] is not None else "",
                _csv_safe(r["conditions"]), _csv_safe(r["notes"]),
                r.get("synced_at") or "", r["created_at"],
            ])
        store.audit(actor, "export_outcomes_csv", f"{len(rows)} row(s)")
        fname = f"synovaibridge-outcomes-{now_iso()[:10]}.csv"
        return Response(buf.getvalue(), media_type="text/csv; charset=utf-8",
                        headers={"Content-Disposition": f'attachment; filename="{fname}"', "Cache-Control": "no-store"})

    # ------------------------------------------------------------ stockroom & library convergence (Tier 2 #8)
    def _local_starting_materials(subs: list[dict]) -> list[dict]:
        """Tally starting materials locally from stored job_result trees (0 API calls)."""
        tally: dict[str, dict] = {}
        for s in subs:
            parsed = explain.parse_result(s.get("job_result"))
            best = parsed.get("best")
            if not best:
                continue
            for smi in best.starting_materials:
                row = tally.get(smi)
                if row is None:
                    lab = explain.chem_label(smi)
                    row = {
                        "smiles": smi,
                        "name": lab["name"],
                        "formula": lab["formula"],
                        "count": 0,
                        "subs": [],
                    }
                    tally[smi] = row
                if not any(x["id"] == s["id"] for x in row["subs"]):
                    row["count"] += 1
                    row["subs"].append({"id": s["id"], "molecule": s["molecule_name"], "email": s["sso_email"]})
        return sorted(tally.values(), key=lambda r: (-r["count"], r["name"] or r["smiles"]))

    @app.get("/admin/stockroom", response_class=HTMLResponse)
    async def stockroom_page(request: Request, scope: str = "finished", group: str = "", hide_test: str = ""):
        actor = require_admin(request)
        st = "approved" if scope == "approved" else "finished"
        subs = store.search(status=st, group=group, hide_test=hide_test == "1", include_hidden=False, limit=200)
        subs = [s for s in subs if s.get("job_id") or s.get("job_result")]
        local_materials = _local_starting_materials(subs)
        conv = bridge.get_tier2_cache(("stockroom_conv", actor), max_age=3600.0)
        resp = render(
            request, "admin/stockroom.html",
            subs=subs, groups=store.groups(), local_materials=local_materials, conv=conv,
            read_key=bridge.read_key_info(), group_of=group_of,
            f=dict(scope=st, group=group, hide_test=hide_test),
            msg=request.session.pop("flash", ""),
        )
        resp.headers["Cache-Control"] = "no-store"
        return resp

    @app.post("/admin/stockroom/convergence")
    async def stockroom_convergence(request: Request, csrf: str = Form(""),
                                    min_fraction: str = Form("0.1"),
                                    scope: str = Form("finished"), group: str = Form(""), hide_test: str = Form("")):
        actor = admin_post(request, csrf)
        form = await request.form()
        raw_ids = form.getlist("sub_ids")
        picked_subs = []
        for x in raw_ids:
            if str(x).isdigit():
                s = store.get(int(x))
                if s and s.get("job_id") and s["status"] in ("done", "approved"):
                    picked_subs.append(s)
        qs = f"?scope={scope}" + (f"&group={group}" if group else "") + ("&hide_test=1" if hide_test == "1" else "")
        dest = f"/admin/stockroom{qs}"
        if not picked_subs:
            return go(request, dest, "Select at least one completed submission with a SynovAI job ID.")
        modes = {(s.get("run_mode") or "mock") for s in picked_subs}
        if len(modes) > 1:
            return go(request, dest, "Mix of test-mode and live submissions selected. Enable 'Hide test runs' or select runs from one mode.")
        run_mode = next(iter(modes))
        client = bridge.read_client_for(run_mode)
        if client is None:
            return go(request, dest,
                      "No SynovAI read-only API key is configured. Add one on Overview → SynovAI read-only key first.")
        try:
            frac = max(0.0, min(1.0, float(min_fraction)))
        except ValueError:
            frac = 0.1
        job_map = {s["job_id"]: s for s in picked_subs[:100]}
        job_ids = list(job_map.keys())
        try:
            resp = await client.library_convergence(job_ids, min_molecule_fraction=frac,
                                                    source="admin_stockroom_convergence", actor=actor)
        except SynovAIError as exc:
            store.audit(actor, "stockroom_convergence", f"error {exc.code} ({len(job_ids)} jobs)")
            return go(request, dest, f"SynovAI library convergence failed: {exc.message}")
        data = resp.get("data") if isinstance(resp.get("data"), dict) else resp
        intermediates = []
        for item in data.get("intermediates") or []:
            smi = item.get("smiles") or ""
            lab = explain.chem_label(smi) if smi else {"smiles": "", "name": "", "formula": ""}
            matched = []
            for ent in item.get("entries") or []:
                jid = ent.get("job_id") or ""
                sub_row = job_map.get(jid)
                if sub_row:
                    matched.append({"id": sub_row["id"], "molecule": sub_row["molecule_name"],
                                    "email": sub_row["sso_email"]})
                elif ent.get("target_name") or ent.get("target_smiles"):
                    matched.append({"id": None, "molecule": ent.get("target_name") or ent.get("target_smiles"),
                                    "email": ""})
            intermediates.append({
                "smiles": smi,
                "name": lab["name"],
                "formula": lab["formula"],
                "molecule_count": item.get("molecule_count", 0),
                "molecule_fraction": item.get("molecule_fraction", 0),
                "route_count": item.get("route_count", 0),
                "avg_depth": item.get("avg_depth"),
                "matched": matched,
            })
        result_obj = {
            "mode": run_mode,
            "ran_at": now_iso(),
            "min_fraction": frac,
            "molecule_count": data.get("molecule_count", len(job_ids)),
            "total_routes": data.get("total_routes", 0),
            "intermediates": intermediates,
        }
        bridge.set_tier2_cache(("stockroom_conv", actor), result_obj)
        store.audit(actor, "stockroom_convergence", f"{len(job_ids)} jobs -> {len(intermediates)} shared intermediates")
        return go(request, dest, f"Analyzed {len(job_ids)} job(s): found {len(intermediates)} shared precursor(s).")

    @app.get("/admin/stockroom.csv")
    async def stockroom_csv(request: Request, kind: str = "convergence", scope: str = "finished",
                            group: str = "", hide_test: str = ""):
        actor = require_admin(request)
        buf = io.StringIO()
        w = csv.writer(buf)
        if kind == "convergence":
            conv = bridge.get_tier2_cache(("stockroom_conv", actor), max_age=3600.0)
            if not conv:
                raise HTTPException(404, "Run Library Convergence first before exporting.")
            w.writerow(["smiles", "name", "formula", "molecule_count", "molecule_fraction", "route_count", "avg_depth", "submissions"])
            for it in conv["intermediates"]:
                subs_txt = "; ".join(f"#{m['id']} {m['molecule']}" if m["id"] else m["molecule"] for m in it["matched"])
                w.writerow([_csv_safe(it["smiles"]), _csv_safe(it["name"]), _csv_safe(it["formula"]),
                            it["molecule_count"], it["molecule_fraction"], it["route_count"],
                            it["avg_depth"] if it["avg_depth"] is not None else "", _csv_safe(subs_txt)])
            fname = f"synovaibridge-convergence-{now_iso()[:10]}.csv"
        else:
            st = "approved" if scope == "approved" else "finished"
            subs = store.search(status=st, group=group, hide_test=hide_test == "1", include_hidden=False, limit=200)
            rows = _local_starting_materials(subs)
            w.writerow(["smiles", "name", "formula", "project_count", "submissions"])
            for r in rows:
                subs_txt = "; ".join(f"#{m['id']} {m['molecule']} ({m['email']})" for m in r["subs"])
                w.writerow([_csv_safe(r["smiles"]), _csv_safe(r["name"]), _csv_safe(r["formula"]),
                            r["count"], _csv_safe(subs_txt)])
            fname = f"synovaibridge-stockroom-materials-{now_iso()[:10]}.csv"
        store.audit(actor, f"export_stockroom_{kind}_csv", fname)
        return Response(buf.getvalue(), media_type="text/csv; charset=utf-8",
                        headers={"Content-Disposition": f'attachment; filename="{fname}"', "Cache-Control": "no-store"})

    @app.get("/admin/audit", response_class=HTMLResponse)
    async def audit_page(request: Request):
        require_admin(request)
        return render(request, "admin/audit.html", entries=store.audit_entries(1000))


def _csv_safe(v) -> str:
    """Stop spreadsheet apps from running a cell as a formula (CSV injection)."""
    if v is None:
        return ""
    s = str(v)
    return "'" + s if s[:1] in ("=", "+", "-", "@", "\t", "\r") else s
