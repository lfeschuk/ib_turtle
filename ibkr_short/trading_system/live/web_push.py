"""Native PWA Web Push (VAPID / RFC 8030 / RFC 8291) for Trading Control phone alerts.

VAPID keys live in the existing chmod-600 secrets file; device subscriptions live in a chmod-600 JSON file in
``cfg.data_path`` so both the running web service and CLI commands (``daily-check``, ``send-note``) share them.
Secrets, private keys, auth tokens, and full subscription endpoints are never logged.
"""
from __future__ import annotations

import base64
import ipaddress
import json
import logging
import os
import re
import threading
import time
import urllib.parse
from pathlib import Path
from typing import Any, Callable

from .config import LiveConfig, save_secrets

log = logging.getLogger(__name__)

try:
    import py_vapid
    import pywebpush
    from cryptography.hazmat.primitives import serialization

    HAS_WEBPUSH = True
except Exception:  # pragma: no cover - optional dependency on dev machines
    py_vapid = None
    pywebpush = None
    serialization = None
    HAS_WEBPUSH = False

MAX_SUBSCRIPTIONS = 20
MAX_ENDPOINT_LEN = 2048
PUSH_TTL_SECONDS = 12 * 3600
PUSH_TIMEOUT_SECONDS = 10
DEFAULT_VAPID_SUBJECT = "mailto:alerts@gapshort.app"

# Strict allowlist of official browser Web Push services (SSRF defense).
_ALLOWED_EXACT_HOSTS = frozenset({
    "fcm.googleapis.com",
    "android.googleapis.com",
    "updates.push.services.mozilla.com",
    "updates-autopush.stage.mozaws.net",
    "web.push.apple.com",
    "api.push.apple.com",
})
_ALLOWED_HOST_SUFFIXES = (
    ".push.apple.com",
    ".notify.windows.com",
    ".push.services.mozilla.com",
    ".push.samsungosp.com",
)
_B64URL_RE = re.compile(r"^[A-Za-z0-9_-]+={0,2}$")
_SUBJECT_RE = re.compile(r"^(mailto:[^\s@]+@[^\s@.]+\.[^\s@.]+|https://[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+(?:/[^\s]*)?)$")


def available() -> bool:
    return HAS_WEBPUSH


def validate_subject(subject: str) -> str:
    s = (subject or "").strip()
    if not s or len(s) > 256 or not _SUBJECT_RE.match(s):
        return DEFAULT_VAPID_SUBJECT
    return s


def validate_endpoint(endpoint: str) -> str:
    """Validate a Web Push subscription endpoint against an allowlist of push service hosts."""
    if not isinstance(endpoint, str) or not (10 <= len(endpoint) <= MAX_ENDPOINT_LEN):
        raise ValueError("invalid push endpoint length")
    if any(ord(ch) <= 0x20 or ord(ch) == 0x7F for ch in endpoint):
        raise ValueError("invalid characters in push endpoint")
    parsed = urllib.parse.urlsplit(endpoint)
    if parsed.scheme != "https":
        raise ValueError("push endpoint must use https")
    if parsed.username is not None or parsed.password is not None:
        raise ValueError("push endpoint must not contain credentials")
    if parsed.port not in (None, 443):
        raise ValueError("unsupported push endpoint port")
    host = (parsed.hostname or "").lower()
    if not host or host.endswith(".") or ".." in host:
        raise ValueError("invalid push endpoint host")
    try:
        ipaddress.ip_address(host)
    except ValueError:
        pass
    else:
        raise ValueError("push endpoint host must not be an IP address")
    allowed = (host in _ALLOWED_EXACT_HOSTS) or any(
        host.endswith(suffix) and len(host) > len(suffix) for suffix in _ALLOWED_HOST_SUFFIXES
    )
    if not allowed:
        raise ValueError("unsupported push service host")
    if not parsed.path or parsed.path == "/":
        raise ValueError("push endpoint path is missing")
    return endpoint


def _b64url_decode(raw: str, name: str) -> bytes:
    if not isinstance(raw, str) or not raw or not _B64URL_RE.match(raw):
        raise ValueError(f"invalid {name} encoding")
    pad = "=" * ((4 - len(raw) % 4) % 4)
    try:
        return base64.urlsafe_b64decode(raw + pad)
    except Exception as exc:
        raise ValueError(f"invalid {name} encoding") from exc


def validate_keys(p256dh: str, auth: str) -> tuple[str, str]:
    """Validate RFC 8291 subscription encryption keys (65-byte uncompressed P-256 key, 16-byte auth secret)."""
    pub_bytes = _b64url_decode(p256dh, "p256dh")
    if len(pub_bytes) != 65 or pub_bytes[0] != 0x04:
        raise ValueError("invalid p256dh key")
    auth_bytes = _b64url_decode(auth, "auth")
    if len(auth_bytes) != 16:
        raise ValueError("invalid auth secret")
    norm_pub = base64.urlsafe_b64encode(pub_bytes).rstrip(b"=").decode("ascii")
    norm_auth = base64.urlsafe_b64encode(auth_bytes).rstrip(b"=").decode("ascii")
    return norm_pub, norm_auth


def sanitize_device_label(user_agent: str) -> str:
    """Derive a non-identifying device category from User-Agent (never stores raw UA)."""
    ua = (user_agent or "").lower()
    if "iphone" in ua:
        return "iPhone"
    if "ipad" in ua:
        return "iPad"
    if "android" in ua:
        return "Android"
    if "mac os" in ua or "macintosh" in ua:
        return "Mac"
    if "windows" in ua:
        return "Windows"
    if "linux" in ua:
        return "Linux"
    return "Browser"


def _vapid_public_key(vapid_obj: Any) -> str:
    raw = vapid_obj.public_key.public_bytes(
        serialization.Encoding.X962,
        serialization.PublicFormat.UncompressedPoint,
    )
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _load_vapid(private_pem: str) -> Any | None:
    if not HAS_WEBPUSH or not private_pem:
        return None
    try:
        return py_vapid.Vapid.from_pem(private_pem.encode("ascii"))
    except Exception:
        log.warning("stored VAPID private key could not be loaded")
        return None


def generate_vapid_keys(subject: str = DEFAULT_VAPID_SUBJECT) -> dict[str, str]:
    """Generate a fresh EC P-256 VAPID keypair using OS cryptographic randomness."""
    if not HAS_WEBPUSH:
        raise RuntimeError("pywebpush is not installed")
    v = py_vapid.Vapid()
    v.generate_keys()
    return {
        "vapid_private_pem": v.private_pem().decode("ascii"),
        "vapid_public_key": _vapid_public_key(v),
        "vapid_subject": validate_subject(subject),
    }


def ensure_vapid_keys(cfg: LiveConfig, secrets: dict) -> bool:
    """Ensure VAPID keys exist in ``secrets`` and are persisted to ``cfg.secrets_file`` (mode 0600).

    Returns True if keys were created or updated.
    """
    if not HAS_WEBPUSH:
        return False
    changed = False
    pem = secrets.get("vapid_private_pem", "")
    v = _load_vapid(pem) if pem else None
    if v is None:
        fresh = generate_vapid_keys(secrets.get("vapid_subject", DEFAULT_VAPID_SUBJECT))
        secrets.update(fresh)
        changed = True
        log.info("generated VAPID keypair for PWA push notifications")
    else:
        pub = _vapid_public_key(v)
        if secrets.get("vapid_public_key") != pub:
            secrets["vapid_public_key"] = pub
            changed = True
        subj = validate_subject(secrets.get("vapid_subject", DEFAULT_VAPID_SUBJECT))
        if secrets.get("vapid_subject") != subj:
            secrets["vapid_subject"] = subj
            changed = True
    if changed:
        # TODO(security): VAPID private key sits in a chmod-600 secrets file alongside the app password hash;
        # use a KMS/hardware-backed secret store if this app is ever multi-tenant.
        save_secrets(cfg, secrets)
    return changed


class PushStore:
    """Thread-safe, chmod-600 JSON store of Web Push subscriptions."""

    def __init__(self, path: Path):
        self.path = Path(path)
        self._lock = threading.Lock()

    def _load_unlocked(self) -> list[dict]:
        if not self.path.exists():
            return []
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except Exception:
            log.warning("could not parse push subscriptions store; treating as empty")
            return []
        if not isinstance(raw, list):
            return []
        valid: list[dict] = []
        for item in raw:
            if not isinstance(item, dict):
                continue
            ep = item.get("endpoint")
            keys = item.get("keys")
            if not isinstance(keys, dict):
                continue
            try:
                ep = validate_endpoint(ep)
                p256dh, auth = validate_keys(keys.get("p256dh", ""), keys.get("auth", ""))
            except ValueError:
                continue
            valid.append({
                "endpoint": ep,
                "keys": {"p256dh": p256dh, "auth": auth},
                "label": str(item.get("label") or "Browser")[:40],
                "created_at": float(item.get("created_at") or 0.0),
                "updated_at": float(item.get("updated_at") or 0.0),
            })
        return valid

    def _save_unlocked(self, subs: list[dict]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        tmp = self.path.with_suffix(f".tmp.{os.getpid()}.{threading.get_ident()}")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(subs, fh)
            os.replace(tmp, self.path)
            os.chmod(self.path, 0o600)
        finally:
            if tmp.exists():
                try:
                    tmp.unlink()
                except OSError:
                    pass

    def add(self, endpoint: str, p256dh: str, auth: str, label: str = "Browser") -> int:
        ep = validate_endpoint(endpoint)
        norm_pub, norm_auth = validate_keys(p256dh, auth)
        safe_label = re.sub(r"[^A-Za-z0-9 _.-]", "", str(label or "Browser"))[:40] or "Browser"
        now = time.time()
        with self._lock:
            subs = self._load_unlocked()
            found = False
            for s in subs:
                if s["endpoint"] == ep:
                    s["keys"] = {"p256dh": norm_pub, "auth": norm_auth}
                    s["label"] = safe_label
                    s["updated_at"] = now
                    found = True
                    break
            if not found:
                subs.append({
                    "endpoint": ep,
                    "keys": {"p256dh": norm_pub, "auth": norm_auth},
                    "label": safe_label,
                    "created_at": now,
                    "updated_at": now,
                })
            if len(subs) > MAX_SUBSCRIPTIONS:
                subs.sort(key=lambda r: r.get("updated_at", 0.0))
                subs = subs[-MAX_SUBSCRIPTIONS:]
            self._save_unlocked(subs)
            return len(subs)

    def remove(self, endpoint: str) -> int:
        ep = validate_endpoint(endpoint)
        with self._lock:
            subs = self._load_unlocked()
            kept = [s for s in subs if s["endpoint"] != ep]
            if len(kept) != len(subs):
                self._save_unlocked(kept)
            return len(kept)

    def remove_many(self, endpoints: set[str]) -> int:
        if not endpoints:
            return 0
        with self._lock:
            subs = self._load_unlocked()
            kept = [s for s in subs if s["endpoint"] not in endpoints]
            removed = len(subs) - len(kept)
            if removed:
                self._save_unlocked(kept)
            return removed

    def list_subscriptions(self) -> list[dict]:
        with self._lock:
            return [
                {
                    "endpoint": s["endpoint"],
                    "keys": dict(s["keys"]),
                    "label": s["label"],
                    "created_at": s["created_at"],
                    "updated_at": s["updated_at"],
                }
                for s in self._load_unlocked()
            ]

    def count(self) -> int:
        with self._lock:
            return len(self._load_unlocked())


def _priority_to_urgency(priority: str) -> str:
    p = (priority or "default").lower()
    if p in ("urgent", "high", "max"):
        return "high"
    if p in ("low", "min"):
        return "low"
    return "normal"


class WebPushService:
    """Sends encrypted VAPID Web Push notifications to all subscribed user devices."""

    def __init__(
        self,
        store: PushStore,
        private_pem: str = "",
        public_key: str = "",
        subject: str = DEFAULT_VAPID_SUBJECT,
        sender: Callable[..., Any] | None = None,
    ):
        self.store = store
        self._vapid = _load_vapid(private_pem) if private_pem else None
        if self._vapid is not None:
            self.public_key = _vapid_public_key(self._vapid)
        else:
            self.public_key = public_key if sender is not None else ""
        self.subject = validate_subject(subject)
        self._sender = sender

    @classmethod
    def from_config(cls, cfg: LiveConfig, secrets: dict) -> "WebPushService":
        store = PushStore(cfg.data_path / "push_subscriptions.json")
        return cls(
            store=store,
            private_pem=secrets.get("vapid_private_pem", ""),
            public_key=secrets.get("vapid_public_key", ""),
            subject=secrets.get("vapid_subject", DEFAULT_VAPID_SUBJECT),
        )

    @property
    def configured(self) -> bool:
        if self._sender is not None:
            return bool(self.public_key)
        return bool(HAS_WEBPUSH and self._vapid is not None and self.public_key)

    @property
    def enabled(self) -> bool:
        return self.configured and self.store.count() > 0

    def count(self) -> int:
        return self.store.count()

    def subscribe(self, endpoint: str, p256dh: str, auth: str, user_agent: str = "") -> int:
        if not self.configured:
            raise RuntimeError("web push is not configured")
        return self.store.add(endpoint, p256dh, auth, label=sanitize_device_label(user_agent))

    def unsubscribe(self, endpoint: str) -> int:
        return self.store.remove(endpoint)

    def send_all(self, title: str, text: str, priority: str = "default", url: str = "/", tag: str = "") -> dict[str, int]:
        if not self.configured:
            return {"delivered": 0, "failed": 0, "pruned": 0, "subscriptions": 0}
        subs = self.store.list_subscriptions()
        if not subs:
            return {"delivered": 0, "failed": 0, "pruned": 0, "subscriptions": 0}

        safe_url = url if (isinstance(url, str) and url.startswith("/") and not url.startswith("//")) else "/"
        payload = json.dumps(
            {
                "title": str(title)[:160],
                "body": str(text)[:1500],
                "priority": str(priority or "default")[:16],
                "url": safe_url,
                "tag": str(tag)[:64] if tag else "",
            },
            ensure_ascii=False,
        )
        urgency = _priority_to_urgency(priority)
        send_fn = self._sender if self._sender is not None else pywebpush.webpush

        delivered = 0
        failed = 0
        dead: set[str] = set()

        for sub in subs:
            ep = sub["endpoint"]
            try:
                validate_endpoint(ep)
            except ValueError:
                dead.add(ep)
                continue
            host = urllib.parse.urlsplit(ep).hostname or "unknown"
            try:
                send_fn(
                    subscription_info={"endpoint": ep, "keys": dict(sub["keys"])},
                    data=payload,
                    vapid_private_key=self._vapid,
                    vapid_claims={"sub": self.subject},  # fresh dict every call (pywebpush mutates it)
                    ttl=PUSH_TTL_SECONDS,
                    timeout=PUSH_TIMEOUT_SECONDS,
                    headers={"Urgency": urgency},
                )
                delivered += 1
            except Exception as exc:
                status_code = getattr(getattr(exc, "response", None), "status_code", None)
                if status_code in (404, 410):
                    dead.add(ep)
                    log.info("pruned expired web push subscription on %s (HTTP %s)", host, status_code)
                else:
                    failed += 1
                    log.warning("web push delivery failed on %s (%s)", host,
                                f"HTTP {status_code}" if status_code else type(exc).__name__)

        pruned = self.store.remove_many(dead) if dead else 0
        return {
            "delivered": delivered,
            "failed": failed,
            "pruned": pruned,
            "subscriptions": self.store.count(),
        }
