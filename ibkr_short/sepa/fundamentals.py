"""Point-in-time quarterly fundamentals from SEC EDGAR XBRL company facts.

Pipeline (see scripts/build_fundamentals.py):
  companyfacts.zip -> raw duration facts for a handful of tags (data/edgar/facts_raw.pkl)
  -> one row per (ticker, fiscal quarter) with first-reported values (data/fund_q.pkl)
  -> daily_fund_panel(): what was known on each trading date.

Point-in-time conventions
  * A quarter's value is the one from the earliest filing that reported it; later
    restatements are ignored. `filed` is that filing's date and a value may only be
    used on dates strictly after it.
  * The year-ago comparative is taken from the same filing whenever possible, which
    keeps EPS on one share basis across splits. Otherwise the year-ago quarter's own
    first-reported value is used, rescaled for detected splits.
  * Quarters a company never tagged as a 3-month value (typically Q4) are derived as
    YTD(long) - YTD(short), e.g. FY - 9M, and are available from the later filing.
"""
from __future__ import annotations

import json
import math
import zipfile

import numpy as np
import pandas as pd

from .paths import DATA

EDGAR_DIR = DATA / "edgar"
FUND_Q_PATH = DATA / "fund_q.pkl"
FACTS_PATH = EDGAR_DIR / "facts_raw.pkl"
COMPANIES_PATH = EDGAR_DIR / "companies.pkl"

EPS_DILUTED_TAGS = ["EarningsPerShareDiluted", "EarningsPerShareBasicAndDiluted", "EarningsPerShareBasic"]
EPS_BASIC_TAGS = ["EarningsPerShareBasic", "EarningsPerShareBasicAndDiluted"]
NI_TAGS = ["NetIncomeLoss", "ProfitLoss", "NetIncomeLossAvailableToCommonStockholdersBasic"]
SHARES_TAGS = [
    "WeightedAverageNumberOfDilutedSharesOutstanding",
    "WeightedAverageNumberOfShareOutstandingBasicAndDiluted",
    "WeightedAverageNumberOfSharesOutstandingBasic",
]
# Priority order; "BankRevenue" is synthesized as net interest income + noninterest income.
REV_TAGS = [
    "Revenues",
    "RevenueFromContractWithCustomerExcludingAssessedTax",
    "RevenueFromContractWithCustomerIncludingAssessedTax",
    "SalesRevenueNet",
    "SalesRevenueGoodsNet",
    "SalesRevenueServicesNet",
    "RevenuesNetOfInterestExpense",
    "BankRevenue",
    "RegulatedAndUnregulatedOperatingRevenue",
    "RegulatedOperatingRevenue",
    "ElectricUtilityRevenue",
    "OilAndGasRevenue",
    "RevenueMineralSales",
    "HealthCareOrganizationRevenue",
    "RealEstateRevenueNet",
    "OperatingLeasesIncomeStatementLeaseRevenue",
    "PremiumsEarnedNet",
    "FinancialServicesRevenue",
    "BrokerageCommissionsRevenue",
    "GrossInvestmentIncomeOperating",
    "InterestAndDividendIncomeOperating",
]
BANK_REV_PARTS = ["InterestIncomeExpenseNet", "NoninterestIncome"]
ALL_TAGS = list(dict.fromkeys(
    EPS_DILUTED_TAGS + EPS_BASIC_TAGS + NI_TAGS + SHARES_TAGS
    + [t for t in REV_TAGS if t != "BankRevenue"] + BANK_REV_PARTS))

# group -> (tags in priority order, collapse tags into one series per unit)
GROUP_SPECS = {
    "eps": (EPS_DILUTED_TAGS, True),
    "epsb": (EPS_BASIC_TAGS, True),
    "rev": (REV_TAGS, False),
    "ni": (NI_TAGS, False),
    "sh": (SHARES_TAGS, True),
}

# Duration classes in days between XBRL start and end: n quarters long.
_NQ_RANGES = ((1, 70, 115), (2, 160, 200), (3, 250, 300), (4, 340, 390))
_PROXY_FORMS = {"DEF 14A", "DEFA14A", "DEFR14A", "DEFC14A", "DEFM14A",
                "PRE 14A", "PRER14A", "PREC14A", "PREM14A"}
_SAME, _FALLBACK, _NONE = 2, 1, 0  # source of the year-ago comparative
_EPS_MIN_PRIOR = 0.01
_GROWTH_CLIP = 10.0

# Plausible split ratios (forward and reverse).
_NICE = sorted({1.2, 1.25, 4 / 3, 1.5, 2.5, *range(2, 101), 120, 150, 200, 250, 300, 400, 500, 1000})
_NICE_ALL = np.array(_NICE + [1.0 / x for x in _NICE])
_SCALE_ERRORS = {1000.0, 0.001}

_FACT_COLS = ["cik", "tag", "unit", "start", "end", "val", "accn", "fy", "fp", "form", "filed"]


# ---------------------------------------------------------------------------
# Extraction from companyfacts JSON
# ---------------------------------------------------------------------------

def extract_company_facts(doc: dict) -> tuple[pd.DataFrame, dict]:
    """Pull the duration facts we care about out of one companyfacts JSON document."""
    cik = int(doc.get("cik") or 0)
    facts = doc.get("facts") or {}
    gaap = facts.get("us-gaap") or {}
    cols = {c: [] for c in _FACT_COLS}
    for tag in ALL_TAGS:
        node = gaap.get(tag)
        if not node:
            continue
        for unit, recs in node.get("units", {}).items():
            for r in recs:
                start = r.get("start")
                if not start:
                    continue
                cols["cik"].append(cik)
                cols["tag"].append(tag)
                cols["unit"].append(unit)
                cols["start"].append(start)
                cols["end"].append(r["end"])
                cols["val"].append(r["val"])
                cols["accn"].append(r["accn"])
                cols["fy"].append(r.get("fy"))
                cols["fp"].append(r.get("fp"))
                cols["form"].append(r.get("form"))
                cols["filed"].append(r.get("filed"))
    df = _tidy_facts(pd.DataFrame(cols))
    meta = {
        "cik": cik,
        "entity": doc.get("entityName"),
        "n_usgaap_tags": len(gaap),
        "n_ifrs_tags": len(facts.get("ifrs-full") or {}),
        "n_facts": len(df),
    }
    return df, meta


def extract_zip_members(args) -> tuple[pd.DataFrame, list[dict]]:
    """Worker: extract facts for a list of members of the companyfacts zip."""
    zip_path, members = args
    frames, metas = [], []
    with zipfile.ZipFile(zip_path) as z:
        for name in members:
            df, meta = extract_company_facts(json.loads(z.read(name)))
            frames.append(df)
            metas.append(meta)
    frames = [f for f in frames if len(f)]
    out = pd.concat(frames, ignore_index=True) if frames else _tidy_facts(pd.DataFrame(columns=_FACT_COLS))
    return out, metas


def _tidy_facts(df: pd.DataFrame) -> pd.DataFrame:
    for c in ("start", "end", "filed"):
        df[c] = pd.to_datetime(df[c], format="%Y-%m-%d", errors="coerce")
    df["val"] = pd.to_numeric(df["val"], errors="coerce").astype("float64")
    df["fy"] = pd.to_numeric(df["fy"], errors="coerce").astype("float32")
    df["cik"] = df["cik"].astype("int64")
    for c in ("tag", "unit", "fp", "form", "accn"):
        df[c] = df[c].astype(object).where(df[c].notna(), "").astype(str)
    return df.dropna(subset=["start", "end", "filed", "val"]).reset_index(drop=True)


# ---------------------------------------------------------------------------
# Per-company quarter building
# ---------------------------------------------------------------------------

def _form_rank(form: str) -> int:
    if form.endswith("/A"):
        return 3
    if form in ("10-Q", "10-K", "10-QT", "10-KT", "20-F", "40-F"):
        return 0
    if form in ("6-K", "8-K"):
        return 1
    return 2


def _cluster_days(days: np.ndarray, tol: int = 10) -> tuple[np.ndarray, np.ndarray]:
    """Group dates closer than `tol` days; returns (cluster id per input, canonical day per cluster)."""
    uniq, inv, cnt = np.unique(days, return_inverse=True, return_counts=True)
    cid = np.concatenate([[0], np.cumsum(np.diff(uniq) > tol)])
    ncl = int(cid[-1]) + 1
    canon = np.empty(ncl, np.int64)
    for c in range(ncl):  # most frequent date in each cluster
        m = np.flatnonzero(cid == c)
        canon[c] = uniq[m[np.argmax(cnt[m])]]
    return cid[inv], canon


def _snap(r: float, tol: float) -> float | None:
    if not (r > 0 and math.isfinite(r)):
        return None
    rel = np.abs(np.log(_NICE_ALL / r))
    i = int(rel.argmin())
    return float(_NICE_ALL[i]) if rel[i] <= tol else None


_PRIMARY_REV = {"Revenues", "RevenueFromContractWithCustomerExcludingAssessedTax",
                "RevenueFromContractWithCustomerIncludingAssessedTax", "SalesRevenueNet"}


def _rev_compatible(a: str, b: str) -> bool:
    ta, _, ua = a.partition("|")
    tb, _, ub = b.partition("|")
    return ua == ub and ta in _PRIMARY_REV and tb in _PRIMARY_REV


class _Group:
    """Facts of one concept group, indexed by (filing order, n quarters, end cluster)."""

    def __init__(self, df: pd.DataFrame, tags: list[str], collapse: bool):
        tprio = {t: i for i, t in enumerate(tags)}
        sub = df[df["tag"].isin(tags)]
        self.vals: dict[tuple, dict] = {}
        self.sc: dict[tuple, int] = {}
        self.first: dict[tuple, int] = {}
        self.prio: dict[str, tuple] = {}
        best: dict[tuple, int] = {}
        for ford, nq, ec, sc, tag, unit, val in zip(
                sub["ford"].to_numpy(), sub["nq"].to_numpy(), sub["ec"].to_numpy(), sub["sc"].to_numpy(),
                sub["tag"].to_numpy(), sub["unit"].to_numpy(), sub["val"].to_numpy()):
            key = (int(ford), int(nq), int(ec))
            p = tprio[tag]
            series = unit if collapse else f"{tag}|{unit}"
            d = self.vals.setdefault(key, {})
            if collapse:
                bk = (key, series)
                if bk in best and best[bk] <= p:
                    continue
                best[bk] = p
            d[series] = float(val)
            self.sc.setdefault(key, int(sc))
            k2 = key[1:]
            if key[0] < self.first.get(k2, 1 << 30):
                self.first[k2] = key[0]
            if series not in self.prio:
                urank = 0 if unit.startswith("USD") else 1
                self.prio[series] = (urank,) if collapse else (p, urank)

    def best(self, key) -> float:
        d = self.vals.get(key)
        if not d:
            return np.nan
        return d[min(d, key=self.prio.__getitem__)]

    def pick(self, cur: dict, py: dict | None):
        """Best series in a filing, preferring one that also has the year-ago value."""
        order = sorted(cur, key=self.prio.__getitem__)
        if py:
            for s in order:
                if s in py:
                    return s, cur[s], py[s]
        return order[0], cur[order[0]], np.nan


def _eps_basis_ratio(G: dict, ka: tuple, kb: tuple) -> float:
    """Share-basis change between the filings of two YTD periods (1 = none, NaN = unexplained break)."""
    sha, shb = G["sh"].best(ka), G["sh"].best(kb)
    nia, nib = G["ni"].best(ka), G["ni"].best(kb)
    ea, eb = G["eps"].best(ka), G["eps"].best(kb)
    r_sh = shb / sha if sha > 0 and shb > 0 else np.nan
    r_imp = np.nan
    if abs(ea) >= 0.05 and abs(eb) >= 0.05 and nia / ea > 0 and nib / eb > 0:
        r_imp = (nib / eb) / (nia / ea)
    if np.isfinite(r_sh) and np.isfinite(r_imp) and abs(math.log(r_sh / r_imp)) > math.log(1.5):
        r, tol = r_imp, 0.10  # share counts look mis-scaled
    elif np.isfinite(r_sh):
        r, tol = r_sh, 0.04
        if not np.isfinite(r_imp) and _snap(r, 0.01) in _SCALE_ERRORS:
            return 1.0
    elif np.isfinite(r_imp):
        r, tol = r_imp, 0.10
    else:
        return 1.0
    if 0.77 < r < 1.3:
        return 1.0
    k = _snap(r, tol)
    return k if k is not None else np.nan


def _group_quarters(name: str, G: dict, yearago: np.ndarray, qbefore: list, e_days, s_days) -> dict:
    """Pick, per quarter end cluster, the earliest-available value (direct 3-month fact or YTD difference)."""
    g = G[name]
    out: dict[int, dict] = {}
    for (nq, ec), f in g.first.items():
        if nq != 1:
            continue
        ya = yearago[ec]
        py = g.vals.get((f, 1, ya)) if ya >= 0 else None
        s, cv, pv = g.pick(g.vals[(f, 1, ec)], py)
        out[ec] = dict(val=cv, py=pv, series=s, ford=f, start=s_days[g.sc[(f, 1, ec)]], derived=0)
    if name == "sh":  # averages are not additive
        return out
    for (nqb, ecb), fb in g.first.items():
        if nqb < 2:
            continue
        scb = g.sc[(fb, nqb, ecb)]
        nqa = nqb - 1
        hit = None
        for eca in qbefore[ecb]:
            fa = g.first.get((nqa, eca))
            if fa is not None and g.sc[(fa, nqa, eca)] == scb:
                hit = (eca, fa)
                break
        if hit is None:
            continue
        eca, fa = hit
        cur_b, cur_a = g.vals[(fb, nqb, ecb)], g.vals[(fa, nqa, eca)]
        yb, ya = yearago[ecb], yearago[eca]
        py_b = g.vals.get((fb, nqb, yb)) if yb >= 0 else None
        py_a = g.vals.get((fa, nqa, ya)) if ya >= 0 else None
        common = sorted((s for s in cur_b if s in cur_a), key=g.prio.__getitem__)
        if common:
            sb = sa = next((s for s in common if py_b and py_a and s in py_b and s in py_a), common[0])
        elif name == "rev":
            # the 10-K sometimes tags total revenue differently from the 10-Qs
            pairs = [(x, y) for x in sorted(cur_b, key=g.prio.__getitem__)
                     for y in sorted(cur_a, key=g.prio.__getitem__) if _rev_compatible(x, y)]
            if not pairs:
                continue
            sb, sa = pairs[0]
        else:
            continue
        k = 1.0
        if name in ("eps", "epsb") and fa != fb:
            k = _eps_basis_ratio(G, (fa, nqa, eca), (fb, nqb, ecb))
        cv = cur_b[sb] - cur_a[sa] / k
        has_py = bool(py_b and py_a and sb in py_b and sa in py_a)
        pv = (py_b[sb] - py_a[sa] / k) if has_py else np.nan
        if sb != sa:
            avg = cur_a[sa] / nqa
            if not (cv > 0 and 0.2 * avg < cv < 5 * avg) or (has_py and not pv > 0):
                continue
        rec = dict(val=cv, py=pv, series=sb, ford=max(fa, fb), fb=fb, start=e_days[eca] + 1, derived=nqb)
        if name == "eps":
            # split evidence at the later filing: its restated YTD comparative vs. the first report
            fpy = g.first.get((nqb, yb)) if yb >= 0 else None
            rec["ev"] = np.nan
            if fpy is not None and fpy < fb and has_py:
                kp, kr = (fpy, nqb, yb), (fb, nqb, yb)
                rec["ev"] = _ratio_evidence(g.vals[kp].get(sb, np.nan), py_b[sb],
                                            G["sh"].best(kp), G["sh"].best(kr),
                                            G["ni"].best(kp), G["ni"].best(kr))
        old = out.get(ecb)
        if old is None or rec["ford"] < old["ford"]:
            out[ecb] = rec
    return out


def _calc_eps(G: dict, recs: dict, yearago: np.ndarray) -> dict:
    """EPS = net income / diluted weighted shares for quarters without a usable EPS tag (e.g.
    multi-class companies that only tag EPS per share class)."""
    out = {}
    for ec, r in recs["ni"].items():
        if ec in recs["eps"] or not np.isfinite(r["val"]):
            continue
        f, nq = (r["fb"], r["derived"]) if r["derived"] else (r["ford"], 1)
        sh = G["sh"].best((f, nq, ec))
        if not sh > 0:
            continue
        ya = yearago[ec]
        sh_py = G["sh"].best((f, nq, ya)) if ya >= 0 else np.nan
        py = r["py"] / sh_py if sh_py > 0 else np.nan
        unit = r["series"].partition("|")[2] or "USD"
        out[ec] = dict(val=r["val"] / sh, py=py, series=f"{unit}/shares", ford=r["ford"],
                       start=r["start"], derived=r["derived"], calc=True)
    return out


def _growth(cur, prior, min_abs):
    cur = np.asarray(cur, float)
    prior = np.asarray(prior, float)
    with np.errstate(divide="ignore", invalid="ignore"):
        g = (cur - prior) / np.abs(prior)
    bad = ~np.isfinite(g) | (np.abs(prior) < min_abs) | (prior == 0)
    return np.where(bad, np.nan, np.clip(g, -_GROWTH_CLIP, _GROWTH_CLIP))


def _ratio_evidence(e0, e1, s0, s1, n0, n1, eps_ok=True) -> float:
    """Split factor implied by a period first reported with (EPS e0, shares s0, net income n0) and
    restated later as (e1, s1, n1). Returns k > 0, 1.0 for "same basis", NaN for no evidence."""
    one = math.log(1.15)
    e_ok = eps_ok and np.isfinite(e0) and np.isfinite(e1)
    restated = bool(np.isfinite(n0) and np.isfinite(n1) and n1 != 0 and abs(n0 / n1 - 1) > 0.05)

    def eps_fits(k):
        # is the restated EPS consistent with factor k, allowing for cent rounding?
        if not e_ok or restated:
            return None
        return bool(abs(e0 / k - e1) <= 0.0051 / k + 0.0051 + 0.05 * abs(e1))

    r_eps = tol_eps = np.nan
    if e_ok and not restated and abs(e1) >= 0.05 and abs(e0) >= 0.05 and e0 * e1 > 0:
        r_eps = e0 / e1
        tol_eps = max(0.06, 0.006 / min(abs(e0), abs(e1)))
    if s0 > 0 and s1 > 0:
        r_sh = s1 / s0
        k = _snap(r_sh, 0.03)
        if k is None and np.isfinite(r_eps) and abs(math.log(r_sh / r_eps)) < tol_eps:
            k = r_sh  # an odd ratio (e.g. merger exchange ratio) confirmed by EPS
        if k is not None and abs(math.log(k)) < one:
            k = 1.0
        if k is not None and k != 1.0:
            fk, f1 = eps_fits(k), eps_fits(1.0)
            if fk and f1:
                fk = None  # EPS too small to tell
            if fk is False:
                k = 1.0 if f1 else None  # share counts disagree with EPS: tagging glitch
            elif fk is None and _snap(k, 0.01) in _SCALE_ERRORS:
                k = None  # unconfirmed 1000x jumps are usually unit mistakes
        if k is not None:
            return k
    if np.isfinite(r_eps):
        if abs(math.log(r_eps)) < one or eps_fits(1.0):
            return 1.0
        if abs(math.log(r_eps)) >= math.log(1.4):  # small odd ratios need share-count support
            k = _snap(r_eps, tol_eps)
            if k is not None and eps_fits(k):
                return k
    return np.nan


def _split_evidence(q: pd.DataFrame, ya: np.ndarray) -> np.ndarray:
    """Share-basis factor between each quarter's filing and the year-ago quarter's filing, from
    restated comparatives (1 = same basis, NaN = no evidence). Derived quarters carry their own
    evidence from the restated YTD/annual comparative."""
    eps, eps_py = q["eps_diluted"].to_numpy(), q["eps_diluted_py"].to_numpy()
    sh, sh_py = q["shares_diluted"].to_numpy(), q["shares_diluted_py"].to_numpy()
    ni, ni_py = q["net_income"].to_numpy(), q["net_income_py"].to_numpy()
    derived = q["eps_derived"].fillna(0).to_numpy() > 0
    ev = q["eps_ev"].to_numpy(float).copy()
    for i, j in enumerate(ya):
        if j < 0 or derived[i]:
            continue
        ev[i] = _ratio_evidence(eps[j], eps_py[i], sh[j], sh_py[i], ni[j], ni_py[i],
                                eps_ok=not derived[j])
    ev[ya < 0] = np.nan
    return ev


def _split_basis(q: pd.DataFrame, ya: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """Cumulative split factor per quarter row (EPS * C is on a common share basis) and a mask of
    rows whose basis could not be pinned down."""
    n = len(q)
    ev = _split_evidence(q, ya)
    C = np.ones(n)
    unc = np.zeros(n, bool)
    rows = np.flatnonzero(np.isfinite(ev) & (ya >= 0))
    if not (ev[rows] != 1.0).any():
        return C, unc
    blocked = np.zeros(n + 1, bool)  # a "same basis" comparative rules out a split inside its window
    for i in rows[ev[rows] == 1.0]:
        blocked[ya[i] + 1:i + 1] = True
    sh = q["shares_diluted"].to_numpy()
    e = q["eps_diluted"].to_numpy()
    with np.errstate(divide="ignore", invalid="ignore"):
        imp = np.where(np.abs(e) >= 0.05, q["net_income"].to_numpy() / e, np.nan)

    steps: dict[int, float] = {}

    def factor(a, b):  # product of steps in (a, b]
        return math.prod(k for m, k in steps.items() if a < m <= b)

    for i in rows[ev[rows] != 1.0]:
        resid = ev[i] / factor(ya[i], i)
        if abs(math.log(resid)) < math.log(1.12):
            continue
        lo, hi = max(ya[i] + 1, 1), i
        cands = [m for m in range(lo, hi + 1) if not blocked[m]] or list(range(lo, hi + 1))
        if len(cands) == 1:
            m = cands[0]
        else:
            best = None
            for m in cands:
                a, b = (sh[m - 1], sh[m]) if sh[m - 1] > 0 and sh[m] > 0 else (imp[m - 1], imp[m])
                if a > 0 and b > 0:
                    d = abs(math.log(b / a / resid))
                    if d < min(math.log(1.3), abs(math.log(b / a))) and (best is None or d < best[0]):
                        best = (d, m)
            if best is not None:
                m = best[1]
            else:
                m = cands[-1]
                unc[cands[0]:m] = True
        steps[m] = steps.get(m, 1.0) * resid

    # refine each step from all comparatives that straddle it alone
    for m in list(steps):
        sup = [ev[i] for i in rows if ya[i] < m <= i and ev[i] != 1.0
               and not any(ya[i] < m2 <= i for m2 in steps if m2 != m)]
        if sup:
            med = float(np.median(sup))
            spread = max(abs(math.log(s / med)) for s in sup)
            steps[m] = _snap(med, 0.05 if spread <= 0.03 else 0.10) or med
    for m, k in steps.items():
        C[m:] *= k
    return C, unc


def _fill_labels(q: pd.DataFrame) -> None:
    """Fiscal year / quarter labels: from the filing when the quarter is its current period,
    otherwise extrapolated from neighbouring quarters."""
    lab = q["fy"].to_numpy(float) * 4 + q["qn"].to_numpy(float) - 1
    off = pd.Series(lab - q["q_seq"].to_numpy(float)).ffill().bfill().to_numpy()
    lab = np.where(np.isfinite(lab), lab, q["q_seq"].to_numpy(float) + off)
    ok = np.isfinite(lab)
    fy = np.full(len(q), np.nan)
    fp = np.full(len(q), None, dtype=object)
    fy[ok] = np.floor(lab[ok] / 4)
    fp[ok] = ["Q%d" % (int(v) % 4 + 1) for v in lab[ok]]
    q["fy"] = pd.array(fy, dtype="Int64") if ok.any() else pd.array([pd.NA] * len(q), dtype="Int64")
    q["fp"] = fp
    q.drop(columns=["qn"], inplace=True)


def build_company_quarters(facts: pd.DataFrame) -> pd.DataFrame:
    """Quarter rows for one company from its raw facts (output of extract_company_facts)."""
    df = facts[~facts["form"].isin(_PROXY_FORMS) & (facts["filed"] >= facts["end"])]
    if df.empty:
        return pd.DataFrame()
    dur = (df["end"] - df["start"]).dt.days.to_numpy()
    nq = np.zeros(len(df), np.int8)
    for k, lo, hi in _NQ_RANGES:
        nq[(dur >= lo) & (dur <= hi)] = k
    df = df.loc[nq > 0].assign(nq=nq[nq > 0])
    if df.empty:
        return pd.DataFrame()
    df = _add_bank_revenue(df)

    ec, e_days = _cluster_days(df["end"].to_numpy().astype("datetime64[D]").astype(np.int64))
    sc, s_days = _cluster_days(df["start"].to_numpy().astype("datetime64[D]").astype(np.int64))
    df = df.assign(ec=ec, sc=sc)
    fil = (df.groupby("accn", sort=False)
             .agg(filed=("filed", "min"), form=("form", "first"), fy=("fy", "first"),
                  fp=("fp", "first"), pec=("ec", "max"))
             .reset_index())
    fil["rank"] = [_form_rank(f) for f in fil["form"]]
    fil = fil.sort_values(["filed", "rank", "accn"]).reset_index(drop=True)
    df = df.assign(ford=df["accn"].map(pd.Series(fil.index, index=fil["accn"])).to_numpy())

    # year-ago and one-quarter-before end clusters
    ncl = len(e_days)
    yearago = np.full(ncl, -1)
    qbefore: list[list[int]] = [[] for _ in range(ncl)]
    for c in range(ncl):
        lo, hi = np.searchsorted(e_days, [e_days[c] - 375, e_days[c] - 355])
        if hi > lo:
            yearago[c] = lo + int(np.argmin(np.abs(e_days[lo:hi] - (e_days[c] - 365))))
        lo, hi = np.searchsorted(e_days, [e_days[c] - 115, e_days[c] - 69])
        qbefore[c] = list(range(hi - 1, lo - 1, -1))

    G = {name: _Group(df, tags, collapse) for name, (tags, collapse) in GROUP_SPECS.items()}
    recs = {name: _group_quarters(name, G, yearago, qbefore, e_days, s_days) for name in GROUP_SPECS}
    recs["eps"].update(_calc_eps(G, recs, yearago))
    ecs = sorted(set(recs["eps"]) | set(recs["rev"]) | set(recs["ni"]))
    if not ecs:
        return pd.DataFrame()

    filed_days = fil["filed"].to_numpy().astype("datetime64[D]").astype(np.int64)
    rows = []
    for c in ecs:
        row = {"ec": c, "period_end": e_days[c]}
        prim = None
        for name, col in (("eps", "eps_diluted"), ("epsb", "eps_basic"), ("rev", "revenue"),
                          ("ni", "net_income"), ("sh", "shares_diluted")):
            r = recs[name].get(c)
            if r is None:
                row[col] = row[col + "_py"] = np.nan
                continue
            row[col], row[col + "_py"] = r["val"], r["py"]
            if name in ("eps", "rev", "ni"):
                row[f"{name}_ford"] = r["ford"]
                row[f"{name}_series"] = r["series"]
                row[f"{name}_derived"] = r["derived"]
                if prim is None:
                    prim = r
        row["eps_calc"] = bool(recs["eps"].get(c, {}).get("calc", False))
        row["eps_ev"] = recs["eps"].get(c, {}).get("ev", np.nan)
        row["period_start"] = prim["start"]
        row["ford"] = prim["ford"]
        rows.append(row)
    q = pd.DataFrame(rows).sort_values("period_end").reset_index(drop=True)
    for name in ("eps", "rev", "ni"):
        if f"{name}_ford" not in q:
            q[f"{name}_ford"] = np.nan
            q[f"{name}_series"] = None
            q[f"{name}_derived"] = np.nan
        fo = q[f"{name}_ford"].to_numpy()
        ok = np.isfinite(fo)
        fd = np.full(len(q), np.iinfo(np.int64).min)
        fd[ok] = filed_days[fo[ok].astype(int)]
        q[f"{name}_filed_d"] = np.where(ok, fd, -1)

    # filing metadata from the primary metric's filing
    fo = q["ford"].to_numpy().astype(int)
    q["accn"] = fil["accn"].to_numpy()[fo]
    q["form"] = fil["form"].to_numpy()[fo]
    cur_period = fil["pec"].to_numpy()[fo] == q["ec"].to_numpy()
    fp_f = fil["fp"].to_numpy()[fo]
    qn = np.array([{"Q1": 1, "Q2": 2, "Q3": 3, "Q4": 4, "FY": 4}.get(p, np.nan) for p in fp_f], float)
    q["fy"] = np.where(cur_period & np.isfinite(qn), fil["fy"].to_numpy(float)[fo], np.nan)
    q["qn"] = np.where(cur_period, qn, np.nan)

    # sequential quarter index robust to 52/53-week calendars
    pe = q["period_end"].to_numpy()
    gaps = np.diff(pe)
    q["q_seq"] = np.concatenate([[0], np.cumsum(np.maximum(1, np.round(gaps / 91.31)).astype(int))])
    ya = np.full(len(q), -1)
    for i in range(len(q)):
        lo, hi = np.searchsorted(pe, [pe[i] - 375, pe[i] - 355])
        if hi > lo:
            ya[i] = lo + int(np.argmin(np.abs(pe[lo:hi] - (pe[i] - 365))))

    _fill_comparatives(q, ya)
    _fill_labels(q)
    q = _finish_columns(q)
    return q


def _fix_eps_scale(q: pd.DataFrame) -> None:
    """Undo EPS values tagged 100x/1000x too large (a common XBRL scaling slip), detected
    against net income / diluted shares."""
    sh = q["shares_diluted"].to_numpy()
    for col, ni_col, sh_col in (("eps_diluted", "net_income", "shares_diluted"),
                                ("eps_diluted_py", "net_income_py", "shares_diluted_py")):
        e = q[col].to_numpy().copy()
        n = q[ni_col].to_numpy()
        s = q[sh_col].to_numpy()
        s = np.where(s > 0, s, sh)
        with np.errstate(divide="ignore", invalid="ignore"):
            r = e * s / n
            for p in (1000.0, 100.0):
                hit = (np.abs(e) >= 1) & (r > 0) & (np.abs(np.log10(r / p)) < 0.3) & (s >= 1e5)
                e[hit] /= p
                r[hit] /= p
        q[col] = e


def _fill_comparatives(q: pd.DataFrame, ya: np.ndarray) -> None:
    """Fallback year-ago values, split basis, growth rates and TTM EPS growth."""
    _fix_eps_scale(q)
    for name, col in (("eps", "eps_diluted"), ("rev", "revenue"), ("ni", "net_income")):
        q[f"{name}_py_src"] = np.where(q[col + "_py"].notna(), _SAME, _NONE).astype(np.int8)
    C, unc = _split_basis(q, ya)
    q["split_basis"] = C
    q["basis_uncertain"] = unc

    for name, col in (("eps", "eps_diluted"), ("rev", "revenue"), ("ni", "net_income")):
        cur, py = q[col].to_numpy(), q[col + "_py"].to_numpy().copy()
        src = q[f"{name}_py_src"].to_numpy().copy()
        fd = q[f"{name}_filed_d"].to_numpy()
        ser = q[f"{name}_series"].to_numpy()
        for i, j in enumerate(ya):
            if j < 0 or not np.isnan(py[i]) or np.isnan(cur[i]) or np.isnan(cur[j]):
                continue
            if fd[j] > fd[i] or ser[j] != ser[i]:
                continue
            v = cur[j]
            if name == "eps":
                if unc[i] or unc[j]:
                    continue
                v = v * C[j] / C[i]
            py[i], src[i] = v, _FALLBACK
        q[col + "_py"] = py
        q[f"{name}_py_src"] = src

    eps, eps_py = q["eps_diluted"].to_numpy(), q["eps_diluted_py"].to_numpy()
    ni, ni_py = q["net_income"].to_numpy(), q["net_income_py"].to_numpy()
    g_eps = _growth(eps, eps_py, _EPS_MIN_PRIOR)
    # Guard values that mix filings (fallbacks, derived quarters): the implied share count
    # (net income / EPS) must not jump the way an unhandled split would make it.
    mixed = (q["eps_py_src"].to_numpy() == _FALLBACK) | (q["eps_derived"].fillna(0).to_numpy() > 0)
    with np.errstate(divide="ignore", invalid="ignore"):
        ratio = (ni / eps) / (ni_py / eps_py)
        checkable = (np.abs(eps) >= 0.05) & (np.abs(eps_py) >= 0.05) & (ni / eps > 0) & (ni_py / eps_py > 0)
    broken = mixed & checkable & ((ratio < 0.5) | (ratio > 2.0))
    g_eps[broken] = np.nan
    q["eps_basis_break"] = broken
    q["eps_yoy"] = g_eps
    q["rev_yoy"] = _growth(q["revenue"], q["revenue_py"], 0.0)
    q["ni_yoy"] = _growth(ni, ni_py, 0.0)

    # trailing-four-quarter EPS growth, all pairs rescaled to the latest quarter's basis
    qs = q["q_seq"].to_numpy()
    fd = q["eps_filed_d"].to_numpy()
    C = q["split_basis"].to_numpy()
    ok = np.isfinite(eps) & np.isfinite(eps_py) & ~unc & ~broken
    ttm = np.full(len(q), np.nan)
    for i in range(3, len(q)):
        w = slice(i - 3, i + 1)
        if qs[i] - qs[i - 3] != 3 or not ok[w].all() or (fd[w] > fd[i]).any():
            continue
        f = C[w] / C[i]
        ttm[i] = _growth((eps[w] * f).sum(), (eps_py[w] * f).sum(), _EPS_MIN_PRIOR)
    q["eps_ttm_yoy"] = ttm


def _add_bank_revenue(df: pd.DataFrame) -> pd.DataFrame:
    parts = df[df["tag"].isin(BANK_REV_PARTS)]
    if parts.empty:
        return df
    keys = ["accn", "unit", "start", "end"]
    p = parts.pivot_table(index=keys, columns="tag", values="val", aggfunc="first")
    if not set(BANK_REV_PARTS) <= set(p.columns):
        return df
    p = p.dropna(subset=BANK_REV_PARTS)
    if p.empty:
        return df
    meta = parts.drop_duplicates(keys).set_index(keys)[["cik", "fy", "fp", "form", "filed", "nq"]]
    bank = meta.loc[p.index].assign(val=p[BANK_REV_PARTS].sum(axis=1), tag="BankRevenue").reset_index()
    return pd.concat([df, bank[df.columns]], ignore_index=True)


_OUT_COLS = [
    "cik", "period_end", "period_start", "fy", "fp", "form", "accn", "filed",
    "eps_diluted", "eps_basic", "revenue", "net_income",
    "eps_diluted_py", "revenue_py", "net_income_py", "q4_derived",
    "eps_filed", "rev_filed", "ni_filed", "eps_yoy", "rev_yoy", "ni_yoy", "eps_ttm_yoy",
    "eps_py_src", "rev_py_src", "ni_py_src", "eps_derived", "rev_derived", "ni_derived", "eps_calc",
    "rev_tag", "currency", "shares_diluted", "split_basis", "basis_uncertain", "eps_basis_break", "q_seq",
]


def _finish_columns(q: pd.DataFrame) -> pd.DataFrame:
    def to_date(days):
        days = np.asarray(days, np.int64)
        out = days.astype("datetime64[D]").astype("datetime64[ns]")
        return np.where(days < 0, np.datetime64("NaT"), out)

    q["period_end"] = to_date(q["period_end"].to_numpy())
    q["period_start"] = to_date(q["period_start"].to_numpy())
    for name in ("eps", "rev", "ni"):
        q[f"{name}_filed"] = to_date(q[f"{name}_filed_d"].to_numpy())
        q[f"{name}_derived"] = q[f"{name}_derived"].fillna(0).astype(np.int8)
    q["filed"] = q[["eps_filed", "rev_filed", "ni_filed"]].min(axis=1)
    q["q4_derived"] = (q[["eps_derived", "rev_derived", "ni_derived"]] == 4).any(axis=1)
    rev_tag, currency = [], []
    for rs, es in zip(q["rev_series"], q["eps_series"]):
        tag, _, unit = rs.partition("|") if isinstance(rs, str) else ("", "", "")
        if not unit and isinstance(es, str):
            unit = es.split("/")[0]
        rev_tag.append(tag or None)
        currency.append(unit or None)
    q["rev_tag"] = rev_tag
    q["currency"] = currency
    q["cik"] = 0
    return q[_OUT_COLS]


def build_quarters_chunk(facts: pd.DataFrame) -> pd.DataFrame:
    """Worker: build quarter rows for a chunk of companies' facts."""
    out = []
    for cik, g in facts.groupby("cik", sort=False):
        try:
            q = build_company_quarters(g)
        except Exception as e:  # keep the build going; report the company
            print(f"cik {cik}: {type(e).__name__}: {e}", flush=True)
            continue
        if len(q):
            q["cik"] = int(cik)
            out.append(q)
    return pd.concat(out, ignore_index=True) if out else pd.DataFrame(columns=_OUT_COLS)


# ---------------------------------------------------------------------------
# Loading and daily point-in-time panel
# ---------------------------------------------------------------------------

PANEL_KEYS = [
    "eps_q_yoy", "eps_q_yoy_prev", "eps_q_yoy_prev2",
    "rev_q_yoy", "rev_q_yoy_prev", "rev_q_yoy_prev2",
    "ni_q_yoy", "eps_q", "eps_ttm_yoy", "eps_turnaround",
    "fund_age_days", "n_quarters",
]


def load_fund_quarterly(path=FUND_Q_PATH) -> pd.DataFrame:
    """Quarterly fundamentals, one row per (ticker, fiscal quarter), sorted by ticker and period."""
    return pd.read_pickle(path)


def _family_state(q: pd.DataFrame, avail_col: str, has: np.ndarray, fields: list[tuple]):
    """Per distinct availability date: values of the latest known quarter and of the quarters
    `lag` steps before it. fields: (name, column, lag)."""
    a = q[avail_col].to_numpy().astype("datetime64[D]").astype(np.int64)
    rows = np.flatnonzero(has & ~np.isnat(q[avail_col].to_numpy()))
    if not len(rows):
        return None, None
    ev = np.unique(a[rows])
    qs = q["q_seq"].to_numpy()
    cols = {c: q[c].to_numpy(float) for _, c, _ in fields if c is not None}
    res = {name: np.full(len(ev), np.nan) for name, _, _ in fields}
    for e_i, e in enumerate(ev):
        known = rows[a[rows] <= e]
        latest = known[np.argmax(qs[known])]
        for name, col, lag in fields:
            if col is None:  # special fields
                if name == "_n":
                    res[name][e_i] = len(known)
                elif name == "_filed":
                    res[name][e_i] = a[latest]
                continue
            if lag == 0:
                res[name][e_i] = cols[col][latest]
            else:
                hit = known[qs[known] == qs[latest] - lag]
                if len(hit):
                    res[name][e_i] = cols[col][hit[0]]
    return ev, res


def daily_fund_panel(dates: pd.DatetimeIndex, tickers: list[str], fq: pd.DataFrame | None = None
                     ) -> dict[str, np.ndarray]:
    """Point-in-time fundamentals on each date: float32 arrays (len(dates), len(tickers)), NaN where unknown.

    A quarter counts as known on date d only if its filing date is strictly before d.
    Growth is (cur - prior) / |prior|, clipped to [-10, 10]; `*_prev`/`*_prev2` are the
    YoY growth rates of the one/two fiscal quarters before the latest one.
    """
    if fq is None:
        fq = load_fund_quarterly()
    dates = pd.DatetimeIndex(dates)
    d64 = dates.values.astype("datetime64[D]").astype(np.int64)
    T, N = len(dates), len(tickers)
    out = {k: np.full((T, N), np.nan, np.float32) for k in PANEL_KEYS}
    by_ticker = fq.groupby("ticker", sort=False).indices
    for n, t in enumerate(tickers):
        idx = by_ticker.get(t)
        if idx is None:
            continue
        q = fq.iloc[np.sort(idx)]
        eps = q["eps_diluted"].to_numpy(float)
        eps_py = q["eps_diluted_py"].to_numpy(float)
        turn = np.where(np.isfinite(eps) & np.isfinite(eps_py),
                        ((eps_py <= 0) & (eps > 0)).astype(float), np.nan)
        q = q.assign(_turn=turn)
        fams = [
            ("eps_filed", np.isfinite(eps), [
                ("eps_q_yoy", "eps_yoy", 0), ("eps_q_yoy_prev", "eps_yoy", 1),
                ("eps_q_yoy_prev2", "eps_yoy", 2), ("eps_q", "eps_diluted", 0),
                ("eps_ttm_yoy", "eps_ttm_yoy", 0), ("eps_turnaround", "_turn", 0)]),
            ("rev_filed", q["revenue"].notna().to_numpy(), [
                ("rev_q_yoy", "rev_yoy", 0), ("rev_q_yoy_prev", "rev_yoy", 1),
                ("rev_q_yoy_prev2", "rev_yoy", 2)]),
            ("ni_filed", q["net_income"].notna().to_numpy(), [("ni_q_yoy", "ni_yoy", 0)]),
            ("filed", q["filed"].notna().to_numpy(), [("_n", None, 0), ("_filed", None, 0)]),
        ]
        for avail_col, has, fields in fams:
            ev, res = _family_state(q, avail_col, has, fields)
            if ev is None:
                continue
            pos = np.searchsorted(ev, d64, side="left") - 1  # last availability date < d
            ok = pos >= 0
            p = pos[ok]
            for name, vals in res.items():
                if name == "_n":
                    out["n_quarters"][ok, n] = vals[p]
                elif name == "_filed":
                    out["fund_age_days"][ok, n] = d64[ok] - vals[p]
                else:
                    out[name][ok, n] = vals[p]
    return out
