"""Unified reset flow for the multi-sleeve IBKR trading stack.

Archives and resets ALL persistent bot state for `<cfg.mode>` in `<cfg.data_dir>`:
  - `gapshort-<mode>.db` (+ `-wal`, `-shm`) — preserves non-expired web login sessions unless `--drop-sessions`
  - `combo-<mode>.db`    (+ `-wal`, `-shm`) — seeded immediately with `cfg.combo.initial_capital` (`$100,000`)
  - `dux-<mode>.db`      (+ `-wal`, `-shm`)
  - `zab-<mode>.db`      (+ `-wal`, `-shm`)
  - `puts-<mode>.db`     (+ `-wal`, `-shm`)
  - `diagnostics-<mode>.db` (+ `-wal`, `-shm`)
  - `zab-margin-<mode>.jsonl`
  - `daily_checks/*.json`
  - `reset-<mode>.json`  — records `reset_epoch`, `reset_iso`, `day`, and `ignore_exec_ids` so pre-reset
                           same-day IBKR executions are never re-ingested after the journals are wiped.

When `check_ibkr=True` (default in `paper`/`live` modes):
  - Verifies no running bot process holds any sleeve `clientId` (`17..21`).
  - Cancels all working orders across every sleeve `clientId` (and calls `reqGlobalCancel()` when supported).
  - Refuses to wipe journals if the IBKR account holds open positions unless `flatten=True` (which closes all
    open `STK`/`OPT` positions with `orderRef="reset-flatten"` during regular market hours and verifies flat)
    or `allow_unflat=True`.
  - Refuses `mode == "live"` unless `confirm_live=True` (`--confirm-live`).
"""
from __future__ import annotations

import asyncio
import json
import logging
import math
import os
import shutil
import sqlite3
import time
from datetime import date, datetime, timedelta
from pathlib import Path

from . import market_calendar as mc
from .config import LiveConfig

log = logging.getLogger(__name__)

VALID_MODES = ("paper", "live", "shadow", "demo")
RESET_REF = "reset-flatten"
DB_PREFIXES = ("gapshort", "combo", "dux", "zab", "puts", "diagnostics")

# Cache for `read_reset_marker`: path_str -> (mtime_ns, size, marker_dict_or_none)
_MARKER_CACHE: dict[str, tuple[int, int, dict | None]] = {}


def _assert_within(target: Path, root: Path) -> Path:
    """Resolve `root` and ensure `target` resides strictly inside `root` (prevents path traversal / symlink escape)."""
    root_res = root.resolve()
    parent_res = target.parent.resolve()
    resolved = parent_res / target.name
    prefix = str(root_res) + os.sep
    if resolved != root_res and not str(resolved).startswith(prefix):
        raise ValueError(f"path {target} escapes data directory {root_res}")
    return resolved


def reset_marker_path(data_path: Path, mode: str) -> Path:
    if mode not in VALID_MODES:
        raise ValueError(f"invalid mode {mode!r}")
    return _assert_within(Path(data_path) / f"reset-{mode}.json", Path(data_path))


def read_reset_marker(data_path: Path, mode: str) -> dict | None:
    """Fast mtime-cached read of `reset-<mode>.json` (returns None if absent or unreadable)."""
    if mode not in VALID_MODES:
        return None
    try:
        path = Path(data_path) / f"reset-{mode}.json"
        st = path.stat()
    except OSError:
        _MARKER_CACHE.pop(str(Path(data_path) / f"reset-{mode}.json"), None)
        return None
    key = str(path)
    hit = _MARKER_CACHE.get(key)
    if hit is not None and hit[0] == st.st_mtime_ns and hit[1] == st.st_size:
        return hit[2]
    try:
        raw = json.loads(path.read_text())
        if not isinstance(raw, dict):
            raw = None
        else:
            raw["ignore_exec_ids"] = frozenset(str(x) for x in (raw.get("ignore_exec_ids") or ()))
    except Exception:
        raw = None
    _MARKER_CACHE[key] = (st.st_mtime_ns, st.st_size, raw)
    return raw


def execution_is_pre_reset(ex, marker: dict | None) -> bool:
    """True when an IBKR Execution belongs to `reset-flatten` or occurred prior to the active reset cutoff."""
    ref = getattr(ex, "orderRef", "") or ""
    if ref == RESET_REF:
        return True
    if not marker:
        return False
    exec_id = str(getattr(ex, "execId", "") or "")
    ignore_ids = marker.get("ignore_exec_ids") or ()
    if exec_id and exec_id in ignore_ids:
        return True
    cutoff = marker.get("reset_epoch")
    ex_time = getattr(ex, "time", None)
    if cutoff is not None and ex_time is not None:
        try:
            if float(ex_time.timestamp()) < float(cutoff):
                return True
        except Exception:
            pass
    return False


def _sleeve_client_ids(cfg: LiveConfig) -> list[int]:
    base = int(cfg.client_id)
    offsets = [
        0,
        int(getattr(cfg.dux, "client_id_offset", 1)),
        int(getattr(cfg.combo, "client_id_offset", 2)),
        int(getattr(cfg.zab, "client_id_offset", 3)),
        int(getattr(cfg.puts, "client_id_offset", 4)),
    ]
    out: list[int] = []
    for off in offsets:
        cid = base + off
        if cid not in out:
            out.append(cid)
    return out


def _is_rth_open_for_mkt(now_ny: datetime) -> bool:
    d = now_ny.date()
    if not mc.is_trading_day(d):
        return False
    open_t = now_ny.replace(hour=9, minute=30, second=0, microsecond=0)
    close_t = mc.close_time(d) - timedelta(minutes=1)
    return open_t <= now_ny < close_t


async def _wait_for_rth_open(poll_s: float = 2.0) -> None:
    logged = 0.0
    while True:
        now_ny = mc.now_ny()
        if _is_rth_open_for_mkt(now_ny) and (now_ny.hour > 9 or now_ny.minute > 30 or now_ny.second >= 2):
            return
        if time.monotonic() - logged >= 30.0:
            log.info("reset --wait-open: current NY time %s, waiting for 09:30:02 ET regular session...",
                     now_ny.strftime("%Y-%m-%d %H:%M:%S"))
            logged = time.monotonic()
        await asyncio.sleep(poll_s)


def _active_positions(ib, account_id: str) -> list[dict]:
    """Non-zero STK and OPT positions from IBKR's real-time `positions()` stream (`portfolio()` lags up to 3 min)."""
    rows: dict[tuple, dict] = {}
    all_pos = list(ib.positions(account_id))
    for p in all_pos:
        c = p.contract
        sh = float(p.position or 0.0)
        if c.secType not in ("STK", "OPT") or abs(sh) <= 1e-6:
            continue
        key = (
            c.secType,
            c.symbol,
            str(getattr(c, "lastTradeDateOrContractMonth", "") or ""),
            round(float(getattr(c, "strike", 0.0) or 0.0), 4),
            str(getattr(c, "right", "") or ""),
        )
        rows[key] = {"contract": c, "secType": c.secType, "symbol": c.symbol, "shares": sh,
                     "avg_cost": float(getattr(p, "avgCost", 0.0) or 0.0)}
    if not all_pos:
        for item in ib.portfolio(account_id):
            c = item.contract
            sh = float(item.position or 0.0)
            if c.secType not in ("STK", "OPT") or abs(sh) <= 1e-6:
                continue
            key = (c.secType, c.symbol, "", 0.0, "")
            rows[key] = {"contract": c, "secType": c.secType, "symbol": c.symbol, "shares": sh,
                         "avg_cost": float(getattr(item, "averageCost", 0.0) or 0.0)}
    return list(rows.values())


async def _cancel_and_flatten_ibkr(
    cfg: LiveConfig,
    *,
    flatten: bool,
    wait_open: bool,
    allow_unflat: bool,
) -> dict:
    from ib_async import IB, Option, Order, Stock

    from .broker import DONE_STATES

    if wait_open and flatten:
        await _wait_for_rth_open()

    sleeve_cids = _sleeve_client_ids(cfg)
    ctrl_cid = max(sleeve_cids) + 10
    seen_exec_ids: set[str] = set()
    max_exec_epoch = 0.0
    cancelled_orders = 0
    flattened: list[dict] = []

    def _collect_fills(ib_inst) -> None:
        nonlocal max_exec_epoch
        for f in ib_inst.fills():
            ex = f.execution
            eid = str(getattr(ex, "execId", "") or "")
            if eid:
                seen_exec_ids.add(eid)
            ex_t = getattr(ex, "time", None)
            if ex_t is not None:
                try:
                    max_exec_epoch = max(max_exec_epoch, float(ex_t.timestamp()))
                except Exception:
                    pass

    from .broker import select_account

    wanted_acct = str(getattr(cfg, "account_id", "") or "").strip()
    conn_kw = {"account": wanted_acct} if wanted_acct else {}
    ib_ctrl = IB()
    await ib_ctrl.connectAsync(cfg.tws_host, cfg.tws_port, clientId=ctrl_cid, readonly=False, timeout=20, **conn_kw)
    try:
        accounts = ib_ctrl.managedAccounts()
        if not accounts:
            raise ConnectionError("TWS/Gateway reported no managed account")
        account_id = select_account(accounts, cfg)

        # 1. Global cancel when supported by real IBKR TWS/Gateway
        if hasattr(ib_ctrl, "reqGlobalCancel"):
            ib_ctrl.reqGlobalCancel()
            await asyncio.sleep(0.5)

        # 2. Connect briefly to every sleeve clientId: proves no running bot owns the clientId, cancels its openTrades,
        #    and collects its today execution IDs so none can leak after reset.
        for cid in sleeve_cids:
            ib_sub = IB()
            try:
                await ib_sub.connectAsync(cfg.tws_host, cfg.tws_port, clientId=cid, readonly=False, timeout=5)
            except Exception as exc:
                raise RuntimeError(
                    f"Cannot acquire sleeve clientId {cid} ({type(exc).__name__}: {exc}). "
                    f"Stop the running gapshort service before resetting."
                ) from exc
            try:
                open_tr = [t for t in ib_sub.openTrades() if t.orderStatus.status not in DONE_STATES]
                for t in open_tr:
                    ib_sub.cancelOrder(t.order)
                    cancelled_orders += 1
                if open_tr:
                    for _ in range(24):
                        if all(t.orderStatus.status in DONE_STATES for t in open_tr):
                            break
                        await asyncio.sleep(0.25)
                _collect_fills(ib_sub)
            finally:
                ib_sub.disconnect()

        _collect_fills(ib_ctrl)

        # 3. Inspect positions; flatten if requested
        pos = _active_positions(ib_ctrl, account_id)
        if pos and not flatten:
            if not allow_unflat:
                desc = ", ".join(f"{p['symbol']} ({p['secType']} {p['shares']:+g})" for p in pos)
                raise RuntimeError(
                    f"IBKR account {account_id} is NOT flat ({desc}). "
                    f"Pass --flatten during regular market hours (or --wait-open --flatten, or --allow-unflat)."
                )
        elif pos and flatten:
            now_ny = mc.now_ny()
            if not _is_rth_open_for_mkt(now_ny):
                desc = ", ".join(f"{p['symbol']} ({p['secType']} {p['shares']:+g})" for p in pos)
                raise RuntimeError(
                    f"Cannot MKT-flatten {desc} outside regular hours ({now_ny.strftime('%Y-%m-%d %H:%M:%S')} ET). "
                    f"Run with --wait-open --flatten or at 09:30 ET."
                )
            sent_trades = []
            for p in pos:
                sh = float(p["shares"])
                qty = abs(sh)
                if not math.isfinite(qty) or qty <= 0:
                    continue
                action = "SELL" if sh > 0 else "BUY"
                c_orig = p["contract"]
                if p["secType"] == "STK":
                    contract = Stock(p["symbol"], "SMART", "USD", conId=int(getattr(c_orig, "conId", 0) or 0))
                    q = await ib_ctrl.qualifyContractsAsync(contract)
                    if q:
                        contract = q[0]
                else:
                    contract = Option(
                        p["symbol"],
                        str(getattr(c_orig, "lastTradeDateOrContractMonth", "") or "")[:8],
                        float(getattr(c_orig, "strike", 0.0) or 0.0),
                        str(getattr(c_orig, "right", "P") or "P"),
                        "SMART",
                        str(getattr(c_orig, "multiplier", "100") or "100"),
                        "USD",
                        conId=int(getattr(c_orig, "conId", 0) or 0),
                    )
                order = Order(
                    action=action,
                    totalQuantity=int(round(qty)) if abs(qty - round(qty)) < 1e-6 else qty,
                    orderType="MKT",
                    tif="DAY",
                    orderRef=RESET_REF,
                    account=account_id,
                )
                tr = ib_ctrl.placeOrder(contract, order)
                sent_trades.append((p["symbol"], p["secType"], action, qty, tr))

            for _ in range(240):
                if all(tr.orderStatus.status in DONE_STATES for *_, tr in sent_trades):
                    rem = _active_positions(ib_ctrl, account_id)
                    if not rem:
                        break
                await asyncio.sleep(0.25)

            _collect_fills(ib_ctrl)
            for sym, stype, action, qty, tr in sent_trades:
                flattened.append({
                    "symbol": sym,
                    "secType": stype,
                    "action": action,
                    "qty": qty,
                    "status": tr.orderStatus.status,
                    "avg_price": float(getattr(tr.orderStatus, "avgFillPrice", 0.0) or 0.0),
                })

            rem = _active_positions(ib_ctrl, account_id)
            if rem:
                desc = ", ".join(f"{p['symbol']} ({p['secType']} {p['shares']:+g})" for p in rem)
                raise RuntimeError(f"Flatten incomplete — positions still open on {account_id}: {desc}")

        return {
            "account_id": account_id,
            "cancelled_orders": cancelled_orders,
            "flattened": flattened,
            "ignore_exec_ids": sorted(seen_exec_ids),
            "max_exec_epoch": max_exec_epoch,
        }
    finally:
        ib_ctrl.disconnect()


def _read_valid_sessions(gap_db: Path, now_real: float) -> list[tuple[str, float, float, float]]:
    if not gap_db.exists():
        return []
    conn = sqlite3.connect(str(gap_db))
    try:
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            "SELECT sid_hash, created, last_seen, expires FROM sessions WHERE expires >= ?",
            (float(now_real),),
        ).fetchall()
        return [(str(r["sid_hash"]), float(r["created"]), float(r["last_seen"]), float(r["expires"])) for r in rows]
    except sqlite3.Error:
        return []
    finally:
        conn.close()


def _restore_sessions(gap_db: Path, sessions: list[tuple[str, float, float, float]]) -> None:
    if not sessions:
        return
    conn = sqlite3.connect(str(gap_db))
    try:
        with conn:
            conn.executemany(
                "INSERT OR REPLACE INTO sessions (sid_hash, created, last_seen, expires) VALUES (?, ?, ?, ?)",
                sessions,
            )
    finally:
        conn.close()


def _close_journal_obj(obj) -> None:
    db = getattr(obj, "_db", None)
    if db is not None:
        try:
            db.close()
        except Exception:
            pass


async def reset_everything(
    cfg: LiveConfig,
    *,
    flatten: bool = False,
    wait_open: bool = False,
    drop_sessions: bool = False,
    allow_unflat: bool = False,
    confirm_live: bool = False,
    check_ibkr: bool = True,
) -> dict:
    """Perform a complete, atomic reset of broker orders/positions (optional) and ALL bot journals & state files."""
    mode = cfg.mode
    if mode not in VALID_MODES:
        raise ValueError(f"invalid config mode {mode!r}")
    if mode == "live" and not confirm_live:
        raise PermissionError("Refusing to reset mode='live' without --confirm-live")

    data_root = cfg.data_path.resolve()
    data_root.mkdir(parents=True, exist_ok=True, mode=0o700)

    ibkr_res = {
        "account_id": "",
        "cancelled_orders": 0,
        "flattened": [],
        "ignore_exec_ids": [],
        "max_exec_epoch": 0.0,
    }
    if check_ibkr and mode in ("paper", "live"):
        ibkr_res = await _cancel_and_flatten_ibkr(
            cfg, flatten=flatten, wait_open=wait_open, allow_unflat=allow_unflat
        )

    now_ny = mc.now_ny()
    day_iso = now_ny.date().isoformat()
    reset_epoch = max(float(now_ny.timestamp()), float(ibkr_res["max_exec_epoch"]) + 0.001)

    # 1. Preserve valid web login sessions unless drop_sessions=True
    gap_db = _assert_within(data_root / f"gapshort-{mode}.db", data_root)
    saved_sessions = [] if drop_sessions else _read_valid_sessions(gap_db, time.time())

    # 2. Create timestamped archive directory inside data_root/archive/
    arch_parent = _assert_within(data_root / "archive", data_root)
    arch_parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    stamp = now_ny.strftime("%Y%m%d-%H%M%S")
    archive_dir = _assert_within(arch_parent / f"{stamp}-{mode}", data_root)
    suffix = 2
    while archive_dir.exists():
        archive_dir = _assert_within(arch_parent / f"{stamp}-{mode}-{suffix}", data_root)
        suffix += 1
    archive_dir.mkdir(parents=True, mode=0o700)

    archived_files: list[str] = []

    def _archive_file(src: Path, rel_dest: str | None = None) -> None:
        src_checked = _assert_within(src, data_root)
        if not src_checked.exists() or not src_checked.is_file():
            return
        dst = _assert_within(archive_dir / (rel_dest or src_checked.name), data_root)
        dst.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        shutil.move(str(src_checked), str(dst))
        archived_files.append(rel_dest or src_checked.name)

    # Archive all 6 SQLite DBs (+ -wal / -shm), margin JSONL, old reset marker, and daily_checks/*.json
    for prefix in DB_PREFIXES:
        for ext in (".db", ".db-wal", ".db-shm"):
            _archive_file(data_root / f"{prefix}-{mode}{ext}")
    _archive_file(data_root / f"zab-margin-{mode}.jsonl")
    _archive_file(data_root / f"reset-{mode}.json")

    dc_dir = _assert_within(data_root / "daily_checks", data_root)
    if dc_dir.exists() and dc_dir.is_dir():
        for jf in sorted(dc_dir.glob("*.json")):
            _archive_file(jf, f"daily_checks/{jf.name}")

    # 3. Cleanly re-initialize all 6 SQLite journals & seed Combo's $100,000 capital
    from .combo_journal import ComboJournal
    from .diagnostics import DiagnosticsStore
    from .dux_journal import DuxJournal
    from .journal import Journal
    from .put_journal import PutJournal
    from .zab_journal import ZabJournal

    msg = (
        f"full reset ({mode}): archived {len(archived_files)} file(s) -> {archive_dir.name}; "
        f"cancelled={ibkr_res['cancelled_orders']}, flattened={len(ibkr_res['flattened'])}"
    )

    gj = Journal(_assert_within(data_root / f"gapshort-{mode}.db", data_root))
    if saved_sessions:
        _restore_sessions(_assert_within(data_root / f"gapshort-{mode}.db", data_root), saved_sessions)
    gj.event("info", "reset", msg)
    _close_journal_obj(gj)

    cj = ComboJournal(_assert_within(data_root / f"combo-{mode}.db", data_root))
    init_cap = float(getattr(cfg.combo, "initial_capital", cfg.initial_capital) or 0.0)
    if init_cap > 0:
        cj.cash_flow(day_iso, "deposit", init_cap, "initial combo capital")
    cj.event("info", "reset", msg)
    _close_journal_obj(cj)

    dj = DuxJournal(_assert_within(data_root / f"dux-{mode}.db", data_root))
    dj.event("info", "reset", msg)
    _close_journal_obj(dj)

    zj = ZabJournal(_assert_within(data_root / f"zab-{mode}.db", data_root))
    zj.event("info", "reset", msg)
    _close_journal_obj(zj)

    pj = PutJournal(_assert_within(data_root / f"puts-{mode}.db", data_root))
    pj.event("info", "reset", msg)
    _close_journal_obj(pj)

    ds = DiagnosticsStore(_assert_within(data_root / f"diagnostics-{mode}.db", data_root), enabled=True)
    _close_journal_obj(ds)

    # 4. Write fresh reset-<mode>.json marker (0o600)
    marker_payload = {
        "mode": mode,
        "day": day_iso,
        "reset_iso": now_ny.isoformat(),
        "reset_epoch": reset_epoch,
        "archive_dir": str(archive_dir),
        "account_id": ibkr_res["account_id"],
        "cancelled_orders": ibkr_res["cancelled_orders"],
        "flattened": ibkr_res["flattened"],
        "ignore_exec_ids": ibkr_res["ignore_exec_ids"],
        "sessions_preserved": len(saved_sessions),
    }
    marker_file = reset_marker_path(data_root, mode)
    tmp_marker = _assert_within(data_root / f".reset-{mode}.json.tmp", data_root)
    tmp_marker.write_text(json.dumps(marker_payload, indent=2) + "\n")
    os.chmod(tmp_marker, 0o600)
    os.replace(str(tmp_marker), str(marker_file))
    _MARKER_CACHE.pop(str(marker_file), None)

    log.info("Reset complete: %s", msg)
    return {
        **marker_payload,
        "archived_files": archived_files,
        "combo_initial_capital": init_cap,
    }
