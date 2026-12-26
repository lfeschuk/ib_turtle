"""Pure, deterministic rules for the ZAB intraday noise-area breakout module (Zarattini, Aziz & Barbon 2024).

Signal is computed on QQQ 1-minute RTH bars and executed with 3x ETFs:
  - Long signal  -> BUY TQQQ (no borrow)
  - Short signal -> BUY SQQQ (no borrow)
  - Flat at the close via MOC order submitted at 15:49 ET (or 12:49 ET on 13:00 early-close half-days).
"""
from __future__ import annotations

import math
from dataclasses import dataclass

DEFAULT_CHECKPOINTS: tuple[str, ...] = (
    "10:00", "10:30", "11:00", "11:30",
    "12:00", "12:30", "13:00", "13:30",
    "14:00", "14:30", "15:00", "15:30",
)


def _f(x) -> bool:
    return isinstance(x, (int, float)) and not isinstance(x, bool) and math.isfinite(x)


def hm_to_minute(hm: str) -> int:
    """Convert 'HH:MM' (24-hour ET) to minute-of-day (e.g. '09:30' -> 570, '10:00' -> 600)."""
    h, m = hm.strip().split(":")
    return int(h) * 60 + int(m)


def checkpoint_bar_minute(checkpoint_hm: str) -> int:
    """The price 'at 10:00' is the close of the 1-minute bar starting at 09:59 (minute 599)."""
    return hm_to_minute(checkpoint_hm) - 1


def active_checkpoints_for_close(
    close_minute: int = 960,
    checkpoints: tuple[str, ...] = DEFAULT_CHECKPOINTS,
    no_entry_at: tuple[str, ...] = ("15:30",),
) -> tuple[list[str], set[str]]:
    """Return (active_checkpoints, no_entry_set) for a session closing at `close_minute` (960 = 16:00, 780 = 13:00).
    On half-days (13:00 close), checkpoints run through 12:30 and the final checkpoint (12:30) is exit-only."""
    active = [ck for ck in checkpoints if hm_to_minute(ck) <= close_minute - 30]
    no_entry = set(no_entry_at)
    if active:
        no_entry.add(active[-1])
    return active, no_entry


@dataclass
class QQQMinuteBar:
    minute: int      # minute-of-day in ET (570 = 09:30 .. 959 = 15:59)
    open: float
    high: float
    low: float
    close: float
    volume: float


def extract_session_summary(
    bars: list[QQQMinuteBar],
    checkpoints: tuple[str, ...] = DEFAULT_CHECKPOINTS,
) -> dict | None:
    """Extract {open_px, close_px, ck_closes: {ck: px}} from a session's 1-minute RTH bars.
    Returns None if the 09:30 open bar is missing or empty."""
    if not bars:
        return None
    by_min = {b.minute: b for b in bars if _f(b.open) and _f(b.close) and b.close > 0}
    open_bar = by_min.get(570)
    if open_bar is None or open_bar.open <= 0:
        return None
    last_bar = max(by_min.values(), key=lambda b: b.minute)
    ck_closes: dict[str, float] = {}
    for ck in checkpoints:
        target_min = checkpoint_bar_minute(ck)
        b = by_min.get(target_min)
        if b is None:
            # Fallback to the latest bar at or before target_min within the same half-hour window
            prior = [x for m, x in by_min.items() if target_min - 5 <= m <= target_min]
            if prior:
                b = max(prior, key=lambda x: x.minute)
        if b is not None and _f(b.close) and b.close > 0:
            ck_closes[ck] = float(b.close)
    return {
        "open_px": float(open_bar.open),
        "close_px": float(last_bar.close),
        "ck_closes": ck_closes,
    }


def compute_sigma_table(
    prior_sessions: list[dict],
    lookback_days: int = 14,
    checkpoints: tuple[str, ...] = DEFAULT_CHECKPOINTS,
) -> dict[str, float] | None:
    """Compute sigma[k] = mean(|Close(d, k) / Open_d - 1|) over the last `lookback_days` sessions (excluding today).
    Returns None if fewer than `lookback_days` valid prior sessions are available."""
    if len(prior_sessions) < lookback_days:
        return None
    recent = prior_sessions[-lookback_days:]
    sigmas: dict[str, float] = {}
    for ck in checkpoints:
        moves: list[float] = []
        for sess in recent:
            open_d = sess.get("open_px")
            ck_map = sess.get("ck_closes") or {}
            ck_px = ck_map.get(ck)
            if _f(open_d) and open_d > 0 and _f(ck_px) and ck_px > 0:
                moves.append(abs(float(ck_px) / float(open_d) - 1.0))
        if not moves:
            return None
        sigmas[ck] = float(sum(moves) / len(moves))
    return sigmas


def compute_vwap_through(bars: list[QQQMinuteBar], checkpoint_hm: str) -> tuple[float | None, float | None, float | None]:
    """Return (open_d, price_at_k, vwap_at_k) from today's 1-minute RTH bars 09:30..checkpoint_hm.
    Bar k ends at minute = hm_to_minute(checkpoint_hm) - 1 (e.g. 09:59 for 10:00)."""
    target_min = checkpoint_bar_minute(checkpoint_hm)
    sub = [b for b in bars if 570 <= b.minute <= target_min and _f(b.close) and b.close > 0]
    if not sub:
        return None, None, None
    sub.sort(key=lambda b: b.minute)
    open_bar = next((b for b in sub if b.minute == 570), sub[0])
    open_d = float(open_bar.open) if _f(open_bar.open) and open_bar.open > 0 else None
    last_bar = sub[-1]
    if last_bar.minute < target_min - 5:
        return open_d, None, None
    price_k = float(last_bar.close)
    pv = 0.0
    vv = 0.0
    for b in sub:
        vol = float(b.volume) if _f(b.volume) and b.volume > 0 else 0.0
        tp = (float(b.high) + float(b.low) + float(b.close)) / 3.0
        pv += tp * vol
        vv += vol
    vwap_k = (pv / vv) if vv > 0 else price_k
    return open_d, price_k, float(vwap_k)


def evaluate_checkpoint(
    pos: str,
    qqq_price: float,
    open_d: float,
    prev_close_d: float,
    sigma_k: float,
    vwap_k: float,
    band_mult: float = 1.0,
    allow_entry: bool = True,
) -> dict:
    """Evaluate ZAB rules at checkpoint k:
      1) Exits first:
         if pos == 'LONG'  and P < max(UB, VWAP): exit long
         if pos == 'SHORT' and P > min(LB, VWAP): exit short
      2) Entries (when allow_entry is True):
         if pos == 'FLAT':
             if P > UB:   enter LONG  (buy TQQQ)
             elif P < LB: enter SHORT (buy SQQQ)
      3) If an exit and a same-direction re-entry trigger at the same checkpoint (price between UB and VWAP),
         stay in the position.
    """
    pos = (pos or "FLAT").upper()
    eff_sigma = float(sigma_k) * float(band_mult)
    ub = max(float(open_d), float(prev_close_d)) * (1.0 + eff_sigma)
    lb = min(float(open_d), float(prev_close_d)) * (1.0 - eff_sigma)
    long_stop = max(ub, float(vwap_k))
    short_stop = min(lb, float(vwap_k))

    want_exit = False
    exit_reason = ""
    if pos == "LONG" and qqq_price < long_stop:
        want_exit = True
        exit_reason = f"P {qqq_price:.2f} < max(UB {ub:.2f}, VWAP {vwap_k:.2f})"
    elif pos == "SHORT" and qqq_price > short_stop:
        want_exit = True
        exit_reason = f"P {qqq_price:.2f} > min(LB {lb:.2f}, VWAP {vwap_k:.2f})"

    want_entry = "FLAT"
    entry_reason = ""
    if allow_entry:
        if qqq_price > ub:
            want_entry = "LONG"
            entry_reason = f"P {qqq_price:.2f} > UB {ub:.2f}"
        elif qqq_price < lb:
            want_entry = "SHORT"
            entry_reason = f"P {qqq_price:.2f} < LB {lb:.2f}"

    # Same-direction hold rule: if exit and same-direction re-entry both trigger at this checkpoint, stay in position
    if want_exit and want_entry == pos:
        return {
            "ub": ub,
            "lb": lb,
            "long_stop": long_stop,
            "short_stop": short_stop,
            "exit": False,
            "enter": None,
            "pos_after": pos,
            "action": "HOLD_SAME_DIR",
            "reason": f"exit & {pos} re-entry both triggered ({entry_reason}); staying in {pos}",
        }

    if want_exit and want_entry in ("LONG", "SHORT") and want_entry != pos:
        return {
            "ub": ub,
            "lb": lb,
            "long_stop": long_stop,
            "short_stop": short_stop,
            "exit": True,
            "enter": want_entry,
            "pos_after": want_entry,
            "action": f"REVERSE_TO_{want_entry}",
            "reason": f"{exit_reason} -> {entry_reason}",
        }

    if want_exit:
        return {
            "ub": ub,
            "lb": lb,
            "long_stop": long_stop,
            "short_stop": short_stop,
            "exit": True,
            "enter": None,
            "pos_after": "FLAT",
            "action": f"EXIT_{pos}",
            "reason": exit_reason,
        }

    if pos == "FLAT" and want_entry in ("LONG", "SHORT"):
        return {
            "ub": ub,
            "lb": lb,
            "long_stop": long_stop,
            "short_stop": short_stop,
            "exit": False,
            "enter": want_entry,
            "pos_after": want_entry,
            "action": f"ENTER_{want_entry}",
            "reason": entry_reason,
        }

    return {
        "ub": ub,
        "lb": lb,
        "long_stop": long_stop,
        "short_stop": short_stop,
        "exit": False,
        "enter": None,
        "pos_after": pos,
        "action": "HOLD" if pos != "FLAT" else "NONE",
        "reason": "inside band" if pos == "FLAT" else f"holding {pos}",
    }


def disaster_stop_slot(minute_of_day: int, check_minutes: int = 5, close_minute: int = 960,
                       checkpoints: tuple[str, ...] = DEFAULT_CHECKPOINTS) -> int | None:
    """The disaster-stop check that is due at `minute_of_day` (ET), or None when none is.

    Checks fall on the clock marks every `check_minutes` between the open and the close (09:35, 09:40, ...), except
    the half-hour checkpoints that are active today: there the normal exit rule decides, as in the backtest
    (rebacktest/zab_stop.py). The returned number names the mark, so that a caller runs each check once.
    """
    step = max(1, int(check_minutes))
    if not (570 < int(minute_of_day) < int(close_minute)):
        return None
    slot = int(minute_of_day) // step
    mark = slot * step
    if mark <= 570:
        return None
    active, _ = active_checkpoints_for_close(close_minute, checkpoints, ())
    if mark in {hm_to_minute(ck) for ck in active}:
        return None
    return slot


def evaluate_disaster_stop(entry_px: float, price: float, stop_pct: float) -> dict:
    """Disaster stop on the 3x fund ZAB holds (TQQQ for a long signal, SQQQ for a short one; both are bought).

    loss = 1 - price / entry price of the trade. The stop is hit when loss >= stop_pct. stop_pct <= 0 switches it
    off; a missing or invalid price never triggers it.
    """
    if not (_f(stop_pct) and stop_pct > 0 and _f(entry_px) and entry_px > 0 and _f(price) and price > 0):
        return {"hit": False, "loss": None, "reason": ""}
    loss = 1.0 - float(price) / float(entry_px)
    hit = loss >= float(stop_pct) - 1e-12
    return {
        "hit": hit,
        "loss": loss,
        "reason": f"loss {loss:.1%} >= {float(stop_pct):.0%} (price {float(price):.2f}, entry {float(entry_px):.2f})" if hit else "",
    }


def size_zab_entry(
    nlv: float,
    init_margin_req: float,
    maint_margin_req: float,
    margin_rate: float,
    ask_price: float,
    target_pct_nlv: float = 0.60,
    entry_init_cap: float = 0.90,
    entry_maint_cap: float = 0.80,
    min_trade_pct_nlv: float = 0.002,
    lookahead_maint_req: float | None = None,
    lookahead_block_maint: float = 0.88,
    guard_halted: bool = False,
) -> dict:
    """Section 5.1 ZAB entry sizing formula:
      target      = 0.80 * NLV
      room_init   = (0.90 * NLV - IM) / m
      room_maint  = (0.80 * NLV - MM) / m
      ZAB_dollars = max(0, min(target, room_init, room_maint))
      if ZAB_dollars < 0.002 * NLV: skip
      shares      = floor(ZAB_dollars / ask)
    """
    if guard_halted:
        return {"shares": 0, "dollars": 0.0, "pct_nlv": 0.0, "skipped_reason": "guard halted new ZAB entries today"}
    if not (_f(nlv) and nlv > 0 and _f(ask_price) and ask_price > 0):
        return {"shares": 0, "dollars": 0.0, "pct_nlv": 0.0, "skipped_reason": "invalid NLV or ask price"}
    im = max(0.0, float(init_margin_req) if _f(init_margin_req) else 0.0)
    mm = max(0.0, float(maint_margin_req) if _f(maint_margin_req) else 0.0)
    m = float(margin_rate) if (_f(margin_rate) and margin_rate > 0.05) else 0.75

    if mm / nlv > entry_maint_cap + 1e-9:
        return {"shares": 0, "dollars": 0.0, "pct_nlv": 0.0,
                "skipped_reason": f"maint {mm / nlv:.1%} > {entry_maint_cap:.0%} cap"}
    if _f(lookahead_maint_req) and (float(lookahead_maint_req) / nlv) > lookahead_block_maint:
        return {"shares": 0, "dollars": 0.0, "pct_nlv": 0.0,
                "skipped_reason": f"lookahead maint {float(lookahead_maint_req) / nlv:.1%} > {lookahead_block_maint:.0%}"}

    target = float(target_pct_nlv) * nlv
    room_init = (float(entry_init_cap) * nlv - im) / m
    room_maint = (float(entry_maint_cap) * nlv - mm) / m
    zab_dollars = max(0.0, min(target, room_init, room_maint))

    if zab_dollars < float(min_trade_pct_nlv) * nlv:
        return {
            "shares": 0,
            "dollars": 0.0,
            "pct_nlv": 0.0,
            "target": target,
            "room_init": room_init,
            "room_maint": room_maint,
            "skipped_reason": f"ZAB_dollars ${zab_dollars:,.0f} < {min_trade_pct_nlv:.2%} NLV",
        }

    shares = int(math.floor(zab_dollars / float(ask_price)))
    if shares <= 0:
        return {"shares": 0, "dollars": 0.0, "pct_nlv": 0.0, "skipped_reason": "floor(ZAB_dollars / ask) == 0"}
    notional = shares * float(ask_price)
    return {
        "shares": shares,
        "dollars": notional,
        "pct_nlv": notional / nlv,
        "target": target,
        "room_init": room_init,
        "room_maint": room_maint,
        "margin_rate": m,
        "skipped_reason": "",
    }


def plan_short_room_trim(
    nlv: float,
    im_now_incl_zab: float,
    planned_overnight_init_margin: float,
    margin_rate: float,
    zab_shares: int,
    zab_price: float,
    ib_accept_cap_init: float = 0.98,
) -> dict:
    """Section 5.3 pre-close margin trim (15:47 ET step):
      need = planned_short_initial_margin (plus any net overnight Combo initial margin addition)
      free = ib_accept_cap_init * NLV - IM_now   (IM_now includes ZAB)
      if need > free: sell (need - free) / m dollars of ZAB TQQQ/SQQQ now; MOC the rest at 15:49
    """
    if zab_shares <= 0 or not (_f(nlv) and nlv > 0 and _f(zab_price) and zab_price > 0):
        return {"trim_shares": 0, "trim_dollars": 0.0, "remaining_shares": max(0, int(zab_shares)), "reason": ""}
    m = float(margin_rate) if (_f(margin_rate) and margin_rate > 0.05) else 0.75
    need = max(0.0, float(planned_overnight_init_margin) if _f(planned_overnight_init_margin) else 0.0)
    im_now = max(0.0, float(im_now_incl_zab) if _f(im_now_incl_zab) else 0.0)
    free = float(ib_accept_cap_init) * nlv - im_now
    if need <= free + 1e-6:
        return {"trim_shares": 0, "trim_dollars": 0.0, "remaining_shares": int(zab_shares), "reason": ""}
    trim_dollars = (need - free) / m
    trim_shares = min(int(zab_shares), int(math.ceil(trim_dollars / float(zab_price) - 1e-9)))
    return {
        "trim_shares": trim_shares,
        "trim_dollars": trim_shares * float(zab_price),
        "remaining_shares": int(zab_shares) - trim_shares,
        "reason": f"need ${need:,.0f} > free ${free:,.0f} (cap {ib_accept_cap_init:.0%} NLV)",
    }


def evaluate_margin_guard(
    nlv: float,
    maint_margin_req: float,
    excess_liquidity: float | None,
    lookahead_maint_req: float | None,
    margin_rate: float,
    zab_shares: int,
    zab_price: float,
    trim_above_maint: float = 0.88,
    trim_to_maint: float = 0.86,
    eject_above_maint: float = 0.95,
    eject_excess_liq_pct: float = 0.03,
    lookahead_block_maint: float = 0.88,
) -> dict:
    """Section 6 real-time margin guard (polled every 15s during RTH):
      maint = MaintMarginReq / NetLiquidation
      if maint > 0.95 or ExcessLiquidity < 0.03 * NLV:
          close ALL ZAB now (market), cancel ZAB entry orders, no new ZAB today
      elif maint > 0.88:
          sell ZAB shares until maint <= 0.86
      if LookAheadMaintMarginReq / NLV > 0.88:
          no new ZAB entries
    """
    if not (_f(nlv) and nlv > 0 and _f(maint_margin_req)):
        return {"action": "NONE", "sell_shares": 0, "block_new_entries": False, "reason": ""}
    maint_pct = float(maint_margin_req) / float(nlv)
    ex_pct = (float(excess_liquidity) / float(nlv)) if _f(excess_liquidity) else (1.0 - maint_pct)
    la_pct = (float(lookahead_maint_req) / float(nlv)) if _f(lookahead_maint_req) else maint_pct
    block_new = la_pct > float(lookahead_block_maint) or maint_pct > float(trim_above_maint)

    if maint_pct > float(eject_above_maint) or ex_pct < float(eject_excess_liq_pct):
        why = (f"maint {maint_pct:.1%} > {eject_above_maint:.0%}"
               if maint_pct > float(eject_above_maint)
               else f"ExcessLiquidity {ex_pct:.1%} < {eject_excess_liq_pct:.1%} NLV")
        return {
            "action": "EJECT_ALL",
            "sell_shares": max(0, int(zab_shares)),
            "block_new_entries": True,
            "maint_pct": maint_pct,
            "excess_pct": ex_pct,
            "reason": why,
        }

    if maint_pct > float(trim_above_maint) and zab_shares > 0 and _f(zab_price) and zab_price > 0:
        m = float(margin_rate) if (_f(margin_rate) and margin_rate > 0.05) else 0.75
        excess_maint_dollars = (maint_pct - float(trim_to_maint)) * float(nlv)
        trim_dollars = max(0.0, excess_maint_dollars / m)
        sell_sh = min(int(zab_shares), max(1, int(math.ceil(trim_dollars / float(zab_price) - 1e-9))))
        return {
            "action": "TRIM",
            "sell_shares": sell_sh,
            "block_new_entries": True,
            "maint_pct": maint_pct,
            "excess_pct": ex_pct,
            "reason": f"maint {maint_pct:.1%} > {trim_above_maint:.0%} -> trim {sell_sh} sh to reach {trim_to_maint:.0%}",
        }

    return {
        "action": "NONE",
        "sell_shares": 0,
        "block_new_entries": block_new,
        "maint_pct": maint_pct,
        "excess_pct": ex_pct,
        "reason": f"lookahead maint {la_pct:.1%} > {lookahead_block_maint:.0%}" if block_new else "",
    }
