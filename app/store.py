"""SQLite storage for submissions."""
from __future__ import annotations

import os
import re
import sqlite3
import tempfile
import threading
from datetime import datetime, timezone
from typing import Any, Optional

STANDARD_GROUPS: tuple[str, ...] = tuple(f"Group {n}" for n in range(1, 13))
_BARE_GROUP_RE = re.compile(r"^(?:group\s*)?(\d+)$", re.I)


def normalize_group(value: str) -> str:
    """Standardize group names so bare numbers ('3') or casing ('group 2') become 'Group N'."""
    grp = " ".join((value or "").split())[:60]
    if not grp:
        return ""
    m = _BARE_GROUP_RE.match(grp)
    if m:
        return f"Group {int(m.group(1))}"
    return grp

SCHEMA = """
CREATE TABLE IF NOT EXISTS submissions (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    sso_email       TEXT NOT NULL,
    block_email     TEXT NOT NULL,
    block_group     TEXT NOT NULL,
    synovai_group   TEXT,
    molecule_name   TEXT NOT NULL,
    smiles          TEXT NOT NULL,
    canonical_smiles TEXT,
    inchikey        TEXT,
    formula         TEXT,
    name_check      TEXT,
    route_steps     INTEGER NOT NULL,
    rationale       TEXT NOT NULL,
    transcript      TEXT NOT NULL,
    raw_block       TEXT NOT NULL,
    warnings        TEXT NOT NULL DEFAULT '',
    precheck        TEXT,                   -- JSON from GET /class/projects at paste time
    class_project   TEXT,
    project_title   TEXT,
    status          TEXT NOT NULL,          -- draft|submitting|queued|running|done|failed|refused|submit_unknown|approved|cancelled|void
    queue_position  INTEGER,
    job_id          TEXT UNIQUE,
    view_url        TEXT,
    project_url     TEXT,
    error_code      TEXT,
    error_text      TEXT,
    created_at      TEXT NOT NULL,
    submitted_at    TEXT,
    finished_at     TEXT,
    approved_at     TEXT,
    last_job_poll   REAL,
    last_approval_check REAL
);
CREATE INDEX IF NOT EXISTS ix_sub_email ON submissions(sso_email);
CREATE INDEX IF NOT EXISTS ix_sub_status ON submissions(status);
CREATE TABLE IF NOT EXISTS settings (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
-- Encrypted values (the SynovAI class key pasted in the panel). Kept apart from settings so the
-- ciphertext is never handed to page templates.
CREATE TABLE IF NOT EXISTS secrets (
    name    TEXT PRIMARY KEY,
    value   TEXT NOT NULL,
    set_at  TEXT NOT NULL,
    set_by  TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS audit_log (
    id      INTEGER PRIMARY KEY AUTOINCREMENT,
    at      TEXT NOT NULL,
    actor   TEXT NOT NULL,
    action  TEXT NOT NULL,
    sub_id  INTEGER,
    detail  TEXT NOT NULL DEFAULT ''
);
-- Per-student access codes (SSO_MODE=codes). Only salted PBKDF2-SHA256 hashes are stored, never plaintext.
CREATE TABLE IF NOT EXISTS access_codes (
    email        TEXT PRIMARY KEY,
    code_hash    TEXT NOT NULL,
    created_at   TEXT NOT NULL,
    created_by   TEXT NOT NULL,
    last_used_at TEXT
);
-- Per-student group assignments managed by instructors in the control panel.
CREATE TABLE IF NOT EXISTS student_groups (
    email        TEXT PRIMARY KEY,
    group_name   TEXT NOT NULL,
    updated_at   TEXT NOT NULL,
    updated_by   TEXT NOT NULL
);
-- Cached SynovAI enrollment checks per student & run mode (mock|live), updated via Check All.
CREATE TABLE IF NOT EXISTS student_enrollment (
    email        TEXT NOT NULL,
    run_mode     TEXT NOT NULL,
    status       TEXT NOT NULL,          -- enrolled | not_enrolled | error
    message      TEXT NOT NULL DEFAULT '',
    checked_at   TEXT NOT NULL,
    PRIMARY KEY (email, run_mode)
);
-- Per-admin personal password overrides (salted PBKDF2-SHA256 hashes, never plaintext).
CREATE TABLE IF NOT EXISTS admin_passwords (
    email        TEXT PRIMARY KEY,
    pw_hash      TEXT NOT NULL,
    updated_at   TEXT NOT NULL
);
-- Outbound SynovAI API traffic log (never stores API keys or full response bodies).
CREATE TABLE IF NOT EXISTS synovai_requests (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    at          TEXT NOT NULL,
    ts          REAL NOT NULL,
    run_mode    TEXT NOT NULL,
    source      TEXT NOT NULL,
    method      TEXT NOT NULL,
    path        TEXT NOT NULL,
    actor       TEXT NOT NULL DEFAULT '',
    status_code INTEGER NOT NULL DEFAULT 0,
    ok          INTEGER NOT NULL DEFAULT 0,
    duration_ms INTEGER NOT NULL DEFAULT 0,
    detail      TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS ix_synreq_ts ON synovai_requests(ts);
-- Post-lab bench outcomes logged by students/instructors and optionally synced to SynovAI POST /outcomes.
CREATE TABLE IF NOT EXISTS lab_outcomes (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    sub_id         INTEGER NOT NULL,
    sso_email      TEXT NOT NULL,
    route_index    INTEGER NOT NULL DEFAULT 0,
    status         TEXT NOT NULL,
    yield_pct      REAL,
    failure_mode   TEXT NOT NULL DEFAULT 'NONE',
    failed_at_step INTEGER,
    conditions     TEXT NOT NULL DEFAULT '{}',
    notes          TEXT NOT NULL DEFAULT '',
    synced_at      TEXT,
    sync_error     TEXT NOT NULL DEFAULT '',
    created_at     TEXT NOT NULL,
    updated_at     TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_outcomes_sub ON lab_outcomes(sub_id);
-- Incoming SynovAI webhook deliveries (verified & rejected).
CREATE TABLE IF NOT EXISTS webhook_deliveries (
    id       INTEGER PRIMARY KEY AUTOINCREMENT,
    at       TEXT NOT NULL,
    event    TEXT NOT NULL,
    job_id   TEXT NOT NULL DEFAULT '',
    verified INTEGER NOT NULL DEFAULT 0,
    handled  TEXT NOT NULL DEFAULT '',
    detail   TEXT NOT NULL DEFAULT ''
);
"""

# Columns added after the first release. Added on start-up if an older database lacks them.
MIGRATIONS = {
    "bridge_group": "TEXT",       # the submitting group set in the control panel when the block was pasted
    "admin_note": "TEXT",         # free-text note from the instructor
    "flagged": "INTEGER NOT NULL DEFAULT 0",
    "job_result": "TEXT",         # JSON 'result' from GET /jobs when the run succeeded
    "run_mode": "TEXT",           # mock | live: the bridge's mode when the block was pasted (NULL = mock)
    "run_tool": "TEXT",           # super_sample | predict_route: SynovAI tool when pasted (NULL = predict_route)
    "lengths": "TEXT",            # comma-separated route lengths swept by super_sample
    "execute_meta": "TEXT",       # JSON metadata from POST /execute (desalted, grid_size, sweeping, schema_version)
    "pipeline_stage": "TEXT",     # JSON pipeline stage / pending approval decision from SynovAI PATCH /jobs/{id}
}

DEFAULT_SETTINGS = {
    "current_group": "Group 1",
    "boodlebox_url": "",          # Optional link to the course BoodleBox mentor bot shown on student landing page
    "submissions_open": "1",
    "closed_message": "Submissions are paused right now. Please check back later.",
    "group_mismatch": "warn",     # warn | block: SynovAI's group differs from current_group
    "extra_admins": "",           # comma-separated emails added from the panel
    "synovai_mode": "",           # mock | live, set in the panel; "" = use SYNOVAI_MODE
    "mode_changed_at": "",
    "pilot_emails": "",           # publish mode + test sign-in: who may sign in (besides admins)
    "run_tool": "super_sample",   # super_sample | predict_route: SynovAI /execute tool
    "super_sample_lengths": "",   # comma-separated lengths for super_sample; "" = all class-allowed lengths
    "synovai_paused": "0",        # "1" = emergency kill switch: blocks ALL outbound live SynovAI calls
    "poller_paused": "0",         # "1" = pause background job/approval polling only
    "synovai_daily_limit": "0",   # max live SynovAI calls per 24h ("0" = unlimited)
    "feat_embed_admin": "0",      # "1" = show embedded route tree on instructor detail page
    "feat_embed_student": "0",    # "1" = show embedded route tree on student status page
    "feat_lab_prep_admin": "1",   # "1" = show lab prep & PubChem GHS on instructor detail page
    "feat_lab_prep_student": "1", # "1" = show lab prep & PubChem GHS on student status page
    "feat_scored_admin": "1",     # "1" = show scoring lens on instructor detail page
    "feat_scored_student": "1",   # "1" = show scoring lens on student status page
    "feat_outcomes_admin": "1",   # "1" = show bench outcome logger on instructor detail page
    "feat_outcomes_student": "1", # "1" = show bench outcome logger on student status page
    "webhook_mode": "0",          # "1" = webhook-first mode (background job polling backs off to 5m reconciliation)
    "webhook_endpoint_id": "",    # registered SynovAI webhook id (if created via panel)
    "webhook_url": "",            # registered callback URL
}

# Filter shortcuts in the control panel.
STATUS_GROUPS = {
    "active": ("submitting", "queued", "running"),
    "attention": ("submit_unknown", "failed"),
    "finished": ("done", "approved"),
}

ACTIVE_JOB = ("queued", "running")


def now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class Store:
    def __init__(self, path: str):
        self._conn = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self._conn.row_factory = sqlite3.Row
        self._lock = threading.Lock()
        with self._lock:
            if path != ":memory:":
                self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.executescript(SCHEMA)
            have = {r[1] for r in self._conn.execute("PRAGMA table_info(submissions)")}
            for col, decl in MIGRATIONS.items():
                if col not in have:
                    self._conn.execute(f"ALTER TABLE submissions ADD COLUMN {col} {decl}")
            # Migrate single-toggle Tier 2 settings (if present) into split admin/student settings once.
            existing = {r[0]: r[1] for r in self._conn.execute("SELECT key, value FROM settings")}
            for base in ("feat_embed", "feat_lab_prep", "feat_scored"):
                if base in existing:
                    for suffix in ("_admin", "_student"):
                        if f"{base}{suffix}" not in existing:
                            self._conn.execute(
                                "INSERT OR IGNORE INTO settings(key, value) VALUES (?, ?)",
                                (f"{base}{suffix}", existing[base]),
                            )
            # Normalize any legacy bare-number or inconsistent-case group names (e.g. "3" -> "Group 3").
            cur_g = existing.get("current_group", "")
            norm_cur = normalize_group(cur_g)
            if norm_cur and norm_cur != cur_g:
                self._conn.execute("UPDATE settings SET value=? WHERE key='current_group'", (norm_cur,))
            for r in self._conn.execute("SELECT email, group_name FROM student_groups").fetchall():
                ng = normalize_group(r[1])
                if ng and ng != r[1]:
                    self._conn.execute("UPDATE student_groups SET group_name=? WHERE email=?", (ng, r[0]))

    def _exec(self, sql: str, args: tuple = ()) -> sqlite3.Cursor:
        with self._lock:
            return self._conn.execute(sql, args)

    def create_draft(self, **fields: Any) -> int:
        fields.setdefault("status", "draft")
        fields.setdefault("created_at", now_iso())
        cols = ", ".join(fields)
        qs = ", ".join("?" for _ in fields)
        return self._exec(f"INSERT INTO submissions ({cols}) VALUES ({qs})", tuple(fields.values())).lastrowid

    def get(self, sub_id: int) -> Optional[dict]:
        row = self._exec("SELECT * FROM submissions WHERE id=?", (sub_id,)).fetchone()
        return dict(row) if row else None

    def update(self, sub_id: int, **fields: Any) -> None:
        if not fields:
            return
        sets = ", ".join(f"{k}=?" for k in fields)
        self._exec(f"UPDATE submissions SET {sets} WHERE id=?", (*fields.values(), sub_id))

    def claim_for_submit(self, sub_id: int) -> bool:
        """Atomically move draft -> submitting so a double click can't send two runs."""
        return self._exec("UPDATE submissions SET status='submitting' WHERE id=? AND status='draft'",
                          (sub_id,)).rowcount == 1

    def for_email(self, email: str) -> list[dict]:
        rows = self._exec("SELECT * FROM submissions WHERE sso_email=? AND status!='cancelled' "
                          "ORDER BY id DESC", (email,)).fetchall()
        return [dict(r) for r in rows]

    def all(self, limit: int = 500) -> list[dict]:
        rows = self._exec("SELECT * FROM submissions WHERE status NOT IN ('draft','cancelled') "
                          "ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
        return [dict(r) for r in rows]

    def due_job_polls(self, before: float) -> list[dict]:
        rows = self._exec(
            "SELECT * FROM submissions WHERE status IN ('queued','running') AND job_id IS NOT NULL "
            "AND (last_job_poll IS NULL OR last_job_poll < ?) ORDER BY COALESCE(last_job_poll, 0)",
            (before,)).fetchall()
        return [dict(r) for r in rows]

    def due_approval_checks(self, before: float) -> list[dict]:
        """One row per student whose finished run is awaiting approval."""
        rows = self._exec(
            "SELECT * FROM submissions WHERE status='done' "
            "AND (last_approval_check IS NULL OR last_approval_check < ?) "
            "GROUP BY sso_email, COALESCE(run_mode, 'mock') ORDER BY COALESCE(last_approval_check, 0)", (before,)).fetchall()
        return [dict(r) for r in rows]

    def mark_approval_checked(self, email: str, ts: float, run_mode: str = "mock") -> None:
        self._exec("UPDATE submissions SET last_approval_check=? WHERE sso_email=? AND status='done' "
                   "AND COALESCE(run_mode, 'mock')=?", (ts, email, run_mode))

    def approve_project(self, email: str, class_project: str, run_mode: str = "mock") -> int:
        return self._exec(
            "UPDATE submissions SET status='approved', approved_at=? "
            "WHERE sso_email=? AND class_project=? AND status='done' AND COALESCE(run_mode, 'mock')=?",
            (now_iso(), email, class_project, run_mode)).rowcount

    # ------------------------------------------------------------ settings
    def get_settings(self) -> dict[str, str]:
        vals = dict(DEFAULT_SETTINGS)
        vals.update({r["key"]: r["value"] for r in self._exec("SELECT key, value FROM settings").fetchall()})
        return vals

    def setting(self, key: str) -> str:
        row = self._exec("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
        return row["value"] if row else DEFAULT_SETTINGS[key]

    def set_setting(self, key: str, value: str) -> None:
        if key not in DEFAULT_SETTINGS:
            raise KeyError(key)
        self._exec("INSERT INTO settings (key, value) VALUES (?, ?) "
                   "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, value))

    # ------------------------------------------------------------ secrets (already encrypted)
    def get_secret(self, name: str) -> Optional[dict]:
        row = self._exec("SELECT * FROM secrets WHERE name=?", (name,)).fetchone()
        return dict(row) if row else None

    def set_secret(self, name: str, value: str, actor: str) -> None:
        self._exec("INSERT INTO secrets (name, value, set_at, set_by) VALUES (?, ?, ?, ?) "
                   "ON CONFLICT(name) DO UPDATE SET value=excluded.value, set_at=excluded.set_at, "
                   "set_by=excluded.set_by", (name, value, now_iso(), actor))

    def delete_secret(self, name: str) -> None:
        self._exec("DELETE FROM secrets WHERE name=?", (name,))

    # ------------------------------------------------------------ per-student access codes (hashed)
    def get_access_code(self, email: str) -> Optional[dict]:
        row = self._exec("SELECT * FROM access_codes WHERE email=?", (email.strip().lower(),)).fetchone()
        return dict(row) if row else None

    def list_access_codes(self) -> list[dict]:
        rows = self._exec("SELECT email, created_at, created_by, last_used_at FROM access_codes ORDER BY email").fetchall()
        return [dict(r) for r in rows]

    def set_access_code(self, email: str, code_hash: str, actor: str) -> None:
        self._exec("INSERT INTO access_codes (email, code_hash, created_at, created_by, last_used_at) "
                   "VALUES (?, ?, ?, ?, NULL) "
                   "ON CONFLICT(email) DO UPDATE SET code_hash=excluded.code_hash, "
                   "created_at=excluded.created_at, created_by=excluded.created_by, last_used_at=NULL",
                   (email.strip().lower(), code_hash, now_iso(), actor))

    def mark_access_code_used(self, email: str) -> None:
        self._exec("UPDATE access_codes SET last_used_at=? WHERE email=?", (now_iso(), email.strip().lower()))

    def delete_access_code(self, email: str) -> int:
        return self._exec("DELETE FROM access_codes WHERE email=?", (email.strip().lower(),)).rowcount

    # ------------------------------------------------------------ per-student groups
    def get_student_group(self, email: str) -> str:
        row = self._exec("SELECT group_name FROM student_groups WHERE email=?", (email.strip().lower(),)).fetchone()
        return row["group_name"] if row else ""

    def set_student_group(self, email: str, group_name: str, actor: str) -> None:
        em = email.strip().lower()
        grp = normalize_group(group_name)
        if not grp:
            self._exec("DELETE FROM student_groups WHERE email=?", (em,))
            return
        self._exec(
            "INSERT INTO student_groups (email, group_name, updated_at, updated_by) VALUES (?, ?, ?, ?) "
            "ON CONFLICT(email) DO UPDATE SET group_name=excluded.group_name, "
            "updated_at=excluded.updated_at, updated_by=excluded.updated_by",
            (em, grp, now_iso(), actor),
        )

    # ------------------------------------------------------------ cached SynovAI enrollment checks
    def set_student_enrollment(self, email: str, run_mode: str, status: str, message: str) -> None:
        self._exec(
            "INSERT INTO student_enrollment (email, run_mode, status, message, checked_at) VALUES (?, ?, ?, ?, ?) "
            "ON CONFLICT(email, run_mode) DO UPDATE SET status=excluded.status, "
            "message=excluded.message, checked_at=excluded.checked_at",
            (email.strip().lower(), run_mode, status, (message or "")[:500], now_iso()),
        )

    def all_student_enrollments(self, run_mode: str) -> dict[str, dict]:
        rows = self._exec(
            "SELECT email, status, message, checked_at FROM student_enrollment WHERE run_mode=?",
            (run_mode,),
        ).fetchall()
        return {r["email"]: dict(r) for r in rows}

    # ------------------------------------------------------------ per-admin personal passwords
    def get_admin_password(self, email: str) -> Optional[dict]:
        row = self._exec(
            "SELECT email, pw_hash, updated_at FROM admin_passwords WHERE email=?",
            (email.strip().lower(),),
        ).fetchone()
        return dict(row) if row else None

    def set_admin_password(self, email: str, pw_hash: str) -> None:
        self._exec(
            "INSERT INTO admin_passwords (email, pw_hash, updated_at) VALUES (?, ?, ?) "
            "ON CONFLICT(email) DO UPDATE SET pw_hash=excluded.pw_hash, updated_at=excluded.updated_at",
            (email.strip().lower(), pw_hash, now_iso()),
        )

    def delete_admin_password(self, email: str) -> bool:
        return self._exec(
            "DELETE FROM admin_passwords WHERE email=?",
            (email.strip().lower(),),
        ).rowcount > 0

    # ------------------------------------------------------------ SynovAI traffic monitor
    def log_synovai_request(self, *, run_mode: str, source: str, method: str, path: str,
                            actor: str = "", status_code: int = 0, ok: bool = True,
                            duration_ms: int = 0, detail: str = "", ts: Optional[float] = None) -> None:
        now = ts if ts is not None else datetime.now(timezone.utc).timestamp()
        self._exec(
            "INSERT INTO synovai_requests (at, ts, run_mode, source, method, path, actor, status_code, ok, duration_ms, detail) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (now_iso(), now, run_mode, source[:40], method[:10], path[:120], (actor or "")[:120],
             int(status_code), 1 if ok else 0, int(duration_ms), (detail or "")[:200]),
        )
        # Keep table bounded to the latest 10,000 rows so disk stays compact over a semester.
        self._exec("DELETE FROM synovai_requests WHERE id <= (SELECT MAX(id) - 10000 FROM synovai_requests)")

    def count_live_calls_since(self, since_ts: float) -> int:
        return self._exec(
            "SELECT COUNT(*) FROM synovai_requests WHERE run_mode='live' AND ts >= ? AND detail != 'blocked_paused' AND detail != 'blocked_daily_limit'",
            (since_ts,),
        ).fetchone()[0]

    def recent_synovai_requests(self, limit: int = 150, live_only: bool = False) -> list[dict]:
        if live_only:
            rows = self._exec(
                "SELECT * FROM synovai_requests WHERE run_mode='live' ORDER BY id DESC LIMIT ?", (limit,)
            ).fetchall()
        else:
            rows = self._exec("SELECT * FROM synovai_requests ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
        return [dict(r) for r in rows]

    def synovai_traffic_stats(self, live_only: bool = True, now_ts: Optional[float] = None) -> dict:
        now = now_ts if now_ts is not None else datetime.now(timezone.utc).timestamp()
        mode_sql = " AND run_mode='live'" if live_only else ""
        counted = " AND detail NOT IN ('blocked_paused','blocked_daily_limit')"
        def _count(since: float, extra: str = "") -> int:
            return self._exec(f"SELECT COUNT(*) FROM synovai_requests WHERE ts >= ?{mode_sql}{extra}", (since,)).fetchone()[0]
        by_src_rows = self._exec(
            f"SELECT source, COUNT(*) AS n FROM synovai_requests WHERE ts >= ?{mode_sql}{counted} GROUP BY source ORDER BY n DESC",
            (now - 86400,),
        ).fetchall()
        return {
            "last_1m": _count(now - 60, counted),
            "last_1h": _count(now - 3600, counted),
            "last_24h": _count(now - 86400, counted),
            "executes_24h": _count(now - 86400, counted + " AND method='POST' AND path='/execute'"),
            "errors_24h": _count(now - 86400, " AND ok=0"),
            "total": self._exec(f"SELECT COUNT(*) FROM synovai_requests WHERE 1=1{mode_sql}{counted}").fetchone()[0],
            "by_source_24h": {r["source"]: r["n"] for r in by_src_rows},
        }

    def count_active(self, run_mode: str) -> int:
        return self._exec("SELECT COUNT(*) FROM submissions WHERE status IN ('submitting','queued','running') "
                          "AND COALESCE(run_mode, 'mock')=?", (run_mode,)).fetchone()[0]

    def count_test_submissions(self) -> int:
        return self._exec("SELECT COUNT(*) FROM submissions WHERE COALESCE(run_mode, 'mock')='mock'").fetchone()[0]

    def count_all_submissions(self) -> int:
        return self._exec("SELECT COUNT(*) FROM submissions").fetchone()[0]

    def purge_test_submissions(self) -> int:
        return self._exec("DELETE FROM submissions WHERE COALESCE(run_mode, 'mock')='mock'").rowcount

    def purge_all_submissions(self) -> int:
        return self._exec("DELETE FROM submissions").rowcount

    def backup_bytes(self) -> bytes:
        """Consistent point-in-time SQLite backup using SQLite's online backup API."""
        fd, tmp_path = tempfile.mkstemp(suffix=".db")
        os.close(fd)
        try:
            dst = sqlite3.connect(tmp_path)
            try:
                with self._lock:
                    self._conn.backup(dst)
            finally:
                dst.close()
            with open(tmp_path, "rb") as f:
                return f.read()
        finally:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass

    # ------------------------------------------------------------ audit log
    def audit(self, actor: str, action: str, detail: str = "", sub_id: Optional[int] = None) -> None:
        self._exec("INSERT INTO audit_log (at, actor, action, sub_id, detail) VALUES (?, ?, ?, ?, ?)",
                   (now_iso(), actor, action, sub_id, detail))

    def audit_entries(self, limit: int = 200, sub_id: Optional[int] = None) -> list[dict]:
        if sub_id is None:
            rows = self._exec("SELECT * FROM audit_log ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
        else:
            rows = self._exec("SELECT * FROM audit_log WHERE sub_id=? ORDER BY id DESC LIMIT ?",
                              (sub_id, limit)).fetchall()
        return [dict(r) for r in rows]

    # ------------------------------------------------------------ control panel queries
    def search(self, *, status: str = "", group: str = "", q: str = "", email: str = "",
               include_hidden: bool = False, flagged: bool = False, hide_test: bool = False,
               limit: int = 1000) -> list[dict]:
        where, args = [], []
        if status in STATUS_GROUPS:
            where.append(f"status IN ({','.join('?' * len(STATUS_GROUPS[status]))})")
            args += STATUS_GROUPS[status]
        elif status:
            where.append("status=?")
            args.append(status)
        elif not include_hidden:
            where.append("status NOT IN ('draft','cancelled')")
        if group:
            where.append("COALESCE(NULLIF(synovai_group,''), NULLIF(bridge_group,''), block_group)=?")
            args.append(group)
        if email:
            where.append("sso_email=?")
            args.append(email)
        if flagged:
            where.append("flagged=1")
        if hide_test:
            where.append("COALESCE(run_mode, 'mock')='live'")
        if q:
            like = f"%{q.lower()}%"
            where.append("(LOWER(sso_email) LIKE ? OR LOWER(molecule_name) LIKE ? OR LOWER(smiles) LIKE ? "
                         "OR LOWER(COALESCE(canonical_smiles,'')) LIKE ? OR LOWER(COALESCE(inchikey,'')) LIKE ? "
                         "OR LOWER(COALESCE(job_id,'')) LIKE ? OR CAST(id AS TEXT)=?)")
            args += [like] * 6 + [q.strip().lstrip("#")]
        sql = "SELECT * FROM submissions"
        if where:
            sql += " WHERE " + " AND ".join(where)
        sql += " ORDER BY id DESC LIMIT ?"
        return [dict(r) for r in self._exec(sql, (*args, limit)).fetchall()]

    def status_counts(self) -> dict[str, int]:
        rows = self._exec("SELECT status, COUNT(*) AS n FROM submissions GROUP BY status").fetchall()
        return {r["status"]: r["n"] for r in rows}

    def groups(self) -> list[str]:
        rows = self._exec(
            "SELECT DISTINCT g FROM ("
            "  SELECT COALESCE(NULLIF(synovai_group,''), NULLIF(bridge_group,''), block_group) AS g "
            "  FROM submissions WHERE status NOT IN ('draft','cancelled') "
            "  UNION "
            "  SELECT group_name AS g FROM student_groups"
            ") WHERE g IS NOT NULL AND g != '' ORDER BY g").fetchall()
        return [r["g"] for r in rows if r["g"]]

    def group_options(self) -> list[str]:
        """Standardized dropdown list (Group 1..12) plus any custom group already present."""
        opts = list(STANDARD_GROUPS)
        seen = set(opts)
        extra = [self.setting("current_group")] + self.groups()
        for g in extra:
            ng = normalize_group(g)
            if ng and ng not in seen:
                seen.add(ng)
                opts.append(ng)
        return opts

    def student_summary(self, *, hide_test: bool = False) -> list[dict]:
        extra = " AND COALESCE(run_mode, 'mock')='live'" if hide_test else ""
        extra_join = " AND COALESCE(s.run_mode, 'mock')='live'" if hide_test else ""
        rows = self._exec(f"""
            WITH emails AS (
                SELECT sso_email AS email FROM submissions WHERE status!='cancelled'{extra}
                UNION
                SELECT email FROM access_codes
                UNION
                SELECT email FROM student_groups
            )
            SELECT e.email AS sso_email,
                   COALESCE(NULLIF(sg.group_name,''), MAX(NULLIF(s.synovai_group,'')), MAX(NULLIF(s.bridge_group,''))) AS grp,
                   COALESCE(sg.group_name, '') AS assigned_group,
                   COALESCE(SUM(CASE WHEN s.job_id IS NOT NULL THEN 1 ELSE 0 END), 0) AS runs_sent,
                   COALESCE(SUM(CASE WHEN s.status IN ('queued','running','submitting') THEN 1 ELSE 0 END), 0) AS active,
                   COALESCE(SUM(CASE WHEN s.status='done' THEN 1 ELSE 0 END), 0) AS done,
                   COALESCE(SUM(CASE WHEN s.status='approved' THEN 1 ELSE 0 END), 0) AS approved,
                   COALESCE(SUM(CASE WHEN s.status IN ('failed','refused','submit_unknown') THEN 1 ELSE 0 END), 0) AS problems,
                   COALESCE(SUM(CASE WHEN s.status='draft' THEN 1 ELSE 0 END), 0) AS drafts,
                   COALESCE(MAX(s.created_at), ac.last_used_at, ac.created_at, sg.updated_at) AS last_activity,
                   CASE WHEN ac.email IS NOT NULL THEN 1 ELSE 0 END AS has_code,
                   ac.created_at AS code_created_at,
                   ac.last_used_at AS code_last_used_at
            FROM emails e
            LEFT JOIN submissions s ON s.sso_email = e.email AND s.status!='cancelled'{extra_join}
            LEFT JOIN access_codes ac ON ac.email = e.email
            LEFT JOIN student_groups sg ON sg.email = e.email
            GROUP BY e.email
            ORDER BY e.email""").fetchall()
        return [dict(r) for r in rows]

    def linked_job_ids(self) -> set[str]:
        rows = self._exec("SELECT job_id FROM submissions WHERE job_id IS NOT NULL AND job_id != ''").fetchall()
        return {r["job_id"] for r in rows}

    def get_by_job_id(self, job_id: str) -> Optional[dict]:
        row = self._exec("SELECT * FROM submissions WHERE job_id=?", (job_id,)).fetchone()
        return dict(row) if row else None

    # ------------------------------------------------------------ post-lab bench outcomes
    def create_outcome(self, *, sub_id: int, sso_email: str, route_index: int, status: str,
                       yield_pct: Optional[float] = None, failure_mode: str = "NONE",
                       failed_at_step: Optional[int] = None, conditions: str = "{}",
                       notes: str = "") -> int:
        ts = now_iso()
        cur = self._exec(
            "INSERT INTO lab_outcomes (sub_id, sso_email, route_index, status, yield_pct, failure_mode, "
            "failed_at_step, conditions, notes, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (sub_id, sso_email.strip().lower(), int(route_index), status, yield_pct,
             failure_mode or "NONE", failed_at_step, conditions or "{}", notes or "", ts, ts),
        )
        return int(cur.lastrowid)

    def get_outcome(self, outcome_id: int) -> Optional[dict]:
        row = self._exec(
            "SELECT o.*, s.molecule_name, s.job_id, s.run_mode, s.smiles, s.canonical_smiles, "
            "s.synovai_group, s.bridge_group, s.block_group "
            "FROM lab_outcomes o JOIN submissions s ON s.id = o.sub_id WHERE o.id=?",
            (outcome_id,),
        ).fetchone()
        return dict(row) if row else None

    def list_outcomes(self, *, sub_id: Optional[int] = None, status: str = "",
                      synced: str = "", q: str = "", limit: int = 300) -> list[dict]:
        where, args = [], []
        if sub_id is not None:
            where.append("o.sub_id=?")
            args.append(int(sub_id))
        if status:
            where.append("o.status=?")
            args.append(status)
        if synced == "1":
            where.append("o.synced_at IS NOT NULL")
        elif synced == "0":
            where.append("o.synced_at IS NULL")
        if q:
            like = f"%{q.lower()}%"
            where.append("(LOWER(o.sso_email) LIKE ? OR LOWER(s.molecule_name) LIKE ? OR LOWER(o.notes) LIKE ? OR CAST(o.sub_id AS TEXT)=?)")
            args += [like, like, like, q.strip().lstrip("#")]
        sql = (
            "SELECT o.*, s.molecule_name, s.job_id, s.run_mode, s.synovai_group, s.bridge_group, s.block_group "
            "FROM lab_outcomes o JOIN submissions s ON s.id = o.sub_id"
        )
        if where:
            sql += " WHERE " + " AND ".join(where)
        sql += " ORDER BY o.id DESC LIMIT ?"
        return [dict(r) for r in self._exec(sql, (*args, limit)).fetchall()]

    def mark_outcome_synced(self, outcome_id: int, *, error: str = "") -> None:
        if error:
            self._exec("UPDATE lab_outcomes SET sync_error=?, updated_at=? WHERE id=?",
                       (error[:300], now_iso(), outcome_id))
        else:
            ts = now_iso()
            self._exec("UPDATE lab_outcomes SET synced_at=?, sync_error='', updated_at=? WHERE id=?",
                       (ts, ts, outcome_id))

    def outcome_stats(self) -> dict[str, int]:
        rows = self._exec(
            "SELECT status, COUNT(*) AS n, SUM(CASE WHEN synced_at IS NOT NULL THEN 1 ELSE 0 END) AS s "
            "FROM lab_outcomes GROUP BY status"
        ).fetchall()
        counts = {r["status"]: r["n"] for r in rows}
        synced = sum((r["s"] or 0) for r in rows)
        total = sum(counts.values())
        return {
            "total": total,
            "success": counts.get("RAN_SUCCESS", 0),
            "partial": counts.get("RAN_PARTIAL", 0),
            "failed": counts.get("FAILED", 0),
            "not_attempted": counts.get("NOT_ATTEMPTED", 0),
            "synced": synced,
            "unsynced": max(0, total - synced),
        }

    # ------------------------------------------------------------ incoming webhook deliveries
    def log_webhook_delivery(self, *, event: str, job_id: str = "", verified: bool = False,
                             handled: str = "", detail: str = "") -> None:
        self._exec(
            "INSERT INTO webhook_deliveries (at, event, job_id, verified, handled, detail) VALUES (?, ?, ?, ?, ?, ?)",
            (now_iso(), (event or "")[:60], (job_id or "")[:80], 1 if verified else 0,
             (handled or "")[:40], (detail or "")[:300]),
        )
        self._exec("DELETE FROM webhook_deliveries WHERE id <= (SELECT MAX(id) - 500 FROM webhook_deliveries)")

    def recent_webhook_deliveries(self, limit: int = 50) -> list[dict]:
        rows = self._exec("SELECT * FROM webhook_deliveries ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
        return [dict(r) for r in rows]
