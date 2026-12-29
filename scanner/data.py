"""Daily price history from Yahoo Finance, downloaded in batches."""
from __future__ import annotations

import logging
import time

import pandas as pd
import yfinance as yf

from . import config

log = logging.getLogger(__name__)


def _split(df: pd.DataFrame, tickers: list[str]) -> dict[str, pd.DataFrame]:
    out = {}
    if df is None or df.empty:
        return out
    if isinstance(df.columns, pd.MultiIndex):
        level0 = set(df.columns.get_level_values(0))
        for t in tickers:
            if t in level0:
                sub = df[t].dropna(how="all")
                if not sub.empty and "Close" in sub:
                    out[t] = sub
    elif len(tickers) == 1 and "Close" in df:
        out[tickers[0]] = df.dropna(how="all")
    return out


def _download(tickers: list[str]) -> dict[str, pd.DataFrame]:
    df = yf.download(
        tickers, period="2y", interval="1d", group_by="ticker",
        auto_adjust=False, threads=True, progress=False,  # split-adjusted only, like FinViz and most charts
    )
    return _split(df, tickers)


def history(tickers: list[str]) -> dict[str, pd.DataFrame]:
    """Return {ticker: DataFrame with Close/Volume}. Tickers Yahoo has no data for are left out."""
    result: dict[str, pd.DataFrame] = {}
    n = config.DOWNLOAD_CHUNK
    for i in range(0, len(tickers), n):
        chunk = tickers[i:i + n]
        try:
            result.update(_download(chunk))
        except Exception as e:  # noqa: BLE001
            log.warning("chunk %d failed: %s", i // n, e)
        log.info("downloaded %d/%d", min(i + n, len(tickers)), len(tickers))
        time.sleep(1)

    missing = [t for t in tickers if t not in result]
    if missing:
        log.info("retrying %d tickers", len(missing))
        time.sleep(10)
        for i in range(0, len(missing), 100):
            try:
                result.update(_download(missing[i:i + 100]))
            except Exception as e:  # noqa: BLE001
                log.warning("retry failed: %s", e)
            time.sleep(2)
    return result
