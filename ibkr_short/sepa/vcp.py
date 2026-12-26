"""Volatility Contraction Pattern (VCP) detector.

For each day t (where the caller's mask is true) the detector looks back over `lookback` days:

1. Base start = the most recent highest high in the window (the "left-side high" H0).
2. A zigzag with reversal threshold `theta` splits the base into swing highs and lows.
3. Each high -> following low is a contraction. If a later low undercuts an earlier one, the two
   contractions are merged, so the remaining list has rising lows (supply drying up).
4. A VCP needs >= `min_contr` contractions, a first contraction between `d1_min` and `d1_max`,
   each contraction no deeper than `shrink` x the previous one, a last contraction no deeper
   than `dlast_max`, and the pivot (start high of the last contraction) within `pivot_max_below`
   of H0. The close must still be below the pivot (not yet broken out).

Outputs at row t describe the setup as known at the close of day t; a breakout above `pivot`
can then be traded on day t+1.
"""

from __future__ import annotations
import numba as nb
import numpy as np

# Columns of the per-day result vector.
OK, PIVOT, STOP_REF, NCONTR, D1, DLAST, BASE_LEN, VDU, H0 = range(9)
NRES = 9


@nb.njit(cache=True)
def vcp_at(h, l, c, v, av50, t, lookback, min_len, theta, min_contr, d1_min, d1_max, dlast_max,
           shrink, pivot_max_below, res, zh_i, zh_v, zl_i, zl_v, sh_i, sh_v, sl_i, sl_v):
    res[OK] = 0.0
    s = t - lookback + 1
    if s < 0:
        s = 0
    i0 = s
    H0v = h[s]
    for j in range(s + 1, t + 1):
        if h[j] >= H0v:
            H0v = h[j]
            i0 = j
    base_len = t - i0
    if base_len < min_len or not (H0v > 0):
        return

    # Zigzag over the base, starting from the left-side high.
    nh = 1
    nl = 0
    zh_i[0] = i0
    zh_v[0] = H0v
    state = 0  # 0: looking for a low, 1: looking for a high
    cl = 1e30
    cli = -1
    ch = -1.0
    chi = -1
    for j in range(i0 + 1, t + 1):
        if state == 0:
            if l[j] < cl:
                cl = l[j]
                cli = j
            if cli < j and h[j] >= cl * (1.0 + theta):
                zl_i[nl] = cli
                zl_v[nl] = cl
                nl += 1
                state = 1
                ch = h[j]
                chi = j
        else:
            if h[j] > ch:
                ch = h[j]
                chi = j
            if chi < j and l[j] <= ch * (1.0 - theta):
                zh_i[nh] = chi
                zh_v[nh] = ch
                nh += 1
                state = 0
                cl = l[j]
                cli = j

    # Contractions (high -> next low); a still-falling last leg counts as a tentative contraction.
    ncand = nl
    if state == 0 and cli > zh_i[nh - 1]:
        zl_i[nl] = cli
        zl_v[nl] = cl
        ncand = nl + 1

    ns = 0
    for k in range(ncand):
        hi = zh_i[k]
        hv = zh_v[k]
        li = zl_i[k]
        lv = zl_v[k]
        while ns > 0 and lv < sl_v[ns - 1]:
            ns -= 1
            if sh_v[ns] >= hv:
                hv = sh_v[ns]
                hi = sh_i[ns]
        sh_i[ns] = hi
        sh_v[ns] = hv
        sl_i[ns] = li
        sl_v[ns] = lv
        ns += 1

    if ns < min_contr:
        return
    d_prev = 1.0 - sl_v[0] / sh_v[0]
    if d_prev < d1_min or d_prev > d1_max:
        return
    d1 = d_prev
    for k in range(1, ns):
        d = 1.0 - sl_v[k] / sh_v[k]
        if d > shrink * d_prev:
            return
        d_prev = d
    dlast = d_prev
    if dlast > dlast_max:
        return
    pivot = sh_v[ns - 1]
    if pivot < (1.0 - pivot_max_below) * H0v:
        return
    if not (c[t] < pivot):
        return

    # Volume during the last contraction relative to the 50-day average.
    vs = 0.0
    m = 0
    for j in range(sh_i[ns - 1], t + 1):
        if v[j] == v[j]:
            vs += v[j]
            m += 1
    vdu = (vs / m) / av50[t] if (m > 0 and av50[t] > 0) else np.nan

    res[OK] = 1.0
    res[PIVOT] = pivot
    res[STOP_REF] = sl_v[ns - 1]
    res[NCONTR] = ns
    res[D1] = d1
    res[DLAST] = dlast
    res[BASE_LEN] = base_len
    res[VDU] = vdu
    res[H0] = H0v


@nb.njit(parallel=True, cache=True)
def _detect(H, L, C, V, AV50, mask, lookback, min_len, theta, min_contr, d1_min, d1_max, dlast_max,
            shrink, pivot_max_below, vdu_max):
    T, N = C.shape
    out = np.full((NRES, T, N), np.nan, dtype=np.float32)
    for i in nb.prange(N):
        h = H[:, i].astype(np.float64)
        l = L[:, i].astype(np.float64)
        c = C[:, i].astype(np.float64)
        v = V[:, i].astype(np.float64)
        a = AV50[:, i].astype(np.float64)
        res = np.zeros(NRES)
        n = lookback + 3
        zh_i = np.empty(n, np.int64)
        zh_v = np.empty(n)
        zl_i = np.empty(n, np.int64)
        zl_v = np.empty(n)
        sh_i = np.empty(n, np.int64)
        sh_v = np.empty(n)
        sl_i = np.empty(n, np.int64)
        sl_v = np.empty(n)
        for t in range(T):
            out[OK, t, i] = 0.0
            if not mask[t, i]:
                continue
            if not (h[t] == h[t]):
                continue
            vcp_at(h, l, c, v, a, t, lookback, min_len, theta, min_contr, d1_min, d1_max, dlast_max,
                   shrink, pivot_max_below, res, zh_i, zh_v, zl_i, zl_v, sh_i, sh_v, sl_i, sl_v)
            if res[OK] > 0 and (vdu_max >= 9.0 or res[VDU] <= vdu_max):
                for k in range(NRES):
                    out[k, t, i] = res[k]
    return out


DEFAULTS = dict(lookback=252, min_len=15, theta=0.03, min_contr=2, d1_min=0.08, d1_max=0.40,
                dlast_max=0.10, shrink=1.0, pivot_max_below=0.15, vdu_max=99.0)


def detect_vcp(high, low, close, volume, avgvol50, mask, **kw) -> dict:
    """Run the detector on [T, N] arrays. Returns dict of [T, N] float32 arrays."""
    p = {**DEFAULTS, **kw}
    # Fill short gaps so swing logic is not broken by missing days.
    out = _detect(np.ascontiguousarray(high), np.ascontiguousarray(low), np.ascontiguousarray(close),
                  np.ascontiguousarray(volume), np.ascontiguousarray(avgvol50), np.ascontiguousarray(mask),
                  int(p["lookback"]), int(p["min_len"]), float(p["theta"]), int(p["min_contr"]),
                  float(p["d1_min"]), float(p["d1_max"]), float(p["dlast_max"]), float(p["shrink"]),
                  float(p["pivot_max_below"]), float(p["vdu_max"]))
    names = ["ok", "pivot", "stop_ref", "n_contr", "d1", "dlast", "base_len", "vdu", "h0"]
    d = {k: out[j] for j, k in enumerate(names)}
    d["ok"] = d["ok"] > 0.5
    return d


def describe(n_contr, d1, dlast, base_len) -> str:
    """Minervini-style shorthand, e.g. 'VCP 12W 24/4 3T'."""
    return f"VCP {int(round(base_len / 5))}W {d1 * 100:.0f}/{dlast * 100:.0f} {int(n_contr)}T"
