"""Settings, read once from the environment (and .env if present)."""
from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from pathlib import Path

from dotenv import load_dotenv

GUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.I)

SERVER_DIR = Path(__file__).resolve().parent.parent


def _list(value: str) -> list[str]:
    return [v.strip().lower() for v in value.split(",") if v.strip()]


@dataclass
class Settings:
    synovai_mode: str = "mock"
    synovai_base_url: str = "https://platform.synovai.net/api/v1"
    synovai_class_key: str = field(default="", repr=False)  # never printed; overrides a key saved in the panel
    synovai_read_key: str = field(default="", repr=False)   # optional read-only instructor API key; never printed
    key_encryption_key: str = field(default="", repr=False)  # encrypts the panel-saved key; default SESSION_SECRET
    synovai_calls_per_min: int = 40

    sso_mode: str = "dev"
    dev_login_allowed_emails: list[str] = field(default_factory=list)
    instructor_emails: list[str] = field(default_factory=list)
    student_email_domain: str = "huntington.edu"
    session_secret: str = field(default="change-me", repr=False)
    test_login_password: str = field(default="", repr=False)  # shared password for the test sign-in
    admin_login_password: str = field(default="", repr=False)  # instructor password when SSO_MODE=codes
    entra_tenant_id: str = ""
    entra_client_id: str = ""
    entra_client_secret: str = field(default="", repr=False)  # never printed
    entra_redirect_uri: str = ""  # e.g. https://<host>/auth/callback; empty = work it out per request
    entra_email_claims: list[str] = field(default_factory=lambda: ["preferred_username", "email", "upn"])
    public: bool = False  # running on a public host (Railway sets RAILWAY_ENVIRONMENT)

    name_check: str = "warn"  # warn | block | off

    db_path: str = "bridge.db"
    volume_mount_path: str = ""  # Railway sets RAILWAY_VOLUME_MOUNT_PATH when a volume is attached
    poll_job_seconds: int = 30
    approval_check_seconds: int = 300

    mock_job_seconds: int = 60
    mock_allowed_lengths: list[int] = field(default_factory=lambda: [2, 4, 7])
    mock_runs_per_student: int = 2
    mock_super_sample_per_student: int = 1

    def validate(self) -> None:
        if self.synovai_mode not in ("mock", "live"):
            raise RuntimeError("SYNOVAI_MODE must be 'mock' or 'live'")
        if self.sso_mode not in ("dev", "codes", "oidc"):
            raise RuntimeError("SSO_MODE must be 'dev', 'codes' or 'oidc'")
        if self.name_check not in ("warn", "block", "off"):
            raise RuntimeError("NAME_CHECK must be warn, block or off")
        # SYNOVAI_MODE is only the starting mode; the control panel switches it. Publish (live) mode
        # without a key (from the environment or the panel) runs as test mode until a key is saved.
        if self.synovai_mode == "live" and self.session_secret in ("", "change-me"):
            raise RuntimeError("Set SESSION_SECRET to a random value before using live mode")
        if self.key_encryption_key and len(self.key_encryption_key) < 16:
            raise RuntimeError("KEY_ENCRYPTION_KEY must be at least 16 characters (use a long random value)")
        if self.public:
            if self.session_secret in ("", "change-me"):
                raise RuntimeError("Public deploy: set SESSION_SECRET to a long random value")
            if self.sso_mode == "dev" and len(self.test_login_password) < 8:
                raise RuntimeError("Public deploy with the test sign-in: set TEST_LOGIN_PASSWORD (8+ characters)")
            if self.sso_mode == "codes" and len(self.admin_login_password or self.test_login_password) < 8:
                raise RuntimeError("Public deploy with SSO_MODE=codes: set ADMIN_LOGIN_PASSWORD (8+ characters)")
        if self.sso_mode == "codes":
            if self.session_secret in ("", "change-me"):
                raise RuntimeError("SSO_MODE=codes: set SESSION_SECRET to a long random value")
            if not (self.admin_login_password or self.test_login_password):
                raise RuntimeError("SSO_MODE=codes needs ADMIN_LOGIN_PASSWORD (for instructor sign-in)")
        if self.sso_mode == "oidc":
            missing = [n for n, v in (("ENTRA_TENANT_ID", self.entra_tenant_id),
                                      ("ENTRA_CLIENT_ID", self.entra_client_id),
                                      ("ENTRA_CLIENT_SECRET", self.entra_client_secret)) if not v]
            if missing:
                raise RuntimeError("SSO_MODE=oidc needs " + ", ".join(missing))
            if not GUID_RE.match(self.entra_tenant_id) or not GUID_RE.match(self.entra_client_id):
                raise RuntimeError("ENTRA_TENANT_ID and ENTRA_CLIENT_ID must be the GUIDs from the app "
                                   "registration (Directory (tenant) ID and Application (client) ID)")
            if self.entra_redirect_uri and not self.entra_redirect_uri.endswith("/auth/callback"):
                raise RuntimeError("ENTRA_REDIRECT_URI must end with /auth/callback")
            if self.session_secret in ("", "change-me"):
                raise RuntimeError("SSO_MODE=oidc: set SESSION_SECRET to a long random value")

    @property
    def db_persistent(self) -> bool:
        """False when the database will be wiped by the next deploy (public host, not on a volume)."""
        if not self.public:
            return True
        mount = self.volume_mount_path.rstrip("/")
        return bool(mount) and os.path.abspath(self.db_path).startswith(mount + "/")

    @property
    def mock(self) -> bool:
        return self.synovai_mode == "mock"


def load_settings(env_file: str | os.PathLike | None = None, **overrides) -> Settings:
    load_dotenv(env_file or SERVER_DIR / ".env", override=False)
    e = os.environ.get
    s = Settings(
        synovai_mode=e("SYNOVAI_MODE", "mock").strip().lower(),
        synovai_base_url=e("SYNOVAI_BASE_URL", "https://platform.synovai.net/api/v1").rstrip("/"),
        synovai_class_key=e("SYNOVAI_CLASS_KEY", "").strip(),
        synovai_read_key=(e("SYNOVAI_INSTRUCTOR_KEY", "").strip() or e("SYNOVAI_READ_KEY", "").strip()),
        key_encryption_key=e("KEY_ENCRYPTION_KEY", "").strip(),
        synovai_calls_per_min=int(e("SYNOVAI_CALLS_PER_MIN", "40")),
        sso_mode=e("SSO_MODE", "dev").strip().lower(),
        dev_login_allowed_emails=_list(e("DEV_LOGIN_ALLOWED_EMAILS", "")),
        instructor_emails=_list(e("INSTRUCTOR_EMAILS", "")),
        student_email_domain=e("STUDENT_EMAIL_DOMAIN", "huntington.edu").strip().lower(),
        session_secret=e("SESSION_SECRET", "change-me"),
        test_login_password=e("TEST_LOGIN_PASSWORD", ""),
        admin_login_password=e("ADMIN_LOGIN_PASSWORD", ""),
        entra_tenant_id=e("ENTRA_TENANT_ID", "").strip(),
        entra_client_id=e("ENTRA_CLIENT_ID", "").strip(),
        entra_client_secret=e("ENTRA_CLIENT_SECRET", "").strip(),
        entra_redirect_uri=e("ENTRA_REDIRECT_URI", "").strip()
        or (f"https://{e('RAILWAY_PUBLIC_DOMAIN')}/auth/callback" if e("RAILWAY_PUBLIC_DOMAIN") else ""),
        entra_email_claims=_list(e("ENTRA_EMAIL_CLAIMS", "preferred_username,email,upn")),
        public=bool(e("RAILWAY_PROJECT_ID") or e("RAILWAY_ENVIRONMENT_NAME") or e("RAILWAY_ENVIRONMENT") or e("PUBLIC_DEPLOY", "").lower() in ("1", "true", "yes")),
        name_check=e("NAME_CHECK", "warn").strip().lower(),
        # With a Railway volume attached and no DB_PATH, keep the database on the volume.
        db_path=e("DB_PATH", "").strip() or (f"{e('RAILWAY_VOLUME_MOUNT_PATH').rstrip('/')}/bridge.db"
                                            if e("RAILWAY_VOLUME_MOUNT_PATH") else str(SERVER_DIR / "bridge.db")),
        volume_mount_path=e("RAILWAY_VOLUME_MOUNT_PATH", "").strip(),
        poll_job_seconds=int(e("POLL_JOB_SECONDS", "30")),
        approval_check_seconds=int(e("APPROVAL_CHECK_SECONDS", "300")),
        mock_job_seconds=int(e("MOCK_JOB_SECONDS", "60")),
        mock_allowed_lengths=[int(x) for x in e("MOCK_ALLOWED_LENGTHS", "2,4,7").split(",") if x.strip()],
        mock_runs_per_student=int(e("MOCK_RUNS_PER_STUDENT", "2")),
        mock_super_sample_per_student=int(e("MOCK_SUPER_SAMPLE_PER_STUDENT", "1")),
    )
    for k, v in overrides.items():
        setattr(s, k, v)
    s.validate()
    return s
