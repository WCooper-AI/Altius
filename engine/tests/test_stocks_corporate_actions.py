"""Stocks Stage B: splits smoothed out of the prices, dividends paid or charged on open trades."""
import os
import time

import numpy as np
import pandas as pd
import pytest
import yaml

from tradealerts import corpactions, invariants
from tradealerts.backtest import run_backtest
from tradealerts.config import load_config
from tradealerts.runner import process_strategy
from tradealerts.sample import synthetic_bars
from tradealerts.state import StateStore
from tradealerts.strategy import strategy_from_dict

from .conftest import make_strategy

NY = "America/New_York"
RISK = {"account_size": 1000, "risk_per_trade_pct": 1, "point_value": 1, "size_step": 0.01, "min_size": 0.01,
        "compound": False}


def _daily(closes, start="2026-03-02"):
    """Daily candles at the New York open (14:30 UTC) that open where they close, so an
    overnight jump shows between one candle's close and the next one's open."""
    idx = pd.date_range(start, periods=len(closes), freq="1D", tz=NY) + pd.Timedelta(hours=9, minutes=30)
    c = np.array(closes, dtype=float)
    o = c.copy()
    return pd.DataFrame({"open": o, "high": np.maximum(o, c) + 1, "low": np.minimum(o, c) - 1, "close": c,
                         "volume": 100.0}, index=idx.tz_convert("UTC"))


# --------------------------------------------------------------------------- which markets

@pytest.mark.parametrize("market,want", [
    ({"symbol": "aapl", "provider": "auto"}, "AAPL"),
    ({"symbol": "spy", "provider": "auto"}, "SPY"),
    ({"symbol": "eurusd", "provider": "auto"}, None),
    ({"symbol": "NVDA", "provider": "yahoo"}, "NVDA"),
    ({"symbol": "EURUSD=X", "provider": "yahoo"}, None),
    ({"symbol": "bars.csv", "provider": "csv"}, None),
])
def test_only_builtin_stocks(market, want):
    s = make_strategy(market={**market, "label": "x", "timeframe": "1d"})
    assert corpactions.ticker_for(s) == want


# --------------------------------------------------------------------------- prices

def test_split_jump_is_smoothed_and_adjusted_prices_left_alone():
    raw = _daily([400, 404, 408, 103, 104])  # 4-for-1 on the 4th day, not adjusted
    out, done = corpactions.adjust_splits(raw, [("2026-03-05", 4.0)], NY)
    assert done == ["2026-03-05"]
    assert out["close"].tolist() == pytest.approx([100, 101, 102, 103, 104])
    assert out["volume"].iloc[0] == 400 and out["volume"].iloc[3] == 100
    assert raw["close"].iloc[0] == 400  # the input isn't changed
    already = _daily([100, 101, 102, 103, 104])  # Yahoo-style: split-adjusted already
    same, done = corpactions.adjust_splits(already, [("2026-03-05", 4.0)], NY)
    assert done == [] and same is already


def test_reverse_split_and_finer_candles():
    raw = _daily([10, 10.2, 50.5, 51])  # 1-for-5 on the 3rd day
    out, done = corpactions.adjust_splits(raw, [("2026-03-04", 0.2)], NY)
    assert done and out["close"].iloc[0] == pytest.approx(50)


def test_dividend_marks_first_candle_of_ex_day():
    df = synthetic_bars(days=6, freq="1h", seed=1)
    out = corpactions.mark_dividends(df, [("2024-01-03", 0.25), ("1990-01-01", 9.0)], NY)
    hit = out.index[out["dividend"] > 0]
    assert len(hit) == 1 and out["dividend"].sum() == pytest.approx(0.25)
    assert hit[0].tz_convert(NY).strftime("%Y-%m-%d") == "2024-01-03"
    assert hit[0].tz_convert(NY) - pd.Timedelta(hours=1) < pd.Timestamp("2024-01-03", tz=NY)


# --------------------------------------------------------------------------- simulator

@pytest.mark.parametrize("direction", ["long", "short"])
def test_dividend_paid_to_longs_and_charged_to_shorts(direction):
    df = synthetic_bars(days=20, freq="1h", seed=3)
    s = make_strategy(direction=direction, risk=RISK, exit={"stop": {"points": 1000}, "max_bars": 60},
                      entry={"left": "close", "op": ">", "right": 0})
    base = run_backtest(s, df)
    t = base.trades.iloc[0]
    mid = pd.Timestamp(t.entry_time) + pd.Timedelta(hours=5)
    i = int(df.index.searchsorted(mid))
    with_div = df.assign(dividend=np.where(np.arange(len(df)) == i, 0.5, 0.0))
    res = run_backtest(s, with_div)
    sign = 1 if direction == "long" else -1
    want = sign * 0.5 * t["size"]
    assert res.trades["dividend"].iloc[0] == pytest.approx(want)
    assert res.trades["pnl"].iloc[0] == pytest.approx(t.pnl + want)
    assert res.metrics["total_dividends"] == pytest.approx(want)
    assert invariants.check(res) == []
    assert (res.trades["dividend"].iloc[1:] == 0).all()


def test_trade_opened_on_ex_day_gets_nothing():
    df = synthetic_bars(days=10, freq="1h", seed=3)
    s = make_strategy(risk=RISK, exit={"stop": {"points": 1000}, "max_bars": 30},
                      entry={"left": "close", "op": ">", "right": 0})
    t = run_backtest(s, df).trades.iloc[0]
    i = int(df.index.searchsorted(pd.Timestamp(t.entry_time)))  # the candle it opened on
    res = run_backtest(s, df.assign(dividend=np.where(np.arange(len(df)) == i, 0.5, 0.0)))
    assert res.trades["dividend"].iloc[0] == 0


# --------------------------------------------------------------------------- loading

class Cfg:
    def __init__(self, path):
        self.cache_dir = path


def test_loader_caches_and_falls_back(tmp_path):
    calls = []

    def fetch(ticker):
        calls.append(ticker)
        if len(calls) > 1:
            raise OSError("offline")
        return {"splits": [["2024-06-10", 10.0]], "dividends": [["2024-06-11", 0.01]]}

    load = corpactions.loader(Cfg(tmp_path), fetch=fetch)
    first = load("nvda")
    assert first["splits"] == [["2024-06-10", 10.0]] and calls == ["nvda"]
    assert load("NVDA") == first and len(calls) == 1  # from disk
    path = tmp_path / "corporate-actions" / "NVDA.json"
    old = time.time() - 2 * 86400
    os.utime(path, (old, old))
    assert load("NVDA") == first and len(calls) == 2  # tried again, kept the old copy
    assert corpactions.loader(Cfg(tmp_path / "empty"), fetch=fetch)("AAPL") is None


def test_attach_notes_when_nothing_loads():
    df = _daily([100, 101])
    s = make_strategy(market={"symbol": "aapl", "provider": "auto", "label": "Apple", "timeframe": "1d"})
    out, fine, note = corpactions.attach(df, None, s, lambda t: None)
    assert out is df and "AAPL" in note and "dividend" in note
    fx = make_strategy(market={"symbol": "eurusd", "provider": "auto", "label": "EUR/USD", "timeframe": "1d"})
    assert corpactions.attach(df, None, fx, lambda t: pytest.fail("not a stock")) == (df, None, None)


# --------------------------------------------------------------------------- forward tests

def test_apply_splits_converts_an_open_position_once():
    acts = {"splits": [["2024-06-10", 10.0]], "dividends": []}
    fresh = {"position": {"entry_time": "2024-06-03T14:30:00+00:00", "size": 5, "entry_price": 1200, "stop": 1100,
                          "target": None}}
    assert corpactions.apply_splits(fresh, acts) == [] and fresh["position"]["size"] == 5  # a new test knows it
    assert fresh["splits"] == ["2024-06-10"]
    old = {"splits": [], "position": {"entry_time": "2024-06-03T14:30:00+00:00", "size": 5, "entry_price": 1200,
                                      "stop": 1100, "target": 1500, "entry_half_spread": 0.1}}
    assert corpactions.apply_splits(old, acts) == ["2024-06-10"]
    p = old["position"]
    assert p["size"] == 50 and p["entry_price"] == 120 and p["stop"] == 110 and p["target"] == 150
    assert p["entry_half_spread"] == pytest.approx(0.01)
    assert corpactions.apply_splits(old, acts) == [] and p["size"] == 50
    after = {"splits": [], "position": {"entry_time": "2024-06-10T14:30:00+00:00", "size": 5, "entry_price": 120,
                                        "stop": 110, "target": None}}
    assert corpactions.apply_splits(after, acts) == [] and after["position"]["size"] == 5


def test_paper_trades_keep_dividends(tmp_path):
    store = StateStore(tmp_path / "s.db")
    store.add_trade("s1", {"direction": "long", "entry_time": "a", "exit_time": "b", "pnl": 3.0, "dividend": 1.25})
    assert store.trades()[0]["dividend"] == 1.25
    store.close()


def test_forward_test_matches_backtest_with_dividends(tmp_path):
    data = {"name": "Apple test", "market": {"symbol": "aapl", "provider": "auto", "label": "Apple", "timeframe": "1h"},
            "direction": "long", "entry": {"left": "close", "op": ">", "right": {"indicator": "sma", "period": 3}},
            "exit": {"stop": {"points": 50}, "max_bars": 40},
            "risk": {**RISK, "currency": "USD"}, "costs": {"spread": 0, "funding_pct": 0, "borrow_pct": 0}}
    (tmp_path / "strategies").mkdir()
    (tmp_path / "strategies" / "a.yaml").write_text(yaml.safe_dump(data))
    (tmp_path / "config.yaml").write_text("poll_minutes: 60\n")
    cfg = load_config(tmp_path / "config.yaml")
    bars = synthetic_bars(days=12, freq="1h", seed=5)
    days = sorted({t.tz_convert(NY).strftime("%Y-%m-%d") for t in bars.index})[2:10:3]
    acts = {"splits": [], "dividends": [[d, 0.4] for d in days]}
    s = strategy_from_dict(data)
    store = StateStore(cfg.state_db)
    for i in range(1, len(bars)):
        process_strategy(cfg, s, store, [], now=bars.index[i] + pd.Timedelta("1h"), loader=lambda c, st: bars,
                         actions_load=lambda t: acts)
    live = pd.DataFrame(store.trades())
    bt = run_backtest(s, corpactions.attach(bars, None, s, lambda t: acts)[0]).trades
    bt = bt[bt.exit_reason != "end_of_data"]
    assert len(live) == len(bt) > 3 and live["dividend"].abs().sum() > 0
    np.testing.assert_allclose(live["dividend"].to_numpy(float), bt["dividend"].to_numpy(float))
    np.testing.assert_allclose(live["pnl"].to_numpy(float), bt["pnl"].to_numpy(float))
    store.close()
