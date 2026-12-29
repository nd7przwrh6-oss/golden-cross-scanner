"""Builds the data behind the online dashboard (docs/index.html reads docs/data.json).

Per flagged ticker: a year of price with the 50/200-day lines (for the before/after chart),
expected cross date, performance since the cross, recent news, next earnings date, sector.
Also keeps data/history.json, a running log of every ticker the scanner has flagged, and
computes how often an "approaching" signal turned into a cross over the past year.
"""
from __future__ import annotations

import json
import logging
import math
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta
from pathlib import Path

import numpy as np
import pandas as pd

from . import config

log = logging.getLogger(__name__)

ROOT = Path(__file__).resolve().parent.parent
DOCS = ROOT / "docs"
HISTORY = ROOT / "data" / "history.json"
EXTRAS_CACHE = ROOT / "data" / "extras.json"  # last good sector/earnings per ticker, in case Yahoo rate-limits
CHART_DAYS = 260  # about a year of trading days


def _num(x, nd=2):
    if x is None:
        return None
    try:
        x = float(x)
    except (TypeError, ValueError):
        return None
    return None if math.isnan(x) or math.isinf(x) else round(x, nd)


def _str(x):
    return None if x is None or (isinstance(x, float) and math.isnan(x)) or x == "" else str(x)


def _add_business_days(d: str, n: float) -> str | None:
    if n is None or (isinstance(n, float) and math.isnan(n)):
        return None
    return str(np.busday_offset(d, max(1, int(math.ceil(n))), roll="forward"))


# ---------- per-ticker extras from Yahoo (news, earnings, sector) ----------

def _news(tk) -> list[dict]:
    out = []
    try:
        items = tk.news or []
    except Exception:  # noqa: BLE001
        return out
    for it in items[:6]:
        c = it.get("content", it)  # newer yfinance nests everything under "content"
        title = c.get("title")
        url = (c.get("canonicalUrl") or {}).get("url") or (c.get("clickThroughUrl") or {}).get("url") or c.get("link")
        pub = (c.get("provider") or {}).get("displayName") or c.get("publisher")
        when = c.get("pubDate") or c.get("displayTime")
        if not when and c.get("providerPublishTime"):
            when = datetime.utcfromtimestamp(c["providerPublishTime"]).isoformat() + "Z"
        if title and url:
            out.append({"title": title, "url": url, "publisher": pub, "time": when})
    return out[:5]


def _earnings(tk) -> str | None:
    try:
        cal = tk.calendar
        dates = cal.get("Earnings Date") if isinstance(cal, dict) else None
        if dates:
            future = sorted(d for d in dates if d >= date.today() - timedelta(days=1))
            return future[0].isoformat() if future else None
    except Exception:  # noqa: BLE001
        pass
    return None


def _sector(tk) -> str | None:
    try:
        info = tk.get_info()
        return info.get("sector") or info.get("category") or (
            "Index" if info.get("quoteType") == "INDEX" else None)
    except Exception:  # noqa: BLE001
        return None


def _extras(ticker: str) -> dict:
    import yfinance as yf
    tk = yf.Ticker(ticker)
    return {"news": _news(tk), "earnings": _earnings(tk), "sector": _sector(tk)}


# ---------- hit rate: how often "approaching" became a cross over the past year ----------

def approach_events(close: pd.Series) -> list[tuple[int, int | None]]:
    """(index where an approach began, trading days until it crossed or None) over the series."""
    close = close.dropna()
    if len(close) < config.SLOW_MA + config.TREND_DAYS + 2:
        return []
    fast = close.rolling(config.FAST_MA).mean()
    slow = close.rolling(config.SLOW_MA).mean()
    diff = (fast - slow).dropna().to_numpy()
    gap = diff / slow.dropna().to_numpy()[-len(diff):] * 100
    events, i, n, td = [], config.TREND_DAYS, len(diff), config.TREND_DAYS
    while i < n:
        approaching = diff[i] < 0 and abs(gap[i]) <= config.APPROACH_PCT and diff[i] > diff[i - td]
        if approaching:
            crossed = None
            for j in range(i + 1, n):
                if diff[j] > 0:
                    crossed = j - i
                    break
                if abs(gap[j]) > config.APPROACH_PCT * 2:  # drifted well away: the signal failed
                    break
            events.append((i, crossed))
            # skip to the end of this episode
            j = i + 1
            while j < n and diff[j] < 0 and abs(gap[j]) <= config.APPROACH_PCT * 2:
                j += 1
            i = j + 1
        else:
            i += 1
    return events


def hit_rate(prices: dict[str, pd.DataFrame], tickers: list[str]) -> dict:
    total = crossed10 = crossed20 = crossed_any = 0
    days = []
    for t in tickers:
        df = prices.get(t)
        if df is None:
            continue
        evs = approach_events(df["Close"])
        n = len(df["Close"].dropna()) - config.SLOW_MA + 1
        for start, d in evs:
            if n - start < 20 or n - start > 260:  # too recent to judge, or older than a year
                continue
            total += 1
            if d is not None:
                crossed_any += 1
                days.append(d)
                crossed10 += d <= 10
                crossed20 += d <= 20
    if not total:
        return {"signals": 0}
    return {
        "signals": total,
        "crossed_pct": round(crossed_any / total * 100, 1),
        "within_10_pct": round(crossed10 / total * 100, 1),
        "within_20_pct": round(crossed20 / total * 100, 1),
        "median_days": float(np.median(days)) if days else None,
    }


# ---------- tracker: running history of every flagged ticker ----------

def update_history(results: pd.DataFrame, prices: dict[str, pd.DataFrame], run_date: str) -> dict:
    hist = json.loads(HISTORY.read_text()) if HISTORY.exists() else {}
    flagged = results[results.status.isin(["crossed", "approaching"])]
    for _, r in flagged.iterrows():
        h = hist.setdefault(r.ticker, {"ticker": r.ticker, "first_flagged": run_date})
        h.update(name=_str(r.name_), indexes=_str(r.indexes), last_seen=run_date, last_status=r.status)
        if r.status == "approaching" and not h.get("first_approaching"):
            h["first_approaching"] = run_date
        if r.status == "crossed":
            h["crossed_on"] = _str(r.cross_date)
            df = prices.get(r.ticker)
            if df is not None:
                close = df["Close"].dropna()
                at = close.loc[close.index >= pd.Timestamp(r.cross_date)]
                if len(at):
                    h["cross_price"] = _num(at.iloc[0])
    # Refresh every tracked ticker with today's price and where it stands now.
    for t, h in hist.items():
        df = prices.get(t)
        if df is None:
            continue
        close = df["Close"].dropna()
        if len(close) < config.SLOW_MA:
            continue
        f = close.rolling(config.FAST_MA).mean().iloc[-1]
        s = close.rolling(config.SLOW_MA).mean().iloc[-1]
        h["price"] = _num(close.iloc[-1])
        h["gap_pct"] = _num((f - s) / s * 100)
        if h.get("cross_price"):
            h["perf_since_cross_pct"] = _num((close.iloc[-1] / h["cross_price"] - 1) * 100)
        if h.get("last_seen") != run_date:
            if h.get("crossed_on"):
                h["state"] = "still above" if f > s else "crossed back below"
            else:
                h["state"] = "faded" if f < s else "crossed (after leaving the list)"
        else:
            h["state"] = "crossed" if h.get("last_status") == "crossed" else "approaching"
        if h.get("first_approaching") and h.get("crossed_on") and h["crossed_on"] >= h["first_approaching"]:
            h["days_to_cross"] = int(np.busday_count(h["first_approaching"], h["crossed_on"]))
    HISTORY.parent.mkdir(parents=True, exist_ok=True)
    HISTORY.write_text(json.dumps(hist, indent=0, sort_keys=True, allow_nan=False, default=str))
    return hist


# ---------- the dashboard data file ----------

def build(results: pd.DataFrame, prices: dict[str, pd.DataFrame], stats: dict, warnings: list[str],
          slot: str, run_time: str) -> Path:
    flagged = results[results.status.isin(["crossed", "approaching"])].copy()
    run_date = max(results["date"]) if len(results) else date.today().isoformat()

    log.info("dashboard: fetching news/earnings/sector for %d tickers", len(flagged))
    with ThreadPoolExecutor(max_workers=4) as ex:
        extras = dict(zip(flagged.ticker, ex.map(_extras, flagged.ticker)))
    cache = json.loads(EXTRAS_CACHE.read_text()) if EXTRAS_CACHE.exists() else {}
    today = date.today().isoformat()
    for t, e in extras.items():
        old = cache.get(t, {})
        for k in ("sector", "earnings"):
            if e.get(k):
                old[k] = e[k]
            elif old.get(k) and not (k == "earnings" and old[k] < today):
                e[k] = old[k]
        cache[t] = old
    EXTRAS_CACHE.write_text(json.dumps(cache, sort_keys=True, indent=0))

    rows = []
    for _, r in flagged.iterrows():
        df = prices.get(r.ticker)
        series = None
        perf = None
        if df is not None:
            close = df["Close"].dropna()
            f = close.rolling(config.FAST_MA).mean()
            s = close.rolling(config.SLOW_MA).mean()
            tail = close.index[-CHART_DAYS:]
            series = {
                "d": [d.date().isoformat() for d in tail],
                "c": [_num(v) for v in close.loc[tail]],
                "f": [_num(v) for v in f.loc[tail]],
                "s": [_num(v) for v in s.loc[tail]],
            }
            if r.status == "crossed" and _str(r.cross_date):
                at = close.loc[close.index >= pd.Timestamp(r.cross_date)]
                if len(at):
                    perf = _num((close.iloc[-1] / at.iloc[0] - 1) * 100)
        ex = extras.get(r.ticker, {})
        earn = ex.get("earnings")
        rows.append({
            "ticker": r.ticker, "name": r.name_, "indexes": r.indexes, "is_index": bool(r.is_watchlist),
            "status": r.status, "price": _num(r.price), "fast_ma": _num(r.fast_ma), "slow_ma": _num(r.slow_ma),
            "gap_pct": _num(r.gap_pct, 3), "gap_change_pct": _num(r.gap_change_pct, 3),
            "avg_volume": _num(r.avg_volume, 0), "date": r.date,
            "cross_date": _str(r.cross_date),
            "days_since_cross": None if pd.isna(r.days_since_cross) else int(r.days_since_cross),
            "est_days_to_cross": _num(r.est_days_to_cross, 1),
            "expected_cross_date": _add_business_days(run_date, r.est_days_to_cross) if r.status == "approaching" else None,
            "perf_since_cross_pct": perf,
            "sector": ex.get("sector"), "earnings": earn,
            "earnings_soon": bool(earn and earn <= (date.today() + timedelta(days=14)).isoformat()),
            "news": ex.get("news", []),
            "series": series,
        })

    hist = update_history(results, prices, run_date)
    universe = [t for t in results.ticker]
    hr = hit_rate(prices, universe)

    payload = {
        "generated": run_time, "slot": slot, "data_date": run_date, "stats": stats, "warnings": warnings,
        "settings": {"fast": config.FAST_MA, "slow": config.SLOW_MA, "approach_pct": config.APPROACH_PCT,
                     "recent_days": config.RECENT_DAYS, "trend_days": config.TREND_DAYS},
        "hit_rate": hr, "rows": rows,
        "tracker": sorted(hist.values(), key=lambda h: h.get("last_seen", ""), reverse=True),
    }
    DOCS.mkdir(exist_ok=True)
    out = DOCS / "data.json"
    out.write_text(json.dumps(payload, separators=(",", ":"), allow_nan=False, default=str))
    log.info("dashboard: wrote %s (%d KB)", out, out.stat().st_size // 1024)
    return out
