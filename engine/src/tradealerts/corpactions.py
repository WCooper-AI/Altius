"""Stock splits and dividends for the built-in stock markets.

Prices stay as the data source gives them (Yahoo's are already adjusted for splits but not
for dividends), with two changes:

* a split that shows up in the prices as a jump is smoothed out: the candles before it are
  divided by the split ratio, so indicators and stops don't see a fall that never happened.
  Sources that already adjust for splits show no jump and are left alone;
* a ``dividend`` column marks the first candle of each ex-dividend day with the amount per
  share. The price drops by about that much at that open while the holder is paid it, so the
  simulator pays it to a long position held into that day and charges it to a short one,
  as CFD brokers do.

A forward test that was holding a position when a split happened has its position converted
to the new share count (see :func:`apply_splits`), since the prices it opened at were in the
old units. Splits and dividends come from Yahoo Finance and are cached for a day.
"""
from __future__ import annotations

import json
import logging
import math
import time
from pathlib import Path
from typing import Callable

import numpy as np
import pandas as pd

from . import instruments
from .recipes import MARKETS_BY_KEY

log = logging.getLogger(__name__)

PRICE_COLS = ("open", "high", "low", "close", "spread")
EXCHANGE_TZ = {"XNYS": "America/New_York", "XNAS": "America/New_York"}
CACHE_HOURS = 24

# A corporate action: when it applies from (the ex-date, a day in the exchange's own time zone)
# and what it is. ``Actions`` is {"splits": [(day, ratio)], "dividends": [(day, amount)]}.
Actions = dict


def ticker_for(strategy) -> str | None:
    """The Yahoo ticker to look up splits and dividends for, when the strategy trades a
    built-in stock market (one with an exchange calendar); None for anything else."""
    m = strategy.market
    if m.provider == "auto":
        inst = instruments.get(m.symbol)
        if inst and inst.exchange:
            return MARKETS_BY_KEY[m.symbol]["symbol"]
        return None
    if m.provider == "yahoo":
        for mk in MARKETS_BY_KEY.values():
            if mk.get("exchange") and mk.get("symbol") == m.symbol:
                return m.symbol
    return None


def _tz(strategy) -> str:
    inst = instruments.get(strategy.market.symbol) if strategy.market.provider == "auto" else None
    return EXCHANGE_TZ.get(inst.exchange if inst else "XNYS", "America/New_York")


# --------------------------------------------------------------------------- loading

def from_yahoo(ticker: str) -> Actions:
    """Every split and dividend Yahoo knows for ``ticker``."""
    import yfinance as yf

    raw = yf.Ticker(ticker).actions
    out: Actions = {"splits": [], "dividends": []}
    if raw is None or raw.empty:
        return out
    for t, row in raw.iterrows():
        day = pd.Timestamp(t).strftime("%Y-%m-%d")
        split = float(row.get("Stock Splits", 0) or 0)
        div = float(row.get("Dividends", 0) or 0)
        if split > 0 and split != 1 and math.isfinite(split):
            out["splits"].append((day, split))
        if div > 0 and math.isfinite(div):
            out["dividends"].append((day, div))
    return out


def loader(cfg, cache=None, fetch: Callable[[str], Actions] = from_yahoo) -> Callable[[str], Actions | None]:
    """``load(ticker)``: splits and dividends, kept on disk for a day (and shared through
    ``cache`` when given). An older copy on disk is used if the download fails; None when
    there is nothing at all."""
    folder = Path(cfg.cache_dir) / "corporate-actions"

    def load_one(ticker: str) -> Actions | None:
        path = folder / f"{ticker.upper()}.json"
        saved = None
        try:
            saved = json.loads(path.read_text(encoding="utf-8"))
            if time.time() - path.stat().st_mtime < CACHE_HOURS * 3600:
                return saved
        except (OSError, ValueError):
            pass
        try:
            got = fetch(ticker)
        except Exception as exc:  # network, rate limit, yfinance missing
            log.warning("Couldn't load splits and dividends for %s: %s", ticker, exc)
            return saved
        try:
            folder.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(got), encoding="utf-8")
        except OSError:
            pass
        return got

    def load(ticker: str) -> Actions | None:
        if cache is None:
            return load_one(ticker)
        return cache.get(("corpactions", str(folder), ticker.upper(), int(time.time() // 3600)), lambda: load_one(ticker))

    return load


# --------------------------------------------------------------------------- applying to prices

def _first_bar(index: pd.DatetimeIndex, day: str, tz: str) -> int:
    """Position of the first candle on or after ``day`` (exchange time); len(index) if none."""
    local = index.tz_convert(tz) if index.tz is not None else index.tz_localize("UTC").tz_convert(tz)
    return int(np.searchsorted(local.normalize().tz_localize(None).values, np.datetime64(day), "left"))


def _jumped(df: pd.DataFrame, i: int, ratio: float) -> bool:
    """The prices fall by about the split ratio between candle ``i - 1`` and ``i``: the source
    didn't adjust for this split."""
    if i <= 0 or i >= len(df):
        return False
    before, after = float(df["close"].iloc[i - 1]), float(df["open"].iloc[i])
    if not (before > 0 and after > 0):
        return False
    move = math.log(after / before)
    return abs(move + math.log(ratio)) < abs(move)


def adjust_splits(df: pd.DataFrame | None, splits: list, tz: str) -> tuple[pd.DataFrame | None, list[str]]:
    """``df`` with any split that shows as a jump smoothed out (earlier prices divided by the
    ratio, volume multiplied), and the days of the splits that were."""
    if df is None or df.empty or not splits:
        return df, []
    done, out = [], df
    for day, ratio in splits:
        i = _first_bar(out.index, day, tz)
        if not _jumped(out, i, ratio):
            continue
        out = out.copy() if out is df else out
        cols = [c for c in PRICE_COLS if c in out.columns]
        out.iloc[:i, [out.columns.get_loc(c) for c in cols]] = out.iloc[:i][cols].to_numpy(dtype=float) / ratio
        if "volume" in out.columns:
            out.iloc[:i, out.columns.get_loc("volume")] = out["volume"].iloc[:i].to_numpy(dtype=float) * ratio
        done.append(day)
    return out, done


def mark_dividends(df: pd.DataFrame, dividends: list, tz: str) -> pd.DataFrame:
    """``df`` with a ``dividend`` column: the amount per share on the first candle of each
    ex-dividend day, 0 elsewhere."""
    col = np.zeros(len(df))
    for day, amount in dividends:
        i = _first_bar(df.index, day, tz)
        if 0 < i < len(df):  # the data has to start before the ex-date for anyone to hold into it
            col[i] += float(amount)
    return df.assign(dividend=col)


def attach(df: pd.DataFrame, fine: pd.DataFrame | None, strategy,
           load: Callable[[str], Actions | None]) -> tuple[pd.DataFrame, pd.DataFrame | None, str | None]:
    """Splits smoothed out and dividends marked, for a built-in stock market; anything else is
    returned as it is. The third value is a note for the results when the actions couldn't load."""
    ticker = ticker_for(strategy)
    if ticker is None or df.empty:
        return df, fine, None
    acts = load(ticker)
    if acts is None:
        return df, fine, (f"Couldn't load {ticker}'s dividends and splits, so the results leave them out: "
                          "a dividend shows only as the price drop on its ex-dividend day.")
    tz = _tz(strategy)
    splits = [(d, float(r)) for d, r in acts.get("splits", [])]
    df, _ = adjust_splits(df, splits, tz)
    fine, _ = adjust_splits(fine, splits, tz)
    return mark_dividends(df, acts.get("dividends", []), tz), fine, None


def dividends_for(df: pd.DataFrame) -> np.ndarray | None:
    """The ``dividend`` column for the simulator, when there is one."""
    if "dividend" in df.columns:
        return df["dividend"].to_numpy(dtype=float)
    return None


# --------------------------------------------------------------------------- forward tests

def apply_splits(state: dict, acts: Actions | None) -> list[str]:
    """Bring a forward test's saved position into line with splits it hasn't seen yet.

    A position opened before a split has its size multiplied by the ratio and its prices
    divided by it (the value stays the same). Splits are remembered in ``state["splits"]``, so
    each is applied once; a new forward test starts with every known split already seen.
    Returns the days of the splits applied to an open position."""
    if not acts:
        return []
    seen = set(state.get("splits") or [])
    fresh = state.get("splits") is None
    applied = []
    for day, ratio in acts.get("splits", []):
        if day in seen:
            continue
        seen.add(day)
        p = state.get("position")
        if fresh or not p or str(p.get("entry_time", ""))[:10] >= day:
            continue
        ratio = float(ratio)
        p["size"] = p["size"] * ratio
        for k in ("entry_price", "stop", "target", "entry_half_spread", "entry_slippage"):
            if p.get(k) is not None:
                p[k] = p[k] / ratio
        applied.append(day)
    state["splits"] = sorted(seen)
    return applied
