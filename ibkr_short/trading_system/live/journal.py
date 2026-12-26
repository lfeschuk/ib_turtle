"""SQLite journal: events, trades, processed fills, daily equity, settings, login sessions, and the backtest twin
of every signal the bot acted on (for the end-of-day report).

Every query is parameterized.
"""
from __future__ import annotations

import sqlite3
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

_SCHEMA = """
CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT NOT NULL, level TEXT NOT NULL, kind TEXT NOT NULL,
    message TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS trades (
    id INTEGER PRIMARY KEY AUTOINCREMENT, symbol TEXT NOT NULL, entry_date TEXT NOT NULL, entry_price REAL,
    shares REAL NOT NULL, notional REAL, stop REAL, target REAL, score REAL, setups TEXT, status TEXT NOT NULL,
    exit_date TEXT, exit_price REAL, exit_reason TEXT, pnl REAL, exit_shares REAL DEFAULT 0);
CREATE TABLE IF NOT EXISTS fills (exec_id TEXT PRIMARY KEY, symbol TEXT, side TEXT, shares REAL, price REAL,
    day TEXT, role TEXT, commission REAL DEFAULT 0, trade_id INTEGER);
CREATE TABLE IF NOT EXISTS equity (day TEXT PRIMARY KEY, nlv REAL NOT NULL, adj REAL NOT NULL);
CREATE TABLE IF NOT EXISTS signals (day TEXT NOT NULL, symbol TEXT NOT NULL, score REAL, setups TEXT,
    action TEXT NOT NULL, detail TEXT, notional REAL, PRIMARY KEY (day, symbol));
CREATE TABLE IF NOT EXISTS kv (key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS sessions (sid_hash TEXT PRIMARY KEY, created REAL NOT NULL, last_seen REAL NOT NULL,
    expires REAL NOT NULL);
CREATE TABLE IF NOT EXISTS twin (
    id INTEGER PRIMARY KEY AUTOINCREMENT, day TEXT NOT NULL, symbol TEXT NOT NULL, setups TEXT, score REAL,
    kind TEXT NOT NULL, note TEXT, exp_ret REAL, shares REAL, plan_price REAL, fee_rate REAL, trade_id INTEGER,
    status TEXT NOT NULL DEFAULT 'waiting', close_ok INTEGER,
    m_close REAL, m_entry REAL, m_stop REAL, m_target REAL, m_mark REAL, m_borrow REAL DEFAULT 0, m_last_day TEXT,
    m_exit_day TEXT, m_exit REAL, m_reason TEXT,
    a_mark REAL, a_borrow REAL DEFAULT 0, a_last_day TEXT, a_done INTEGER DEFAULT 0,
    UNIQUE (day, symbol));
CREATE TABLE IF NOT EXISTS edge_daily (
    day TEXT PRIMARY KEY, actual REAL, theory REAL NOT NULL, expected REAL NOT NULL, var REAL NOT NULL,
    missed REAL NOT NULL, n_open INTEGER, n_closed INTEGER);
"""

# Columns added after the first release; older databases get them on startup.
_MIGRATIONS = (("trades", "exit_shares", "REAL DEFAULT 0"), ("fills", "commission", "REAL DEFAULT 0"),
               ("fills", "trade_id", "INTEGER"), ("trades", "tier", "TEXT"), ("trades", "bet_frac", "REAL"),
               ("trades", "kelly_mult", "REAL"), ("signals", "tier", "TEXT"),
               # Borrow fee of a short, booked as the backtest engine charges it (see BotService._accrue_borrow):
               # dollars booked so far, the annual rate fixed at entry, the last day booked, and the short's market
               # value at the last close (what the next night is charged on). `pnl` stays gross of the fee.
               ("trades", "borrow_fee", "REAL DEFAULT 0"), ("trades", "borrow_rate", "REAL"),
               ("trades", "borrow_day", "TEXT"), ("trades", "borrow_base", "REAL"),
               # A split while the short was open (see Journal.apply_split): the price ratio applied to the row
               # (15 = 1-for-15 reverse split; NULL = never split) and the P&L dollars booked for the fractional
               # share the broker settled in cash (already inside `pnl`).
               ("trades", "split_ratio", "REAL"), ("trades", "split_cash", "REAL DEFAULT 0"))

# Strategy tiers of the combined bot: the 100%+ gap short (S3a / S5b / I3b) and the D2 short.
TIER_GAP = "GAP"
TIER_D2 = "D2"
TIERS = (TIER_GAP, TIER_D2)


def tier_of(setups: str | None) -> str:
    """Tier from a setups string such as "S5b" or "D2"."""
    return TIER_D2 if "D2" in (setups or "").split("+") else TIER_GAP

# Twin columns the service may update (column names come only from this list, never from input).
_TWIN_UPDATABLE = frozenset((
    "kind", "note", "shares", "trade_id", "status", "close_ok", "m_close", "m_entry", "m_stop", "m_target", "m_mark",
    "m_borrow", "m_last_day", "m_exit_day", "m_exit", "m_reason", "a_mark", "a_borrow", "a_last_day", "a_done"))
_TWIN_KINDS = ("pending", "taken", "missed", "shadow")
_TWIN_STATUSES = ("waiting", "open", "closed", "void")


class Journal:
    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        self._db = sqlite3.connect(str(path), check_same_thread=False, isolation_level=None)
        self._db.row_factory = sqlite3.Row
        self._lock = threading.Lock()
        with self._lock:
            self._db.execute("PRAGMA journal_mode = WAL")
            self._db.execute("PRAGMA synchronous = NORMAL")
            self._db.executescript(_SCHEMA)
            for table, column, decl in _MIGRATIONS:  # constants, not user input
                cols = {r["name"] for r in self._db.execute(f"PRAGMA table_info({table})")}
                if column not in cols:
                    self._db.execute(f"ALTER TABLE {table} ADD COLUMN {column} {decl}")
            for table in ("trades", "signals"):  # constants; tag rows written before the tier column existed
                self._db.execute(f"UPDATE {table} SET tier = CASE WHEN ('+' || COALESCE(setups, '') || '+') "
                                 f"LIKE '%+D2+%' THEN ? ELSE ? END WHERE tier IS NULL", (TIER_D2, TIER_GAP))
        path.chmod(0o600)

    def _q(self, sql: str, params: tuple = ()) -> list[sqlite3.Row]:
        with self._lock:
            return self._db.execute(sql, params).fetchall()

    def _insert(self, sql: str, params: tuple) -> int:
        with self._lock:
            return int(self._db.execute(sql, params).lastrowid)

    def reset(self) -> None:
        with self._lock:
            for table in ("events", "trades", "fills", "equity", "signals", "twin", "edge_daily"):
                self._db.execute(f"DELETE FROM {table}")  # table names are constants, not user input

    # events
    def event(self, level: str, kind: str, message: str) -> None:
        ts = datetime.now(timezone.utc).isoformat(timespec="seconds")
        self._q("INSERT INTO events (ts, level, kind, message) VALUES (?, ?, ?, ?)", (ts, level, kind, message))

    def events(self, limit: int = 100) -> list[dict]:
        rows = self._q("SELECT ts, level, kind, message FROM events ORDER BY id DESC LIMIT ?", (int(limit),))
        return [dict(r) for r in rows]

    # trades (a short can fill in several executions; they are merged into one trade)
    def record_entry_fill(self, symbol: str, day: str, price: float, shares: float, plan: dict) -> tuple[int, float, bool]:
        """Add a short-sale execution. Returns (trade id, total shares, whether this opened a new trade)."""
        rows = self._q("SELECT id, entry_price, shares FROM trades WHERE symbol = ? AND entry_date = ? AND status = 'open' "
                       "ORDER BY id DESC LIMIT 1", (symbol, day))
        if rows:
            r = rows[0]
            total = r["shares"] + shares
            vwap = (r["entry_price"] * r["shares"] + price * shares) / total if total > 0 else price
            self._q("UPDATE trades SET shares = ?, entry_price = ? WHERE id = ?", (total, vwap, r["id"]))
            return int(r["id"]), float(total), False
        setups = plan.get("setups", "")
        tier = plan.get("tier") if plan.get("tier") in TIERS else tier_of(setups)
        trade_id = self._insert(
            "INSERT INTO trades (symbol, entry_date, entry_price, shares, notional, stop, target, score, setups, status, "
            "exit_shares, tier, bet_frac, kelly_mult, borrow_fee, borrow_rate, borrow_day) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'open', 0, ?, ?, ?, 0, ?, ?)",
            (symbol, day, price, shares, plan.get("notional", price * shares), plan.get("stop"), plan.get("target"),
             plan.get("score"), setups, tier, plan.get("bet_frac"), plan.get("kelly_mult"), plan.get("borrow_rate"),
             day))
        return trade_id, float(shares), True

    def record_exit_fill(self, symbol: str, day: str, price: float, shares: float, reason: str) -> dict | None:
        """Add a buy-to-cover execution to the open trade; the trade closes when every share is bought back."""
        rows = self._q("SELECT id, entry_price, shares, exit_shares, exit_price, pnl, exit_reason, tier FROM trades "
                       "WHERE symbol = ? AND status = 'open' ORDER BY id LIMIT 1", (symbol,))
        if not rows:
            return None
        r = rows[0]
        done = r["exit_shares"] or 0.0
        take = min(shares, max(r["shares"] - done, 0.0))
        if take <= 0:
            return None
        new_done = done + take
        exit_price = ((r["exit_price"] or 0.0) * done + price * take) / new_done
        pnl = (r["pnl"] or 0.0) + (r["entry_price"] - price) * take if r["entry_price"] else None
        closed = new_done >= r["shares"] - 1e-6
        first_reason = r["exit_reason"] or reason
        self._q("UPDATE trades SET exit_shares = ?, exit_price = ?, pnl = ?, exit_reason = ?, status = ?, exit_date = ? "
                "WHERE id = ?", (new_done, exit_price, pnl, first_reason, "closed" if closed else "open",
                                 day if closed else None, r["id"]))
        return {"id": int(r["id"]), "symbol": symbol, "pnl": pnl, "reason": first_reason, "closed": closed,
                "covered": new_done, "shares": r["shares"], "tier": r["tier"] or TIER_GAP}

    def add_borrow_fee(self, trade_id: int, fee: float, day: str) -> None:
        """Book `fee` dollars of borrow on a trade and remember `day` as the last day booked."""
        self._q("UPDATE trades SET borrow_fee = COALESCE(borrow_fee, 0) + ?, borrow_day = ? WHERE id = ?",
                (fee, day, trade_id))

    def set_borrow_base(self, trade_id: int, base: float) -> None:
        """Market value ($) of the short at the last close: what the next night's borrow fee is charged on."""
        self._q("UPDATE trades SET borrow_base = ? WHERE id = ?", (base, trade_id))

    def set_brackets(self, trade_id: int, stop: float, target: float) -> None:
        """Update an open trade's recorded stop and target prices after re-pegging to the actual fill price."""
        self._q("UPDATE trades SET stop = ?, target = ? WHERE id = ? AND status = 'open'",
                (stop, target, trade_id))

    def apply_split(self, trade_id: int, ratio: float, broker_shares: float, cash_pnl: float = 0.0) -> dict | None:
        """Rewrite an OPEN trade to post-split terms. `ratio` = new price / old price (15 for a 1-for-15 reverse
        split, 0.5 for a 2-for-1 split); `broker_shares` = the shares the broker now shows short; `cash_pnl` = P&L
        dollars on the fractional share the broker settled in cash (there is no execution for it), added to `pnl`.

        Entry, stop, target and the average cover price so far are multiplied by the ratio; the shares already
        bought back are divided by it (so the P&L booked on them is unchanged); the open shares become the broker's
        count; the borrow base (dollars) shrinks by the fraction that was cashed out. The backtest twin of the trade
        moves to the same terms. One transaction. Returns {"old": row, "new": row}, or None if the trade is not open.
        """
        ratio, broker_shares = float(ratio or 0.0), abs(float(broker_shares or 0.0))
        with self._lock:
            row = self._db.execute("SELECT * FROM trades WHERE id = ? AND status = 'open'", (trade_id,)).fetchone()
            if row is None or ratio <= 0 or broker_shares <= 0:
                return None
            old = dict(row)
            done_old = old["exit_shares"] or 0.0
            open_old = old["shares"] - done_old
            kept = broker_shares * ratio / open_old if open_old > 0 else 1.0     # part of the open short still there
            mul = lambda v: v * ratio if v is not None else None
            target = old["target"] * ratio if old["target"] is not None and old["target"] > 0 else old["target"]
            pnl = (old["pnl"] or 0.0) + cash_pnl if (old["pnl"] is not None or cash_pnl) else None
            self._db.execute("BEGIN")
            try:
                self._db.execute(
                    "UPDATE trades SET shares = ?, exit_shares = ?, entry_price = ?, stop = ?, target = ?, "
                    "exit_price = ?, pnl = ?, borrow_base = ?, split_ratio = ?, split_cash = ? WHERE id = ?",
                    (broker_shares + done_old / ratio, done_old / ratio, mul(old["entry_price"]), mul(old["stop"]),
                     target, mul(old["exit_price"]), pnl,
                     old["borrow_base"] * kept if old["borrow_base"] is not None else None,
                     (old["split_ratio"] or 1.0) * ratio, (old["split_cash"] or 0.0) + cash_pnl, trade_id))
                self._db.execute(
                    "UPDATE twin SET shares = shares / ?, plan_price = plan_price * ?, m_close = m_close * ?, "
                    "m_entry = m_entry * ?, m_stop = m_stop * ?, m_mark = m_mark * ?, a_mark = a_mark * ?, "
                    "m_target = CASE WHEN m_target > 0 THEN m_target * ? ELSE m_target END "
                    "WHERE trade_id = ? AND status IN ('waiting', 'open')", (ratio,) * 8 + (trade_id,))
                self._db.execute("COMMIT")
            except Exception:
                self._db.execute("ROLLBACK")
                raise
            new = dict(self._db.execute("SELECT * FROM trades WHERE id = ?", (trade_id,)).fetchone())
        return {"old": old, "new": new}

    def open_trades(self) -> list[dict]:
        return [dict(r) for r in self._q("SELECT * FROM trades WHERE status = 'open' ORDER BY id")]

    def recent_trades(self, limit: int = 50) -> list[dict]:
        return [dict(r) for r in self._q("SELECT * FROM trades ORDER BY id DESC LIMIT ?", (int(limit),))]

    def trades_by_id(self) -> dict[int, dict]:
        return {int(r["id"]): dict(r) for r in self._q("SELECT * FROM trades")}

    def last_exit_date(self, symbol: str) -> str | None:
        rows = self._q("SELECT MAX(exit_date) AS d FROM trades WHERE symbol = ? AND status = 'closed'", (symbol,))
        return rows[0]["d"] if rows else None

    def trades_since(self, day: str) -> list[dict]:
        rows = self._q("SELECT * FROM trades WHERE entry_date >= ? ORDER BY entry_date, id", (day,))
        return [dict(r) for r in rows]

    def tier_summary(self, since: str = "0000-01-01") -> list[dict]:
        """Per tier since a day: close orders sent, filled, not filled, and the results of the filled shorts."""
        out = {t: {"tier": t, "signals": 0, "placed": 0, "would_place": 0, "skipped": 0, "not_filled": 0,
                   "filled": 0, "open": 0, "closed": 0, "wins": 0, "pnl": 0.0, "avg_bet_frac": None}
               for t in TIERS}
        for r in self._q("SELECT tier, action, COUNT(*) AS n FROM signals WHERE day >= ? GROUP BY tier, action",
                         (since,)):
            row = out.get(r["tier"] or TIER_GAP)
            if row is None:
                continue
            row["signals"] += r["n"]
            key = {"placed": "placed", "would place": "would_place", "skipped": "skipped"}.get(r["action"])
            if key:
                row[key] += r["n"]
        for r in self._q("SELECT setups FROM twin WHERE day >= ? AND kind = 'missed' AND note = 'entry not filled'",
                         (since,)):
            out[tier_of(r["setups"])]["not_filled"] += 1
        for r in self._q("SELECT tier, COUNT(*) AS n, SUM(status = 'open') AS n_open, SUM(status = 'closed') AS n_closed, "
                         "SUM(status = 'closed' AND pnl > 0) AS wins, COALESCE(SUM(CASE WHEN status = 'closed' "
                         "THEN pnl END), 0) AS pnl, AVG(bet_frac) AS f FROM trades WHERE entry_date >= ? GROUP BY tier",
                         (since,)):
            row = out.get(r["tier"] or TIER_GAP)
            if row is None:
                continue
            row.update(filled=int(r["n"]), open=int(r["n_open"] or 0), closed=int(r["n_closed"] or 0),
                       wins=int(r["wins"] or 0), pnl=float(r["pnl"]), avg_bet_frac=r["f"])
        return [out[t] for t in TIERS]

    def realized_pnl_since(self, day: str) -> float:
        """Closed-trade P&L before borrow fees (the `pnl` column). The ledger uses `realized_net_since`."""
        rows = self._q("SELECT COALESCE(SUM(pnl), 0) AS p FROM trades WHERE status = 'closed' AND exit_date >= ?",
                       (day,))
        return float(rows[0]["p"])

    def realized_net_since(self, day: str) -> float:
        """Closed-trade P&L less the borrow fees booked on those trades (0 for trades closed before fees were kept)."""
        rows = self._q("SELECT COALESCE(SUM(COALESCE(pnl, 0) - COALESCE(borrow_fee, 0)), 0) AS p FROM trades "
                       "WHERE status = 'closed' AND exit_date >= ?", (day,))
        return float(rows[0]["p"])

    def open_borrow_fees(self) -> float:
        """Borrow fees booked so far on the shorts that are still open."""
        rows = self._q("SELECT COALESCE(SUM(borrow_fee), 0) AS f FROM trades WHERE status = 'open'")
        return float(rows[0]["f"])

    # fills (each broker execution is processed once)
    def fill_seen(self, exec_id: str) -> bool:
        return bool(self._q("SELECT 1 FROM fills WHERE exec_id = ?", (exec_id,)))

    def record_fill(self, exec_id: str, symbol: str, side: str, shares: float, price: float, day: str,
                    role: str, commission: float = 0.0, trade_id: int | None = None) -> None:
        self._q("INSERT OR IGNORE INTO fills (exec_id, symbol, side, shares, price, day, role, commission, trade_id) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)", (exec_id, symbol, side, shares, price, day, role, commission,
                                                       trade_id))

    def set_fill_commission(self, exec_id: str, commission: float) -> None:
        """IBKR reports commissions a moment after the execution, so they are filled in later."""
        self._q("UPDATE fills SET commission = ? WHERE exec_id = ?", (commission, exec_id))

    def commissions_by_trade(self) -> dict[int, float]:
        rows = self._q("SELECT trade_id, COALESCE(SUM(commission), 0) AS c FROM fills WHERE trade_id IS NOT NULL "
                       "GROUP BY trade_id")
        return {int(r["trade_id"]): float(r["c"]) for r in rows}

    # backtest twin of each signal the bot acted on
    def twin_add(self, day: str, symbol: str, setups: str, score: float, kind: str, note: str, exp_ret: float | None,
                 shares: float, plan_price: float, fee_rate: float | None) -> None:
        if kind not in _TWIN_KINDS:
            raise ValueError(kind)
        self._q("INSERT INTO twin (day, symbol, setups, score, kind, note, exp_ret, shares, plan_price, fee_rate, status) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'waiting') ON CONFLICT(day, symbol) DO NOTHING",
                (day, symbol, setups, score, kind, note, exp_ret, shares, plan_price, fee_rate))

    def twin_link_fill(self, day: str, symbol: str, trade_id: int, shares: float) -> None:
        self._q("UPDATE twin SET kind = 'taken', note = '', trade_id = ?, shares = ? WHERE day = ? AND symbol = ? "
                "AND kind IN ('pending', 'taken', 'missed')", (trade_id, shares, day, symbol))

    def twin_update(self, twin_id: int, **fields) -> None:
        cols = [c for c in fields if c in _TWIN_UPDATABLE]
        if not cols:
            return
        sets = ", ".join(f"{c} = ?" for c in cols)  # column names from the allow-list above
        self._q(f"UPDATE twin SET {sets} WHERE id = ?", tuple(fields[c] for c in cols) + (twin_id,))

    def twin_rows(self, kinds: tuple[str, ...] = _TWIN_KINDS, statuses: tuple[str, ...] = _TWIN_STATUSES,
                  day: str | None = None) -> list[dict]:
        kinds = tuple(k for k in kinds if k in _TWIN_KINDS)
        statuses = tuple(s for s in statuses if s in _TWIN_STATUSES)
        if not kinds or not statuses:
            return []
        sql = (f"SELECT * FROM twin WHERE kind IN ({','.join('?' * len(kinds))}) "
               f"AND status IN ({','.join('?' * len(statuses))})")
        params: tuple = kinds + statuses
        if day is not None:
            sql += " AND day = ?"
            params += (day,)
        return [dict(r) for r in self._q(sql + " ORDER BY id", params)]

    def twin_active(self) -> list[dict]:
        """Rows the end-of-day update still has to move forward."""
        return [dict(r) for r in self._q("SELECT * FROM twin WHERE kind != 'pending' AND (status IN ('waiting', 'open') "
                                         "OR (kind = 'taken' AND status = 'closed' AND a_done = 0)) ORDER BY id")]

    def twin_last_exit(self, symbol: str) -> str | None:
        rows = self._q("SELECT MAX(m_exit_day) AS d FROM twin WHERE symbol = ? AND kind = 'shadow' AND status = 'closed'",
                       (symbol,))
        return rows[0]["d"] if rows else None

    # end-of-day report snapshots (cumulative values in dollars)
    def edge_upsert(self, day: str, actual: float | None, theory: float, expected: float, var: float, missed: float,
                    n_open: int, n_closed: int) -> None:
        self._q("INSERT INTO edge_daily (day, actual, theory, expected, var, missed, n_open, n_closed) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT(day) DO UPDATE SET actual = excluded.actual, "
                "theory = excluded.theory, expected = excluded.expected, var = excluded.var, missed = excluded.missed, "
                "n_open = excluded.n_open, n_closed = excluded.n_closed",
                (day, actual, theory, expected, var, missed, n_open, n_closed))

    def edge_series(self, limit: int = 400) -> list[dict]:
        rows = self._q("SELECT * FROM (SELECT * FROM edge_daily ORDER BY day DESC LIMIT ?) ORDER BY day", (int(limit),))
        return [dict(r) for r in rows]

    # equity
    def record_equity(self, day: str, nlv: float, adj: float) -> None:
        self._q("INSERT INTO equity (day, nlv, adj) VALUES (?, ?, ?) ON CONFLICT(day) DO UPDATE SET nlv = excluded.nlv,"
                " adj = excluded.adj", (day, nlv, adj))

    def equity(self, limit: int = 400) -> list[dict]:
        rows = self._q("SELECT day, nlv, adj FROM (SELECT * FROM equity ORDER BY day DESC LIMIT ?) ORDER BY day",
                       (int(limit),))
        return [dict(r) for r in rows]

    def peak_adj_since(self, day: str) -> float | None:
        rows = self._q("SELECT MAX(adj) AS p FROM equity WHERE day >= ?", (day,))
        return rows[0]["p"] if rows and rows[0]["p"] is not None else None

    def last_equity_before(self, day: str) -> dict | None:
        rows = self._q("SELECT day, nlv, adj FROM equity WHERE day < ? ORDER BY day DESC LIMIT 1", (day,))
        return dict(rows[0]) if rows else None

    def first_equity_since(self, day: str) -> dict | None:
        rows = self._q("SELECT day, nlv, adj FROM equity WHERE day >= ? ORDER BY day LIMIT 1", (day,))
        return dict(rows[0]) if rows else None

    # signals
    def record_signal(self, day: str, symbol: str, score: float, setups: str, action: str, detail: str,
                      notional: float) -> None:
        self._q("INSERT INTO signals (day, symbol, score, setups, action, detail, notional, tier) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)"
                " ON CONFLICT(day, symbol) DO UPDATE SET score = excluded.score, setups = excluded.setups,"
                " action = excluded.action, detail = excluded.detail, notional = excluded.notional,"
                " tier = excluded.tier",
                (day, symbol, score, setups, action, detail, notional, tier_of(setups)))

    def signals(self, day: str) -> list[dict]:
        rows = self._q("SELECT symbol, score, setups, tier, action, detail, notional FROM signals WHERE day = ? "
                       "ORDER BY score DESC", (day,))
        return [dict(r) for r in rows]

    def last_signal_day(self) -> str | None:
        rows = self._q("SELECT MAX(day) AS d FROM signals")
        return rows[0]["d"] if rows else None

    # settings
    def get(self, key: str, default: str | None = None) -> str | None:
        rows = self._q("SELECT value FROM kv WHERE key = ?", (key,))
        return rows[0]["value"] if rows else default

    def set(self, key: str, value: str) -> None:
        self._q("INSERT INTO kv (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (key, value))

    # sessions (only a hash of the session token is stored)
    def add_session(self, sid_hash: str, lifetime_s: float) -> None:
        now = time.time()
        self._q("INSERT INTO sessions (sid_hash, created, last_seen, expires) VALUES (?, ?, ?, ?)",
                (sid_hash, now, now, now + lifetime_s))

    def get_session(self, sid_hash: str) -> dict | None:
        rows = self._q("SELECT sid_hash, created, last_seen, expires FROM sessions WHERE sid_hash = ?", (sid_hash,))
        return dict(rows[0]) if rows else None

    def touch_session(self, sid_hash: str) -> None:
        self._q("UPDATE sessions SET last_seen = ? WHERE sid_hash = ?", (time.time(), sid_hash))

    def delete_session(self, sid_hash: str) -> None:
        self._q("DELETE FROM sessions WHERE sid_hash = ?", (sid_hash,))

    def delete_all_sessions(self) -> None:
        self._q("DELETE FROM sessions")

    def purge_sessions(self, idle_s: float) -> None:
        now = time.time()
        self._q("DELETE FROM sessions WHERE expires < ? OR last_seen < ?", (now, now - idle_s))
