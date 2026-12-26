'use strict';
// Trading Control App (Small-Cap 100%+ Gap + D2 Short).
// Builds every element with createElement/textContent: no HTML strings, no inline code.
(() => {
  const POLL_MS = 10000;
  const SVG_NS = 'http://www.w3.org/2000/svg';
  const root = document.getElementById('app');
  const view = {};
  let pollTimer = null;
  let screen = 'score';        // 'score' (Scoreboard home) or 'details' (the full app with tabs)
  let sbPeriod = 'all';

  // ---------------------------------------------------------------- DOM helpers
  function h(tag, props, ...kids) {
    const el = document.createElement(tag);
    for (const [k, v] of Object.entries(props || {})) {
      if (v === null || v === undefined || v === false) continue;
      if (k === 'class') el.className = v;
      else if (k === 'text') el.textContent = String(v);
      else if (k.startsWith('on')) { if (typeof v === 'function') el.addEventListener(k.slice(2), v); }
      else el.setAttribute(k, v === true ? '' : String(v));
    }
    for (const kid of kids.flat()) {
      if (kid === null || kid === undefined || kid === false) continue;
      el.appendChild(kid instanceof Node ? kid : document.createTextNode(String(kid)));
    }
    return el;
  }

  function svg(tag, attrs) {
    const el = document.createElementNS(SVG_NS, tag);
    for (const [k, v] of Object.entries(attrs || {})) el.setAttribute(k, String(v));
    return el;
  }

  function icon(size) {
    const s = svg('svg', { width: size, height: size, viewBox: '0 0 64 64', 'aria-hidden': 'true' });
    s.appendChild(svg('rect', { x: 0, y: 0, width: 64, height: 64, rx: 14, fill: '#1e293b' }));
    s.appendChild(svg('line', { x1: 22, y1: 12, x2: 22, y2: 50, stroke: '#ef4444', 'stroke-width': 3 }));
    s.appendChild(svg('rect', { x: 15, y: 18, width: 14, height: 24, rx: 2, fill: '#ef4444' }));
    s.appendChild(svg('polyline', { points: '36,16 44,30 50,26 56,46', fill: 'none', stroke: '#e2e8f0',
      'stroke-width': 4, 'stroke-linecap': 'round', 'stroke-linejoin': 'round' }));
    s.appendChild(svg('polyline', { points: '49,46 56,46 56,39', fill: 'none', stroke: '#e2e8f0', 'stroke-width': 4,
      'stroke-linecap': 'round', 'stroke-linejoin': 'round' }));
    return s;
  }

  const isNum = (v) => typeof v === 'number' && isFinite(v);
  const money = (v, signed) => !isNum(v) ? '–' : (signed && v > 0 ? '+' : '') +
    new Intl.NumberFormat('en-US', { style: 'currency', currency: 'USD', maximumFractionDigits: 0 }).format(v);
  const pct = (v, signed) => !isNum(v) ? '–' : (signed && v > 0 ? '+' : '') + v.toFixed(1) + '%';
  const frac = (v, signed) => isNum(v) ? pct(v * 100, signed) : '–';   // 0.034 -> 3.4%
  const price = (v) => !isNum(v) ? '–' : (v >= 1 ? v.toFixed(2) : v.toFixed(4));
  const shares = (v) => !isNum(v) ? '–' : Math.round(v).toLocaleString('en-US');
  const tone = (v) => !isNum(v) || v === 0 ? '' : (v > 0 ? 'pos' : 'neg');

  function stat(label, value, cls) {
    return h('div', { class: 'stat' }, h('div', { class: 'label', text: label }),
      h('div', { class: 'value ' + (cls || ''), text: value }));
  }

  // ---------------------------------------------------------------- API
  function csrfToken() {
    const c = document.cookie.split('; ').find((x) => x.startsWith('__Host-gs_csrf='));
    return c ? decodeURIComponent(c.slice('__Host-gs_csrf='.length)) : '';
  }

  async function api(path, body) {
    const opts = { credentials: 'same-origin', headers: { Accept: 'application/json' } };
    if (body !== undefined) {
      opts.method = 'POST';
      opts.headers['Content-Type'] = 'application/json';
      opts.headers['X-CSRF-Token'] = csrfToken();
      opts.body = JSON.stringify(body);
    }
    const res = await fetch(path, opts);
    let data = {};
    try { data = await res.json(); } catch (_) { data = {}; }
    const passwordCheck = body !== undefined && Object.prototype.hasOwnProperty.call(body, 'password');
    if (res.status === 401 && !passwordCheck) {
      showLogin('Signed out. Please sign in again.');
      throw new Error('Signed out');
    }
    if (!res.ok) throw new Error(typeof data.detail === 'string' ? data.detail : (data.error || 'Request failed'));
    return data;
  }

  // ---------------------------------------------------------------- dialogs
  function toast(message, kind) {
    const t = h('div', { class: 'toast ' + (kind || ''), role: 'status', text: message });
    document.body.appendChild(t);
    setTimeout(() => t.remove(), 3500);
  }

  function ask({ title, message, confirmText, danger, password }) {
    return new Promise((resolve) => {
      const pw = password ? h('input', { type: 'password', autocomplete: 'current-password',
        placeholder: 'App password', maxlength: 256, required: true }) : null;
      const cancel = h('button', { class: 'btn', type: 'button', text: 'Cancel' });
      const ok = h('button', { class: 'btn ' + (danger ? 'danger' : 'primary'), type: 'submit', text: confirmText });
      const box = h('form', { class: 'modal', role: 'dialog', 'aria-modal': 'true' },
        h('h2', { text: title }), h('p', { text: message }), pw, h('div', { class: 'row' }, cancel, ok));
      const overlay = h('div', { class: 'overlay' }, box);
      const done = (value) => { overlay.remove(); resolve(value); };
      cancel.addEventListener('click', () => done(null));
      overlay.addEventListener('click', (e) => { if (e.target === overlay) done(null); });
      box.addEventListener('submit', (e) => { e.preventDefault(); done(password ? pw.value : true); });
      document.body.appendChild(overlay);
      (pw || ok).focus();
    });
  }

  // ---------------------------------------------------------------- screens
  function showLogin(message) {
    stopPolling();
    for (const k of Object.keys(view)) delete view[k];
    const pw = h('input', { type: 'password', autocomplete: 'current-password', placeholder: 'App password',
      maxlength: 256, required: true });
    const err = h('p', { class: 'error', text: message || '' });
    const btn = h('button', { class: 'btn primary wide', type: 'submit', text: 'Sign in' });
    const form = h('form', { class: 'login' }, h('div', { class: 'logo' }, icon(72)),
      h('h1', { text: 'Trading Control' }),
      h('p', { class: 'muted', text: 'Small-Cap Gap + D2 Short' }), pw, btn, err);
    form.addEventListener('submit', async (e) => {
      e.preventDefault();
      btn.disabled = true;
      err.textContent = '';
      try {
        await api('/api/login', { password: pw.value });
        pw.value = '';
        showMain();
      } catch (ex) {
        err.textContent = ex.message;
      } finally {
        btn.disabled = false;
      }
    });
    root.className = '';
    root.replaceChildren(form);
    pw.focus();
  }

  const TABS = [['now', 'Now'], ['dux', 'Dux'], ['zab', 'ZAB'], ['combo', 'Golden+3P'], ['cmp', 'Compare'], ['report', 'Report'], ['activity', 'Activity']];
  let currentTab = TABS.some(([k]) => '#' + k === window.location.hash) ? window.location.hash.slice(1) : 'now';

  function selectTab(key) {
    currentTab = key;
    for (const [k, b] of Object.entries(view.tabButtons || {})) {
      b.className = 'tab' + (k === key ? ' on' : '');
      b.setAttribute('aria-selected', k === key ? 'true' : 'false');
    }
    for (const [k, pane] of Object.entries(view.panes || {})) pane.hidden = k !== key;
    history.replaceState(null, '', '#' + key);
    window.scrollTo(0, 0);
  }

  function resetView() {
    for (const k of Object.keys(view)) delete view[k];
  }

  function showDetails() {
    resetView();
    screen = 'details';
    view.badge = h('span', { class: 'badge' });
    view.dot = h('span', { class: 'dot', title: 'TWS connection' });
    view.state = h('span', { class: 'state' });

    view.tabButtons = {};
    const tabbar = h('nav', { class: 'tabs', role: 'tablist' });
    for (const [key, label] of TABS) {
      view.tabButtons[key] = h('button', { class: 'tab', type: 'button', role: 'tab', text: label, onclick: () => selectTab(key) });
      tabbar.appendChild(view.tabButtons[key]);
    }

    const top = h('header', { class: 'top' },
      h('div', { class: 'top-row' }, h('div', { class: 'brand' },
        h('button', { class: 'link back', type: 'button', text: '‹ Scoreboard', 'aria-label': 'Back to the scoreboard', onclick: showMain }),
        h('span', { text: 'Details' })),
        h('div', { class: 'top-right' }, view.badge, view.dot, view.state)),
      tabbar);

    for (const k of ['account', 'stackPositions', 'controls', 'positions', 'signals', 'day', 'edge', 'compare', 'equity', 'orders', 'trades',
                     'events', 'duxStatus', 'duxDay', 'duxEdge', 'zabStatus', 'zabCheckpoints', 'zabTrades',
                     'comboStatus', 'comboPillars', 'comboGolden', 'comboPcs',
                     'comboBook', 'comboFills', 'cmpCurves', 'cmpStats', 'cmpTable']) {
      view[k] = h('section', { class: 'card' });
    }
    view.panes = {
      now: h('div', { class: 'pane' }, view.account, view.stackPositions, view.controls, view.positions, view.signals),
      dux: h('div', { class: 'pane' }, view.duxStatus, view.duxDay, view.duxEdge),
      zab: h('div', { class: 'pane' }, view.zabStatus, view.zabCheckpoints, view.zabTrades),
      combo: h('div', { class: 'pane' }, view.comboStatus, view.comboPillars, view.comboGolden, view.comboPcs,
        view.comboBook, view.comboFills),
      cmp: h('div', { class: 'pane' }, view.cmpCurves, view.cmpStats, view.cmpTable),
      report: h('div', { class: 'pane' }, view.day, view.edge, view.compare, view.equity),
      activity: h('div', { class: 'pane' }, view.orders, view.trades, view.events),
    };
    view.updated = h('span', { class: 'muted' });
    const foot = h('footer', { class: 'foot' }, view.updated,
      h('button', { class: 'link', type: 'button', text: 'Sign out', onclick: signOut }));
    root.className = '';
    root.replaceChildren(top, h('main', { class: 'content' },
      view.panes.now, view.panes.dux, view.panes.zab, view.panes.combo, view.panes.cmp, view.panes.report, view.panes.activity, foot));
    selectTab(currentTab);
    refresh();
    startPolling();
  }

  // ---------------------------------------------------------------- Scoreboard (home screen)
  const PERIOD_TEXT = [['all', 'All'], ['ytd', 'YTD'], ['mtd', 'MTD'], ['30d', '30d']];
  const CARD_KEYS = ['gap', 'dux', 'zab', 'combo', 'all'];
  const LINE_CLS = { gap: 'l-gap', dux: 'l-dux', zab: 'l-zab', combo: 'l-combo', puts: 'l-puts' };
  const CARD_TITLE = { gap: 'Gap+D2', dux: 'Dux', zab: 'ZAB', combo: 'Golden+3P', puts: 'Put Ladder', all: 'Total' };

  function renderLivePositionsCard(target, live) {
    if (!target) return;
    const list = (live && live.positions) || [];
    const kids = [h('h2', {},
      h('span', { text: 'Open positions (all sleeves)' }),
      h('span', { text: String(list.length) }))];
    if (!list.length) {
      kids.push(h('div', { class: 'empty', text: 'Flat right now across all sleeves.' }));
    }
    for (const p of list) {
      const unit = p.unit || 'sh';
      const qtyTxt = shares(p.shares) + ' ' + unit;
      const valTxt = isNum(p.value) ? ' · val ' + money(p.value) : '';
      kids.push(h('div', { class: 'item' },
        h('div', { class: 'item-head' },
          h('span', {},
            h('span', { class: 'sym', text: p.symbol }),
            p.sleeve ? h('span', { class: 'chip placed', text: p.sleeve }) : null,
            p.side ? h('span', { class: 'chip', text: p.side }) : null),
          h('span', { class: tone(p.pnl), text: money(p.pnl, true) + '  ' + pct(p.pnl_pct, true) })),
        h('div', { class: 'sub', text: qtyTxt + ' · entry ' + price(p.entry) + ' · mark ' + price(p.mark) + valTxt }),
        p.detail ? h('div', { class: 'sub', text: p.detail }) : null));
    }
    target.replaceChildren(...kids);
  }

  function showMain() {
    resetView();
    screen = 'score';
    view.badge = h('span', { class: 'badge' });
    view.sbTop = h('section', { class: 'card sb-top' });
    view.sbOpen = h('section', { class: 'card' });
    view.sbPeriod = h('div', { class: 'tabs sb-period', role: 'tablist' });
    view.sbCards = h('div', { class: 'sb-cards' });
    view.sbChart = h('section', { class: 'card' });
    view.updated = h('span', { class: 'muted' });
    const top = h('header', { class: 'top' },
      h('div', { class: 'top-row' }, h('div', { class: 'brand' }, icon(26), h('span', { text: 'Scoreboard' })),
        h('div', { class: 'top-right' }, view.badge)),
      view.sbPeriod);
    const actions = h('div', { class: 'row sb-actions' },
      h('button', { class: 'btn', type: 'button', text: 'Controls', onclick: openControls }),
      h('button', { class: 'btn', type: 'button', text: 'Alerts', onclick: openPushModal }),
      h('button', { class: 'btn primary', type: 'button', text: 'Details', onclick: showDetails }));
    const foot = h('footer', { class: 'foot' }, view.updated,
      h('button', { class: 'link', type: 'button', text: 'Sign out', onclick: signOut }));
    root.className = '';
    root.replaceChildren(top, h('main', { class: 'content' }, view.sbTop, view.sbOpen, view.sbCards, view.sbChart, actions, foot));
    renderPeriodSwitch();
    history.replaceState(null, '', window.location.pathname);
    window.scrollTo(0, 0);
    refresh();
    startPolling();
    syncPushIfGranted();
  }

  function renderPeriodSwitch() {
    view.sbPeriod.replaceChildren(...PERIOD_TEXT.map(([k, label]) => h('button', {
      class: 'tab' + (k === sbPeriod ? ' on' : ''), type: 'button', role: 'tab', 'aria-selected': k === sbPeriod ? 'true' : 'false',
      text: label, onclick: () => { sbPeriod = k; renderPeriodSwitch(); refresh(); } })));
  }

  const DOT_TEXT = { ok: 'All good', warn: 'Check', bad: 'Problem' };

  function renderScoreTop(sb) {
    const st = sb.status || {}, t = sb.total || {}, lv = sb.live || null;
    const todayPnl = lv && isNum(lv.pnl_today) ? lv.pnl_today : t.pnl_today;
    const totalPnl = lv && isNum(lv.pnl_total) ? lv.pnl_total : t.pnl_total;
    const totalRet = lv && isNum(lv.return_total_pct) ? lv.return_total_pct : t.return_total_pct;
    view.badge.textContent = (sb.mode || '').toUpperCase();
    view.badge.className = 'badge mode-' + sb.mode;
    const subBits = [];
    if (lv && isNum(lv.nlv)) subBits.push('Stack NLV ' + money(lv.nlv));
    if (lv && isNum(lv.open_pnl) && (lv.open_count || Math.abs(lv.open_pnl) > 0.5)) {
      subBits.push('Open ' + money(lv.open_pnl, true) + ' · Realized ' + money(t.pnl_total, true));
    }
    view.sbTop.replaceChildren(
      h('div', { class: 'sb-status' }, h('span', { class: 'dot big-dot ' + (st.status || 'warn'), title: DOT_TEXT[st.status] || '' }),
        h('span', { class: 'sb-reason ' + (st.status === 'ok' ? 'muted' : (st.status === 'bad' ? 'neg' : 'warn-text')), text: st.reason || '' })),
      h('div', { class: 'sb-totals' },
        h('div', {}, h('div', { class: 'label', text: 'Today (incl. open)' }), h('div', { class: 'sb-num ' + tone(todayPnl), text: money(todayPnl, true) })),
        h('div', {}, h('div', { class: 'label', text: 'Total (incl. open)' }), h('div', { class: 'sb-num ' + tone(totalPnl), text: money(totalPnl, true) }),
          h('div', { class: 'sub ' + tone(totalRet), text: frac(totalRet, true) }))),
      subBits.length ? h('div', { class: 'note', text: subBits.join('  ·  ') }) : null,
      sb.virtual ? h('div', { class: 'note', text: 'Includes virtual (shadow) books: no real orders behind those numbers.' }) : null);
  }

  function scoreCard(r, leader, liveInfo, liveTotal) {
    const trips = r.wl_basis === 'round-trips';
    const wl = r.trades ? r.wins + 'W / ' + r.losses + 'L, ' + Math.round((r.win_rate || 0) * 100) + '%' : '–';
    const st = (r.status || {}).status || 'ok';
    const openN = liveInfo && isNum(liveInfo.open_positions) ? liveInfo.open_positions : (r.open_positions || 0);
    const openPnl = liveInfo && isNum(liveInfo.open_pnl) ? liveInfo.open_pnl : 0;
    const cap = r.start_capital || 100000;
    let pPeriod = r.pnl_period, pToday = r.pnl_today, pMtd = r.pnl_mtd, pYtd = r.pnl_ytd;
    if (r.key === 'all' && liveTotal) {
      const delta = (liveTotal.pnl_total || 0) - (r.pnl_total || 0);
      pPeriod = (r.pnl_period || 0) + delta;
      pToday = liveTotal.pnl_today;
      pMtd = (r.pnl_mtd || 0) + delta;
      pYtd = (r.pnl_ytd || 0) + delta;
    } else if (liveInfo) {
      const delta = (liveInfo.pnl_total || 0) - (r.pnl_total || 0);
      pPeriod = (r.pnl_period || 0) + delta;
      pToday = liveInfo.pnl_today;
      pMtd = (r.pnl_mtd || 0) + delta;
      pYtd = (r.pnl_ytd || 0) + delta;
    }
    const retPeriod = cap > 0 && isNum(pPeriod) ? pPeriod / cap : r.return_period_pct;
    const head = h('div', { class: 'sb-head' },
      h('span', { class: 'sb-title' }, LINE_CLS[r.key] ? h('span', { class: 'sw ' + LINE_CLS[r.key] }) : null, CARD_TITLE[r.key] || r.label),
      h('span', {},
        openN > 0 ? h('span', { class: 'chip placed', text: openN + ' open' }) : null,
        r.key === leader ? h('span', { class: 'chip leader', text: 'leader' }) : null,
        r.virtual ? h('span', { class: 'chip would', text: 'virtual' }) : null,
        h('span', { class: 'dot inline ' + st, title: DOT_TEXT[st] || '' })));
    const big = h('div', { class: 'sb-big' },
      h('span', { class: 'sb-num ' + tone(pPeriod), text: money(pPeriod, true) }),
      h('span', { class: 'sb-pct ' + tone(retPeriod), text: frac(retPeriod, true) }));
    const grid = h('div', { class: 'grid sb-grid' },
      stat(trips ? 'W / L (round-trips)' : 'W / L', wl),
      stat('Open P&L', openN > 0 || Math.abs(openPnl) > 0.5 ? money(openPnl, true) : '–', tone(openPnl)),
      stat('Profit factor', isNum(r.profit_factor) ? r.profit_factor.toFixed(2) : (r.wins && !r.losses ? 'no losses' : '–')),
      stat('Max DD', isNum(r.max_drawdown_pct) && r.max_drawdown_pct > 0 ? frac(-r.max_drawdown_pct) : '0%', r.max_drawdown_pct > 0 ? 'neg' : ''),
      stat('Sharpe', isNum(r.sharpe) ? r.sharpe.toFixed(2) : '– (<20d)'),
      stat('Up / down days', (r.up_days || 0) + ' / ' + (r.down_days || 0)));
    const small = h('div', { class: 'sb-small' },
      ...[['Today', pToday], ['MTD', pMtd], ['YTD', pYtd]].map(([k, v]) =>
        h('span', {}, h('span', { class: 'muted', text: k + ' ' }), h('span', { class: tone(v), text: money(v, true) }))));
    const notes = [];
    if (st !== 'ok' && r.status.reason) notes.push(h('div', { class: st === 'bad' ? 'warn neg' : 'warn', text: r.status.reason }));
    if (r.key !== 'all' && !r.days_live && !openN) notes.push(h('div', { class: 'note', text: 'No history yet.' }));
    return h('section', { class: 'card sb-card' + (r.key === leader ? ' lead' : '') + (r.key === 'all' ? ' total' : '') },
      head, big, grid, small, ...notes);
  }

  function putsCard(putsLive, cap) {
    const openN = putsLive.open_positions || 0;
    const pTot = putsLive.pnl_total || 0;
    const ret = cap > 0 ? pTot / cap : null;
    const head = h('div', { class: 'sb-head' },
      h('span', { class: 'sb-title' }, h('span', { class: 'sw l-puts' }), 'Put Ladder (XSP)'),
      h('span', {},
        openN > 0 ? h('span', { class: 'chip placed', text: openN + ' open' }) : null,
        putsLive.virtual ? h('span', { class: 'chip would', text: 'virtual' }) : null,
        h('span', { class: 'dot inline ok', title: 'All good' })));
    const big = h('div', { class: 'sb-big' },
      h('span', { class: 'sb-num ' + tone(pTot), text: money(pTot, true) }),
      h('span', { class: 'sb-pct ' + tone(ret), text: frac(ret, true) }));
    const small = h('div', { class: 'sb-small' },
      h('span', {}, h('span', { class: 'muted', text: 'Today ' }), h('span', { class: tone(putsLive.pnl_today), text: money(putsLive.pnl_today, true) })),
      h('span', {}, h('span', { class: 'muted', text: 'Open P&L ' }), h('span', { class: tone(putsLive.open_pnl), text: money(putsLive.open_pnl, true) })));
    return h('section', { class: 'card sb-card' }, head, big, small);
  }

  function renderScoreCards(sb) {
    const rows = {};
    for (const r of sb.rows || []) rows[r.key] = r;
    const lv = sb.live || {};
    const byKey = lv.by_key || {};
    const cards = [];
    for (const k of ['gap', 'dux', 'zab', 'combo']) {
      if (rows[k]) cards.push(scoreCard(rows[k], sb.leader, byKey[k], null));
    }
    if (byKey.puts) cards.push(putsCard(byKey.puts, lv.start_capital || 100000));
    if (rows.all) cards.push(scoreCard(rows.all, sb.leader, null, lv));
    view.sbCards.replaceChildren(...cards);
  }

  function renderScoreChart(sb) {
    const keys = ['gap', 'dux', 'zab', 'combo'].filter((k) => (sb.curves || {})[k] && (sb.rows || []).some((r) => r.key === k));
    const days = [...new Set(keys.flatMap((k) => sb.curves[k].map((p) => p[0])))].sort();
    const head = h('h2', { text: 'Cumulative P&L' });
    if (days.length < 2 || !keys.length) {
      view.sbChart.replaceChildren(head, h('div', { class: 'empty', text: 'The chart appears after two trading days.' }));
      return;
    }
    const series = keys.map((k) => {
      const at = new Map(sb.curves[k]);
      let last = null;
      return [k, days.map((d) => { if (at.has(d)) last = at.get(d); return last; })];
    });
    const vals = [0];
    for (const [, s] of series) for (const v of s) if (isNum(v)) vals.push(v);
    const lo = Math.min(...vals), hi = Math.max(...vals), span = hi - lo || 1;
    const W = 100, H = 60, n = days.length;
    const y = (v) => (H - 2 - (v - lo) / span * (H - 4)).toFixed(2);
    const c = svg('svg', { class: 'chart', viewBox: '0 0 ' + W + ' ' + H, preserveAspectRatio: 'none', role: 'img',
      'aria-label': 'Cumulative profit per strategy' });
    c.appendChild(svg('line', { class: 'zero', x1: 0, x2: W, y1: y(0), y2: y(0) }));
    for (const [k, s] of series) {
      const pts = s.map((v, i) => (isNum(v) ? (i / (n - 1) * W).toFixed(2) + ',' + y(v) : null)).filter(Boolean);
      if (pts.length > 1) c.appendChild(svg('polyline', { class: LINE_CLS[k], points: pts.join(' ') }));
    }
    view.sbChart.replaceChildren(head, c,
      legend(series.map(([k, s]) => [LINE_CLS[k], CARD_TITLE[k] + ' ' + money(s[s.length - 1], true)])),
      h('div', { class: 'note', text: days[0] + ' → ' + days[n - 1] }));
  }

  async function refreshScore() {
    try {
      const sb = await api('/api/scoreboard?period=' + encodeURIComponent(sbPeriod));
      if (screen !== 'score' || !view.sbCards) return;
      view.sb = sb;
      renderScoreTop(sb);
      renderLivePositionsCard(view.sbOpen, sb.live);
      renderScoreCards(sb);
      renderScoreChart(sb);
      view.updated.textContent = 'Updated ' + new Date().toLocaleTimeString();
    } catch (e) {
      if (view.updated) view.updated.textContent = e.message;
    }
  }

  function openControls() {
    const c = (view.sb || {}).controls || { gap: { available: true, paused: false } };
    const overlay = h('div', { class: 'overlay' });
    const close = () => overlay.remove();
    const run = (fn) => () => { close(); fn(); };
    const line = (label, ctl, onToggle) => (ctl && ctl.available ? h('div', { class: 'ctl-row' },
      h('span', {}, label, ctl.paused ? h('span', { class: 'chip warn', text: 'paused' }) : null),
      h('button', { class: 'btn small ' + (ctl.paused ? 'primary' : ''), type: 'button', text: ctl.paused ? 'Resume' : 'Pause',
        onclick: run(() => onToggle(ctl.paused)) })) : null);
    const box = h('div', { class: 'modal', role: 'dialog', 'aria-modal': 'true' },
      h('h2', { text: 'Controls' }),
      line('Gap+D2 (new shorts)', c.gap, togglePause),
      line('Dux', c.dux, toggleDux),
      line('ZAB (intraday QQQ)', c.zab, toggleZab),
      line('Golden+3P', c.combo, toggleCombo),
      h('div', { class: 'row ctl-danger' },
        h('button', { class: 'btn danger', type: 'button', text: 'Close all shorts', onclick: run(flattenAll) }),
        c.combo && c.combo.available ? h('button', { class: 'btn danger', type: 'button', text: 'Sell all (combo)', onclick: run(flattenCombo) }) : null),
      h('div', { class: 'row' }, h('button', { class: 'btn', type: 'button', text: 'Done', onclick: close })));
    overlay.appendChild(box);
    overlay.addEventListener('click', (e) => { if (e.target === overlay) close(); });
    document.body.appendChild(overlay);
  }


  // ---------------------------------------------------------------- Native PWA Push
  function urlBase64ToUint8Array(base64String) {
    const padding = '='.repeat((4 - (base64String.length % 4)) % 4);
    const base64 = (base64String + padding).replace(/-/g, '+').replace(/_/g, '/');
    const raw = window.atob(base64);
    const out = new Uint8Array(raw.length);
    for (let i = 0; i < raw.length; i++) out[i] = raw.charCodeAt(i);
    return out;
  }

  function sameKeyBytes(a, b) {
    if (!a || !b) return false;
    const ua = a instanceof Uint8Array ? a : new Uint8Array(a);
    const ub = b instanceof Uint8Array ? b : new Uint8Array(b);
    if (ua.length !== ub.length) return false;
    for (let i = 0; i < ua.length; i++) if (ua[i] !== ub[i]) return false;
    return true;
  }

  function isStandalonePwa() {
    return (window.matchMedia && window.matchMedia('(display-mode: standalone)').matches)
      || window.navigator.standalone === true;
  }

  function isIosDevice() {
    const ua = navigator.userAgent || '';
    return /iPhone|iPad|iPod/i.test(ua) || (navigator.platform === 'MacIntel' && navigator.maxTouchPoints > 1);
  }

  function browserPushSupported() {
    return ('serviceWorker' in navigator) && ('PushManager' in window) && ('Notification' in window);
  }

  async function readyServiceWorker() {
    if (!('serviceWorker' in navigator)) return null;
    try { await navigator.serviceWorker.register('/sw.js'); } catch (_) { /* continue to ready */ }
    const timeout = new Promise((resolve) => setTimeout(() => resolve(null), 5000));
    try {
      return await Promise.race([navigator.serviceWorker.ready, timeout]);
    } catch (_) {
      return null;
    }
  }

  async function getLocalPushSub() {
    if (!browserPushSupported()) return { reg: null, sub: null };
    const reg = await readyServiceWorker();
    if (!reg || !reg.pushManager) return { reg, sub: null };
    try {
      const sub = await reg.pushManager.getSubscription();
      return { reg, sub };
    } catch (_) {
      return { reg, sub: null };
    }
  }

  function extractSubPayload(sub) {
    if (!sub || typeof sub.toJSON !== 'function') return null;
    const j = sub.toJSON();
    if (!j || !j.endpoint || !j.keys || !j.keys.p256dh || !j.keys.auth) return null;
    return { endpoint: j.endpoint, keys: { p256dh: j.keys.p256dh, auth: j.keys.auth } };
  }

  let pushSyncedOnce = false;
  async function syncPushIfGranted() {
    if (pushSyncedOnce || !browserPushSupported() || Notification.permission !== 'granted') return;
    pushSyncedOnce = true;
    try {
      const [status, local] = await Promise.all([api('/api/push/status'), getLocalPushSub()]);
      if (!status || !status.supported || !local.sub) return;
      if (status.subscriptions === 0) {
        const payload = extractSubPayload(local.sub);
        if (payload) await api('/api/push/subscribe', payload);
      }
    } catch (_) { /* best effort */ }
  }

  function openPushModal() {
    const overlay = h('div', { class: 'overlay' });
    const close = () => overlay.remove();
    const box = h('div', { class: 'modal', role: 'dialog', 'aria-modal': 'true' });
    overlay.appendChild(box);
    overlay.addEventListener('click', (e) => { if (e.target === overlay) close(); });
    document.body.appendChild(overlay);

    let state = { loading: true, status: null, reg: null, sub: null, busy: false, err: '' };

    function renderModal() {
      const status = state.status || { supported: false, public_key: '', subscriptions: 0 };
      const count = status.subscriptions || 0;
      const perm = ('Notification' in window) ? Notification.permission : 'unsupported';
      const iosNeedsInstall = isIosDevice() && !isStandalonePwa() && !browserPushSupported();

      let chipText = 'Checking…';
      let chipCls = 'chip';
      let msg = 'Checking push alert status…';
      const actionBtns = [];

      if (state.loading) {
        chipText = 'Checking…';
      } else if (iosNeedsInstall) {
        chipText = 'Add to Home Screen';
        chipCls = 'chip warn';
        msg = 'On iPhone/iPad, open this link in Safari, tap Share → Add to Home Screen, then open Trading Control from your Home Screen to enable native lock-screen alerts.';
      } else if (!browserPushSupported()) {
        chipText = 'Unavailable';
        chipCls = 'chip warn';
        msg = 'This browser does not support Web Push notifications. Use Safari (Home Screen app on iPhone) or Chrome on Android/desktop.';
      } else if (!status.supported || !status.public_key) {
        chipText = 'Server off';
        chipCls = 'chip warn';
        msg = 'Native Web Push is not enabled on the server yet.';
      } else if (perm === 'denied') {
        chipText = 'Blocked';
        chipCls = 'chip error';
        msg = 'Notifications are blocked in your device or browser settings. Allow notifications for Trading Control, then reopen this menu.';
      } else if (state.sub && count > 0) {
        chipText = 'Active';
        chipCls = 'chip placed';
        msg = 'Native lock-screen push alerts are active on this device (' + count + ' device' + (count === 1 ? '' : 's') + ' subscribed).';
        actionBtns.push(h('button', { class: 'btn primary', type: 'button', text: state.busy ? 'Sending…' : 'Send test',
          disabled: state.busy, onclick: doTest }));
        actionBtns.push(h('button', { class: 'btn', type: 'button', text: 'Turn off',
          disabled: state.busy, onclick: doDisable }));
      } else {
        chipText = count > 0 ? (count + ' other device' + (count === 1 ? '' : 's')) : 'Off';
        chipCls = count > 0 ? 'chip would' : 'chip';
        msg = 'Get trade fills, risk alerts, and daily check summaries directly on your phone lock screen — no extra app needed.';
        actionBtns.push(h('button', { class: 'btn primary', type: 'button', text: state.busy ? 'Enabling…' : 'Enable push alerts',
          disabled: state.busy, onclick: doEnable }));
        if (count > 0) {
          actionBtns.push(h('button', { class: 'btn', type: 'button', text: 'Send test',
            disabled: state.busy, onclick: doTest }));
        }
      }

      const kids = [
        h('div', { class: 'push-head' },
          h('h2', { text: 'Phone Push Alerts' }),
          h('span', { class: chipCls, text: chipText })),
        h('p', { text: msg }),
      ];
      if (state.err) kids.push(h('div', { class: 'warn neg', text: state.err }));
      if (actionBtns.length) kids.push(h('div', { class: 'row push-actions' }, ...actionBtns));
      kids.push(h('div', { class: 'row' }, h('button', { class: 'btn', type: 'button', text: 'Done', onclick: close })));
      box.replaceChildren(...kids);
    }

    async function loadState() {
      state.loading = true;
      state.err = '';
      renderModal();
      try {
        const [status, local] = await Promise.all([api('/api/push/status'), getLocalPushSub()]);
        state.status = status;
        state.reg = local.reg;
        state.sub = local.sub;
      } catch (ex) {
        state.err = ex.message || 'Could not load push status';
      } finally {
        state.loading = false;
        renderModal();
      }
    }

    async function doEnable() {
      if (state.busy || !state.status || !state.status.public_key) return;
      state.busy = true;
      state.err = '';
      renderModal();
      try {
        // Call requestPermission first inside the click handler to preserve iOS Safari user activation.
        const perm = Notification.permission === 'granted' ? 'granted' : await Notification.requestPermission();
        if (perm !== 'granted') {
          state.err = perm === 'denied'
            ? 'Permission blocked. Enable notifications in your phone settings.'
            : 'Notification permission was not granted.';
          return;
        }
        const reg = state.reg || await readyServiceWorker();
        if (!reg || !reg.pushManager) {
          state.err = 'Service worker is not ready yet. Reload the app and try again.';
          return;
        }
        const appKey = urlBase64ToUint8Array(state.status.public_key);
        let sub = await reg.pushManager.getSubscription();
        if (sub && sub.options && sub.options.applicationServerKey && !sameKeyBytes(sub.options.applicationServerKey, appKey)) {
          await sub.unsubscribe();
          sub = null;
        }
        if (!sub) {
          sub = await reg.pushManager.subscribe({ userVisibleOnly: true, applicationServerKey: appKey });
        }
        const payload = extractSubPayload(sub);
        if (!payload) {
          state.err = 'Browser returned an incomplete push subscription.';
          return;
        }
        const res = await api('/api/push/subscribe', payload);
        state.reg = reg;
        state.sub = sub;
        state.status = Object.assign({}, state.status, { subscriptions: res.subscriptions });
        toast('Push alerts enabled', 'ok');
      } catch (ex) {
        state.err = ex.message || 'Could not enable push alerts';
      } finally {
        state.busy = false;
        renderModal();
      }
    }

    async function doDisable() {
      if (state.busy) return;
      state.busy = true;
      state.err = '';
      renderModal();
      try {
        let count = state.status ? state.status.subscriptions : 0;
        if (state.sub) {
          try {
            const r = await api('/api/push/unsubscribe', { endpoint: state.sub.endpoint });
            count = r.subscriptions;
          } catch (_) { /* still unsubscribe locally */ }
          try { await state.sub.unsubscribe(); } catch (_) { /* ignore */ }
        }
        state.sub = null;
        if (state.status) state.status = Object.assign({}, state.status, { subscriptions: count });
        toast('Push alerts turned off', 'ok');
      } catch (ex) {
        state.err = ex.message || 'Could not disable push alerts';
      } finally {
        state.busy = false;
        renderModal();
      }
    }

    async function doTest() {
      if (state.busy) return;
      state.busy = true;
      state.err = '';
      renderModal();
      try {
        const r = await api('/api/push/test', {});
        if (state.status && typeof r.subscriptions === 'number') {
          state.status = Object.assign({}, state.status, { subscriptions: r.subscriptions });
        }
        if (r.delivered > 0) {
          toast('Test push sent (' + r.delivered + ' device' + (r.delivered === 1 ? '' : 's') + ')', 'ok');
        } else {
          state.err = 'No device accepted the test push. Try disabling and re-enabling alerts.';
        }
      } catch (ex) {
        state.err = ex.message || 'Test push failed';
      } finally {
        state.busy = false;
        renderModal();
      }
    }

    loadState();
  }

  // ---------------------------------------------------------------- renderers
  const STATE_TEXT = { running: 'Running', paused: 'Paused', connecting: 'Connecting', disconnected: 'Offline',
    error: 'Error', starting: 'Starting' };

  function renderStatus(s) {
    view.badge.textContent = (s.mode || '').toUpperCase();
    view.badge.className = 'badge mode-' + s.mode;
    view.dot.className = 'dot ' + (s.connected ? 'ok' : 'bad');
    view.state.textContent = STATE_TEXT[s.state] || s.state;

    const kids = [h('h2', {}, h('span', { text: 'Gap Short Ledger ($100k Base)' }),
      h('span', { text: s.account || '' }))];
    kids.push(h('div', { class: 'big', text: money(s.net_liquidation) }));

    const grid = [
      stat('Return vs $100k', pct(s.total_return_pct, true), tone(s.total_return_pct)),
      stat('Today', money(s.day_pnl, true), tone(s.day_pnl)),
      stat('From peak', pct(s.drawdown_pct, true), tone(s.drawdown_pct)),
      stat('Open shorts', isNum(s.positions) ? s.positions + ' / ' + s.max_positions : '–'),
      stat('Margin used', pct(s.margin_use_pct)),
    ];
    const share = (m) => { const n = Math.round(1 / m); return Math.abs(1 / m - n) < 0.05 ? '1/' + n : m.toFixed(2); };
    if (s.sizing && s.sizing.mode === 'perbet_dd') {
      grid.push(stat('Room before limit', pct(s.cushion_pct)));
      grid.push(stat('Sizing', 'Per-bet Kelly, ' + Math.round(s.sizing.dd_limit * 100) + '% limit'));
    } else if (s.sizing && s.sizing.mode === 'perbet') {
      grid.push(stat('Sizing', 'Per-bet Kelly × ' + share(s.sizing.kelly_mult)));
    } else if (s.sizing && s.sizing.mode === 'perbet_house') {
      grid.push(stat('Profit this year', pct(s.house_pct) + ' of account'));
      grid.push(stat('Sizing', 'Kelly × ' + share(s.sizing.kelly_mult) + ', profit × ' + share(s.sizing.profit_kelly_mult)));
    } else if (s.sizing) {
      grid.push(stat('Sizing', (s.sizing.static_pct * 100).toFixed(1) + '% per short'));
    }
    kids.push(h('div', { class: 'grid' }, grid));

    if (s.demo) kids.push(h('div', { class: 'note', text: 'Demo day ' + s.demo.day + ' (' + s.demo.done + ' of ' + s.demo.total + ')' }));
    else if (s.next && s.next.name) {
      const mins = s.next.in_minutes;
      const inText = isNum(mins) ? ' (in ' + (mins >= 60 ? Math.floor(mins / 60) + 'h ' : '') + (mins % 60) + 'm)' : '';
      kids.push(h('div', { class: 'note', text: 'Next: ' + s.next.name + ' ' + s.next.at + inText }));
    }
    if (s.last_decision && s.last_decision.day) {
      const d = s.last_decision;
      const txt = 'Last close ' + d.day + ': ' + d.candidates + ' signals, ' + d.placed + ' shorts, ' + d.exits + ' day-3 exits' + (d.note ? ' (' + d.note + ')' : '');
      kids.push(h('div', { class: 'note', text: txt }));
    }
    if (s.mode === 'shadow') kids.push(h('div', { class: 'note', text: 'Shadow mode: read-only, the bot only logs what it would do.' }));
    if (s.problem) kids.push(h('div', { class: 'warn', text: s.problem }));
    view.account.replaceChildren(...kids);
  }

  function renderControls(s, positions) {
    const paused = s.state === 'paused';
    const real = positions.filter((p) => !p.virtual);
    const pauseBtn = h('button', { class: 'btn ' + (paused ? 'primary' : ''), type: 'button',
      text: paused ? 'Resume trading' : 'Pause new shorts', onclick: () => togglePause(paused) });
    const flatBtn = h('button', { class: 'btn danger', type: 'button', text: 'Close all',
      disabled: !real.length, onclick: flattenAll });
    view.controls.replaceChildren(h('h2', { text: 'Controls' }),
      h('div', { class: 'row' }, pauseBtn, flatBtn),
      h('div', { class: 'note', text: paused
        ? 'Paused: no new shorts. Open shorts keep their stops, targets and day-3 exits.'
        : 'Pausing stops new shorts only. Open shorts stay protected.' }),
      h('div', { class: 'ctl-row push-ctl' },
        h('span', { text: 'Phone push alerts' }),
        h('button', { class: 'btn small', type: 'button', text: 'Alerts', onclick: openPushModal })));
  }

  function renderPositions(list) {
    const virtual = list.length > 0 && list.every((p) => p.virtual);
    const kids = [h('h2', {}, h('span', { text: virtual ? 'Virtual shorts' : 'Open shorts' }), h('span', { text: String(list.length) }))];
    if (!list.length) kids.push(h('div', { class: 'empty', text: 'No open shorts' }));
    for (const p of list) {
      kids.push(h('div', { class: 'item' },
        h('div', { class: 'item-head' },
          h('span', {}, h('span', { class: 'sym', text: p.symbol }), p.setups ? h('span', { class: 'chip', text: p.setups }) : null,
            p.virtual ? h('span', { class: 'chip would', text: 'virtual' }) : null),
          h('span', { class: tone(p.pnl), text: money(p.pnl, true) + '  ' + pct(p.pnl_pct, true) })),
        h('div', { class: 'sub', text: shares(p.shares) + ' sh, entry ' + price(p.entry) + ', mark ' + price(p.last) }),
        h('div', { class: 'sub', text: 'Stop ' + price(p.stop) + ' · ' +
          (isNum(p.target) && p.target > 0 ? 'target ' + price(p.target) : '3d MOC exit') +
          (isNum(p.day) ? ' · day ' + p.day + ' of ' + p.hold_days : '') }),
        p.virtual ? null : h('div', { class: 'item-actions' }, h('button', { class: 'btn danger small', type: 'button', text: 'Close',
          onclick: () => closeOne(p.symbol) }))));
    }
    if (virtual) kids.push(h('div', { class: 'note', text: 'Shadow mode: what the bot would hold, priced at the last close it recorded.' }));
    view.positions.replaceChildren(...kids);
  }

  function renderSignals(data) {
    const kids = [h('h2', {}, h('span', { text: 'Signals' }), h('span', { text: data.day || '' }))];
    if (!data.signals || !data.signals.length) kids.push(h('div', { class: 'empty', text: 'No signals yet' }));
    for (const s of data.signals || []) {
      const cls = s.action === 'placed' ? 'placed' : (s.action === 'would place' ? 'would' : (s.action === 'error' ? 'error' : ''));
      kids.push(h('div', { class: 'item' },
        h('div', { class: 'item-head' },
          h('span', {}, h('span', { class: 'sym', text: s.symbol }), h('span', { class: 'chip', text: s.setups || '' })),
          h('span', { class: 'chip ' + cls, text: s.action })),
        h('div', { class: 'sub', text: 'Score ' + (isNum(s.score) ? s.score.toFixed(2) : '–') + (s.notional ? ' · ' + money(s.notional) : '') + ' · ' + (s.detail || '') })));
    }
    view.signals.replaceChildren(...kids);
  }

  function renderEquity(rows) {
    const kids = [h('h2', { text: 'Equity' })];
    const vals = rows.map((r) => r.nlv).filter(isNum);
    if (vals.length < 2) {
      kids.push(h('div', { class: 'empty', text: 'Builds up after a few trading days' }));
    } else {
      const lo = Math.min(...vals), hi = Math.max(...vals), span = hi - lo || 1;
      const pts = vals.map((v, i) => (i / (vals.length - 1) * 100).toFixed(2) + ',' + (38 - (v - lo) / span * 34).toFixed(2)).join(' ');
      const chart = svg('svg', { class: 'spark', viewBox: '0 0 100 40', preserveAspectRatio: 'none', role: 'img', 'aria-label': 'Equity chart' });
      chart.appendChild(svg('line', { class: 'base', x1: 0, y1: 39.5, x2: 100, y2: 39.5 }));
      chart.appendChild(svg('polyline', { points: pts }));
      const change = (vals[vals.length - 1] / vals[0] - 1) * 100;
      kids.push(chart, h('div', { class: 'note', text: rows[0].day + ' → ' + rows[rows.length - 1].day + ': ' + pct(change, true) + ' (low ' + money(lo) + ', high ' + money(hi) + ')' }));
    }
    view.equity.replaceChildren(...kids);
  }

  // ---------------------------------------------------------------- end-of-day report
  const VERDICT = { ok: 'On track', watch: 'Watch', bad: 'Problem', early: 'Too early' };
  const EXEC_VERDICT = { ok: 'Good', watch: 'Watch', bad: 'Problem', early: 'Too early' };

  function pill(verdict, labels) {
    return h('span', { class: 'pill ' + (verdict || 'early'), text: (labels || VERDICT)[verdict] || verdict || '' });
  }

  function legend(items) {
    return h('div', { class: 'legend' }, items.map(([cls, label]) => h('span', { class: 'key' }, h('span', { class: 'sw ' + cls }), label)));
  }

  function cumChart(series, shadow) {
    const W = 100, H = 60, n = series.length;
    const x = (i) => (i / (n - 1) * W).toFixed(2);
    const vals = [0];
    for (const s of series) {
      vals.push(s.theory, s.expected + 2 * s.sd, s.expected - 2 * s.sd);
      if (!shadow && isNum(s.actual)) vals.push(s.actual);
    }
    const lo = Math.min(...vals), hi = Math.max(...vals), span = hi - lo || 1;
    const y = (v) => (H - 2 - (v - lo) / span * (H - 4)).toFixed(2);
    const c = svg('svg', { class: 'chart', viewBox: '0 0 ' + W + ' ' + H, preserveAspectRatio: 'none', role: 'img',
      'aria-label': 'Profit since the start: actual, backtest and expected, with the normal range' });
    for (const [k, cls] of [[2, 'band2'], [1, 'band1']]) {
      const up = series.map((s, i) => x(i) + ',' + y(s.expected + k * s.sd));
      const down = series.map((s, i) => x(i) + ',' + y(s.expected - k * s.sd)).reverse();
      c.appendChild(svg('polygon', { class: cls, points: up.concat(down).join(' ') }));
    }
    c.appendChild(svg('line', { class: 'zero', x1: 0, x2: W, y1: y(0), y2: y(0) }));
    const line = (key, cls) => {
      const pts = series.map((s, i) => (isNum(s[key]) ? x(i) + ',' + y(s[key]) : null)).filter(Boolean);
      if (pts.length > 1) c.appendChild(svg('polyline', { class: cls, points: pts.join(' ') }));
    };
    line('expected', 'exp');
    line('theory', 'theory');
    if (!shadow) line('actual', 'actual');
    return c;
  }

  function dailyChart(daily, shadow) {
    const W = 100, H = 44, n = daily.length, slot = W / n;
    const keys = shadow ? ['theory'] : ['actual', 'theory'];
    const vals = [];
    for (const d of daily) for (const k of keys.concat(['expected'])) if (isNum(d[k])) vals.push(Math.abs(d[k]));
    const m = Math.max(1, ...vals);
    const y = (v) => H / 2 - v / m * (H / 2 - 1);
    const c = svg('svg', { class: 'bars', viewBox: '0 0 ' + W + ' ' + H, preserveAspectRatio: 'none', role: 'img',
      'aria-label': 'Daily profit: actual and backtest' });
    c.appendChild(svg('line', { class: 'zero', x1: 0, x2: W, y1: H / 2, y2: H / 2 }));
    daily.forEach((d, i) => {
      const width = slot * (shadow ? 0.6 : 0.34);
      keys.forEach((k, j) => {
        if (!isNum(d[k])) return;
        const top = Math.min(y(d[k]), H / 2), height = Math.max(Math.abs(y(d[k]) - H / 2), 0.3);
        c.appendChild(svg('rect', { class: 'bar-' + k, x: (i * slot + slot * 0.13 + j * width * 1.1).toFixed(2), y: top.toFixed(2),
          width: width.toFixed(2), height: height.toFixed(2) }));
      });
      if (isNum(d.expected)) {
        c.appendChild(svg('line', { class: 'exp-tick', x1: (i * slot + slot * 0.08).toFixed(2), x2: ((i + 1) * slot - slot * 0.08).toFixed(2),
          y1: y(d.expected).toFixed(2), y2: y(d.expected).toFixed(2) }));
      }
    });
    return c;
  }

  function eventItem(e) {
    const chipText = e.type === 'new' ? 'new' : e.type === 'exit' ? (e.reason || 'exit') : e.type === 'missed' ? 'missed' : 'differs';
    const chipCls = e.type === 'new' ? 'placed' : e.type === 'missed' ? 'error' : (e.type === 'diverged' ? 'warn' : '');
    const head = (right, cls) => h('div', { class: 'item-head' },
      h('span', {}, h('span', { class: 'sym', text: e.symbol }), h('span', { class: 'chip ' + chipCls, text: chipText }),
        e.virtual ? h('span', { class: 'chip would', text: 'virtual' }) : null),
      h('span', { class: cls || 'muted', text: right }));
    let right = '', cls = 'muted', sub = '';
    if (e.type === 'new') {
      right = 'edge ' + frac(e.exp_ret, true);
      sub = e.virtual ? 'Would enter ' + shares(e.shares) + ', ref ' + price(e.close)
        : 'Entered ' + shares(e.shares) + ' at ' + price(e.fill);
    } else if (e.type === 'exit') {
      right = money(e.pnl, true);
      cls = tone(e.pnl);
      sub = e.virtual ? 'Settled at ' + price(e.fill) + ', ' + frac(e.ret, true)
        : 'Settled · backtest ' + (e.model_open ? 'still open' : '(' + e.model_reason + '), fills ' + money(e.gap, true));
    } else if (e.type === 'missed') {
      right = 'edge ' + frac(e.exp_ret, true);
      sub = 'Not entered: ' + e.note;
    } else {
      right = 'check';
      cls = 'warn-text';
      sub = 'The backtest exited at the ' + e.reason + ', but the real position is still open.';
    }
    return h('div', { class: 'item' }, head(right, cls), h('div', { class: 'sub', text: sub }));
  }

  function renderDay(r) {
    const head = h('h2', {}, h('span', { text: 'Day report' }), h('span', { text: r.day || '' }));
    if (!r.day || !r.today) {
      view.day.replaceChildren(head, h('div', { class: 'empty', text: 'Appears after the first close the bot records (16:15 New York time).' }));
      return;
    }
    const t = r.today, shadow = r.mode === 'shadow';
    const grid = shadow
      ? [stat('Shadow book', money(t.theory, true), tone(t.theory)), stat('Expected', money(t.expected, true), tone(t.expected))]
      : [stat('Actual', money(t.actual, true), tone(t.actual)), stat('Backtest', money(t.theory, true), tone(t.theory)),
        stat('Fills vs backtest', money(t.gap, true), tone(t.gap)), stat('Expected', money(t.expected, true), tone(t.expected))];
    const kids = [head, h('div', { class: 'grid' }, grid)];
    const events = r.events || [];
    if (events.length) kids.push(h('div', { class: 'sub-h', text: 'Today' }), ...events.map(eventItem));
    else kids.push(h('div', { class: 'note', text: 'No new entries or exits on this day.' }));
    if ((r.daily || []).length >= 2) {
      kids.push(h('div', { class: 'sub-h', text: 'Last ' + r.daily.length + ' days' }), dailyChart(r.daily, shadow),
        legend(shadow ? [['theory', 'Shadow book'], ['exp', 'Expected']] : [['actual', 'Actual'], ['theory', 'Backtest'], ['exp', 'Expected']]));
    }
    view.day.replaceChildren(...kids);
  }

  function renderEdge(r) {
    const ed = r.edge || {}, ex = r.execution || {}, mi = r.missed || {}, shadow = r.mode === 'shadow';
    const kids = [h('h2', {}, h('span', { text: 'Edge check' }), h('span', { text: (ed.n || 0) + ' trades' }))];
    kids.push(h('div', { class: 'verdict' }, pill(ed.verdict), h('span', { text: ed.text || '' })));
    const series = r.series || [];
    if (series.length >= 2) {
      const last = series[series.length - 1];
      kids.push(h('div', { class: 'sub-h', text: 'Profit since the start' }), cumChart(series, shadow),
        legend((shadow ? [] : [['actual', 'Actual ' + money(last.actual, true)]]).concat([
          ['theory', (shadow ? 'Shadow book ' : 'Backtest ') + money(last.theory, true)],
          ['exp', 'Expected ' + money(last.expected, true)],
          ['band', 'Normal range ' + money(last.expected - 2 * last.sd, true) + ' to ' + money(last.expected + 2 * last.sd, true)]])));
    } else {
      kids.push(h('div', { class: 'empty', text: 'The chart builds up after a few closes.' }));
    }
    const grid = [stat('Per trade, backtest', frac(ed.live_mean, true), tone(ed.live_mean)), stat('Expected', frac(ed.expected_mean, true))];
    if (isNum(ed.rank)) grid.push(stat('Typical-trade rank', Math.round(ed.rank * 100) + ' (normal ' + Math.round(ed.rank_lo * 100) + '–' + Math.round(ed.rank_hi * 100) + ')'));
    if (ed.ci) grid.push(stat('95% range per trade', frac(ed.ci[0], true) + ' to ' + frac(ed.ci[1], true)));
    kids.push(h('div', { class: 'grid' }, grid));
    if (!shadow) {
      kids.push(h('div', { class: 'sub-h', text: 'Execution' }), h('div', { class: 'verdict' }, pill(ex.verdict, EXEC_VERDICT), h('span', { text: ex.text || '' })));
      if (ex.n) {
        kids.push(h('div', { class: 'grid' }, stat('Per trade, actual', frac(ex.actual_ret, true), tone(ex.actual_ret)),
          stat('Same trades, backtest', frac(ex.backtest_ret, true), tone(ex.backtest_ret)),
          stat('Fills vs backtest', frac(ex.gap, true) + ' per trade', tone(ex.gap)), stat('In dollars', money(ex.gap_usd, true), tone(ex.gap_usd))));
      }
    }
    if (mi.n) {
      const reasons = Object.entries(mi.reasons || {}).map(([k, v]) => v + ' ' + k).join(', ');
      kids.push(h('div', { class: 'note', text: 'Missed signals: ' + mi.n + ' (' + reasons + '). The backtest made ' + money(mi.theory_usd, true) + ' on them.' }));
    }
    view.edge.replaceChildren(...kids);
  }

  function renderCompare(r) {
    const list = r.trades || [];
    const kids = [h('h2', {}, h('span', { text: 'Trades vs backtest' }), h('span', { text: list.length ? 'last ' + list.length : '' }))];
    if (!list.length) kids.push(h('div', { class: 'empty', text: 'No closed trades yet' }));
    for (const t of list) {
      const main = isNum(t.actual) ? t.actual : t.backtest;
      const bits = ['backtest ' + frac(t.backtest, true) + ' (' + (t.backtest_reason || '') + ')'];
      if (isNum(t.actual)) bits.unshift('actual ' + frac(t.actual, true));
      if (isNum(t.gap)) bits.push('fills ' + frac(t.gap, true));
      bits.push('expected ' + frac(t.expected, true));
      kids.push(h('div', { class: 'item' },
        h('div', { class: 'item-head' },
          h('span', {}, h('span', { class: 'sym', text: t.symbol }), h('span', { class: 'chip', text: t.setups }),
            t.virtual ? h('span', { class: 'chip would', text: 'virtual' }) : null),
          h('span', { class: tone(main), text: frac(main, true) })),
        h('div', { class: 'sub', text: t.day + ' → ' + (t.exit_day || '') }),
        h('div', { class: 'sub', text: bits.join(' · ') })));
    }
    view.compare.replaceChildren(...kids);
  }

  function renderReport(r) {
    renderDay(r);
    renderEdge(r);
    renderCompare(r);
  }

  function renderOrders(list) {
    const kids = [h('h2', {}, h('span', { text: 'Working orders' }), h('span', { text: String(list.length) }))];
    if (!list.length) kids.push(h('div', { class: 'empty', text: 'None' }));
    for (const o of list) {
      const px = o.stop ? 'stop ' + price(o.stop) : (o.limit ? 'limit ' + price(o.limit) : o.type);
      kids.push(h('div', { class: 'item' }, h('div', { class: 'item-head' },
        h('span', {}, h('span', { class: 'sym', text: o.symbol }), h('span', { class: 'chip', text: o.role })),
        h('span', { class: 'muted', text: o.status })),
      h('div', { class: 'sub', text: o.action + ' ' + shares(o.qty) + ' · ' + px })));
    }
    view.orders.replaceChildren(...kids);
  }

  function renderTrades(list) {
    const kids = [h('h2', { text: 'Recent trades' })];
    const closed = list.filter((t) => t.status === 'closed').slice(0, 15);
    if (!closed.length) kids.push(h('div', { class: 'empty', text: 'No closed trades yet' }));
    for (const t of closed) {
      kids.push(h('div', { class: 'item' }, h('div', { class: 'item-head' },
        h('span', {}, h('span', { class: 'sym', text: t.symbol }), h('span', { class: 'chip', text: t.exit_reason || '' })),
        h('span', { class: tone(t.pnl), text: money(t.pnl, true) })),
      h('div', { class: 'sub', text: t.entry_date + ' → ' + (t.exit_date || '') + ' · ' + (t.setups || '') })));
    }
    view.trades.replaceChildren(...kids);
  }

  function renderEvents(list) {
    const kids = [h('h2', { text: 'Activity' })];
    for (const e of list.slice(0, 25)) {
      kids.push(h('div', { class: 'event ' + e.level }, h('span', { class: 'ts', text: (e.ts || '').replace('T', ' ').slice(5, 16) }), e.message));
    }
    view.events.replaceChildren(...kids);
  }

  // ---------------------------------------------------------------- Dux intraday setups
  const STAGE_TEXT = { premarket: '9:20 pre-market', open: '9:31 open', entry: '10:00 entries', exit: '15:44 market exits',
    reconcile: '16:12 reconcile' };

  function renderDuxStatus(s) {
    if (!s || !s.enabled) {
      view.duxStatus.replaceChildren(h('h2', { text: 'Dux setups' }), h('div', { class: 'empty', text: 'Off ([dux] enabled = false)' }));
      return;
    }
    const live = s.live || {};
    const mode = s.trading ? (s.paused ? 'paused (virtual only)' : 'real orders') : 'virtual only';
    const kids = [h('h2', {}, h('span', { text: 'Dux: Gap-up short + First Red Day' }), h('span', { text: mode }))];
    kids.push(h('div', { class: 'grid' },
      stat('Gap size', frac(s.sizes.gap)), stat('FRD size', frac(s.sizes.frd)),
      stat('Live trades', String(live.trades || 0)), stat('Live mean / trade', frac(live.mean_net, true), tone(live.mean_net)),
      stat('Live win rate', frac(live.win_rate)), stat('Actual vs model', frac(live.mean_vs_model, true), tone(live.mean_vs_model))));
    kids.push(h('div', { class: 'note', text: 'Today: ' + Object.entries(s.stages || {}).map(([k, v]) => (v ? '✓ ' : '· ') + STAGE_TEXT[k]).join('  ') }));
    for (const p of (s.open_live || [])) {
      kids.push(h('div', { class: 'note', text: 'Open Dux short: ' + p.symbol + ' (' + p.setup + ', ' + p.day + ') ' +
        Number(p.shares || 0).toLocaleString() + ' sh @ ' + (p.entry_px == null ? '?' : Number(p.entry_px).toPrecision(4)) +
        ', stop ' + (p.stop == null ? '?' : Number(p.stop).toPrecision(4)) }));
    }
    const btn = h('button', { class: 'btn ' + (s.paused ? 'primary' : ''), type: 'button',
      text: s.paused ? 'Resume Dux' : 'Pause Dux', onclick: () => toggleDux(s.paused) });
    kids.push(h('div', { class: 'row' }, btn));
    if (s.problem) kids.push(h('div', { class: 'warn', text: s.problem }));
    view.duxStatus.replaceChildren(...kids);
  }

  function traceRow(r) {
    const mark = r.passed === 1 ? '✓' : (r.passed === 0 ? '✗' : '·');
    const val = isNum(r.value) ? (Math.abs(r.value) >= 1000 ? Math.round(r.value).toLocaleString('en-US') : String(Math.round(r.value * 10000) / 10000)) : String(r.value);
    return h('div', { class: 'sub ' + (r.passed === 0 ? 'neg' : '') },
      mark + ' ' + r.stage + ' · ' + r.rule + ' = ' + val + (r.threshold ? ' (' + r.threshold + ')' : '') + (r.note ? ' — ' + r.note : ''));
  }

  function renderDuxDay(d) {
    const kids = [h('h2', {}, h('span', { text: 'Today\'s decisions' }), h('span', { text: d.day || '' }))];
    const cands = d.candidates || [];
    if (!cands.length) kids.push(h('div', { class: 'empty', text: 'No candidates yet (pre-market scan at 9:20 New York time)' }));
    const byTrade = {};
    for (const t of d.trades || []) byTrade[t.setup + ':' + t.symbol] = t;
    for (const c of cands) {
      const t = byTrade[c.setup + ':' + c.symbol];
      const rows = (d.trace || []).filter((r) => r.symbol === c.symbol && r.setup === c.setup);
      const details = h('details', {}, h('summary', { text: rows.length + ' rule checks' }), ...rows.map(traceRow));
      const cls = c.status === 'ordered' ? 'placed' : (c.status === 'virtual' ? 'would' : (c.status === 'rejected' || c.status === 'error' ? 'error' : ''));
      kids.push(h('div', { class: 'item' },
        h('div', { class: 'item-head' },
          h('span', {}, h('span', { class: 'sym', text: c.symbol }), h('span', { class: 'chip', text: c.setup })),
          h('span', { class: 'chip ' + cls, text: c.status })),
        h('div', { class: 'sub', text: c.reason || '' }),
        t ? h('div', { class: 'sub ' + tone(t.pnl), text: t.kind + ' ' + t.status + ': ' + shares(t.shares) + ' sh, entry ' + price(t.entry_px) +
          ', exit ' + price(t.exit_px) + (t.exit_reason ? ' (' + t.exit_reason + ')' : '') + ', P&L ' + money(t.pnl, true) +
          (isNum(t.model_net) ? ' · model ' + frac(t.model_net, true) : '') }) : null,
        details));
    }
    view.duxDay.replaceChildren(...kids);
  }

  function renderDuxEdge(s) {
    const kids = [h('h2', { text: 'Live edge (shadow book, all days)' })];
    const rows = (s && s.shadow) || [];
    if (!rows.length) kids.push(h('div', { class: 'empty', text: 'Builds up after the first session (16:12 New York time).' }));
    const exp = (s && s.expected_net) || {};
    for (const r of rows) {
      const e = exp[r.variant];
      kids.push(h('div', { class: 'item' }, h('div', { class: 'item-head' },
        h('span', {}, h('span', { class: 'sym', text: r.variant }), h('span', { class: 'chip', text: r.setup })),
        h('span', { class: tone(r.mean_net), text: frac(r.mean_net, true) + ' / trade' })),
      h('div', { class: 'sub', text: r.n + ' trades · win ' + frac(r.win) + ' · t ' + (isNum(r.t) ? r.t.toFixed(2) : '–') +
        ' · worst ' + frac(r.worst, true) + (isNum(e) ? ' · backtest ' + frac(e, true) : '') })));
    }
    view.duxEdge.replaceChildren(...kids);
  }

  async function toggleDux(paused) {
    try {
      await api(paused ? '/api/dux/resume' : '/api/dux/pause', {});
      toast(paused ? 'Dux resumed' : 'Dux paused', 'ok');
      refresh();
    } catch (e) { toast(e.message, 'bad'); }
  }

  // ---------------------------------------------------------------- ZAB intraday QQQ noise-area breakout
  function renderZab(zs, zd) {
    if (!zs || !zs.enabled) {
      view.zabStatus.replaceChildren(h('h2', { text: 'ZAB intraday (3x QQQ)' }), h('div', { class: 'empty', text: 'Off ([zab] enabled = false)' }));
      view.zabCheckpoints.replaceChildren();
      view.zabTrades.replaceChildren();
      return;
    }
    const mode = zs.trading ? (zs.paused ? 'paused' : 'real orders') : 'virtual only';
    const act = zs.active_trade;
    const trList = (zd && zd.trades) || zs.trades_today || [];
    const dayPnl = trList.reduce((acc, t) => acc + (isNum(t.realized_pnl) ? t.realized_pnl - (t.commission || 0) : 0), 0);
    const openPnl = act && isNum(act.open_pnl) ? act.open_pnl : null;
    const markTxt = act && isNum(act.mark_px) ? price(act.mark_px) + (isNum(act.stop_px) ? ' (stop ' + price(act.stop_px) + ')' : '') : '–';
    const kids = [h('h2', {}, h('span', { text: 'ZAB: QQQ Noise-Area Breakout (TQQQ / SQQQ)' }), h('span', { text: mode }))];
    kids.push(h('div', { class: 'grid' },
      stat('Position', act ? act.direction + ' (' + act.symbol + ')' : 'FLAT'),
      stat('Open shares', act ? shares(act.remaining_shares) + ' @ ' + price(act.entry_px) : '0'),
      stat('Mark / Stop', markTxt),
      stat('Open P&L', isNum(openPnl) ? money(openPnl, true) + ' (' + pct(act.open_pnl_pct, true) + ')' : '–', tone(openPnl)),
      stat('Today realized P&L', money(dayPnl, true), tone(dayPnl)),
      stat('Guard', zs.guard_halted ? 'HALTED TODAY' : 'OK', zs.guard_halted ? 'neg' : 'pos')));
    const btn = h('button', { class: 'btn ' + (zs.paused ? 'primary' : ''), type: 'button',
      text: zs.paused ? 'Resume ZAB' : 'Pause ZAB', onclick: () => toggleZab(zs.paused) });
    kids.push(h('div', { class: 'row' }, btn));
    if (zs.problem) kids.push(h('div', { class: 'warn', text: zs.problem }));
    view.zabStatus.replaceChildren(...kids);

    const cks = (zd && zd.checkpoints) || zs.checkpoints_today || [];
    const ckKids = [h('h2', {}, h('span', { text: 'Half-hour checkpoints' }), h('span', { text: (zd && zd.day) || '' }))];
    if (!cks.length) ckKids.push(h('div', { class: 'empty', text: 'First checkpoint at 10:00 New York time.' }));
    for (const c of cks) {
      const cls = (c.action || '').startsWith('ENTER_') ? 'placed' : ((c.action || '').startsWith('EXIT_') ? 'warn' : '');
      ckKids.push(h('div', { class: 'item' },
        h('div', { class: 'item-head' },
          h('span', {}, h('span', { class: 'sym', text: c.checkpoint }),
            h('span', { class: 'chip ' + cls, text: (c.pos_before || 'FLAT') + ' → ' + (c.pos_after || 'FLAT') })),
          h('span', { class: 'muted', text: c.action || '' })),
        h('div', { class: 'sub', text: 'QQQ ' + price(c.qqq_px) + ' · LB ' + price(c.lb) + ' · UB ' + price(c.ub) + ' · VWAP ' + price(c.vwap) }),
        h('div', { class: 'sub', text: (c.shares ? shares(c.shares) + ' ' + (c.symbol || '') + ' (' + money(c.notional) + ') · ' : '') +
          'IM ' + frac(c.im_pct) + ' · MM ' + frac(c.mm_pct) + (c.reason ? ' · ' + c.reason : '') })));
    }
    view.zabCheckpoints.replaceChildren(...ckKids);

    const trKids = [h('h2', { text: 'ZAB trades today' })];
    if (!trList.length) trKids.push(h('div', { class: 'empty', text: 'No ZAB trades today.' }));
    for (const t of trList) {
      const net = (t.realized_pnl || 0) - (t.commission || 0);
      trKids.push(h('div', { class: 'item' },
        h('div', { class: 'item-head' },
          h('span', {}, h('span', { class: 'sym', text: t.symbol }), h('span', { class: 'chip', text: t.direction }),
            h('span', { class: 'chip ' + (t.status === 'open' ? 'placed' : ''), text: t.status })),
          h('span', { class: tone(net), text: money(net, true) })),
        h('div', { class: 'sub', text: shares(t.shares) + ' sh @ ' + price(t.entry_px) + ' (' + (t.entry_checkpoint || '') + ')' +
          (t.exit_px ? ' → exit ' + price(t.exit_px) + ' (' + (t.exit_reason || '') + ')' : ' · open (' + shares(t.remaining_shares) + ' sh rem)') })));
    }
    view.zabTrades.replaceChildren(...trKids);
  }

  async function toggleZab(paused) {
    try {
      await api(paused ? '/api/zab/resume' : '/api/zab/pause', {});
      toast(paused ? 'ZAB resumed' : 'ZAB paused', 'ok');
      refresh();
    } catch (e) { toast(e.message, 'bad'); }
  }

  // ---------------------------------------------------------------- Golden+3P combo bot
  const DOW = ['Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat', 'Sun'];
  const num = (v, d) => isNum(v) ? v.toFixed(d === undefined ? 3 : d) : '–';
  const onOff = (on) => h('span', { class: 'chip ' + (on ? 'placed' : ''), text: on ? 'ON' : 'OFF' });
  const check = (label, value, rule, ok) => h('div', { class: 'sub ' + (ok === false ? 'neg' : '') },
    (ok === true ? '✓ ' : ok === false ? '✗ ' : '· ') + label + ' = ' + value + (rule ? ' (' + rule + ')' : ''));

  function renderComboStatus(s) {
    if (!s || !s.enabled) {
      view.comboStatus.replaceChildren(h('h2', { text: 'Golden+3P' }), h('div', { class: 'empty', text: 'Off ([combo] enabled = false)' }));
      for (const k of ['comboPillars', 'comboGolden', 'comboPcs', 'comboBook', 'comboFills']) view[k].replaceChildren();
      return;
    }
    const L = s.ledger || {}, sig = s.signals || {}, cal = (sig.calendar || {});
    const mode = s.trading ? (s.paused ? 'paused' : 'real orders') : (s.paused ? 'paused (virtual)' : 'virtual only');
    const kids = [h('h2', {}, h('span', { text: 'Golden+3P ($' + Math.round((L.initial_capital || 0) / 1000) + 'k ledger)' }), h('span', { text: mode }))];
    kids.push(h('div', { class: 'big', text: money(L.nav) }));
    kids.push(h('div', { class: 'grid' },
      stat('Return', frac(isNum(L.nav) && L.initial_capital ? L.nav / L.initial_capital - 1 : null, true), tone(L.nav - L.initial_capital)),
      stat('Incl. virtual PCS', money(L.nav_incl_pcs)), stat('Golden sleeve', money(L.golden)), stat('3-Pillar sleeve', money(L.threep)),
      stat('Cash', money(L.cash, true), tone(L.cash)), stat('Gross', isNum(L.gross) && L.nav ? (L.gross / L.nav).toFixed(2) + 'x' : '–'),
      stat('Mode', (s.mode || '').toUpperCase() + (s.trade_flag ? ' · trade on' : ' · trade off')),
      stat('TWS', s.connected ? 'connected (client ' + s.client_id + ')' : 'offline')));
    const na = s.next_action || {};
    if (na.stage) kids.push(h('div', { class: 'note', text: 'Next: ' + na.stage + ' ' + (na.at || '').replace('T', ' ') + ' New York' }));
    kids.push(h('div', { class: 'note', text: 'Today: ' + Object.entries(s.stages || {}).map(([k, v]) => (v ? '✓ ' : '· ') + k).join('  ') }));
    if (sig.session) {
      kids.push(h('div', { class: 'note', text: 'Decided ' + sig.day + ' for session ' + sig.session + ': trading day ' + cal.tdm +
        ' of month, ' + cal.td_rem + ' left, ' + (DOW[cal.dow] || '?') }));
    }
    if (sig.regt) kids.push(h('div', { class: 'note', text: 'Reg-T: ' + frac(sig.regt.util_after) + ' of NAV after guard (max ' +
      frac(s.weights.regt_max_util) + ')' + (sig.regt.scale < 1 ? ', 3-Pillar scaled x' + sig.regt.scale.toFixed(2) : '') }));
    if (sig.executed) kids.push(h('div', { class: 'note', text: 'Orders: ' + sig.executed.sent + ' sent, ' + sig.executed.filled + ' filled, ' +
      sig.executed.skipped + ' skipped' + (sig.note ? ' (' + sig.note + ')' : '') }));
    for (const p of (sig.problems || [])) kids.push(h('div', { class: 'warn', text: p }));
    if (s.problem) kids.push(h('div', { class: 'warn', text: s.problem }));
    const pauseBtn = h('button', { class: 'btn ' + (s.paused ? 'primary' : ''), type: 'button',
      text: s.paused ? 'Resume Golden+3P' : 'Pause Golden+3P', onclick: () => toggleCombo(s.paused) });
    const flatBtn = h('button', { class: 'btn danger', type: 'button', text: 'Sell all (combo)', onclick: flattenCombo });
    kids.push(h('div', { class: 'row' }, pauseBtn, flatBtn));
    view.comboStatus.replaceChildren(...kids);
    renderComboPillars(s);
    renderComboGolden(s);
    renderComboPcs(s);
    renderComboBook(s);
  }

  function renderComboPillars(s) {
    const tp = (s.signals || {}).pillars;
    const kids = [h('h2', {}, h('span', { text: '3-Pillar (next session)' }), h('span', { text: (s.signals || {}).session || '' }))];
    if (!tp) { view.comboPillars.replaceChildren(...kids, h('div', { class: 'empty', text: 'First decision at close − 14 min.' })); return; }
    const p1 = tp.P1 || {}, p2 = tp.P2 || {}, p3 = tp.P3 || {};
    kids.push(h('div', { class: 'item' }, h('div', { class: 'item-head' }, h('span', {}, h('span', { class: 'sym', text: 'P1 ' + (p1.hold || 'bonds') }),
      h('span', { class: 'chip', text: 'TMF / TMV' })), h('span', {}, onOff(p1.on), ' ', money(p1.target))),
    check('td_rem', p1.td_rem, '≤1 → TMF; ≤4 and SPY−TLT MTD > 0 → TMF', p1.hold === 'TMF' ? true : null),
    check('tdm', p1.tdm, '≤7 → TMV', p1.hold === 'TMV' ? true : null),
    check('SPY − TLT MTD', frac(p1.rebal_diff, true), p1.needs_mtd ? 'needed today' : 'not needed', p1.needs_mtd ? (isNum(p1.rebal_diff) ? p1.rebal_diff > 0 : false) : null),
    h('div', { class: 'sub', text: p1.reason || '' })));
    kids.push(h('div', { class: 'item' }, h('div', { class: 'item-head' }, h('span', {}, h('span', { class: 'sym', text: 'P2 UGL' }),
      h('span', { class: 'chip', text: 'gold month start' })), h('span', {}, onOff(p2.on), ' ', money(p2.target))),
    check('tdm', p2.tdm, '≤4', p2.on), h('div', { class: 'sub', text: p2.reason || '' })));
    kids.push(h('div', { class: 'item' }, h('div', { class: 'item-head' }, h('span', {}, h('span', { class: 'sym', text: 'P3 SVIX' }),
      h('span', { class: 'chip', text: 'VIX term structure' })), h('span', {}, onOff(p3.on), ' ', money(p3.target))),
    check('VIX9D/VIX', num(p3.ts_9_30), '< 0.98', isNum(p3.ts_9_30) ? p3.ts_9_30 < 0.98 : null),
    check('VIX/VIX3M', num(p3.ts_30_90), '< 0.96 (A) / < 1.00 (B)', isNum(p3.ts_30_90) ? p3.ts_30_90 < 1.0 : null),
    check('10d velocity', num(p3.ts_vel10), '< 1.00 (A) / < 0.95 (B)', isNum(p3.ts_vel10) ? p3.ts_vel10 < 1.0 : null),
    check('VIXY − 0.48·VIX', frac(p3.disloc1, true), '> 0 (A)', isNum(p3.disloc1) ? p3.disloc1 > 0 : null),
    check('session day', DOW[p3.dow] || '?', 'Mon/Wed/Fri', p3.dow_ok),
    h('div', { class: 'sub', text: p3.reason || '' })));
    view.comboPillars.replaceChildren(...kids);
  }

  function renderComboGolden(s) {
    const g = (s.signals || {}).golden;
    const kids = [h('h2', {}, h('span', { text: 'Golden 80/20' }), h('span', { text: g && g.event ? g.event : 'hold' }))];
    if (!g) { view.comboGolden.replaceChildren(...kids, h('div', { class: 'empty', text: 'No decision yet.' })); return; }
    const s11 = g.s11 || {};
    const st = g.state || [];
    kids.push(h('div', { class: 'grid' },
      stat('S11 split IEF/GLD/SGOV', st.length ? st.map((w) => Math.round(w * 100)).join(' / ') : '–'),
      stat('TQQQ share', frac(g.tq_share) + ' (cap ' + frac(g.tq_cap) + ')', isNum(g.tq_share) && g.tq_share > g.tq_cap ? 'neg' : ''),
      stat('Reload pending', g.pending ? 'yes' : 'no'), stat('Golden target', money(Object.values(g.targets || {}).reduce((a, b) => a + b, 0)))));
    kids.push(check('IEF vs SMA200', price(s11.ief_last) + ' / ' + price(s11.ief_sma), 'above → IEF on', s11.ief_on));
    kids.push(check('GLD vs SMA200', price(s11.gld_last) + ' / ' + price(s11.gld_sma), 'above → GLD on', s11.gld_on));
    kids.push(check('QQQ vs SMA200', price(g.qqq_last) + ' / ' + price(g.qqq_sma), 'reload: above; pending: > 1.03×', g.qqq_up));
    if (g.note) kids.push(h('div', { class: 'warn', text: g.note }));
    view.comboGolden.replaceChildren(...kids);
  }

  function renderComboPcs(s) {
    const p = (s.signals || {}).pcs || {};
    const kids = [h('h2', {}, h('span', { text: 'XSP put credit spread (VIX ≥ ' + (p.threshold || 30) + ')' }),
      h('span', { text: s.pcs_trade ? 'real' : 'virtual' }))];
    kids.push(h('div', { class: 'grid' }, stat('VIX prior close', num(p.vix_prev_close, 2)), stat('VIX live', num(p.vix_live, 2)),
      stat('Virtual PCS P&L', money((s.ledger || {}).pcs_virtual_pnl, true), tone((s.ledger || {}).pcs_virtual_pnl))));
    if (p.action) kids.push(h('div', { class: 'note', text: 'Last decision: ' + p.action }));
    for (const r of (s.pcs_open || [])) {
      kids.push(h('div', { class: 'item' }, h('div', { class: 'item-head' },
        h('span', {}, h('span', { class: 'sym', text: r.k_short + '/' + r.k_long + 'P' }), h('span', { class: 'chip ' + (r.source === 'real' ? 'placed' : 'would'), text: r.source })),
        h('span', { class: tone(r.pnl), text: money(r.pnl, true) })),
      h('div', { class: 'sub', text: r.contracts + ' × XSP, exp ' + r.expiry + ', credit ' + num(r.credit, 2) + ', risk ' + money(r.risk_usd) +
        ', mark ' + num(r.mark_value, 2) + (r.mark_day ? ' (' + r.mark_day + ')' : '') })));
    }
    if (!(s.pcs_open || []).length) kids.push(h('div', { class: 'empty', text: 'No open spread' }));
    view.comboPcs.replaceChildren(...kids);
  }

  function renderComboBook(s) {
    const kids = [h('h2', { text: 'Positions vs targets' })];
    for (const p of (s.positions || [])) {
      if (!p.shares && !p.target) continue;
      kids.push(h('div', { class: 'item' }, h('div', { class: 'item-head' },
        h('span', {}, h('span', { class: 'sym', text: p.symbol }), h('span', { class: 'chip', text: p.sleeve })),
        h('span', { text: money(p.value) + ' / ' + money(p.target) })),
      h('div', { class: 'sub', text: shares(p.shares) + ' sh · avg ' + price(p.avg_cost) + ' · mark ' + price(p.mark) })));
    }
    if (kids.length === 1) kids.push(h('div', { class: 'empty', text: 'No positions yet' }));
    view.comboBook.replaceChildren(...kids);
    const f = [h('h2', { text: 'Recent combo fills' })];
    for (const x of (s.fills || []).slice(0, 15)) {
      f.push(h('div', { class: 'item' }, h('div', { class: 'item-head' },
        h('span', {}, h('span', { class: 'sym', text: x.symbol }), h('span', { class: 'chip', text: x.sleeve }),
          h('span', { class: 'chip ' + (x.source === 'real' ? 'placed' : 'would'), text: x.source })),
        h('span', { class: 'muted', text: x.day })),
      h('div', { class: 'sub', text: x.side + ' ' + shares(x.shares) + ' @ ' + price(x.price) })));
    }
    if (f.length === 1) f.push(h('div', { class: 'empty', text: 'No fills yet' }));
    view.comboFills.replaceChildren(...f);
  }

  async function toggleCombo(paused) {
    try {
      await api(paused ? '/api/combo/resume' : '/api/combo/pause', {});
      toast(paused ? 'Golden+3P resumed' : 'Golden+3P paused', 'ok');
      refresh();
    } catch (e) { toast(e.message, 'bad'); }
  }

  async function flattenCombo() {
    const pw = await ask({ title: 'Sell all Golden+3P positions?', danger: true, password: true, confirmText: 'Sell all',
      message: 'Sells every combo ETF position now (market hours only) and pauses the combo bot. The gap-short bot and Dux are not touched.' });
    if (!pw) return;
    try {
      const r = await api('/api/combo/flatten', { password: pw });
      toast(r.sold + ' sell orders; Golden+3P paused', 'ok');
      refresh();
    } catch (e) { toast(e.message, 'bad'); }
  }

  // ---------------------------------------------------------------- Compare: shorts ledger vs Golden+3P
  function renderCompareTab(r) {
    const head = h('h2', {}, h('span', { text: 'Shorts vs Golden+3P' }), h('span', { text: r && r.ok ? r.start + ' → ' + r.end : '' }));
    if (!r || !r.ok) {
      view.cmpCurves.replaceChildren(head, h('div', { class: 'empty', text: (r && r.reason) || 'No data yet' }));
      view.cmpStats.replaceChildren();
      view.cmpTable.replaceChildren();
      return;
    }
    const series = [['shorts', 'theory', 'Shorts'], ['combo', 'actual', 'Golden+3P'], ['combo_incl_pcs', 'exp', '+ virtual PCS'], ['combined', 'comb', 'Combined']];
    const n = r.days.length;
    const kids = [head];
    if (n >= 2) {
      const vals = [];
      for (const [k] of series) vals.push(...r[k].map((v) => (k === 'combined' ? v / 2 : v)));
      const lo = Math.min(...vals), hi = Math.max(...vals), span = hi - lo || 1;
      const W = 100, H = 60;
      const c = svg('svg', { class: 'chart', viewBox: '0 0 ' + W + ' ' + H, preserveAspectRatio: 'none', role: 'img', 'aria-label': 'Equity curves' });
      for (const [k, cls] of series) {
        const pts = r[k].map((v, i) => (i / (n - 1) * W).toFixed(2) + ',' + (H - 2 - ((k === 'combined' ? v / 2 : v) - lo) / span * (H - 4)).toFixed(2));
        c.appendChild(svg('polyline', { class: cls, points: pts.join(' ') }));
      }
      kids.push(c, legend(series.map(([k, cls, label]) => [cls, label + ' ' + money(r[k][n - 1])])),
        h('div', { class: 'note', text: 'Each ledger normalised to ' + money(r.base) + '; the combined line is drawn at half scale (sum of both / 2).' +
          (r.shorts_adjusted_from ? ' Shorts = account NLV minus combo P&L from ' + r.shorts_adjusted_from + '.' : '') }));
    } else {
      kids.push(h('div', { class: 'empty', text: 'Curves appear after two days of overlap.' }));
    }
    view.cmpCurves.replaceChildren(...kids);
    const st = r.stats || {};
    const rows = series.map(([k, , label]) => {
      const x = st[k] || {};
      return h('tr', {}, h('td', { text: label }), h('td', { class: tone(x.total_return), text: frac(x.total_return, true) }),
        h('td', { class: 'neg', text: frac(x.max_dd) }), h('td', { text: frac(x.ann_vol) }), h('td', { text: isNum(x.sharpe) ? x.sharpe.toFixed(2) : '–' }));
    });
    view.cmpStats.replaceChildren(h('h2', {}, h('span', { text: 'Stats' }), h('span', { text: 'corr ' + (isNum(r.correlation) ? r.correlation.toFixed(2) : '–') })),
      h('table', { class: 'tbl' }, h('tr', {}, ...['', 'Total', 'Max DD', 'Vol', 'Sharpe'].map((t) => h('th', { text: t }))), ...rows));
    const table = (title, key) => {
      const periods = Object.keys((st.combo || {})[key] || {});
      return [h('div', { class: 'sub-h', text: title }), h('table', { class: 'tbl' },
        h('tr', {}, ...['', 'Shorts', 'Combo', '+PCS', 'Combined'].map((t) => h('th', { text: t }))),
        ...periods.slice().reverse().map((p) => h('tr', {}, h('td', { text: p }),
          ...['shorts', 'combo', 'combo_incl_pcs', 'combined'].map((k) => {
            const v = ((st[k] || {})[key] || {})[p];
            return h('td', { class: tone(v), text: frac(v, true) });
          }))))];
    };
    view.cmpTable.replaceChildren(h('h2', { text: 'Returns' }), ...table('Yearly', 'yearly'), ...table('Monthly', 'monthly'));
  }

  // ---------------------------------------------------------------- actions
  async function togglePause(paused) {
    const ok = await ask({
      title: paused ? 'Resume trading?' : 'Pause new shorts?',
      message: paused ? 'The bot will place new shorts again at the next close.' : 'No new shorts until you resume. Open shorts keep their stops, targets and day-3 exits.',
      confirmText: paused ? 'Resume' : 'Pause',
    });
    if (!ok) return;
    try {
      await api(paused ? '/api/resume' : '/api/pause', {});
      toast(paused ? 'Resumed' : 'Paused', 'ok');
      refresh();
    } catch (e) { toast(e.message, 'bad'); }
  }

  async function closeOne(symbol) {
    const pw = await ask({ title: 'Close ' + symbol + '?', danger: true, password: true, confirmText: 'Close short',
      message: 'Cancels its stop and target and buys it back now, or at the next open if the market is closed.' });
    if (!pw) return;
    try {
      const r = await api('/api/close', { symbol, password: pw });
      toast('Buy-back sent (' + r.order_type + ')', 'ok');
      refresh();
    } catch (e) { toast(e.message, 'bad'); }
  }

  async function flattenAll() {
    const pw = await ask({ title: 'Close all shorts?', danger: true, password: true, confirmText: 'Close all',
      message: 'Buys back every open short (gap-short bot and Dux) and pauses both. Use this only if something is wrong.' });
    if (!pw) return;
    try {
      const r = await api('/api/flatten', { password: pw });
      toast(r.covered + ' buy-backs sent; bot paused', 'ok');
      refresh();
    } catch (e) { toast(e.message, 'bad'); }
  }

  async function signOut() {
    try { await api('/api/logout', {}); } catch (_) { /* reload regardless */ }
    window.location.replace('/');
  }

  // ---------------------------------------------------------------- polling
  async function refresh() {
    if (screen === 'score') return refreshScore();
    if (!view.account) return;
    try {
      const [s, p, sg, eq, o, t, ev, rep, sb] = await Promise.all([
        api('/api/status'), api('/api/positions'), api('/api/signals'), api('/api/equity'),
        api('/api/orders'), api('/api/trades'), api('/api/events'), api('/api/report'),
        api('/api/scoreboard?period=all'),
      ]);
      if (!view.account) return;
      renderStatus(s);
      renderLivePositionsCard(view.stackPositions, sb.live);
      renderControls(s, p.positions);
      renderPositions(p.positions);
      renderSignals(sg);
      renderReport(rep);
      renderEquity(eq.equity);
      renderOrders(o.orders);
      renderTrades(t.trades);
      renderEvents(ev.events);
      try {
        const [ds, dd] = await Promise.all([api('/api/dux/status'), api('/api/dux/day')]);
        renderDuxStatus(ds);
        if (ds.enabled) { renderDuxDay(dd); renderDuxEdge(ds); } else { view.duxDay.replaceChildren(); view.duxEdge.replaceChildren(); }
      } catch (e) {
        view.duxStatus.replaceChildren(h('h2', { text: 'Dux setups' }), h('div', { class: 'warn', text: e.message }));
      }
      try {
        const [zs, zd] = await Promise.all([api('/api/zab/status'), api('/api/zab/day')]);
        renderZab(zs, zd);
      } catch (e) {
        view.zabStatus.replaceChildren(h('h2', { text: 'ZAB intraday' }), h('div', { class: 'warn', text: e.message }));
      }
      try {
        const [cs, cmp] = await Promise.all([api('/api/combo/status'), api('/api/compare')]);
        renderComboStatus(cs);
        renderCompareTab(cmp);
      } catch (e) {
        view.comboStatus.replaceChildren(h('h2', { text: 'Golden+3P' }), h('div', { class: 'warn', text: e.message }));
      }
      view.updated.textContent = 'Updated ' + new Date().toLocaleTimeString();
    } catch (e) {
      if (view.updated) view.updated.textContent = e.message;
    }
  }

  function startPolling() {
    stopPolling();
    pollTimer = setInterval(() => { if (document.visibilityState === 'visible') refresh(); }, POLL_MS);
  }

  function stopPolling() {
    if (pollTimer) clearInterval(pollTimer);
    pollTimer = null;
  }

  document.addEventListener('visibilitychange', () => {
    if (document.visibilityState === 'visible' && pollTimer) refresh();
  });

  async function boot() {
    if ('serviceWorker' in navigator) navigator.serviceWorker.register('/sw.js').catch(() => {});
    try {
      const s = await api('/api/session');
      if (s.authenticated) showMain(); else showLogin();
    } catch (_) {
      showLogin('Cannot reach the laptop. Is the service running and Tailscale on?');
    }
  }

  boot();
})();
