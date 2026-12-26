"""PWA Web Push (VAPID) unit + API security tests (run: python3 tests/test_web_push.py)."""
from __future__ import annotations

import asyncio
import base64
import json
import os
import stat
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
try:  # Python 3.10 without tomli
    import tomllib  # noqa: F401
except ModuleNotFoundError:
    import types
    sys.modules.setdefault("tomli", types.ModuleType("tomli"))

from trading_system.live.auth import CSRF_COOKIE, CSRF_HEADER, AuthStore, hash_password  # noqa: E402
from trading_system.live.config import LiveConfig, load_secrets  # noqa: E402
from trading_system.live.journal import Journal  # noqa: E402
from trading_system.live.notify import Notifier  # noqa: E402
from trading_system.live.web_push import (  # noqa: E402
    MAX_SUBSCRIPTIONS,
    PushStore,
    WebPushService,
    available,
    ensure_vapid_keys,
    validate_endpoint,
    validate_keys,
)
from trading_system.live.web_server import create_app  # noqa: E402

PASSWORD = "correct-horse-battery-staple-99"
VALID_P256DH = base64.urlsafe_b64encode(b"\x04" + bytes(range(1, 65))).rstrip(b"=").decode("ascii")
VALID_AUTH = base64.urlsafe_b64encode(bytes(range(16))).rstrip(b"=").decode("ascii")
APPLE_EP = "https://web.push.apple.com/QBb1234567890abcdef"
FCM_EP = "https://fcm.googleapis.com/fcm/send/c1234567890abcdef"
MOZ_EP = "https://updates.push.services.mozilla.com/wpush/v2/gAAAAABtesttoken"
WNS_EP = "https://wns2-bl2p.notify.windows.com/w/?token=AwYAAAtest"


def test_endpoint_and_key_validation() -> None:
    for ok in (APPLE_EP, FCM_EP, MOZ_EP, WNS_EP):
        assert validate_endpoint(ok) == ok

    bad_endpoints = [
        "",
        "http://web.push.apple.com/abc",
        "https://localhost/push",
        "https://127.0.0.1/push",
        "https://169.254.169.254/latest/meta-data/",
        "https://[::1]/push",
        "https://evil.example.com/push",
        "https://fcm.googleapis.com.evil.com/fcm/send/abc",
        "https://user:pass@fcm.googleapis.com/fcm/send/abc",
        "https://fcm.googleapis.com:8443/fcm/send/abc",
        "https://web.push.apple.com/",
        "https://web.push.apple.com",
        "https://web.push.apple.com/abc\nX-Injected: 1",
        "https://web.push.apple.com/" + ("a" * 2100),
    ]
    for bad in bad_endpoints:
        try:
            validate_endpoint(bad)
        except ValueError:
            pass
        else:
            raise AssertionError(f"endpoint should have been rejected: {bad!r}")

    pub, auth = validate_keys(VALID_P256DH, VALID_AUTH)
    assert pub == VALID_P256DH and auth == VALID_AUTH

    for bad_pub, bad_auth in (
        ("short", VALID_AUTH),
        (base64.urlsafe_b64encode(b"\x02" + bytes(64)).decode(), VALID_AUTH),   # compressed, not 0x04
        (base64.urlsafe_b64encode(b"\x04" + bytes(32)).decode(), VALID_AUTH),   # wrong length
        (VALID_P256DH, "short"),
        (VALID_P256DH, base64.urlsafe_b64encode(bytes(32)).decode()),           # 32 != 16
        (VALID_P256DH, "not!valid!base64!!"),
    ):
        try:
            validate_keys(bad_pub, bad_auth)
        except ValueError:
            pass
        else:
            raise AssertionError(f"keys should have been rejected: {(bad_pub, bad_auth)!r}")
    print("endpoint & key validation ok (SSRF allowlist + RFC 8291 key lengths)")


def test_vapid_and_store() -> None:
    with tempfile.TemporaryDirectory() as d:
        tmp = Path(d)
        cfg = LiveConfig(mode="live", allow_live=True, data_dir=str(tmp / "data"),
                         secrets_path=str(tmp / "secrets.json"))
        secrets = {"password_hash": hash_password(PASSWORD)}
        if available():
            assert ensure_vapid_keys(cfg, secrets) is True
            assert "vapid_private_pem" in secrets and "vapid_public_key" in secrets
            assert len(secrets["vapid_public_key"]) == 87
            assert (cfg.secrets_file.stat().st_mode & 0o777) == 0o600
            first_pub = secrets["vapid_public_key"]
            # Second call is idempotent
            reloaded = load_secrets(cfg)
            assert ensure_vapid_keys(cfg, reloaded) is False
            assert reloaded["vapid_public_key"] == first_pub

        store = PushStore(tmp / "data" / "push_subscriptions.json")
        assert store.count() == 0
        assert store.add(APPLE_EP, VALID_P256DH, VALID_AUTH, label="iPhone") == 1
        assert (store.path.stat().st_mode & 0o777) == 0o600
        # Duplicate endpoint updates in-place instead of creating a second entry
        assert store.add(APPLE_EP, VALID_P256DH, VALID_AUTH, label="iPhone") == 1
        assert store.add(FCM_EP, VALID_P256DH, VALID_AUTH, label="Android") == 2
        assert store.remove(APPLE_EP) == 1
        assert store.count() == 1

        # Cap at MAX_SUBSCRIPTIONS
        for i in range(MAX_SUBSCRIPTIONS + 5):
            store.add(f"https://web.push.apple.com/sub-{i:03d}", VALID_P256DH, VALID_AUTH)
        assert store.count() == MAX_SUBSCRIPTIONS
    print("VAPID keygen & PushStore ok (chmod 0600, idempotent, capped)")


def test_send_and_prune_410_and_notifier() -> None:
    with tempfile.TemporaryDirectory() as d:
        tmp = Path(d)
        cfg = LiveConfig(mode="paper", data_dir=str(tmp / "data"), secrets_path=str(tmp / "secrets.json"))
        store = PushStore(cfg.data_path / "push_subscriptions.json")
        store.add(APPLE_EP, VALID_P256DH, VALID_AUTH, label="iPhone")
        store.add(FCM_EP, VALID_P256DH, VALID_AUTH, label="Android")
        store.add(MOZ_EP, VALID_P256DH, VALID_AUTH, label="Mac")

        calls: list[dict] = []

        class FakePushErr(Exception):
            def __init__(self, status_code: int):
                self.response = SimpleNamespace(status_code=status_code)

        def fake_sender(**kwargs):
            ep = kwargs["subscription_info"]["endpoint"]
            calls.append(kwargs)
            if ep == FCM_EP:
                raise FakePushErr(410)   # Gone -> must prune
            if ep == MOZ_EP:
                raise FakePushErr(500)   # Transient error -> must keep

        wp = WebPushService(store, public_key=VALID_P256DH, sender=fake_sender)
        assert wp.configured and wp.enabled
        res = wp.send_all("Filled TQQQ", "Bought 100 @ 50.00", priority="high")
        assert res == {"delivered": 1, "failed": 1, "pruned": 1, "subscriptions": 2}, res
        assert len(calls) == 3
        payload = json.loads(calls[0]["data"])
        assert payload["title"] == "Filled TQQQ" and payload["priority"] == "high"
        assert calls[0]["headers"]["Urgency"] == "high"
        assert calls[0]["ttl"] > 0
        # FCM was pruned, Apple + Mozilla kept
        remaining = {s["endpoint"] for s in store.list_subscriptions()}
        assert remaining == {APPLE_EP, MOZ_EP}, remaining

        # Notifier integration: empty secrets -> disabled; configured with subs -> enabled & sends with prefix
        n_empty = Notifier(cfg, {})
        assert not n_empty.enabled
        n = Notifier(cfg, {})
        n.web_push = wp
        assert n.enabled
        calls.clear()
        asyncio.run(n.send("Check", "All ok", priority="default"))
        assert len(calls) == 2
        assert json.loads(calls[0]["data"])["title"] == "[paper] Check"
        assert calls[0]["headers"]["Urgency"] == "normal"
    print("WebPushService send, 410 pruning, and Notifier integration ok")


class _MiniAsgiClient:
    """Zero-dependency ASGI 3.0 test client (no httpx/httpx2 needed)."""

    def __init__(self, app):
        self.app = app
        self.cookies: dict[str, str] = {}

    def _request(self, method: str, path: str, body: dict | None = None, headers: dict[str, str] | None = None):
        raw_body = b"" if body is None else json.dumps(body).encode("utf-8")
        hdrs: list[tuple[bytes, bytes]] = [(b"host", b"testserver")]
        if body is not None:
            hdrs.append((b"content-type", b"application/json"))
            hdrs.append((b"content-length", str(len(raw_body)).encode("ascii")))
        if self.cookies:
            cookie_str = "; ".join(f"{k}={v}" for k, v in self.cookies.items())
            hdrs.append((b"cookie", cookie_str.encode("ascii")))
        for k, v in (headers or {}).items():
            hdrs.append((k.lower().encode("ascii"), v.encode("ascii")))

        scope = {
            "type": "http",
            "asgi": {"version": "3.0"},
            "http_version": "1.1",
            "method": method,
            "scheme": "https",
            "path": path,
            "raw_path": path.encode("ascii"),
            "query_string": b"",
            "headers": hdrs,
            "client": ("127.0.0.1", 12345),
            "server": ("testserver", 443),
        }
        sent_body = False
        status = 0
        resp_headers: dict[str, str] = {}
        chunks: list[bytes] = []

        async def receive():
            nonlocal sent_body
            if not sent_body:
                sent_body = True
                return {"type": "http.request", "body": raw_body, "more_body": False}
            return {"type": "http.disconnect"}

        async def send(msg):
            nonlocal status
            if msg["type"] == "http.response.start":
                status = msg["status"]
                for k_b, v_b in msg.get("headers", []):
                    k = k_b.decode("latin1").lower()
                    v = v_b.decode("latin1")
                    if k == "set-cookie":
                        pair = v.split(";", 1)[0]
                        if "=" in pair:
                            ck, cv = pair.split("=", 1)
                            if "max-age=0" in v.lower():
                                self.cookies.pop(ck.strip(), None)
                            else:
                                self.cookies[ck.strip()] = cv.strip()
                    resp_headers[k] = v
            elif msg["type"] == "http.response.body":
                chunks.append(msg.get("body", b""))

        asyncio.run(self.app(scope, receive, send))
        text = b"".join(chunks).decode("utf-8", errors="replace")
        return SimpleNamespace(
            status_code=status,
            headers=resp_headers,
            text=text,
            json=lambda: json.loads(text),
        )

    def get(self, path: str, headers: dict[str, str] | None = None):
        return self._request("GET", path, None, headers)

    def post(self, path: str, json: dict | None = None, headers: dict[str, str] | None = None):
        return self._request("POST", path, json if json is not None else {}, headers)


def test_api_security_and_lifecycle() -> None:
    with tempfile.TemporaryDirectory() as d:
        tmp = Path(d)
        cfg = LiveConfig(mode="live", allow_live=True, data_dir=str(tmp / "data"),
                         secrets_path=str(tmp / "secrets.json"))
        journal = Journal(tmp / "data" / "gapshort-live.db")
        store = PushStore(cfg.data_path / "push_subscriptions.json")
        sent: list[dict] = []

        def fake_sender(**kwargs):
            sent.append(kwargs)

        if available():
            secrets = {"password_hash": hash_password(PASSWORD)}
            ensure_vapid_keys(cfg, secrets)
            notifier = Notifier(cfg, secrets)
            notifier.web_push._sender = fake_sender
        else:
            notifier = Notifier(cfg, {})
            notifier.web_push = WebPushService(store, public_key=VALID_P256DH, sender=fake_sender)

        fake_service = SimpleNamespace(journal=journal, notifier=notifier)
        app = create_app(fake_service, cfg, AuthStore(journal, hash_password(PASSWORD)))
        c = _MiniAsgiClient(app)

        # 1. Unauthenticated access rejected on all push endpoints (even with empty/malformed JSON body)
        assert c.get("/api/push/status").status_code == 401
        assert c.post("/api/push/subscribe", json={}).status_code == 401
        assert c.post("/api/push/subscribe", json={"endpoint": APPLE_EP, "keys": {"p256dh": VALID_P256DH, "auth": VALID_AUTH}}).status_code == 401
        assert c.post("/api/push/unsubscribe", json={}).status_code == 401
        assert c.post("/api/push/test", json={}).status_code == 401

        # Obtain CSRF cookie & sign in
        r = c.get("/")
        assert r.status_code == 200
        csrf = c.cookies.get(CSRF_COOKIE)
        assert csrf
        r = c.post("/api/login", json={"password": PASSWORD}, headers={CSRF_HEADER: csrf})
        assert r.status_code == 200
        csrf = c.cookies.get(CSRF_COOKIE)

        # 2. Missing CSRF rejected on all POST push endpoints
        assert c.post("/api/push/subscribe", json={"endpoint": APPLE_EP, "keys": {"p256dh": VALID_P256DH, "auth": VALID_AUTH}}).status_code == 403
        assert c.post("/api/push/unsubscribe", json={"endpoint": APPLE_EP}).status_code == 403
        assert c.post("/api/push/test", json={}).status_code == 403

        # 3. GET /api/push/status + security headers + no private key leak
        r = c.get("/api/push/status")
        assert r.status_code == 200
        assert "PRIVATE KEY" not in r.text
        assert r.headers.get("cache-control") == "no-store"
        assert r.headers.get("x-content-type-options") == "nosniff"
        assert r.headers.get("x-frame-options") == "DENY"
        assert "unsafe-inline" not in r.headers.get("content-security-policy", "")
        st = r.json()
        assert st["supported"] is True and len(st["public_key"]) >= 60 and st["subscriptions"] == 0, st

        # 4. SSRF endpoint rejected with 422
        r = c.post(
            "/api/push/subscribe",
            json={"endpoint": "https://169.254.169.254/latest/meta-data/", "keys": {"p256dh": VALID_P256DH, "auth": VALID_AUTH}},
            headers={CSRF_HEADER: csrf},
        )
        assert r.status_code == 422, r.text

        # 5. Valid Apple subscription succeeds
        r = c.post(
            "/api/push/subscribe",
            json={"endpoint": APPLE_EP, "keys": {"p256dh": VALID_P256DH, "auth": VALID_AUTH}},
            headers={CSRF_HEADER: csrf, "user-agent": "Mozilla/5.0 (iPhone; CPU iPhone OS 18_0 like Mac OS X)"},
        )
        assert r.status_code == 200 and r.json() == {"ok": True, "subscriptions": 1}, r.text

        # 6. Test push dispatches and rate-limits rapid repeats
        r = c.post("/api/push/test", json={}, headers={CSRF_HEADER: csrf})
        assert r.status_code == 200 and r.json()["ok"] is True and r.json()["delivered"] == 1, r.text
        assert len(sent) == 1
        r2 = c.post("/api/push/test", json={}, headers={CSRF_HEADER: csrf})
        assert r2.status_code == 429, r2.text

        # 7. Unsubscribe removes device cleanly
        r = c.post("/api/push/unsubscribe", json={"endpoint": APPLE_EP}, headers={CSRF_HEADER: csrf})
        assert r.status_code == 200 and r.json() == {"ok": True, "subscriptions": 0}, r.text

        # 8. Service worker serves updated cache & push handler
        sw = c.get("/sw.js")
        assert sw.status_code == 200
        assert "gapshort-v11" in sw.text and "addEventListener('push'" in sw.text
    print("API auth, CSRF, SSRF rejection, lifecycle, and SW serving ok")


def main() -> None:
    test_endpoint_and_key_validation()
    test_vapid_and_store()
    test_send_and_prune_410_and_notifier()
    test_api_security_and_lifecycle()
    print("all web push tests passed")


if __name__ == "__main__":
    main()
