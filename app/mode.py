"""Test mode vs publish mode, and where the SynovAI class key comes from.

Test mode ("mock"): runs are simulated by MockBackend; nothing reaches SynovAI.
Publish mode ("live"): runs go to the real SynovAI with the class key.

The mode is switched in the control panel and kept in the database. Until someone switches it,
SYNOVAI_MODE from the environment is the starting mode.

The class key comes from, in order:
  1. SYNOVAI_CLASS_KEY in the server's environment (Railway Variables, or a root-only env file on
     the campus server). When set it always wins and the panel can't change it.
  2. The key pasted in the control panel, stored encrypted (see secretbox.py).
Publish mode can't be switched on without a key, and falls back to test mode if the key goes away.

Every submission records the mode it was made in. Test runs keep being checked against the simulator
and real runs against SynovAI, whatever the current mode, so switching never mixes them up.
"""
from __future__ import annotations

import logging
import time
from typing import Optional

from .config import Settings
from .secretbox import SecretBox
from .store import Store, now_iso
from .synovai import LiveBackend, MockBackend, RateLimiter, SynovAIClient

log = logging.getLogger(__name__)

MODES = ("mock", "live")
MODE_LABELS = {"mock": "Test mode", "live": "Publish mode"}
KEY_SECRET = "synovai_class_key"
READ_KEY_SECRET = "synovai_read_key"
WEBHOOK_SECRET = "synovai_webhook_secret"


class Bridge:
    def __init__(self, settings: Settings, store: Store, mock_backend: MockBackend, live_backend_factory=None):
        self.settings = settings
        # Tests pass a factory(key) -> backend; normally the real HTTPS client is built.
        self._make_live = live_backend_factory or (lambda key: LiveBackend(settings.synovai_base_url, key))
        self.store = store
        self.mock_backend = mock_backend
        self._clients: dict[str, SynovAIClient] = {
            "mock": SynovAIClient(mock_backend, RateLimiter(settings.synovai_calls_per_min),
                                  mode="mock", on_call=store.log_synovai_request)}
        self._live_key: Optional[str] = None  # the key the live client was built with
        self._read_key: Optional[str] = None  # the optional read-only instructor API key
        # One limiter for SynovAI across key changes: the 60/min limit belongs to the class.
        self._live_limiter = RateLimiter(settings.synovai_calls_per_min)
        self._read_limiter = RateLimiter(settings.synovai_calls_per_min)
        self._retired: list[SynovAIClient] = []
        # Last GET /health snapshot per mode ("mock" | "live"); updated on explicit check.
        self._health_cache: dict[str, dict] = {}
        # Short TTL cache of GET /class/projects snapshots per (mode, email) for student allowance cards.
        self._allowance_cache: dict[tuple[str, str], dict] = {}
        # Short TTL cache for read-only Tier 2 responses (lab-prep, scored) to minimize upstream calls.
        self._tier2_cache: dict[tuple, dict] = {}
        secret = settings.key_encryption_key or (
            settings.session_secret if settings.session_secret not in ("", "change-me") else "")
        self.box = SecretBox(secret) if secret else None
        self.kek_source = ("KEY_ENCRYPTION_KEY" if settings.key_encryption_key
                           else "SESSION_SECRET" if secret else "")

    # ------------------------------------------------------------ key
    def key_info(self) -> dict:
        """What the panel may show about the key. Never the key itself."""
        env_key = self.settings.synovai_class_key
        stored = self.store.get_secret(KEY_SECRET)
        info = {"source": "", "last4": "", "set_at": "", "set_by": "", "unreadable": False,
                "panel_saved": bool(stored), "can_store": self.box is not None, "kek_source": self.kek_source}
        if stored:
            info.update(set_at=stored["set_at"], set_by=stored["set_by"])
        if env_key:
            info.update(source="env", last4=env_key[-4:])
        elif stored:
            plain = self.box.decrypt(stored["value"]) if self.box else None
            if plain is None:
                info["unreadable"] = True
            else:
                info.update(source="panel", last4=plain[-4:])
        return info

    def class_key(self) -> str:
        if self.settings.synovai_class_key:
            return self.settings.synovai_class_key
        stored = self.store.get_secret(KEY_SECRET)
        if stored and self.box:
            return self.box.decrypt(stored["value"]) or ""
        return ""

    def save_key(self, key: str, actor: str) -> None:
        if not self.box:
            raise RuntimeError("Set SESSION_SECRET (or KEY_ENCRYPTION_KEY) on the server before saving a key.")
        self.store.set_secret(KEY_SECRET, self.box.encrypt(key), actor)

    def clear_key(self) -> None:
        self.store.delete_secret(KEY_SECRET)

    # ------------------------------------------------------------ read-only instructor key (Tier 2)
    def read_key_info(self) -> dict:
        """What the panel may show about the optional read-only instructor API key. Never the key itself."""
        env_key = self.settings.synovai_read_key
        stored = self.store.get_secret(READ_KEY_SECRET)
        info = {"source": "", "last4": "", "set_at": "", "set_by": "", "unreadable": False,
                "panel_saved": bool(stored), "can_store": self.box is not None, "kek_source": self.kek_source}
        if stored:
            info.update(set_at=stored["set_at"], set_by=stored["set_by"])
        if env_key:
            info.update(source="env", last4=env_key[-4:])
        elif stored:
            plain = self.box.decrypt(stored["value"]) if self.box else None
            if plain is None:
                info["unreadable"] = True
            else:
                info.update(source="panel", last4=plain[-4:])
        return info

    def read_key(self) -> str:
        if self.settings.synovai_read_key:
            return self.settings.synovai_read_key
        stored = self.store.get_secret(READ_KEY_SECRET)
        if stored and self.box:
            return self.box.decrypt(stored["value"]) or ""
        return ""

    def save_read_key(self, key: str, actor: str) -> None:
        if not self.box:
            raise RuntimeError("Set SESSION_SECRET (or KEY_ENCRYPTION_KEY) on the server before saving a key.")
        self.store.set_secret(READ_KEY_SECRET, self.box.encrypt(key), actor)

    def clear_read_key(self) -> None:
        self.store.delete_secret(READ_KEY_SECRET)

    # ------------------------------------------------------------ webhook signing secret
    def webhook_secret_info(self) -> dict:
        stored = self.store.get_secret(WEBHOOK_SECRET)
        info = {"saved": False, "last4": "", "set_at": "", "set_by": "", "unreadable": False}
        if stored:
            info.update(set_at=stored["set_at"], set_by=stored["set_by"])
            plain = self.box.decrypt(stored["value"]) if self.box else None
            if plain is None:
                info["unreadable"] = True
            else:
                info.update(saved=True, last4=plain[-4:])
        return info

    def webhook_secret(self) -> str:
        stored = self.store.get_secret(WEBHOOK_SECRET)
        if stored and self.box:
            return self.box.decrypt(stored["value"]) or ""
        return ""

    def save_webhook_secret(self, secret: str, actor: str) -> None:
        if not self.box:
            raise RuntimeError("Set SESSION_SECRET (or KEY_ENCRYPTION_KEY) before storing a webhook secret.")
        self.store.set_secret(WEBHOOK_SECRET, self.box.encrypt(secret), actor)

    def clear_webhook_secret(self) -> None:
        self.store.delete_secret(WEBHOOK_SECRET)

    # ------------------------------------------------------------ mode
    @property
    def chosen_mode(self) -> str:
        """The mode set in the panel (or SYNOVAI_MODE until the panel is used)."""
        m = self.store.setting("synovai_mode")
        return m if m in MODES else self.settings.synovai_mode

    @property
    def mode(self) -> str:
        """The mode actually in effect: publish mode needs a key."""
        m = self.chosen_mode
        return "live" if m == "live" and self.class_key() else "mock"

    @property
    def live_blocked(self) -> bool:
        """Publish mode was chosen but there's no usable key, so the bridge is running in test mode."""
        return self.chosen_mode == "live" and self.mode == "mock"

    @property
    def mock(self) -> bool:
        return self.mode == "mock"

    def set_mode(self, mode: str) -> None:
        if mode not in MODES:
            raise ValueError(mode)
        self.store.set_setting("synovai_mode", mode)
        self.store.set_setting("mode_changed_at", now_iso())

    # ------------------------------------------------------------ emergency pause & cap
    def live_pause_reason(self) -> Optional[tuple[str, str]]:
        """Non-None when outbound live SynovAI traffic is blocked (kill switch or 24h cap)."""
        if self.store.setting("synovai_paused") == "1":
            return ("synovai_paused",
                    "All SynovAI traffic is paused by the instructor. Nothing was sent.")
        raw_cap = self.store.setting("synovai_daily_limit")
        if raw_cap.isdigit() and int(raw_cap) > 0:
            cap = int(raw_cap)
            used = self.store.count_live_calls_since(time.time() - 86400)
            if used >= cap:
                return ("synovai_daily_limit",
                        f"Daily live SynovAI request cap ({cap}/24h) has been reached. Ask your instructor.")
        return None

    # ------------------------------------------------------------ clients
    def client_for(self, mode: Optional[str]) -> Optional[SynovAIClient]:
        """Client for runs made in `mode` (None/'' = rows from before modes were recorded = test)."""
        if (mode or "mock") == "mock":
            return self._clients["mock"]
        key = self.class_key()
        if not key:
            return None
        if key != self._live_key or "live" not in self._clients:
            old = self._clients.pop("live", None)
            if old:
                self._retired.append(old)  # closed on shutdown; a request may still be using it
            self._clients["live"] = SynovAIClient(
                self._make_live(key), self._live_limiter,
                mode="live", on_call=self.store.log_synovai_request,
                pause_check=self.live_pause_reason,
            )
            self._live_key = key
        return self._clients["live"]

    def read_client_for(self, mode: Optional[str]) -> Optional[SynovAIClient]:
        """Client for Tier 2 read-only endpoints (embed, lab-prep, scored, library-convergence)."""
        if (mode or "mock") == "mock":
            return self._clients["mock"]
        key = self.read_key()
        if not key:
            return None
        if key != self._read_key or "live_read" not in self._clients:
            old = self._clients.pop("live_read", None)
            if old:
                self._retired.append(old)
            self._clients["live_read"] = SynovAIClient(
                self._make_live(key), self._read_limiter,
                mode="live", on_call=self.store.log_synovai_request,
                pause_check=self.live_pause_reason,
            )
            self._read_key = key
        return self._clients["live_read"]

    def get_tier2_cache(self, key: tuple, *, max_age: float = 600.0) -> Optional[dict]:
        entry = self._tier2_cache.get(key)
        if not entry or (time.time() - entry["ts"] > max_age):
            return None
        return entry["data"]

    def set_tier2_cache(self, key: tuple, data: dict) -> None:
        if len(self._tier2_cache) > 256:
            # Drop oldest half to keep memory bounded
            oldest = sorted(self._tier2_cache.items(), key=lambda kv: kv[1]["ts"])[:128]
            for k, _ in oldest:
                self._tier2_cache.pop(k, None)
        self._tier2_cache[key] = {"ts": time.time(), "data": data}

    @property
    def client(self) -> SynovAIClient:
        return self.client_for(self.mode)

    @property
    def live_limiter(self) -> RateLimiter:
        return self._live_limiter

    # ------------------------------------------------------------ health & allowance cache
    def record_health(self, mode: str, *, ok: bool, status: str = "", database: str = "",
                      models: str = "", error: str = "", latency_ms: int = 0) -> dict:
        snap = {
            "mode": mode,
            "ok": bool(ok),
            "status": status or ("ok" if ok else "error"),
            "database": database or ("ok" if ok else "unknown"),
            "models": models or ("ok" if ok else "unknown"),
            "error": error,
            "latency_ms": int(latency_ms),
            "checked_at": now_iso(),
            "checked_ts": time.time(),
        }
        self._health_cache[mode] = snap
        return snap

    def health_snapshot(self, mode: Optional[str] = None) -> Optional[dict]:
        m = mode or self.mode
        snap = self._health_cache.get(m)
        if not snap:
            return None
        out = dict(snap)
        secs = max(0, int(time.time() - snap["checked_ts"]))
        if secs < 60:
            out["age"] = f"{secs}s ago"
        elif secs < 3600:
            out["age"] = f"{secs // 60}m ago"
        else:
            out["age"] = f"{secs // 3600}h ago"
        return out

    def get_allowance(self, mode: str, email: str, *, max_age: float = 120.0) -> Optional[dict]:
        entry = self._allowance_cache.get((mode, email.lower()))
        if not entry:
            return None
        if time.time() - entry["ts"] > max_age:
            return None
        return entry["data"]

    def set_allowance(self, mode: str, email: str, data: dict) -> None:
        self._allowance_cache[(mode, email.lower())] = {"ts": time.time(), "data": data}

    def clear_allowance(self, mode: str, email: str) -> None:
        self._allowance_cache.pop((mode, email.lower()), None)

    async def aclose(self) -> None:
        for c in [*self._clients.values(), *self._retired]:
            await c.aclose()
