"""SQLite journal for the ZAB intraday noise-area breakout module (zab-<mode>.db).

Stores:
  - session_bars: last 14+ sessions of QQQ 09:30 open, 16:00 close, and half-hour checkpoint closes
  - checkpoints:  every half-hour checkpoint evaluation (bands, VWAP, QQQ price, action, sizing)
  - trades:       every ZAB position (TQQQ for long signals, SQQQ for short signals), isolated from Golden's TQQQ
  - fills:        execution fills tagged with zb-* orderRefs
  - orders:       every zb-* order sent for a trade and how much of it is booked on the trade so far
  - events / kv:  structured logs and persistent state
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
CREATE TABLE IF NOT EXISTS session_bars (
    day TEXT PRIMARY KEY, open_px REAL NOT NULL, close_px REAL NOT NULL, ck_closes TEXT NOT NULL,
    updated TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS checkpoints (
    day TEXT NOT NULL, checkpoint TEXT NOT NULL, ts TEXT NOT NULL, qqq_px REAL, open_px REAL, prev_close_px REAL,
    sigma REAL, ub REAL, lb REAL, vwap REAL, pos_before TEXT, action TEXT, pos_after TEXT, symbol TEXT,
    shares INTEGER DEFAULT 0, notional REAL DEFAULT 0, nlv REAL, im_pct REAL, mm_pct REAL, reason TEXT,
    PRIMARY KEY (day, checkpoint));
CREATE TABLE IF NOT EXISTS trades (
    id INTEGER PRIMARY KEY AUTOINCREMENT, day TEXT NOT NULL, direction TEXT NOT NULL, symbol TEXT NOT NULL,
    kind TEXT NOT NULL, status TEXT NOT NULL, shares INTEGER NOT NULL, remaining_shares INTEGER NOT NULL,
    notional REAL, pct_nlv REAL, entry_checkpoint TEXT, entry_ts TEXT, entry_px REAL, exit_ts TEXT,
    exit_px REAL, exit_reason TEXT, realized_pnl REAL DEFAULT 0.0, commission REAL DEFAULT 0.0, note TEXT);
CREATE INDEX IF NOT EXISTS trades_day ON trades (day, status);
CREATE TABLE IF NOT EXISTS fills (
    exec_id TEXT PRIMARY KEY, symbol TEXT, side TEXT, shares REAL, price REAL, day TEXT, role TEXT,
    commission REAL DEFAULT 0.0, trade_id INTEGER);
CREATE TABLE IF NOT EXISTS kv (key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS orders (
    day TEXT NOT NULL, order_id INTEGER NOT NULL, trade_id INTEGER NOT NULL, symbol TEXT NOT NULL, side TEXT NOT NULL,
    ref TEXT, reason TEXT, closing INTEGER DEFAULT 0, qty INTEGER NOT NULL, booked_shares REAL DEFAULT 0.0,
    booked_value REAL DEFAULT 0.0, status TEXT NOT NULL, ts TEXT NOT NULL, PRIMARY KEY (day, order_id));
"""

# Columns added after the first release: (table, column, declaration). Added in place only when missing, so an
# existing journal file keeps every row and every old column as it was.
_ADDED_COLUMNS = (
    ("fills", "order_id", "INTEGER"),
)
ORDER_STATUSES = ("working", "done")

_TRADE_UPDATABLE = frozenset((
    "status", "shares", "remaining_shares", "notional", "pct_nlv", "entry_ts", "entry_px", "exit_ts",
    "exit_px", "exit_reason", "realized_pnl", "commission", "note",
))
TRADE_KINDS = ("live", "virtual")
TRADE_STATUSES = ("pending", "open", "closed", "cancelled")


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class ZabJournal:
    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        self._db = sqlite3.connect(str(path), check_same_thread=False, isolation_level=None)
        self._db.row_factory = sqlite3.Row
        self._lock = threading.Lock()
        with self._lock:
            self._db.execute("PRAGMA journal_mode = WAL")
            self._db.execute("PRAGMA synchronous = NORMAL")
            self._db.executescript(_SCHEMA)
            for table, column, decl in _ADDED_COLUMNS:
                have = {r["name"] for r in self._db.execute(f"PRAGMA table_info({table})").fetchall()}
                if column not in have:
                    self._db.execute(f"ALTER TABLE {table} ADD COLUMN {column} {decl}")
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

    # session_bars (14-day rolling QQQ checkpoint closes)
    def put_session_bar(self, day: str, open_px: float, close_px: float, ck_closes: dict[str, float]) -> None:
        self._q(
            "INSERT INTO session_bars (day, open_px, close_px, ck_closes, updated) VALUES (?, ?, ?, ?, ?) "
            "ON CONFLICT(day) DO UPDATE SET open_px = excluded.open_px, close_px = excluded.close_px, "
            "ck_closes = excluded.ck_closes, updated = excluded.updated",
            (day, float(open_px), float(close_px), json.dumps(ck_closes), _now()),
        )

    def prior_sessions(self, before_day: str, limit: int = 20) -> list[dict]:
        rows = self._q(
            "SELECT day, open_px, close_px, ck_closes FROM session_bars WHERE day < ? ORDER BY day DESC LIMIT ?",
            (before_day, int(limit)),
        )
        out = []
        for r in reversed(rows):
            out.append({
                "day": r["day"],
                "open_px": float(r["open_px"]),
                "close_px": float(r["close_px"]),
                "ck_closes": json.loads(r["ck_closes"] or "{}"),
            })
        return out

    # checkpoints
    def record_checkpoint(self, day: str, checkpoint: str, **fields) -> None:
        self._q(
            "INSERT INTO checkpoints (day, checkpoint, ts, qqq_px, open_px, prev_close_px, sigma, ub, lb, vwap, "
            "pos_before, action, pos_after, symbol, shares, notional, nlv, im_pct, mm_pct, reason) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(day, checkpoint) DO UPDATE SET ts = excluded.ts, qqq_px = excluded.qqq_px, "
            "open_px = excluded.open_px, prev_close_px = excluded.prev_close_px, sigma = excluded.sigma, "
            "ub = excluded.ub, lb = excluded.lb, vwap = excluded.vwap, pos_before = excluded.pos_before, "
            "action = excluded.action, pos_after = excluded.pos_after, symbol = excluded.symbol, "
            "shares = excluded.shares, notional = excluded.notional, nlv = excluded.nlv, im_pct = excluded.im_pct, "
            "mm_pct = excluded.mm_pct, reason = excluded.reason",
            (
                day,
                checkpoint,
                _now(),
                fields.get("qqq_px"),
                fields.get("open_px"),
                fields.get("prev_close_px"),
                fields.get("sigma"),
                fields.get("ub"),
                fields.get("lb"),
                fields.get("vwap"),
                fields.get("pos_before"),
                fields.get("action"),
                fields.get("pos_after"),
                fields.get("symbol"),
                int(fields.get("shares") or 0),
                float(fields.get("notional") or 0.0),
                fields.get("nlv"),
                fields.get("im_pct"),
                fields.get("mm_pct"),
                fields.get("reason") or "",
            ),
        )

    def checkpoints(self, day: str) -> list[dict]:
        return [dict(r) for r in self._q("SELECT * FROM checkpoints WHERE day = ? ORDER BY checkpoint", (day,))]

    # trades
    def open_position(
        self,
        day: str,
        direction: str,
        symbol: str,
        kind: str,
        shares: int,
        entry_px: float,
        pct_nlv: float,
        entry_checkpoint: str,
        note: str = "",
    ) -> int:
        if kind not in TRADE_KINDS:
            raise ValueError(kind)
        notional = int(shares) * float(entry_px)
        return self._insert(
            "INSERT INTO trades (day, direction, symbol, kind, status, shares, remaining_shares, notional, pct_nlv, "
            "entry_checkpoint, entry_ts, entry_px, realized_pnl, commission, note) "
            "VALUES (?, ?, ?, ?, 'open', ?, ?, ?, ?, ?, ?, ?, 0.0, 0.0, ?)",
            (day, direction, symbol, kind, int(shares), int(shares), notional, float(pct_nlv), entry_checkpoint,
             _now(), float(entry_px), note),
        )

    def update_trade(self, trade_id: int, **fields) -> None:
        cols = [c for c in fields if c in _TRADE_UPDATABLE]
        if "status" in fields and fields["status"] not in TRADE_STATUSES:
            raise ValueError(fields["status"])
        if not cols:
            return
        sets = ", ".join(f"{c} = ?" for c in cols)
        self._q(f"UPDATE trades SET {sets} WHERE id = ?", tuple(fields[c] for c in cols) + (int(trade_id),))

    def active_trade(self, day: str | None = None) -> dict | None:
        if day:
            rows = self._q(
                "SELECT * FROM trades WHERE day = ? AND status = 'open' AND remaining_shares > 0 ORDER BY id DESC LIMIT 1",
                (day,),
            )
        else:
            rows = self._q(
                "SELECT * FROM trades WHERE status = 'open' AND remaining_shares > 0 ORDER BY id DESC LIMIT 1"
            )
        return dict(rows[0]) if rows else None

    def open_shares_by_symbol(self) -> dict[str, int]:
        rows = self._q(
            "SELECT symbol, COALESCE(SUM(remaining_shares), 0) AS sh FROM trades "
            "WHERE status = 'open' AND remaining_shares > 0 GROUP BY symbol"
        )
        return {str(r["symbol"]): int(r["sh"]) for r in rows if int(r["sh"]) > 0}

    def open_trades(self) -> list[dict]:
        """Every trade that still holds shares, oldest first (ZAB is intraday: normally at most today's one)."""
        return [dict(r) for r in self._q(
            "SELECT * FROM trades WHERE status = 'open' AND remaining_shares > 0 ORDER BY id")]

    def trade(self, trade_id: int) -> dict | None:
        rows = self._q("SELECT * FROM trades WHERE id = ?", (int(trade_id),))
        return dict(rows[0]) if rows else None

    def reduce_or_close_trade(self, trade_id: int, sell_shares: int, exit_px: float, reason: str,
                              commission: float = 0.0) -> float:
        """Reduce `remaining_shares` on an open ZAB trade (partial trim or full exit) and book realized P&L."""
        rows = self._q("SELECT * FROM trades WHERE id = ?", (int(trade_id),))
        if not rows:
            return 0.0
        tr = dict(rows[0])
        rem = int(tr["remaining_shares"] or 0)
        sold = min(rem, max(0, int(sell_shares)))
        if sold <= 0:
            return 0.0
        epx = float(tr["entry_px"] or exit_px)
        leg_pnl = sold * (float(exit_px) - epx)
        new_rem = rem - sold
        new_pnl = float(tr["realized_pnl"] or 0.0) + leg_pnl
        new_comm = float(tr["commission"] or 0.0) + float(commission)
        new_status = "closed" if new_rem == 0 else "open"
        self.update_trade(
            int(trade_id),
            remaining_shares=new_rem,
            status=new_status,
            exit_ts=_now(),
            exit_px=float(exit_px),
            exit_reason=reason,
            realized_pnl=new_pnl,
            commission=new_comm,
        )
        return leg_pnl - float(commission)

    def trades(self, day: str | None = None, limit: int = 200) -> list[dict]:
        if day:
            return [dict(r) for r in self._q("SELECT * FROM trades WHERE day = ? ORDER BY id DESC LIMIT ?",
                                             (day, int(limit)))]
        return [dict(r) for r in self._q("SELECT * FROM trades ORDER BY id DESC LIMIT ?", (int(limit),))]

    def realized_pnl_since(self, day: str, include_virtual: bool = True) -> float:
        if include_virtual:
            rows = self._q(
                "SELECT COALESCE(SUM(realized_pnl), 0) - COALESCE(SUM(commission), 0) AS p FROM trades WHERE day >= ?",
                (day,),
            )
        else:
            rows = self._q(
                "SELECT COALESCE(SUM(realized_pnl), 0) - COALESCE(SUM(commission), 0) AS p FROM trades "
                "WHERE kind = 'live' AND day >= ?",
                (day,),
            )
        return float(rows[0]["p"] or 0.0)

    # fills
    def fill_seen(self, exec_id: str) -> bool:
        return bool(self._q("SELECT 1 FROM fills WHERE exec_id = ?", (exec_id,)))

    def record_fill(self, exec_id: str, symbol: str, side: str, shares: float, price: float, day: str, role: str,
                    commission: float, trade_id: int | None, order_id: int | None = None) -> None:
        self._q(
            "INSERT OR IGNORE INTO fills (exec_id, symbol, side, shares, price, day, role, commission, trade_id, "
            "order_id) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (exec_id, symbol, side, shares, price, day, role, commission, trade_id, order_id),
        )

    def set_fill_commission(self, exec_id: str, commission: float) -> None:
        """IBKR reports the commission a moment after the fill: store it when it is known."""
        self._q("UPDATE fills SET commission = ? WHERE exec_id = ?", (float(commission), exec_id))

    def trades_with_fills(self, day: str) -> list[int]:
        return [int(r["trade_id"]) for r in self._q(
            "SELECT DISTINCT trade_id FROM fills WHERE day = ? AND trade_id IS NOT NULL", (day,))]

    def fills_commission(self, trade_id: int) -> float:
        rows = self._q("SELECT COALESCE(SUM(commission), 0) AS c FROM fills WHERE trade_id = ?", (int(trade_id),))
        return float(rows[0]["c"] or 0.0)

    # orders: which trade a zb-* order belongs to, and how much of it the trade has booked
    def add_order(self, day: str, order_id: int, trade_id: int, symbol: str, side: str, ref: str, reason: str,
                  qty: int, closing: bool = False, booked_shares: float = 0.0, booked_value: float = 0.0,
                  status: str = "working") -> None:
        if status not in ORDER_STATUSES:
            raise ValueError(status)
        self._q(
            "INSERT OR IGNORE INTO orders (day, order_id, trade_id, symbol, side, ref, reason, closing, qty, "
            "booked_shares, booked_value, status, ts) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (day, int(order_id), int(trade_id), symbol, side, ref, reason, 1 if closing else 0, int(qty),
             float(booked_shares), float(booked_value), status, _now()),
        )

    def order(self, day: str, order_id: int) -> dict | None:
        rows = self._q("SELECT * FROM orders WHERE day = ? AND order_id = ?", (day, int(order_id)))
        return dict(rows[0]) if rows else None

    def orders(self, day: str | None = None, status: str | None = None) -> list[dict]:
        sql, params = "SELECT * FROM orders WHERE 1 = 1", ()
        if day:
            sql, params = sql + " AND day = ?", params + (day,)
        if status:
            sql, params = sql + " AND status = ?", params + (status,)
        return [dict(r) for r in self._q(sql + " ORDER BY rowid", params)]

    def order_booked(self, day: str, order_id: int, booked_shares: float, booked_value: float, status: str) -> None:
        if status not in ORDER_STATUSES:
            raise ValueError(status)
        self._q("UPDATE orders SET booked_shares = ?, booked_value = ?, status = ? WHERE day = ? AND order_id = ?",
                (float(booked_shares), float(booked_value), status, day, int(order_id)))

    def working_sell_shares(self, trade_id: int) -> int:
        """Shares of a trade that sell orders still working at the exchange (a MOC until the close) will sell."""
        rows = self._q(
            "SELECT COALESCE(SUM(qty - booked_shares), 0) AS sh FROM orders "
            "WHERE trade_id = ? AND side = 'SELL' AND status = 'working'", (int(trade_id),))
        return max(0, int(round(float(rows[0]["sh"] or 0.0))))

    # kv
    def get(self, key: str, default: str | None = None) -> str | None:
        rows = self._q("SELECT value FROM kv WHERE key = ?", (key,))
        return rows[0]["value"] if rows else default

    def set(self, key: str, value: str) -> None:
        self._q("INSERT INTO kv (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (key, value))
