"""Command line for the live service.

  python -m trading_system.live.main set-password     --config ~/.config/gapshort/config.toml
  python -m trading_system.live.main check            --config ~/.config/gapshort/config.toml
  python -m trading_system.live.main run              --config ~/.config/gapshort/config.toml
  python -m trading_system.live.main reset            --config ~/.config/gapshort/config.toml [--flatten] [--wait-open]
  python -m trading_system.live.main reset-year-start --config ~/.config/gapshort/config.toml
  python -m trading_system.live.main tier-report      --config ~/.config/gapshort/config.toml [--since 2026-11-01] [--csv out.csv]
  python -m trading_system.live.main dux-report       --config ~/.config/gapshort/config.toml [--day 2026-11-05]
  python -m trading_system.live.main compare-report   --config ~/.config/gapshort/config.toml [--csv out.csv]
  python -m trading_system.live.main daily-check      --config ~/.config/gapshort/config.toml [--day 2026-11-05] [--no-push]
  python -m trading_system.live.main puts-report      --config ~/.config/gapshort/config.toml
  echo "body" | python -m trading_system.live.main send-note --config ~/.config/gapshort/config.toml --title "..."
"""
from __future__ import annotations

import argparse
import asyncio
import getpass
import logging
import math
import sys

from .auth import MIN_PASSWORD_LEN, hash_password
from .config import LiveConfig, load_config, load_secrets, save_secrets
from .journal import Journal

log = logging.getLogger("gapshort")


def _journal(cfg: LiveConfig) -> Journal:
    return Journal(cfg.data_path / f"gapshort-{cfg.mode}.db")


def _dux_journal(cfg: LiveConfig):
    from .dux_journal import DuxJournal

    return DuxJournal(cfg.data_path / f"dux-{cfg.mode}.db")


def _combo_journal(cfg: LiveConfig):
    from .combo_journal import ComboJournal

    return ComboJournal(cfg.data_path / f"combo-{cfg.mode}.db")


def _zab_journal(cfg: LiveConfig):
    from .zab_journal import ZabJournal

    return ZabJournal(cfg.data_path / f"zab-{cfg.mode}.db")


def _put_journal(cfg: LiveConfig):
    from .put_journal import PutJournal

    return PutJournal(cfg.data_path / f"puts-{cfg.mode}.db")


def cmd_puts_report(cfg: LiveConfig) -> int:
    """Print the Put Ladder state (shadow and live), recent orders, marks and events."""
    from . import put_rules as PR

    if not (cfg.data_path / f"puts-{cfg.mode}.db").exists():
        print(f"No put ladder journal yet ({cfg.data_path / f'puts-{cfg.mode}.db'}).")
        return 1
    j = _put_journal(cfg)
    print(f"== Put Ladder ({cfg.mode}; enabled={cfg.puts.enabled}, trade={cfg.puts.trade}) ==")
    for kind in ("virtual", "live"):
        st = j.state(kind)
        if not st:
            continue
        print(f"-- {kind} state: carry {st.get('carry', 0):+.2f}, go-live done {st.get('go_live_done')}, "
              f"last buy month {st.get('last_buy_month') or '-'}, net cash ${PR.cash_flow(st):+,.0f}")
        for b in st.get("batches", []):
            sold = "; ".join(f"{s['date']} {s['qty']} @ {s['price']:.2f} ({s['why']})" for s in b.get("sold", []))
            stl = b.get("settle")
            print(f"   {b['id']:<16} {b['status']:<6} {b['symbol']} {b['strike']:g}P {b['expiry']}  "
                  f"qty {b['qty']}/{b['qty0']}  cost {b['cost_per_contract']:.2f}  halved {b['halved']}"
                  + (f"  sold: {sold}" if sold else "")
                  + (f"  settled {stl['date']}: ${stl['payout']:,.0f}" if stl else "")
                  + (f"  [{b['note'].strip()}]" if (b.get("note") or "").strip() else ""))
    print("-- last orders")
    for o in j.orders(limit=12):
        print(f"   {o['day']} {o['kind']:<7} {o['side']:<4} {o['filled']}/{o['qty']} {o['symbol']} {o['strike']:g}P "
              f"{o['expiry']} px {o['price']} (mid {o['mid_at_send']}, bid {o['bid']}, ask {o['ask']}, "
              f"VIX {o['vix']}) {o['why']} {o['status']}")
    print("-- last marks")
    for m in j.marks(limit=8):
        pct = f"{m['pct_nlv']:.2%}" if m["pct_nlv"] is not None else "n/a"
        cov = f"{m['coverage']:.2f}x" if m["coverage"] is not None else "n/a"
        print(f"   {m['day']} {m['batch_id']:<16} {m['kind']:<7} qty {m['qty']} mid {m['mid']} = {pct} of NLV, "
              f"coverage {cov}")
    print("-- last events")
    for e in j.events(15):
        print(f"   {e['ts'][:19]} {e['level']:<5} {e['kind']:<10} {e['message'][:200]}")
    return 0


def cmd_diag_report(cfg: LiveConfig, day: str | None) -> int:
    """Print diagnostics telemetry (`diagnostics-<mode>.db`): snapshots, whatIf probes, rejections, and invariants."""
    from . import market_calendar as mc
    from .diagnostics import DiagnosticsStore

    db = cfg.data_path / f"diagnostics-{cfg.mode}.db"
    if not db.exists():
        print(f"No diagnostics store yet ({db}).")
        return 1
    st = DiagnosticsStore(db, enabled=True)
    day = day or mc.now_ny().date().isoformat()
    counts = st.summary_counts()
    print(f"== Diagnostics {day} ({cfg.mode}) | totals: whatIf={counts['whatif']}, snaps={counts['snapshots']}, "
          f"borrows={counts.get('borrows', 0)}, mprobes={counts.get('margin_probes', 0)}, "
          f"orders={counts['order_events']}, errors={counts['rejections']}, "
          f"warn={counts['invariants_warn']}, bad={counts['invariants_bad']} ==")
    snaps = st.snapshots(day=day)
    if snaps:
        print("-- account snapshots")
        for s in snaps:
            sma_s = f" SMA=${s['sma']:>9,.0f}" if s.get("sma") is not None else ""
            print(f"   {s['ts']} [{s['label']:<13}] NLV=${s['nlv'] or 0:>10,.0f} Init=${s['init_margin'] or 0:>9,.0f} "
                  f"Maint=${s['maint_margin'] or 0:>9,.0f} ExLiq=${s['excess_liq'] or 0:>9,.0f} "
                  f"LA_Init=${s['lookahead_init'] or 0:>9,.0f}{sma_s} BooksDiff=${s['books_diff'] or 0:>+8,.0f}")
    mps = st.margin_probe_rows(day=day)
    if mps:
        print(f"-- margin probes ({len(mps)})")
        for m in mps[:30]:
            lpx_s = f"@{m['limit_px']:.2f}" if m.get("limit_px") else ""
            ri = f"{m['eff_init_rate']:.2%}" if m.get("eff_init_rate") is not None else "n/a"
            rm = f"{m['eff_maint_rate']:.2%}" if m.get("eff_maint_rate") is not None else "n/a"
            print(f"   {m['ts']} [{m['label']:<13}] {m['action']:<4} {m['qty']:>6.0f} {m['symbol']:<7} "
                  f"{m['order_type']}{lpx_s:<9} px=${m['mark_px'] or 0:>7.2f} dInit=${m['d_init'] or 0:>+8,.0f} ({ri}) "
                  f"dMaint=${m['d_maint'] or 0:>+8,.0f} ({rm})")
    brs = st.borrow_rows(day=day)
    if brs:
        print(f"-- borrow telemetry ({len(brs)})")
        for b in brs[:30]:
            fee_s = f"{b['ftp_fee']:.1%}" if b.get("ftp_fee") is not None else "n/a"
            ef_s = f" (entry {b['entry_fee']:.1%})" if b.get("entry_fee") is not None else ""
            ib_s = (f" est_bt=${b['est_daily_bt']:,.2f} est_ibkr=${b['est_daily_ibkr']:,.2f}"
                    if b.get("est_daily_ibkr") is not None and b.get("est_daily_bt") is not None else "")
            print(f"   {b['ts']} [{b['stage']:<14}] {b['sleeve']:<4} {b['symbol']:<7} "
                  f"tws_avail={b['tws_available'] or 0:>10,.0f} ftp_avail={b['ftp_available'] or 0:>10,.0f} "
                  f"fee={fee_s}{ef_s} age={b['ftp_age_s'] or 0:.0f}s{ib_s}")
    wi = st.whatif_rows(day=day)
    if wi:
        print(f"-- whatIf probes ({len(wi)})")
        for w in wi[:25]:
            print(f"   {w['ts']} {w['sleeve']:<5} {w['action']:<4} {w['qty']:>6.0f} {w['symbol']:<7} "
                  f"dInit=${w['init_change'] or 0:>+8,.0f} dMaint=${w['maint_change'] or 0:>+8,.0f} "
                  f"scale={w['scale'] if w['scale'] is not None else 1.0:.2f} {w['reason'] or 'ok'}")
    errs = [r for r in st.order_rows(day=day) if r["event"] in ("error", "rejected")]
    if errs:
        print(f"-- order errors / rejections ({len(errs)})")
        for e in errs[:25]:
            print(f"   {e['ts']} {e['sleeve']:<5} {e['symbol']:<7} oid={e['order_id']} [{e['error_code']}] {e['error_msg']}")
    invs = st.invariants(day=day)
    if invs:
        print("-- invariant checks")
        for c in invs:
            mark = {"ok": "ok  ", "warn": "WARN", "bad": "BAD "}.get(c["status"], c["status"])
            print(f"   {c['ts']} [{c['label']:<13}] {mark} {c['code']:<20} {c['detail']}")
    return 0


def cmd_compare_report(cfg: LiveConfig, csv_path: str | None) -> int:
    """Shorts ledger (gapshort-{mode}.db) vs Golden+3P ledger (combo-{mode}.db), both normalised to $100k."""
    from types import SimpleNamespace

    from .combo_service import ComboService

    if not (cfg.data_path / f"combo-{cfg.mode}.db").exists():
        print(f"No combo journal yet ({cfg.data_path / f'combo-{cfg.mode}.db'}).")
        return 1
    svc = ComboService(cfg, SimpleNamespace(), _combo_journal(cfg), None, shorts_journal=_journal(cfg))
    r = svc.compare()
    if not r.get("ok"):
        print(f"Nothing to compare: {r.get('reason')}")
        return 1
    print(f"Shorts vs Golden+3P, {cfg.mode} mode, {r['start']} .. {r['end']} ({len(r['days'])} days), "
          f"normalised to ${r['base']:,.0f}")
    if r.get("shorts_adjusted_from"):
        print(f"(shorts curve = account NLV minus the combo ledger P&L from {r['shorts_adjusted_from']})")
    fmt = lambda x: "-" if x is None else f"{x:+.1%}"
    print(f"\n{'':14}{'total':>9}{'maxDD':>9}{'vol':>8}{'Sharpe':>8}")
    for k in ("shorts", "combo", "combo_incl_pcs", "combined"):
        s = r["stats"][k]
        sh = "-" if s["sharpe"] is None else f"{s['sharpe']:.2f}"
        vol = "-" if s["ann_vol"] is None else f"{s['ann_vol']:.1%}"
        print(f"{k:14}{fmt(s['total_return']):>9}{fmt(s['max_dd']):>9}{vol:>8}{sh:>8}")
    corr = r.get("correlation")
    print(f"\ncorrelation of daily returns: {'-' if corr is None else f'{corr:.2f}'}")
    print(f"\n{'year':6}{'shorts':>9}{'combo':>9}{'+PCS':>9}")
    for y in r["stats"]["combo"]["yearly"]:
        print(f"{y:6}{fmt(r['stats']['shorts']['yearly'].get(y)):>9}{fmt(r['stats']['combo']['yearly'].get(y)):>9}"
              f"{fmt(r['stats']['combo_incl_pcs']['yearly'].get(y)):>9}")
    print(f"\n{'month':8}{'shorts':>9}{'combo':>9}{'+PCS':>9}")
    for m in r["stats"]["combo"]["monthly"]:
        print(f"{m:8}{fmt(r['stats']['shorts']['monthly'].get(m)):>9}{fmt(r['stats']['combo']['monthly'].get(m)):>9}"
              f"{fmt(r['stats']['combo_incl_pcs']['monthly'].get(m)):>9}")
    if csv_path:
        import csv

        with open(csv_path, "w", newline="") as fh:
            w = csv.writer(fh)
            w.writerow(["day", "shorts", "combo", "combo_incl_pcs", "combined"])
            for row in zip(r["days"], r["shorts"], r["combo"], r["combo_incl_pcs"], r["combined"]):
                w.writerow([row[0]] + [f"{x:.2f}" for x in row[1:]])
        print(f"\nWrote {len(r['days'])} rows to {csv_path}")
    return 0


def cmd_dux_report(cfg: LiveConfig, day: str | None) -> int:
    """Print one day of Dux decisions (every rule checked, trades, shadow variants) and the live edge so far."""
    from . import market_calendar as mc

    j = _dux_journal(cfg)
    day = day or mc.now_ny().date().isoformat()
    print(f"== Dux {day} ({cfg.mode}) ==")
    for c in j.candidates(day):
        print(f"{c['setup']:3s} {c['symbol']:6s} {c['status']:9s} {c['reason'] or ''}")
        for r in j.traces(day, c["symbol"]):
            mark = {1: "ok ", 0: "NO ", None: "   "}[r["passed"]]
            print(f"      {r['stage']:9s} {mark} {r['rule']:26s} {r['value']!s:>16} {r['threshold'] or '':28s} {r['note']}")
    for t in j.trades(day=day):
        print(f"trade {t['setup']} {t['symbol']} {t['kind']} {t['status']}: {t['shares']:,.0f} sh, entry {t['entry_px']}, "
              f"exit {t['exit_px']} ({t['exit_reason']}), P&L {t['pnl']}, model net {t['model_net']}")
    print("== shadow book (all days): variant, trades, mean net, win rate, t ==")
    for s in j.shadow_summary():
        mean = f"{s['mean_net']:+.2%}" if s["mean_net"] is not None else "-"
        t = f"{s['t']:.2f}" if s["t"] is not None else "-"
        print(f"  {s['setup']} {s['variant']:14s} n={s['n']:4d} mean={mean:>8} win={s['win']:.0%} t={t}")
    return 0


def cmd_zab_report(cfg: LiveConfig, day: str | None) -> int:
    """Print one day of ZAB checkpoints, bands, VWAP, and trades."""
    from . import market_calendar as mc

    j = _zab_journal(cfg)
    day = day or mc.now_ny().date().isoformat()
    print(f"== ZAB {day} ({cfg.mode}) ==")
    for ck in j.checkpoints(day):
        print(f"  {ck['checkpoint']} QQQ={ck['qqq_px'] or 0:.2f} UB={ck['ub'] or 0:.2f} LB={ck['lb'] or 0:.2f} "
              f"VWAP={ck['vwap'] or 0:.2f} {ck['pos_before']}->{ck['pos_after']} ({ck['action']}) "
              f"sh={ck['shares']} {ck['reason']}")
    for t in j.trades(day=day):
        print(f"  trade #{t['id']} {t['direction']} {t['symbol']} ({t['kind']}/{t['status']}): "
              f"{t['shares']} sh @ {t['entry_px']:.2f} ({t['entry_checkpoint']}), rem={t['remaining_shares']}, "
              f"exit={t['exit_px']} ({t['exit_reason']}), P&L=${t['realized_pnl'] or 0:+,.2f}")
    return 0


_TIER_CSV_COLS = ("id", "tier", "symbol", "setups", "score", "entry_date", "entry_price", "shares", "notional",
                  "bet_frac", "kelly_mult", "stop", "target", "status", "exit_date", "exit_price", "exit_reason", "pnl")


def cmd_tier_report(cfg: LiveConfig, since: str, csv_path: str | None) -> int:
    """Which tier (100%+ gap short or D2) sent orders, got filled, and how the filled shorts did."""
    import csv
    from datetime import date

    try:
        date.fromisoformat(since)
    except ValueError:
        print("--since must be a date like 2026-11-01")
        return 1
    journal = _journal(cfg)
    print(f"Gap + D2 short, {cfg.mode} mode, since {since}\n")
    print(f"{'tier':<5}{'signals':>9}{'orders':>8}{'filled':>8}{'no fill':>9}{'open':>6}{'closed':>8}"
          f"{'win%':>7}{'P&L':>12}{'avg bet':>9}")
    for r in journal.tier_summary(since):
        orders = r["placed"] + r["would_place"]
        win = f"{r['wins'] / r['closed']:.0%}" if r["closed"] else "-"
        bet = f"{r['avg_bet_frac']:.1%}" if r["avg_bet_frac"] is not None else "-"
        print(f"{r['tier']:<5}{r['signals']:>9}{orders:>8}{r['filled']:>8}{r['not_filled']:>9}{r['open']:>6}"
              f"{r['closed']:>8}{win:>7}{r['pnl']:>12,.0f}{bet:>9}")
    trades = journal.trades_since(since)
    if trades:
        print(f"\n{'entry':<11}{'tier':<5}{'symbol':<8}{'setups':<9}{'shares':>9}{'price':>9}{'bet':>7}  "
              f"{'status':<7}{'exit':<11}{'reason':<10}{'P&L':>10}")
        for t in trades:
            bet = f"{t['bet_frac']:.1%}" if t.get("bet_frac") is not None else "-"
            pnl = f"{t['pnl']:,.0f}" if t.get("pnl") is not None else ""
            print(f"{t['entry_date']:<11}{t.get('tier') or '':<5}{t['symbol']:<8}{(t['setups'] or ''):<9}"
                  f"{t['shares']:>9,.0f}{(t['entry_price'] or 0):>9.4g}{bet:>7}  {t['status']:<7}"
                  f"{(t['exit_date'] or ''):<11}{(t['exit_reason'] or ''):<10}{pnl:>10}")
    else:
        print("\nNo filled shorts in this period.")
    if csv_path:
        with open(csv_path, "w", newline="") as fh:
            w = csv.DictWriter(fh, fieldnames=_TIER_CSV_COLS, extrasaction="ignore")
            w.writeheader()
            w.writerows(trades)
        print(f"\nWrote {len(trades)} trades to {csv_path}")
    return 0


def cmd_reset_year_start(cfg: LiveConfig) -> int:
    """Make the last recorded equity this year's starting point for the house-money sizing.

    Use it after a deposit or withdrawal (once the bot has recorded the new equity after the close), or when
    switching to "perbet_house" in the middle of a year, so that only trading profit counts as house money.
    """
    journal = _journal(cfg)
    last = journal.last_equity_before("9999-12-31")
    if not last:
        print("No equity recorded yet. The bot records it after each close; try again tomorrow.")
        return 1
    journal.set("year_start_day", last["day"])
    journal.set("year_start_adj", repr(float(last["adj"])))
    print(f"Gap Short house-money starting point set to ${last['adj']:,.0f} (equity of {last['day']}, net of tax owed). "
          f"It applies until the end of {last['day'][:4]}.")
    return 0


def cmd_reset(cfg: LiveConfig, *, flatten: bool, wait_open: bool, drop_sessions: bool,
              allow_unflat: bool, confirm_live: bool, offline: bool) -> int:
    """Archive and wipe all journals/state for `<cfg.mode>`, optionally cancelling/flattening IBKR first."""
    from .reset_flow import reset_everything

    try:
        res = asyncio.run(
            reset_everything(
                cfg,
                flatten=flatten,
                wait_open=wait_open,
                drop_sessions=drop_sessions,
                allow_unflat=allow_unflat,
                confirm_live=confirm_live,
                check_ibkr=(not offline),
            )
        )
    except Exception as exc:
        print(f"Reset aborted ({type(exc).__name__}): {exc}")
        return 1
    print(f"== Full Reset Complete ({res['mode']} @ {res['reset_iso']}) ==")
    if res.get("account_id"):
        print(f"  IBKR account     : {res['account_id']} (cancelled={res['cancelled_orders']}, "
              f"flattened={len(res['flattened'])})")
        for f in res["flattened"]:
            print(f"    flattened {f['action']} {f['qty']:g} {f['symbol']} ({f['secType']}) "
                  f"status={f['status']} avg_px={f['avg_price']:.4f}")
    print(f"  Archive folder   : {res['archive_dir']} ({len(res['archived_files'])} file(s))")
    print(f"  Combo seeded     : ${res['combo_initial_capital']:,.2f}")
    print(f"  Sessions kept    : {res['sessions_preserved']}")
    return 0


def cmd_set_password(cfg: LiveConfig) -> int:
    pw = getpass.getpass("New app password (12+ characters): ")
    if len(pw) < MIN_PASSWORD_LEN or len(pw) > 256:
        print(f"Use {MIN_PASSWORD_LEN} to 256 characters.")
        return 1
    if getpass.getpass("Repeat it: ") != pw:
        print("The two entries differ.")
        return 1
    secrets = load_secrets(cfg) if cfg.secrets_file.exists() else {}
    secrets["password_hash"] = hash_password(pw)
    save_secrets(cfg, secrets)
    for db in cfg.data_path.glob("gapshort-*.db"):
        Journal(db).delete_all_sessions()  # a new password signs out every phone
    print(f"Saved to {cfg.secrets_file} (readable only by you). All app sessions were signed out.")
    return 0


def cmd_daily_check(cfg: LiveConfig, day: str | None, push: bool) -> int:
    """Run the deterministic daily self-check from the journals (no IBKR connection), write the JSON, push."""
    from datetime import date

    from . import daily_check

    if day is not None:
        try:
            date.fromisoformat(day)
        except ValueError:
            print("--day must be a date like 2026-11-05")
            return 1
    journal = _journal(cfg)
    dux_j = _dux_journal(cfg) if (cfg.dux.enabled or (cfg.data_path / f"dux-{cfg.mode}.db").exists()) else None
    combo_j = _combo_journal(cfg) if cfg.combo.enabled else None
    model = daily_check.edge_model(cfg)
    if model is None:
        print("(edge model unavailable: the gap edge verdict is skipped)")
    zab_j = _zab_journal(cfg) if cfg.zab.enabled else None
    put_j = _put_journal(cfg) if cfg.puts.enabled else None
    res = daily_check.run_checks(cfg, journal, dux_j, combo_j, day, model, zab_journal=zab_j, put_journal=put_j)
    path = daily_check.write_result(cfg.data_path, res)
    for c in res["checks"]:
        mark = {"ok": "ok  ", "warn": "WARN", "bad": "BAD "}[c["status"]]
        print(f"{mark} {c['name']:24s} {c['detail']}")
    print(f"\n{daily_check.push_line(res)}\nWrote {path}")
    if push:
        from .notify import Notifier

        notifier = Notifier(cfg, load_secrets(cfg) if cfg.secrets_file.exists() else {})
        asyncio.run(daily_check.notify(notifier, res, bool(cfg.checks.push_daily)))
    return 0 if res["status"] != "bad" else 3


def cmd_send_note(cfg: LiveConfig, title: str) -> int:
    """Push a note (body from stdin) through the configured Notifier, e.g. an external reviewer's summary."""
    from . import daily_check
    from .notify import Notifier

    body = sys.stdin.read(daily_check.NOTE_MAX_BODY * 4 + 1)
    try:
        t, b = daily_check.clean_note(title, body)
    except ValueError as exc:
        print(f"Not sent: {exc}")
        return 1
    notifier = Notifier(cfg, load_secrets(cfg) if cfg.secrets_file.exists() else {})
    if not notifier.enabled:
        print("Not sent: no ntfy topic, telegram chat, or PWA push subscription configured.")
        return 1
    asyncio.run(daily_check.send_note(notifier, t, b))
    print(f"Sent \"{t}\" ({len(b)} chars).")
    return 0


async def _check(cfg: LiveConfig, symbol: str) -> int:
    from .borrow import BorrowTable
    from .broker import IBKRBroker

    broker = IBKRBroker(cfg, readonly=True,
                        borrow=BorrowTable(cfg.data_path / "ibkr_usa.txt", max_age_s=cfg.borrow_refresh_seconds))
    try:
        await broker.connect()
    except (OSError, asyncio.TimeoutError) as exc:
        print(f"Cannot reach TWS on {cfg.tws_host}:{cfg.tws_port} ({type(exc).__name__}). Is TWS running and logged in, "
              f"with 'Enable ActiveX and Socket Clients' on and socket port {cfg.tws_port}?")
        return 2
    except RuntimeError as exc:
        print(f"Connected, but: {exc}")
        return 2
    try:
        acct = await broker.account()
        print(f"Connected. Account {acct.account_id[:2]}****{acct.account_id[-3:]}, "
              f"net liquidation ${acct.net_liquidation:,.0f}")
        bars = await broker.daily_bars(symbol, days=3)
        for b in bars:
            print(f"  {symbol} {b.day}: close {b.close:.2f}, volume {b.volume:,.0f}")
        print("  If these volumes look 100x too small, untick 'Send market data in lots for US stocks' in TWS API "
              "settings.")
        movers = await broker.movers()
        print(f"Scanner returned {len(movers)} symbols, e.g. {', '.join(movers[:8])}")
        q = await broker.borrow_check(symbol, bars)
        print(f"{symbol}: {q['available']:,.0f} shares available to short, fee {q['fee']}")
    finally:
        await broker.disconnect()
    if cfg.dux.enabled:
        from .dux_broker import DuxBroker

        dux = DuxBroker(cfg, readonly=True,
                        borrow=BorrowTable(cfg.data_path / "ibkr_usa.txt", max_age_s=cfg.borrow_refresh_seconds),
                        client_id_offset=cfg.dux.client_id_offset)
        try:
            await dux.connect()
            mb = await dux.minute_bars(symbol)
            pm = await dux.minute_bars(symbol, rth=False)
            mcap = await dux.market_cap(symbol)
            print(f"Dux (clientId {dux.client_id}): {len(mb)} regular-hours and {len(pm)} extended-hours 1-minute bars "
                  f"today for {symbol}; market cap {'n/a' if mcap is None else f'${mcap / 1e9:,.1f}B'}"
                  + ("" if mcap is not None else " (First Red Day then assumes the smallest dollar block)"))
        except Exception as exc:
            print(f"Dux check warning: {type(exc).__name__}: {exc}")
            return 2
        finally:
            await dux.disconnect()
    if cfg.combo.enabled:
        from .combo_broker import ComboBroker

        cb = ComboBroker(cfg, readonly=True, client_id_offset=cfg.combo.client_id_offset)
        try:
            await cb.connect()
            q = await cb.quotes(["TQQQ", "SVIX", "VIX", "VIX9D", "VIX3M", "XSP"])
            bars = await cb.daily_bars("IEF", days=210)
            have = ", ".join(f"{s} {v['price']:.2f}" for s, v in q.items() if v.get("price"))
            missing = [s for s in ("TQQQ", "SVIX", "VIX", "VIX9D", "VIX3M", "XSP") if not (q.get(s) or {}).get("price")]
            print(f"Golden+3P (clientId {cb.client_id}): quotes {have or 'none'}"
                  + (f"; MISSING {', '.join(missing)} (market data permissions?)" if missing else "")
                  + f"; {len(bars)} IEF daily bars (need 201 for the SMA200)")
        except Exception as exc:
            print(f"Golden+3P check warning: {type(exc).__name__}: {exc}")
            return 2
        finally:
            await cb.disconnect()
    if cfg.zab.enabled:
        from .zab_broker import ZabBroker

        zb = ZabBroker(cfg, readonly=True, client_id_offset=cfg.zab.client_id_offset)
        try:
            await zb.connect()
            q = await zb.quotes([cfg.zab.signal_symbol, cfg.zab.long_symbol, cfg.zab.short_symbol])
            mb = await zb.minute_bars_today(cfg.zab.signal_symbol)
            have = ", ".join(f"{s} {v['price']:.2f}" for s, v in q.items() if v.get("price"))
            print(f"ZAB (clientId {zb.client_id}): quotes {have or 'none'}; {len(mb)} {cfg.zab.signal_symbol} 1-min RTH bars today")
        except Exception as exc:
            print(f"ZAB check warning: {type(exc).__name__}: {exc}")
            return 2
        finally:
            await zb.disconnect()
    return 0


async def _run(cfg: LiveConfig) -> int:
    import uvicorn

    from ..sizing import short_maintenance_per_share
    from .auth import AuthStore
    from .borrow import BorrowTable
    from .broker import IBKRBroker, SimBroker
    from .live_strategy import PerBetModel
    from .notify import Notifier
    from .service import BotService
    from .web_server import create_app

    secrets = load_secrets(cfg)
    if not secrets.get("password_hash"):
        print("Set an app password first: python -m trading_system.live.main set-password --config <file>")
        return 1
    from .web_push import ensure_vapid_keys
    ensure_vapid_keys(cfg, secrets)
    journal = _journal(cfg)
    model = PerBetModel(cfg.sizing.model_path) if cfg.sizing.mode != "static" else None
    if cfg.mode == "demo":
        try:
            broker = SimBroker(cfg)
        except ImportError:
            print("Demo mode needs the research code and price data, which are not part of the laptop package. "
                  "Use mode = \"shadow\" on the laptop.")
            return 1
    else:
        broker = IBKRBroker(cfg, readonly=(cfg.mode == "shadow"),
                            borrow=BorrowTable(cfg.data_path / "ibkr_usa.txt", max_age_s=cfg.borrow_refresh_seconds))
    notifier = Notifier(cfg, secrets)
    service = BotService(cfg, broker, journal, notifier, model)

    dux_service = None
    dux_broker = None
    dux_journal = None
    if cfg.dux.enabled and cfg.mode != "demo":
        from .dux_broker import DuxBroker
        from .dux_service import DuxService

        dux_journal = _dux_journal(cfg)
        dux_broker = DuxBroker(cfg, readonly=(cfg.mode == "shadow" or not cfg.dux.trade),
                               borrow=BorrowTable(cfg.data_path / "ibkr_usa.txt", max_age_s=cfg.borrow_refresh_seconds),
                               client_id_offset=cfg.dux.client_id_offset)
        dux_service = DuxService(cfg, dux_broker, dux_journal, notifier, peer=service)

    combo_service = None
    combo_broker = None
    if cfg.combo.enabled and cfg.mode != "demo":
        from .combo_broker import ComboBroker
        from .combo_service import ComboService

        combo_broker = ComboBroker(cfg, readonly=(cfg.mode == "shadow" or not cfg.combo.trade),
                                   client_id_offset=cfg.combo.client_id_offset)
        combo_service = ComboService(cfg, combo_broker, _combo_journal(cfg), notifier, shorts_journal=journal)

    zab_service = None
    zab_broker = None
    zab_journal = None
    if cfg.zab.enabled and cfg.mode != "demo":
        from .zab_broker import ZabBroker
        from .zab_service import ZabService

        zab_journal = _zab_journal(cfg)
        zab_broker = ZabBroker(cfg, readonly=(cfg.mode == "shadow" or not cfg.zab.trade),
                               client_id_offset=cfg.zab.client_id_offset)
        zab_service = ZabService(cfg, zab_broker, zab_journal, notifier,
                                 gap_service=service, dux_service=dux_service, combo_service=combo_service)

    # Wire all active modules into ONE unified $100,000 stack ledger & margin pool
    if dux_service is not None and zab_service is not None:
        dux_service.zab_peer = zab_service
    if zab_service is not None:
        service.zab_peer = zab_service     # ZAB frees margin for the gap + D2 closing shorts before their margin check
        if combo_service is not None:
            combo_service.zab_peer = zab_service  # ZAB also frees margin for 15:46 Combo overnight buys before whatIf

    # Put Ladder (crash insurance). Sized on the unified ledger, not on the IBKR account's net liquidation.
    put_service = None
    put_broker = None
    if cfg.puts.enabled and cfg.mode != "demo":
        from .put_broker import PutBroker
        from .put_service import PutService

        put_broker = PutBroker(cfg, readonly=(cfg.mode == "shadow" or not cfg.puts.trade),
                               client_id_offset=cfg.puts.client_id_offset)
        stack_fn = None
        if zab_service is not None:
            async def stack_fn():
                return await zab_service.unified_stack_margin(include_zab=True)
        put_service = PutService(cfg, put_broker, _put_journal(cfg), notifier, stack_fn=stack_fn)
        if zab_service is not None:
            zab_service.put_service = put_service

    if combo_service is not None:
        if zab_journal is not None:
            combo_service.zab_shares_fn = zab_journal.open_shares_by_symbol

        def _combo_peer_pnl() -> float:
            # Gap+D2 after borrow fees: closed trades net, less the fees already booked on shorts still open.
            tot = float(journal.realized_net_since("0000-01-01") or 0.0) - float(journal.open_borrow_fees() or 0.0)
            if dux_journal is not None:
                tot += float(dux_journal.realized_pnl_since("0000-01-01") or 0.0)
            if zab_journal is not None:
                inc_virt = not (zab_service is not None and zab_service.trading_enabled)
                tot += float(zab_journal.realized_pnl_since("0000-01-01", include_virtual=inc_virt) or 0.0)
            return tot

        combo_service.peer_pnl_fn = _combo_peer_pnl

    def _unified_peer_realized(since: str) -> float:
        tot = 0.0
        if dux_journal is not None:
            tot += float(dux_journal.realized_pnl_since(since) or 0.0)
        if zab_journal is not None:
            inc_virt = not (zab_service is not None and zab_service.trading_enabled)
            tot += float(zab_journal.realized_pnl_since(since, include_virtual=inc_virt) or 0.0)
        if combo_service is not None and since <= "0000-01-01":
            try:
                cj = combo_service.journal
                marks = cj.get_json("marks", {}) or {}
                led = combo_service._ledger_value(marks, include_peers=False)
                pcs_v = cj.pcs_virtual_pnl() if not combo_service.pcs_real else 0.0
                if cj.cash_rows(1):
                    tot += (float(led["nav"]) + float(pcs_v)) - float(cfg.combo.initial_capital)
            except Exception:
                pass
        return tot

    def _unified_peer_maint() -> float:
        maint = 0.0
        if combo_service is not None:
            try:
                cj = combo_service.journal
                marks = cj.get_json("marks", {}) or {}
                led = combo_service._ledger_value(marks, include_peers=False)
                for sym, val in (led.get("values") or {}).items():
                    v = abs(float(val or 0.0))
                    if v <= 0:
                        continue
                    if sym in ("TQQQ", "SQQQ", "TMF", "TMV"):
                        maint += 0.75 * v
                    elif sym == "UGL":
                        maint += 0.50 * v
                    elif sym in ("SVIX", "SVXY"):
                        maint += 0.50 * v
                    elif sym in ("IEF", "GLD", "SGOV"):
                        maint += 0.25 * v
                    else:
                        maint += 0.30 * v
                for p in cj.pcs_rows(status="open"):
                    maint += float(p.get("max_loss") or 0.0)
            except Exception:
                pass
        if dux_service is not None and dux_journal is not None:
            try:
                kind = "live" if dux_service.trading_enabled else "virtual"
                for tr in dux_journal.trades(statuses=("open", "pending"), kind=kind):
                    sh = abs(float(tr.get("filled_shares") or tr.get("shares") or 0.0))
                    px = float(tr.get("entry_px") or tr.get("ref_px") or 0.0)
                    if sh > 0 and px > 0:
                        maint += sh * short_maintenance_per_share(px)
            except Exception:
                pass
        return maint

    service.peer_realized = _unified_peer_realized
    service.peer_maint = _unified_peer_maint

    from .daily_check import DailyCheckRunner
    from .diagnostics import DiagnosticsRunner, DiagnosticsStore

    diag_store = DiagnosticsStore(cfg.data_path / f"diagnostics-{cfg.mode}.db",
                                  enabled=bool(cfg.diagnostics.enabled) and cfg.mode != "demo")
    if cfg.mode == "paper":
        def _paper_stack_equity() -> float:
            w0 = float(cfg.initial_capital)
            realized_all = float(journal.realized_net_since("0000-01-01") or 0.0) + _unified_peer_realized("0000-01-01")
            open_borrow = float(journal.open_borrow_fees() or 0.0)
            upnl = 0.0
            open_syms = {t["symbol"] for t in journal.open_trades()}
            ib = getattr(broker, "ib", None)
            if open_syms and ib is not None and broker.is_connected() and hasattr(ib, "portfolio"):
                for item in ib.portfolio(broker.account_id):
                    if (getattr(item.contract, "secType", "") == "STK" and item.position < 0
                            and item.contract.symbol in open_syms):
                        v = getattr(item, "unrealizedPNL", None)
                        if isinstance(v, (int, float)) and math.isfinite(v):
                            upnl += float(v)
            return max(1.0, w0 + realized_all + upnl - open_borrow)

        for br in (broker, dux_broker, combo_broker, zab_broker):
            if br is not None and not isinstance(br, SimBroker):
                br.whatif_equity_fn = _paper_stack_equity

    for br in (broker, dux_broker, combo_broker, zab_broker, put_broker):
        if br is not None and not isinstance(br, SimBroker):
            diag_store.register_broker(br)
    diag_runner = DiagnosticsRunner(
        cfg, diag_store, notifier,
        gap_service=service, dux_service=dux_service, combo_service=combo_service, zab_service=zab_service,
        brokers=[b for b in (broker, dux_broker, combo_broker, zab_broker, put_broker)
                 if b is not None and not isinstance(b, SimBroker)],
    )

    positions_fn = None
    if combo_service is not None and combo_service.trading_enabled:
        async def positions_fn():                    # read-only: the combo account positions it already tracks
            return {p.symbol: p.shares for p in await combo_broker.positions()}
    checker = DailyCheckRunner(cfg, journal, dux_journal,
                               combo_service.journal if combo_service is not None else None, notifier, service.edge,
                               positions_fn, zab_journal=zab_journal,
                               put_journal=getattr(put_service, "journal", None))

    app = create_app(service, cfg, AuthStore(journal, secrets["password_hash"]), dux_service=dux_service,
                     combo_service=combo_service, zab_service=zab_service, put_service=put_service)
    server = uvicorn.Server(uvicorn.Config(app, host=cfg.http_host, port=cfg.http_port, log_level="info",
                                           access_log=False, server_header=False, proxy_headers=False))
    log.info("app on http://%s:%s (mode %s, dux %s, combo %s, zab %s, puts %s)", cfg.http_host, cfg.http_port, cfg.mode,
             "off" if dux_service is None else ("orders" if dux_service.trading_enabled else "virtual only"),
             "off" if combo_service is None else ("orders" if combo_service.trading_enabled else "virtual only"),
             "off" if zab_service is None else ("orders" if zab_service.trading_enabled else "virtual only"),
             "off" if put_service is None else ("orders" if put_service.trading_enabled else "shadow"))
    tasks = [asyncio.create_task(server.serve()), asyncio.create_task(service.run())]
    checker_task = asyncio.create_task(checker.run())     # not in `tasks`: its end must not stop the service
    diag_task = asyncio.create_task(diag_runner.run())    # isolated: diagnostics never stops trading
    put_task = asyncio.create_task(put_service.run()) if put_service is not None else None   # same: isolated
    if dux_service is not None:
        tasks.append(asyncio.create_task(dux_service.run()))
    if combo_service is not None:
        tasks.append(asyncio.create_task(combo_service.run()))
    if zab_service is not None:
        tasks.append(asyncio.create_task(zab_service.run()))
    done, pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
    service.stop()
    checker.stop()
    diag_runner.stop()
    if dux_service is not None:
        dux_service.stop()
    if combo_service is not None:
        combo_service.stop()
    if zab_service is not None:
        zab_service.stop()
    if put_service is not None:
        put_service.stop()
    server.should_exit = True
    for t in pending:
        try:
            await asyncio.wait_for(t, timeout=10)
        except (asyncio.TimeoutError, asyncio.CancelledError):
            t.cancel()
    for bg_t in (checker_task, diag_task):
        try:
            await asyncio.wait_for(bg_t, timeout=10)
        except (asyncio.TimeoutError, asyncio.CancelledError, Exception):
            bg_t.cancel()
    await broker.disconnect()
    if dux_broker is not None:
        await dux_broker.disconnect()
    if combo_broker is not None:
        await combo_broker.disconnect()
    if zab_broker is not None:
        await zab_broker.disconnect()
    if put_task is not None:
        try:
            await asyncio.wait_for(put_task, timeout=10)
        except (asyncio.TimeoutError, asyncio.CancelledError, Exception):
            put_task.cancel()
    if put_broker is not None:
        await put_broker.disconnect()
    for t in done:
        if t.exception():
            raise t.exception()
    return 0


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    p = argparse.ArgumentParser(prog="gapshort")
    sub = p.add_subparsers(dest="cmd", required=True)
    for name in ("run", "set-password", "check", "reset", "reset-year-start", "tier-report", "dux-report",
                 "zab-report", "compare-report", "daily-check", "send-note", "puts-report", "diag-report"):
        sp = sub.add_parser(name)
        sp.add_argument("--config", required=True)
        if name == "reset":
            sp.add_argument("--flatten", action="store_true", help="MKT-flatten all open STK/OPT positions first")
            sp.add_argument("--wait-open", action="store_true", help="wait until 09:30:02 ET regular hours before flattening")
            sp.add_argument("--drop-sessions", action="store_true", help="also sign out all web app login sessions")
            sp.add_argument("--allow-unflat", action="store_true", help="wipe journals even if IBKR holds open positions")
            sp.add_argument("--confirm-live", action="store_true", help="required safety confirmation when mode='live'")
            sp.add_argument("--offline", action="store_true", help="skip IBKR connection check (journals only)")
        if name == "check":
            sp.add_argument("--symbol", default="AAPL")
        if name == "tier-report":
            sp.add_argument("--since", default="2000-01-01", help="first entry day, e.g. 2026-11-01 (default: all)")
            sp.add_argument("--csv", default=None, help="also write the filled shorts to this CSV file")
        if name in ("dux-report", "zab-report", "diag-report"):
            sp.add_argument("--day", default=None, help="trading day, e.g. 2026-11-05 (default: today)")
        if name == "compare-report":
            sp.add_argument("--csv", default=None, help="also write both normalised equity curves to this CSV file")
        if name == "daily-check":
            sp.add_argument("--day", default=None, help="trading day, e.g. 2026-11-05 (default: today)")
            sp.add_argument("--no-push", action="store_true", help="print and write the JSON, do not push")
        if name == "send-note":
            sp.add_argument("--title", required=True, help="push title; the body is read from stdin")
    args = p.parse_args(argv)
    cfg = load_config(args.config)
    if args.cmd == "set-password":
        return cmd_set_password(cfg)
    if args.cmd == "reset":
        return cmd_reset(
            cfg,
            flatten=args.flatten,
            wait_open=args.wait_open,
            drop_sessions=args.drop_sessions,
            allow_unflat=args.allow_unflat,
            confirm_live=args.confirm_live,
            offline=args.offline,
        )
    if args.cmd == "reset-year-start":
        return cmd_reset_year_start(cfg)
    if args.cmd == "tier-report":
        return cmd_tier_report(cfg, args.since, args.csv)
    if args.cmd == "dux-report":
        return cmd_dux_report(cfg, args.day)
    if args.cmd == "zab-report":
        return cmd_zab_report(cfg, args.day)
    if args.cmd == "compare-report":
        return cmd_compare_report(cfg, args.csv)
    if args.cmd == "daily-check":
        return cmd_daily_check(cfg, args.day, not args.no_push)
    if args.cmd == "send-note":
        return cmd_send_note(cfg, args.title)
    if args.cmd == "puts-report":
        return cmd_puts_report(cfg)
    if args.cmd == "diag-report":
        return cmd_diag_report(cfg, args.day)
    if args.cmd == "check":
        return asyncio.run(_check(cfg, args.symbol))
    return asyncio.run(_run(cfg))


if __name__ == "__main__":
    sys.exit(main())
