"""Marginal drawdown: the portfolio's worst drop with each strategy taken out in turn."""
from types import SimpleNamespace

import pandas as pd
import pytest

from tradealerts import analysis

from .test_v03_s8e import _parts


def _fake(pnl):
    """A backtest result with just an equity curve and no trades."""
    idx = pd.date_range("2026-01-05", periods=len(pnl), freq="1h", tz="UTC")
    strat = SimpleNamespace(risk=SimpleNamespace(account_size=1000.0, point_value=1.0), direction="long",
                            market=SimpleNamespace(timeframe="1h"))
    trades = pd.DataFrame(columns=["entry_time", "exit_time", "entry_price", "stop", "size", "pnl"])
    return SimpleNamespace(strategy=strat, trades=trades, equity=pd.Series([1000.0 + x for x in pnl], index=idx),
                           metrics={"market": "Test", "trades": 0, "win_rate_pct": None})


def test_hand_worked_two_strategies():
    # A: 0, -100, -100, +50   B: 0, 0, -50, -50   together: 0, -100, -150, 0 on 1000 -> worst -15%
    parts = [("a", "A", _fake([0, -100, -100, 50])), ("b", "B", _fake([0, 0, -50, -50]))]
    out = analysis.portfolio(parts, 1000.0)
    assert out["metrics"]["max_drawdown_pct"] == pytest.approx(-15)
    per = {p["id"]: p for p in out["per_strategy"]}
    assert per["a"]["max_drawdown_without_pct"] == pytest.approx(-5)  # only B left
    assert per["a"]["drawdown_change_pct"] == pytest.approx(-10)
    assert per["b"]["max_drawdown_without_pct"] == pytest.approx(-10)  # only A left
    assert per["b"]["drawdown_change_pct"] == pytest.approx(-5)


def test_one_strategy_has_no_marginal_figure():
    out = analysis.portfolio([("a", "A", _fake([0, -100, 50]))], 1000.0)
    p = out["per_strategy"][0]
    assert p["max_drawdown_without_pct"] is None and p["drawdown_change_pct"] is None


def test_weights_keep_the_others_at_their_own_size():
    # B on a 75% share trades 1.5x; taking A out must leave B at 1.5x, not stretch it to 2x
    parts = [("a", "A", _fake([0, -100, 0])), ("b", "B", _fake([0, 0, -100]))]
    out = analysis.portfolio(parts, 1000.0, weights={"a": 0.25, "b": 0.75})
    per = {p["id"]: p for p in out["per_strategy"]}
    assert per["a"]["max_drawdown_without_pct"] == pytest.approx(-15)


def test_shared_account_replays_without_each(bars_1h):
    parts = _parts(bars_1h)
    out = analysis.shared_account(parts, 5000.0, max_open_trades=1)
    worst = out["metrics"]["max_drawdown_pct"]
    for p in out["per_strategy"]:
        rest = [x for x in parts if x[0] != p["id"]]
        alone = analysis.shared_account(rest, 5000.0, {rest[0][0]: 1.0}, max_open_trades=1, marginal=False)
        assert p["max_drawdown_without_pct"] == pytest.approx(alone["metrics"]["max_drawdown_pct"])
        assert p["drawdown_change_pct"] == pytest.approx(worst - p["max_drawdown_without_pct"])
