"""Portfolio-level daily backtest of Minervini-style breakout trading.

Timeline for each trading day t (no look-ahead):
  * setups, filters and regime are taken from the close of day t-1
  * a buy-stop at the pivot fills on day t if the high reaches it (at the open if it gaps up,
    skipped if the fill would be more than `max_chase` above the pivot)
  * stops are intraday (gap-downs fill at the open); close-based exit rules decided at the close
    of day t execute at the open of day t+1
  * cash earns the 13-week T-bill rate; optional flat tax on realized gains paid each January
"""

from __future__ import annotations
from dataclasses import dataclass, field, asdict

import numpy as np
import pandas as pd


@dataclass
class Config:
    # entry
    entry_mode: str = "stop"        # "stop": buy-stop at the pivot; "close": buy at the close if confirmed
    max_chase: float = 0.05         # never pay more than pivot * (1 + max_chase)
    vol_mult: float = 1.4           # breakout volume vs 50-day average
    vol_rule: str = "none"          # "none" | "eod_exit" (sell next open if volume weak) | "oracle" (look-ahead, diagnostic)
    fail_close_exit: bool = False   # sell next open if the breakout day closes back below the pivot
    cooldown_days: int = 5          # no re-entry into a ticker for N days after an exit
    slippage: float = 0.002         # entry slippage (breakouts fill a bit above the trigger)
    exit_slippage: float = 0.001
    # stops
    stop_buffer: float = 0.005      # stop goes this far below the last contraction low
    max_stop: float = 0.08          # widest allowed initial stop
    min_stop: float = 0.03          # narrowest allowed initial stop
    skip_wide: bool = False         # skip setups that need a stop wider than max_stop (else cap it)
    be_r: float = 2.0               # move stop to break-even once a close is >= be_r * initial risk
    be_lock: float = 0.0
    # profit taking / trailing
    pt_r: float = 0.0               # sell pt_frac at +pt_r R (0 = off)
    pt_pct: float = 0.0             # or at a fixed % gain (0 = off)
    pt_frac: float = 0.5
    trail_ma: int = 50              # after trail_r, sell next open on a close below this MA (10/20/50, 0 = off)
    trail_r: float = 2.0            # gain (in R) that switches the MA trail on (0 = from day one)
    time_stop_days: int = 0         # sell next open if after N days the gain is below time_stop_gain
    time_stop_gain: float = 0.0
    regime_exit: bool = False       # sell everything next open when the regime turns off
    # sizing
    risk_per_trade: float = 0.0125  # fraction of equity lost if the initial stop is hit
    max_pos_pct: float = 0.25
    min_pos_pct: float = 0.02
    max_positions: int = 8
    # misc
    rank_by: str = "rs"             # candidate ranking when capacity is short
    cash_sweep: bool = False        # park idle cash in SPY while the market filter is on (else T-bills)
    tax_rate: float = 0.0           # flat tax on net realized gains + interest, paid each January
    start: str = "2001-01-01"
    end: str | None = None

    def to_dict(self):
        return asdict(self)


@dataclass
class Pos:
    i: int
    shares: float
    entry: float
    stop: float
    stop0: float
    risk: float
    entry_t: int
    pivot: float
    info: dict
    cost: float = 0.0               # remaining cost basis
    proceeds: float = 0.0           # realized sale proceeds so far
    shares0: float = 0.0
    partial_done: bool = False
    trail_on: bool = False
    exit_next: str = ""


def _sell(pos, px, sh, t, reason, trades, dates, tickers, last_exit=None):
    """Sell sh shares at px; returns (cash_in, realized_gain)."""
    cash_in = sh * px
    basis = pos.cost * (sh / pos.shares)
    pos.cost -= basis
    pos.shares -= sh
    pos.proceeds += cash_in
    if pos.shares <= 1e-9:
        if last_exit is not None:
            last_exit[pos.i] = t
        exit_px = pos.proceeds / pos.shares0
        r_mult = (exit_px - pos.entry) / (pos.entry - pos.stop0)
        trades.append({
            "ticker": tickers[pos.i], "entry_date": dates[pos.entry_t], "exit_date": dates[t],
            "entry": pos.entry, "exit": exit_px, "stop0": pos.stop0, "risk_pct": pos.risk,
            "shares": pos.shares0, "ret": exit_px / pos.entry - 1, "R": r_mult, "days": t - pos.entry_t,
            "reason": reason, **pos.info})
    return cash_in, cash_in - basis


def run(m: dict, s: dict, cfg: Config, initial: float = 100_000.0) -> dict:
    """m: market arrays (open/high/low/close/volume/avgvol50/sma*, dates, tickers, cash_rate).
    s: setup arrays from day t-1 logic (ok, pivot, stop_ref, score, regime, plus info fields)."""
    dates = pd.DatetimeIndex(m["dates"])
    tickers = m["tickers"]
    O, H, L, C, V = m["open"], m["high"], m["low"], m["close"], m["volume"]
    AV = m["avgvol50"]
    trail = m.get(f"sma{cfg.trail_ma}") if cfg.trail_ma else None
    ok, pivot, stop_ref, score = s["ok"], s["pivot"], s["stop_ref"], s["score"]
    regime = s["regime"]
    rate = m["cash_rate"]
    info_keys = [k for k in ("n_contr", "d1", "dlast", "base_len", "vdu", "rs") if k in s]

    t0 = int(np.searchsorted(dates, pd.Timestamp(cfg.start)))
    t1 = len(dates) if cfg.end is None else int(np.searchsorted(dates, pd.Timestamp(cfg.end), side="right"))
    cash = initial
    pos: dict[int, Pos] = {}
    last_exit: dict[int, int] = {}
    trades: list[dict] = []
    eq = np.full(len(dates), np.nan)
    gross = np.zeros(len(dates))
    npos = np.zeros(len(dates))
    realized_year = 0.0
    carry = 0.0
    taxes_paid = 0.0
    interest_total = 0.0
    last_close = np.where(np.isnan(C[t0 - 1]), np.nan, C[t0 - 1]).astype(np.float64)

    for t in range(t0, t1):
        # --- January: pay last year's tax
        if cfg.tax_rate > 0 and dates[t].year != dates[t - 1].year:
            base = realized_year + carry
            tax = cfg.tax_rate * base if base > 0 else 0.0
            carry = base if base < 0 else 0.0
            realized_year = 0.0
            if tax > 0:
                taxes_paid += tax
                cash -= tax
                if cash < 0 and pos:  # raise cash pro rata at the open
                    mv = sum(p.shares * (O[t, p.i] if O[t, p.i] == O[t, p.i] else last_close[p.i]) for p in pos.values())
                    frac = min(1.0, -cash / mv) if mv > 0 else 0.0
                    for i, p in list(pos.items()):
                        px = (O[t, i] if O[t, i] == O[t, i] else last_close[i]) * (1 - cfg.exit_slippage)
                        ci, g = _sell(p, px, p.shares * frac, t, "tax", trades, dates, tickers, last_exit)
                        cash += ci
                        realized_year += g
                        if p.shares <= 1e-9:
                            del pos[i]

        equity_prev = cash + sum(p.shares * last_close[p.i] for p in pos.values())

        # --- exits for open positions
        for i, p in list(pos.items()):
            o, h, l, c = O[t, i], H[t, i], L[t, i], C[t, i]
            if not (o == o):  # no trade today (halt / missing)
                continue
            if p.exit_next:
                ci, g = _sell(p, o * (1 - cfg.exit_slippage), p.shares, t, p.exit_next, trades, dates, tickers, last_exit)
                cash += ci
                realized_year += g
                del pos[i]
                continue
            if l <= p.stop:
                px = min(o, p.stop) * (1 - cfg.exit_slippage)
                reason = "stop" if p.stop <= p.stop0 + 1e-9 else "stop_raised"
                ci, g = _sell(p, px, p.shares, t, reason, trades, dates, tickers, last_exit)
                cash += ci
                realized_year += g
                del pos[i]
                continue
            if not p.partial_done and (cfg.pt_r > 0 or cfg.pt_pct > 0):
                tgt = p.entry * (1 + (cfg.pt_r * p.risk if cfg.pt_r > 0 else cfg.pt_pct))
                if h >= tgt:
                    px = max(o, tgt) * (1 - cfg.exit_slippage)
                    ci, g = _sell(p, px, p.shares * cfg.pt_frac, t, "target", trades, dates, tickers, last_exit)
                    cash += ci
                    realized_year += g
                    p.partial_done = True
            # close-based updates
            gain_r = (c / p.entry - 1) / p.risk
            if cfg.be_r > 0 and gain_r >= cfg.be_r:
                p.stop = max(p.stop, p.entry * (1 + cfg.be_lock))
            if trail is not None and not p.trail_on and gain_r >= cfg.trail_r:
                p.trail_on = True
            if p.trail_on and trail is not None and trail[t, i] == trail[t, i] and c < trail[t, i] and t > p.entry_t:
                p.exit_next = "trail_ma"
            if cfg.time_stop_days and t - p.entry_t >= cfg.time_stop_days and c < p.entry * (1 + cfg.time_stop_gain):
                p.exit_next = p.exit_next or "time"
            if cfg.regime_exit and not regime[t]:
                p.exit_next = p.exit_next or "regime"

        # --- entries (setups from yesterday's close)
        if regime[t - 1] and len(pos) < cfg.max_positions:
            okrow = ok[t - 1]
            with np.errstate(invalid="ignore"):
                trig = okrow & (H[t] >= pivot[t - 1])
            cand = np.flatnonzero(trig)
            if len(cand):
                cand = cand[np.argsort(-np.nan_to_num(score[t - 1, cand], nan=-1e9), kind="stable")]
                for i in cand:
                    if len(pos) >= cfg.max_positions:
                        break
                    if i in pos or t - last_exit.get(i, -10**9) <= cfg.cooldown_days:
                        continue
                    P = float(pivot[t - 1, i])
                    o, h, l, c, v = O[t, i], H[t, i], L[t, i], C[t, i], V[t, i]
                    if not (o == o):
                        continue
                    vol_ok = v >= cfg.vol_mult * AV[t - 1, i]
                    if cfg.entry_mode == "open":  # control runs: buy at the open, no pivot logic
                        fill = o * (1 + cfg.slippage)
                    elif o > P * (1 + cfg.max_chase):
                        continue
                    elif cfg.entry_mode == "close":
                        if not (P <= c <= P * (1 + cfg.max_chase)) or not vol_ok:
                            continue
                        fill = c * (1 + cfg.slippage)
                    else:
                        if cfg.vol_rule == "oracle" and not vol_ok:
                            continue
                        fill = max(o, P) * (1 + cfg.slippage)
                        if fill > P * (1 + cfg.max_chase) * (1 + cfg.slippage):
                            continue
                    stop = float(stop_ref[t - 1, i]) * (1 - cfg.stop_buffer)
                    risk = 1 - stop / fill
                    if risk > cfg.max_stop:
                        if cfg.skip_wide:
                            continue
                        stop, risk = fill * (1 - cfg.max_stop), cfg.max_stop
                    if risk < cfg.min_stop:
                        stop, risk = fill * (1 - cfg.min_stop), cfg.min_stop
                    sh = min(cfg.risk_per_trade * equity_prev / (fill - stop),
                             cfg.max_pos_pct * equity_prev / fill, cash / fill)
                    if sh * fill < cfg.min_pos_pct * equity_prev:
                        continue
                    cash -= sh * fill
                    info = {k: float(s[k][t - 1, i]) for k in info_keys}
                    p = Pos(i=i, shares=sh, entry=fill, stop=stop, stop0=stop, risk=risk, entry_t=t, pivot=P,
                            info=info, cost=sh * fill, shares0=sh)
                    pos[i] = p
                    # breakout-day checks (decided at the close, executed tomorrow)
                    if l <= stop and cfg.entry_mode != "close":
                        ci, g = _sell(p, stop * (1 - cfg.exit_slippage), p.shares, t, "stop", trades, dates, tickers, last_exit)
                        cash += ci
                        realized_year += g
                        del pos[i]
                        continue
                    if cfg.entry_mode != "close" and cfg.vol_rule == "eod_exit" and not vol_ok:
                        p.exit_next = "weak_volume"
                    if cfg.fail_close_exit and c < P:
                        p.exit_next = p.exit_next or "failed_close"

        # --- interest (or index sweep) and mark-to-market
        if cash > 0:
            if cfg.cash_sweep and regime[t - 1] and "spy_ret" in m:
                intr = cash * m["spy_ret"][t]  # idle cash parked in SPY while the market filter is on
            else:
                intr = cash * rate[t - 1]
            cash += intr
            realized_year += intr
            interest_total += intr
        last_close = np.where(np.isnan(C[t]), last_close, C[t])
        mv = sum(p.shares * last_close[p.i] for p in pos.values())
        eq[t] = cash + mv
        gross[t] = mv / eq[t] if eq[t] > 0 else 0.0
        npos[t] = len(pos)

    # liquidate at the end for trade stats (marked at last close)
    tl = t1 - 1
    for i, p in list(pos.items()):
        ci, g = _sell(p, last_close[i], p.shares, tl, "open_at_end", trades, dates, tickers, last_exit)
        realized_year += g
    final_tax = 0.0
    if cfg.tax_rate > 0:
        base = realized_year + carry
        final_tax = cfg.tax_rate * base if base > 0 else 0.0
    sl = slice(t0, t1)
    equity = pd.Series(eq[sl], index=dates[sl])
    return {
        "equity": equity,
        "gross": pd.Series(gross[sl], index=dates[sl]),
        "npos": pd.Series(npos[sl], index=dates[sl]),
        "trades": pd.DataFrame(trades),
        "taxes_paid": taxes_paid,
        "interest": interest_total,
        "final_tax": final_tax,
        "after_tax_final": equity.iloc[-1] - final_tax,
        "config": cfg.to_dict(),
    }
