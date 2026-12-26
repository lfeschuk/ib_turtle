"""SQLite journal for the Dux setups: decision traces, snapshots, candidates, trades, fills and the shadow book.

Kept in its own file (dux-<mode>.db) so the gap-short journal and its reports are untouched. The bot's single
$100k ledger adds `realized_pnl_since()` from here to its own realized P&L.
Every query is parameterized; column names only come from constant allow-lists.
"""
from __future__ import annotations

import json
import sqlite3
import threading
from datetime import datetime, timezone
from pathlib import Path

_SCHEMA = """
CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT NOT NULL, level TEXT NOT NULL, kind TEXT NOT NULL,
    message TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS trace (
    id INTEGER PRIMARY KEY AUTOINCREMENT, day TEXT NOT NULL, ts TEXT NOT NULL, setup TEXT NOT NULL,
    symbol TEXT NOT NULL, stage TEXT NOT NULL, rule TEXT NOT NULL, value TEXT, threshold TEXT, passed INTEGER,
    note TEXT);
CREATE INDEX IF NOT EXISTS trace_day ON trace (day, setup, symbol);
CREATE TABLE IF NOT EXISTS snap (
    id INTEGER PRIMARY KEY AUTOINCREMENT, day TEXT NOT NULL, ts TEXT NOT NULL, setup TEXT NOT NULL,
    symbol TEXT NOT NULL, stage TEXT NOT NULL, payload TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS snap_day ON snap (day, setup, symbol);
CREATE TABLE IF NOT EXISTS candidates (
    day TEXT NOT NULL, setup TEXT NOT NULL, symbol TEXT NOT NULL, status TEXT NOT NULL, reason TEXT,
    plan TEXT, updated TEXT NOT NULL, PRIMARY KEY (day, setup, symbol));
CREATE TABLE IF NOT EXISTS trades (
    id INTEGER PRIMARY KEY AUTOINCREMENT, day TEXT NOT NULL, setup TEXT NOT NULL, symbol TEXT NOT NULL,
    variant TEXT NOT NULL, kind TEXT NOT NULL, status TEXT NOT NULL, shares REAL NOT NULL, notional REAL,
    bet_frac REAL, capped_by TEXT, stop REAL, ref_px REAL, entry_ts TEXT, entry_px REAL, exit_ts TEXT,
    exit_px REAL, exit_reason TEXT, filled_shares REAL DEFAULT 0, covered_shares REAL DEFAULT 0, pnl REAL,
    commission REAL DEFAULT 0, model_entry_px REAL, model_exit_px REAL, model_reason TEXT, model_net REAL,
    note TEXT);
CREATE INDEX IF NOT EXISTS trades_day ON trades (day, setup, symbol);
CREATE TABLE IF NOT EXISTS fills (exec_id TEXT PRIMARY KEY, symbol TEXT, side TEXT, shares REAL, price REAL,
    day TEXT, role TEXT, commission REAL DEFAULT 0, trade_id INTEGER);
CREATE TABLE IF NOT EXISTS shadow (
    day TEXT NOT NULL, setup TEXT NOT NULL, symbol TEXT NOT NULL, variant TEXT NOT NULL, entry_min INTEGER,
    entry_px REAL, stop REAL, reason TEXT, gross REAL, net REAL, PRIMARY KEY (day, setup, symbol, variant));
CREATE TABLE IF NOT EXISTS kv (key TEXT PRIMARY KEY, value TEXT);
"""

_TRADE_UPDATABLE = frozenset((
    "status", "shares", "notional", "stop", "entry_ts", "entry_px", "exit_ts", "exit_px", "exit_reason",
    "filled_shares", "covered_shares", "pnl", "commission", "model_entry_px", "model_exit_px", "model_reason",
    "model_net", "note"))
TRADE_KINDS = ("live", "virtual")        # live = real IBKR order; virtual = no order (shadow mode / trade off)
TRADE_STATUSES = ("pending", "open", "closed", "missed", "void")


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class DuxJournal:
    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        self._db = sqlite3.connect(str(path), check_same_thread=False, isolation_level=None)
        self._db.row_factory = sqlite3.Row
        self._lock = threading.Lock()
        with self._lock:
            self._db.execute("PRAGMA journal_mode = WAL")
            self._db.execute("PRAGMA synchronous = NORMAL")
            self._db.executescript(_SCHEMA)
        path.chmod(0o600)

    def _q(self, sql: str, params: tuple = ()) -> list[sqlite3.Row]:
        with self._lock:
            return self._db.execute(sql, params).fetchall()

    def _insert(self, sql: str, params: tuple) -> int:
        with self._lock:
            return int(self._db.execute(sql, params).lastrowid)

    # events
    def event(self, level: str, kind: str, message: str) -> None:
        self._q("INSERT INTO events (ts, level, kind, message) VALUES (?, ?, ?, ?)", (_now(), level, kind, message))

    def events(self, limit: int = 100) -> list[dict]:
        return [dict(r) for r in self._q("SELECT ts, level, kind, message FROM events ORDER BY id DESC LIMIT ?",
                                         (int(limit),))]

    # decision trace + snapshots
    def trace(self, day: str, setup: str, symbol: str, stage: str, rows: list[dict]) -> None:
        ts = _now()
        with self._lock:
            self._db.executemany(
                "INSERT INTO trace (day, ts, setup, symbol, stage, rule, value, threshold, passed, note) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                [(day, ts, setup, symbol, stage, r["rule"], json.dumps(r.get("value")),
                  None if r.get("threshold") is None else str(r["threshold"]),
                  None if r.get("passed") is None else int(bool(r["passed"])), r.get("note") or "")
                 for r in rows])

    def traces(self, day: str, symbol: str | None = None) -> list[dict]:
        sql, params = "SELECT * FROM trace WHERE day = ?", (day,)
        if symbol:
            sql, params = sql + " AND symbol = ?", params + (symbol,)
        rows = []
        for r in self._q(sql + " ORDER BY id", params):
            d = dict(r)
            d["value"] = json.loads(d["value"]) if d["value"] is not None else None
            rows.append(d)
        return rows

    def snap(self, day: str, setup: str, symbol: str, stage: str, payload) -> None:
        self._q("INSERT INTO snap (day, ts, setup, symbol, stage, payload) VALUES (?, ?, ?, ?, ?, ?)",
                (day, _now(), setup, symbol, stage, json.dumps(payload, default=str)))

    def snaps(self, day: str, symbol: str | None = None, stage: str | None = None) -> list[dict]:
        sql, params = "SELECT * FROM snap WHERE day = ?", (day,)
        if symbol:
            sql, params = sql + " AND symbol = ?", params + (symbol,)
        if stage:
            sql, params = sql + " AND stage = ?", params + (stage,)
        out = []
        for r in self._q(sql + " ORDER BY id", params):
            d = dict(r)
            d["payload"] = json.loads(d["payload"])
            out.append(d)
        return out

    # candidates
    def candidate(self, day: str, setup: str, symbol: str, status: str, reason: str = "", plan: dict | None = None):
        self._q("INSERT INTO candidates (day, setup, symbol, status, reason, plan, updated) VALUES (?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(day, setup, symbol) DO UPDATE SET status = excluded.status, reason = excluded.reason, "
                "plan = COALESCE(excluded.plan, candidates.plan), updated = excluded.updated",
                (day, setup, symbol, status, reason, json.dumps(plan, default=str) if plan is not None else None,
                 _now()))

    def candidates(self, day: str, setup: str | None = None, status: str | None = None) -> list[dict]:
        sql, params = "SELECT * FROM candidates WHERE day = ?", (day,)
        if setup:
            sql, params = sql + " AND setup = ?", params + (setup,)
        if status:
            sql, params = sql + " AND status = ?", params + (status,)
        out = []
        for r in self._q(sql + " ORDER BY symbol", params):
            d = dict(r)
            d["plan"] = json.loads(d["plan"]) if d["plan"] else None
            out.append(d)
        return out

    # trades
    def add_trade(self, day: str, setup: str, symbol: str, variant: str, kind: str, shares: float, notional: float,
                  bet_frac: float, capped_by: str, stop: float, ref_px: float, note: str = "") -> int:
        if kind not in TRADE_KINDS:
            raise ValueError(kind)
        return self._insert(
            "INSERT INTO trades (day, setup, symbol, variant, kind, status, shares, notional, bet_frac, capped_by, stop, "
            "ref_px, note) VALUES (?, ?, ?, ?, ?, 'pending', ?, ?, ?, ?, ?, ?, ?)",
            (day, setup, symbol, variant, kind, shares, notional, bet_frac, capped_by, stop, ref_px, note))

    def update_trade(self, trade_id: int, **fields) -> None:
        cols = [c for c in fields if c in _TRADE_UPDATABLE]
        if "status" in fields and fields["status"] not in TRADE_STATUSES:
            raise ValueError(fields["status"])
        if not cols:
            return
        sets = ", ".join(f"{c} = ?" for c in cols)   # names from the allow-list above
        self._q(f"UPDATE trades SET {sets} WHERE id = ?", tuple(fields[c] for c in cols) + (int(trade_id),))

    def trades(self, day: str | None = None, statuses: tuple[str, ...] | None = None, kind: str | None = None,
               limit: int = 500) -> list[dict]:
        sql, params = "SELECT * FROM trades WHERE 1 = 1", ()
        if day:
            sql, params = sql + " AND day = ?", params + (day,)
        if statuses:
            st = tuple(s for s in statuses if s in TRADE_STATUSES)
            sql, params = sql + f" AND status IN ({','.join('?' * len(st))})", params + st
        if kind:
            sql, params = sql + " AND kind = ?", params + (kind,)
        return [dict(r) for r in self._q(sql + " ORDER BY id DESC LIMIT ?", params + (int(limit),))]

    def open_trade(self, day: str, symbol: str, kind: str = "live") -> dict | None:
        rows = self._q("SELECT * FROM trades WHERE day = ? AND symbol = ? AND kind = ? AND status IN ('pending', 'open') "
                       "ORDER BY id DESC LIMIT 1", (day, symbol, kind))
        return dict(rows[0]) if rows else None

    def realized_pnl_since(self, day: str) -> float:
        rows = self._q("SELECT COALESCE(SUM(pnl), 0) - COALESCE(SUM(commission), 0) AS p FROM trades "
                       "WHERE kind = 'live' AND status = 'closed' AND day >= ?", (day,))
        return float(rows[0]["p"])

    # fills
    def fill_seen(self, exec_id: str) -> bool:
        return bool(self._q("SELECT 1 FROM fills WHERE exec_id = ?", (exec_id,)))

    def record_fill(self, exec_id: str, symbol: str, side: str, shares: float, price: float, day: str, role: str,
                    commission: float, trade_id: int | None) -> None:
        self._q("INSERT OR IGNORE INTO fills (exec_id, symbol, side, shares, price, day, role, commission, trade_id) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)", (exec_id, symbol, side, shares, price, day, role, commission,
                                                       trade_id))

    def set_fill_commission(self, exec_id: str, commission: float) -> None:
        self._q("UPDATE fills SET commission = ? WHERE exec_id = ?", (commission, exec_id))

    def fills_for(self, trade_id: int) -> list[dict]:
        return [dict(r) for r in self._q("SELECT * FROM fills WHERE trade_id = ? ORDER BY exec_id", (int(trade_id),))]

    # shadow book
    def shadow_put(self, day: str, setup: str, symbol: str, variants: dict) -> None:
        with self._lock:
            self._db.executemany(
                "INSERT INTO shadow (day, setup, symbol, variant, entry_min, entry_px, stop, reason, gross, net) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT(day, setup, symbol, variant) DO UPDATE SET "
                "entry_min = excluded.entry_min, entry_px = excluded.entry_px, stop = excluded.stop, "
                "reason = excluded.reason, gross = excluded.gross, net = excluded.net",
                [(day, setup, symbol, v, r.get("entry_min"), r.get("entry_px"), r.get("stop"), r.get("reason"),
                  r.get("gross"), r.get("net")) for v, r in variants.items()])

    def shadow_rows(self, since: str = "0000-01-01", setup: str | None = None) -> list[dict]:
        sql, params = "SELECT * FROM shadow WHERE day >= ?", (since,)
        if setup:
            sql, params = sql + " AND setup = ?", params + (setup,)
        return [dict(r) for r in self._q(sql + " ORDER BY day, symbol, variant", params)]

    def shadow_summary(self, since: str = "0000-01-01") -> list[dict]:
        """Per variant: trades taken, mean / median-ish net, win rate — the live edge estimate."""
        rows = self._q("SELECT setup, variant, COUNT(net) AS n, AVG(net) AS mean_net, "
                       "AVG(CASE WHEN net > 0 THEN 1.0 ELSE 0.0 END) AS win, MIN(net) AS worst, MAX(net) AS best, "
                       "AVG(net * net) AS m2 FROM shadow WHERE day >= ? AND net IS NOT NULL "
                       "GROUP BY setup, variant ORDER BY setup, variant", (since,))
        out = []
        for r in rows:
            d = dict(r)
            n, mu = d["n"], d["mean_net"] or 0.0
            var = max(0.0, (d["m2"] or 0.0) - mu * mu) * n / (n - 1) if n > 1 else None
            d["t"] = mu / (var ** 0.5 / n ** 0.5) if var else None
            d.pop("m2")
            out.append(d)
        return out

    # settings
    def get(self, key: str, default: str | None = None) -> str | None:
        rows = self._q("SELECT value FROM kv WHERE key = ?", (key,))
        return rows[0]["value"] if rows else default

    def set(self, key: str, value: str) -> None:
        self._q("INSERT INTO kv (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (key, value))
