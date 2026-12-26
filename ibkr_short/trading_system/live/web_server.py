"""HTTP server for the phone app: a small JSON API plus the installable web app (PWA) files.

It listens on localhost only. `tailscale serve` publishes it with HTTPS to devices on your own tailnet.
"""
from __future__ import annotations

import asyncio
import logging
import re
import time
from pathlib import Path

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse, PlainTextResponse, Response
from pydantic import BaseModel, Field

from .auth import (CSRF_COOKIE, CSRF_HEADER, SESSION_COOKIE, SESSION_LIFETIME_S, AuthStore, LoginLimiter, TokenBucket,
                   csrf_ok, new_csrf_token)
from .config import LiveConfig
from .service import BotService

log = logging.getLogger(__name__)

WEB_DIR = Path(__file__).with_name("web")
_STATIC = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/app.js": ("app.js", "text/javascript; charset=utf-8"),
    "/app.css": ("app.css", "text/css; charset=utf-8"),
    "/sw.js": ("sw.js", "text/javascript; charset=utf-8"),
    "/manifest.webmanifest": ("manifest.webmanifest", "application/manifest+json"),
    "/icon.svg": ("icon.svg", "image/svg+xml"),
    "/icon-192.png": ("icon-192.png", "image/png"),
    "/icon-512.png": ("icon-512.png", "image/png"),
}
_CSP = ("default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; connect-src 'self'; "
        "manifest-src 'self'; worker-src 'self'; object-src 'none'; base-uri 'none'; frame-ancestors 'none'; "
        "form-action 'self'")
_SECURITY_HEADERS = {
    "Content-Security-Policy": _CSP,
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "no-referrer",
    "Permissions-Policy": "camera=(), microphone=(), geolocation=(), payment=(), usb=()",
    "Cross-Origin-Opener-Policy": "same-origin",
    "Cross-Origin-Resource-Policy": "same-origin",
    "Strict-Transport-Security": "max-age=31536000",
}
_MAX_BODY = 4096
_SYMBOL = re.compile(r"^[A-Z][A-Z0-9.]{0,9}$")
_DAY = re.compile(r"^\d{4}-\d{2}-\d{2}$")


class PasswordBody(BaseModel):
    password: str = Field(min_length=1, max_length=256)


class CloseBody(BaseModel):
    symbol: str = Field(min_length=1, max_length=32)
    password: str = Field(min_length=1, max_length=256)


class PushKeysBody(BaseModel):
    p256dh: str = Field(min_length=40, max_length=200)
    auth: str = Field(min_length=16, max_length=64)


class PushSubscribeBody(BaseModel):
    endpoint: str = Field(min_length=10, max_length=2048)
    keys: PushKeysBody


class PushUnsubscribeBody(BaseModel):
    endpoint: str = Field(min_length=10, max_length=2048)


def _set_cookie(resp: Response, key: str, value: str, httponly: bool, max_age: int | None = None) -> None:
    resp.set_cookie(key, value, max_age=max_age, path="/", secure=True, httponly=httponly, samesite="strict")


def create_app(service: BotService, cfg: LiveConfig, auth: AuthStore, web_dir: Path = WEB_DIR,
               dux_service=None, combo_service=None, zab_service=None, put_service=None) -> FastAPI:
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
    files = {route: ((web_dir / name).read_bytes(), media) for route, (name, media) in _STATIC.items()}
    bucket = TokenBucket()
    login_limiter = LoginLimiter()

    @app.middleware("http")
    async def guard(request: Request, call_next):
        if request.method not in ("GET", "HEAD", "POST"):
            resp = PlainTextResponse("Method not allowed", status_code=405)
        elif request.url.path.startswith("/api/") and not bucket.allow():
            resp = JSONResponse({"error": "too many requests"}, status_code=429)
        elif request.method == "POST" and int(request.headers.get("content-length") or 0) > _MAX_BODY:
            resp = JSONResponse({"error": "request too large"}, status_code=413)
        else:
            resp = await call_next(request)
        for k, v in _SECURITY_HEADERS.items():
            resp.headers[k] = v
        resp.headers["Cache-Control"] = "no-store" if request.url.path.startswith("/api/") else "no-cache"
        return resp

    @app.exception_handler(Exception)
    async def on_error(request: Request, exc: Exception):
        log.exception("request failed: %s", request.url.path)
        return JSONResponse({"error": "internal error"}, status_code=500)

    def require_session(request: Request) -> None:
        if not auth.valid_session(request.cookies.get(SESSION_COOKIE)):
            raise HTTPException(status_code=401, detail="login required")

    def require_csrf(request: Request) -> None:
        if not csrf_ok(request.cookies.get(CSRF_COOKIE), request.headers.get(CSRF_HEADER)):
            raise HTTPException(status_code=403, detail="bad or missing CSRF token")

    def require_password(password: str) -> None:
        if login_limiter.blocked():
            raise HTTPException(status_code=429, detail="too many wrong passwords, try later",
                                headers={"Retry-After": str(login_limiter.retry_after_s())})
        if not auth.check_password(password):
            login_limiter.failure()
            raise HTTPException(status_code=401, detail="wrong password")
        login_limiter.success()

    def static(route: str):
        async def handler(request: Request) -> Response:
            body, media = files[route]
            resp = Response(content=body, media_type=media)
            if route == "/" and not request.cookies.get(CSRF_COOKIE):
                _set_cookie(resp, CSRF_COOKIE, new_csrf_token(), httponly=False)
            return resp
        return handler

    for route in _STATIC:
        app.add_api_route(route, static(route), methods=["GET"], include_in_schema=False)

    # ------------------------------------------------------------------ session
    @app.get("/api/session")
    async def session(request: Request):
        resp = JSONResponse({"authenticated": auth.valid_session(request.cookies.get(SESSION_COOKIE)),
                             "mode": cfg.mode})
        if not request.cookies.get(CSRF_COOKIE):
            _set_cookie(resp, CSRF_COOKIE, new_csrf_token(), httponly=False)
        return resp

    @app.post("/api/login")
    async def login(request: Request, body: PasswordBody):
        require_csrf(request)
        require_password(body.password)
        resp = JSONResponse({"ok": True})
        auth.end_session(request.cookies.get(SESSION_COOKIE))
        _set_cookie(resp, SESSION_COOKIE, auth.create_session(), httponly=True, max_age=SESSION_LIFETIME_S)
        _set_cookie(resp, CSRF_COOKIE, new_csrf_token(), httponly=False)
        service.journal.event("info", "login", "App login")
        return resp

    @app.post("/api/logout")
    async def logout(request: Request):
        require_csrf(request)
        auth.end_session(request.cookies.get(SESSION_COOKIE))
        resp = JSONResponse({"ok": True})
        resp.delete_cookie(SESSION_COOKIE, path="/", secure=True, httponly=True, samesite="strict")
        return resp

    # ------------------------------------------------------------------ read
    @app.get("/api/status")
    async def status(request: Request):
        require_session(request)
        return await service.status()

    @app.get("/api/positions")
    async def positions(request: Request):
        require_session(request)
        return {"positions": await service.positions_view()}

    @app.get("/api/orders")
    async def orders(request: Request):
        require_session(request)
        return {"orders": await service.orders_view()}

    @app.get("/api/signals")
    async def signals(request: Request):
        require_session(request)
        return service.signals_view()

    @app.get("/api/trades")
    async def trades(request: Request):
        require_session(request)
        return {"trades": service.journal.recent_trades(50)}

    @app.get("/api/equity")
    async def equity(request: Request):
        require_session(request)
        return {"equity": service.journal.equity(400)}

    @app.get("/api/events")
    async def events(request: Request):
        require_session(request)
        return {"events": service.journal.events(60)}

    @app.get("/api/report")
    async def report(request: Request):
        require_session(request)
        return service.report_view()

    @app.get("/api/tiers")
    async def tiers(request: Request):
        """Gap short vs D2: orders, fills, misses and results per tier, plus recent trades with their tier."""
        require_session(request)
        return {"tiers": service.journal.tier_summary(), "trades": service.journal.recent_trades(50)}

    @app.get("/api/scoreboard")
    async def scoreboard_view(request: Request, period: str = "all"):
        """One row of plain P&L statistics per strategy (read only, from the journals)."""
        require_session(request)
        from . import scoreboard

        if period not in scoreboard.PERIODS:
            raise HTTPException(status_code=400, detail=f"period must be one of {', '.join(scoreboard.PERIODS)}")
        return scoreboard.build(cfg, service.journal, dux_service.journal if dux_service is not None else None,
                                combo_service.journal if combo_service is not None else None, period,
                                model=getattr(service, "edge", None),
                                services={"gap": service, "dux": dux_service, "combo": combo_service,
                                          "zab": zab_service, "puts": put_service})

    # ------------------------------------------------------------------ Dux intraday setups
    @app.get("/api/dux/status")
    async def dux_status(request: Request):
        require_session(request)
        if dux_service is None:
            return {"enabled": False}
        return dux_service.status()

    @app.get("/api/dux/day")
    async def dux_day(request: Request, day: str = ""):
        """Every Dux decision of one trading day: candidates, rule-by-rule trace, trades and shadow variants."""
        require_session(request)
        if dux_service is None:
            return {"enabled": False}
        if day and not _DAY.match(day):
            raise HTTPException(status_code=422, detail="day must look like 2026-11-05")
        return dux_service.day_view(day or dux_service.broker.today().isoformat())

    @app.get("/api/dux/events")
    async def dux_events(request: Request):
        require_session(request)
        return {"events": dux_service.journal.events(60) if dux_service is not None else []}

    # ------------------------------------------------------------------ ZAB intraday module
    @app.get("/api/zab/status")
    async def zab_status(request: Request):
        require_session(request)
        if zab_service is None:
            return {"enabled": False}
        return zab_service.status()

    @app.get("/api/zab/day")
    async def zab_day(request: Request, day: str = ""):
        require_session(request)
        if zab_service is None:
            return {"enabled": False}
        if day and not _DAY.match(day):
            raise HTTPException(status_code=422, detail="day must look like 2026-11-05")
        return zab_service.day_view(day or zab_service.broker.today().isoformat())

    @app.get("/api/zab/events")
    async def zab_events(request: Request):
        require_session(request)
        return {"events": zab_service.journal.events(60) if zab_service is not None else []}

    @app.post("/api/zab/pause")
    async def zab_pause(request: Request):
        require_session(request)
        require_csrf(request)
        if zab_service is None:
            raise HTTPException(status_code=404, detail="ZAB is off")
        await zab_service.pause()
        return {"ok": True}

    @app.post("/api/zab/resume")
    async def zab_resume(request: Request):
        require_session(request)
        require_csrf(request)
        if zab_service is None:
            raise HTTPException(status_code=404, detail="ZAB is off")
        await zab_service.resume()
        return {"ok": True}

    # ------------------------------------------------------------------ Golden+3P combo bot
    @app.get("/api/combo/status")
    async def combo_status(request: Request):
        require_session(request)
        if combo_service is None:
            return {"enabled": False}
        return combo_service.status()

    @app.get("/api/combo/events")
    async def combo_events(request: Request):
        require_session(request)
        return {"events": combo_service.journal.events(60) if combo_service is not None else []}

    @app.get("/api/combo/equity")
    async def combo_equity(request: Request):
        require_session(request)
        return {"equity": combo_service.equity_rows() if combo_service is not None else []}

    @app.get("/api/compare")
    async def compare(request: Request):
        """Shorts ledger vs Golden+3P ledger: normalised curves, monthly / yearly returns, stats, correlation."""
        require_session(request)
        if combo_service is None:
            return {"ok": False, "reason": "Golden+3P combo bot is off", "days": []}
        return combo_service.compare()

    @app.post("/api/combo/pause")
    async def combo_pause(request: Request):
        require_session(request)
        require_csrf(request)
        if combo_service is None:
            raise HTTPException(status_code=404, detail="Golden+3P is off")
        await combo_service.pause()
        return {"ok": True}

    @app.post("/api/combo/resume")
    async def combo_resume(request: Request):
        require_session(request)
        require_csrf(request)
        if combo_service is None:
            raise HTTPException(status_code=404, detail="Golden+3P is off")
        await combo_service.resume()
        return {"ok": True}

    @app.post("/api/combo/flatten")
    async def combo_flatten(request: Request, body: PasswordBody):
        require_session(request)
        require_csrf(request)
        require_password(body.password)
        if combo_service is None:
            raise HTTPException(status_code=404, detail="Golden+3P is off")
        n = await combo_service.flatten()
        return {"ok": True, "sold": n}

    # ------------------------------------------------------------------ actions
    @app.post("/api/pause")
    async def pause(request: Request):
        require_session(request)
        require_csrf(request)
        await service.pause()
        return {"ok": True}

    @app.post("/api/resume")
    async def resume(request: Request):
        require_session(request)
        require_csrf(request)
        await service.resume()
        return {"ok": True}

    @app.post("/api/dux/pause")
    async def dux_pause(request: Request):
        require_session(request)
        require_csrf(request)
        if dux_service is None:
            raise HTTPException(status_code=404, detail="Dux setups are off")
        await dux_service.pause()
        return {"ok": True}

    @app.post("/api/dux/resume")
    async def dux_resume(request: Request):
        require_session(request)
        require_csrf(request)
        if dux_service is None:
            raise HTTPException(status_code=404, detail="Dux setups are off")
        await dux_service.resume()
        return {"ok": True}

    @app.post("/api/close")
    async def close(request: Request, body: CloseBody):
        require_session(request)
        require_csrf(request)
        require_password(body.password)
        symbol = body.symbol.upper()
        if not _SYMBOL.match(symbol):
            raise HTTPException(status_code=422, detail="bad symbol")
        try:
            how = await service.close_position(symbol)
        except LookupError:
            raise HTTPException(status_code=404, detail="no open position in that symbol")
        return {"ok": True, "order_type": how}

    @app.post("/api/flatten")
    async def flatten(request: Request, body: PasswordBody):
        require_session(request)
        require_csrf(request)
        require_password(body.password)
        n_dux = 0
        if dux_service is not None:
            try:
                n_dux = await dux_service.flatten()
            except Exception as exc:          # never block the gap-short flatten
                log.error("dux flatten failed: %s", type(exc).__name__)
        n = await service.flatten()
        return {"ok": True, "covered": n + n_dux, "covered_dux": n_dux}

    # ------------------------------------------------------------------ PWA Web Push
    push_test_last = [0.0]

    def _web_push():
        return getattr(getattr(service, "notifier", None), "web_push", None)

    @app.get("/api/push/status", dependencies=[Depends(require_session)])
    async def push_status(request: Request):
        wp = _web_push()
        supported = bool(wp is not None and wp.configured)
        return {
            "supported": supported,
            "public_key": wp.public_key if supported else "",
            "subscriptions": wp.count() if supported else 0,
        }

    @app.post("/api/push/subscribe", dependencies=[Depends(require_session), Depends(require_csrf)])
    async def push_subscribe(request: Request, body: PushSubscribeBody):
        wp = _web_push()
        if wp is None or not wp.configured:
            raise HTTPException(status_code=503, detail="web push is unavailable")
        try:
            count = wp.subscribe(
                body.endpoint,
                body.keys.p256dh,
                body.keys.auth,
                user_agent=request.headers.get("user-agent", ""),
            )
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc))
        service.journal.event("info", "push", "Enabled phone push notifications")
        return {"ok": True, "subscriptions": count}

    @app.post("/api/push/unsubscribe", dependencies=[Depends(require_session), Depends(require_csrf)])
    async def push_unsubscribe(request: Request, body: PushUnsubscribeBody):
        wp = _web_push()
        if wp is None or not wp.configured:
            raise HTTPException(status_code=503, detail="web push is unavailable")
        try:
            count = wp.unsubscribe(body.endpoint)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc))
        service.journal.event("info", "push", "Disabled phone push notifications")
        return {"ok": True, "subscriptions": count}

    @app.post("/api/push/test", dependencies=[Depends(require_session), Depends(require_csrf)])
    async def push_test(request: Request):
        wp = _web_push()
        if wp is None or not wp.configured:
            raise HTTPException(status_code=503, detail="web push is unavailable")
        now = time.monotonic()
        if push_test_last[0] and (now - push_test_last[0]) < 5.0:
            raise HTTPException(status_code=429, detail="wait a few seconds before sending another test push")
        push_test_last[0] = now
        res = await asyncio.get_running_loop().run_in_executor(
            None,
            wp.send_all,
            "Trading Control",
            "Push notifications are active on this device.",
            "high",
            "/",
            "gapshort-test",
        )
        return {"ok": res["delivered"] > 0, **res}

    return app
