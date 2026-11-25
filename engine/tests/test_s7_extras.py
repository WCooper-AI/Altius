"""Session 7 leftovers: days since the last signal, the data feed's record, and the dashboard dot."""
import pandas as pd
import pytest

from tradealerts import analysis
from tradealerts.state import StateStore

from .test_v03_s7 import FORBIDDEN, STATIC, client, fake_trades, ws  # noqa: F401 (fixtures)
from .test_web import CSV_STRATEGY, H


def _days(*d):
    return [pd.Timestamp("2026-01-01", tz="UTC") + pd.Timedelta(days=x) for x in d]


def test_signal_gaps_percentiles_and_position():
    times = _days(0, 1, 2, 4, 8, 9, 10)  # gaps 1, 1, 2, 4, 1, 1
    g = analysis.signal_gaps(list(reversed(times)), 3.0)  # order doesn't matter
    assert g["gaps"] == 6 and g["median"] == pytest.approx(1.0)
    assert g["low"] == pytest.approx(1.0) and g["high"] == pytest.approx(3.0)
    assert g["position"] == "within"
    assert analysis.signal_gaps(times, 10)["position"] == "above"
    assert analysis.signal_gaps(times, 0.5)["position"] == "below"
    assert analysis.signal_gaps(times, None)["position"] is None


def test_signal_gaps_blank_with_too_few():
    assert analysis.signal_gaps(_days(0, 1, 2, 3, 4), 1.0) is None


def test_range_position_uses_last_band_point():
    pts = [["t0", 990, 995, 1000, 1005, 1010], ["t1", 900, 950, 1000, 1050, 1100]]
    assert analysis.range_position(899, pts) == "below"
    assert analysis.range_position(1000, pts) == "within"
    assert analysis.range_position(1101, pts) == "above"
    assert analysis.range_position(1000, []) is None


def test_event_stats_counts_and_latest(tmp_path):
    store = StateStore(tmp_path / "s.db")
    run = store.start_run("s1", name="x", market="m", timeframe="1h", currency="GBP", start_balance=1000,
                          started_at="2026-01-01T00:00:00+00:00")
    for t in ("2026-01-02 10:00", "2026-01-03 09:00"):
        store.add_event("s1", t, "signal", "", False, run["id"])
    store.add_event("s1", "2026-01-02 11:00", "data_problem", "", False, run["id"])
    store.add_event("s1", "2026-01-04 11:00", "signal", "", False, None)  # another run's
    got = store.event_stats(run["id"], ["signal", "data_problem", "closed"])
    assert got["signal"] == {"count": 2, "last": "2026-01-03 09:00"}
    assert got["data_problem"]["count"] == 1 and got["closed"] == {"count": 0, "last": None}
    store.close()


def test_endpoint_adds_signals_feed_and_saves_dot(client, ws):  # noqa: F811
    sid = client.post("/api/strategies", json={"data": CSV_STRATEGY}, headers=H).json()["id"]
    run = client.post(f"/api/strategies/{sid}/forward-test/start", headers=H).json()
    store = StateStore(ws / "data" / "state.db")
    store.db.execute("UPDATE runs SET started_at = ? WHERE id = ?", ("2024-08-20T00:00:00+00:00", run["id"]))
    for i in range(1, 6):
        store.add_equity(run["id"], f"2024-08-2{i}T00:00:00+00:00", 1000 + i)
    for t in fake_trades(3, start="2024-08-21"):
        store.add_trade(sid, {**t, "direction": "long", "entry_price": 100, "exit_price": 101, "size": 1,
                              "exit_reason": "target"}, run_id=run["id"])
    store.add_event(sid, "2024-08-22T00:00:00+00:00", "signal", "", False, run["id"])
    store.add_event(sid, "2024-08-23T00:00:00+00:00", "data_problem", "", False, run["id"])
    store.commit()
    store.close()
    assert client.get(f"/api/runs/{run['id']}").json()["comparison"] is None
    out = client.post(f"/api/runs/{run['id']}/backtest-range", json={}, headers=H).json()
    assert out["feed"] == {"data_problems": 1, "last_problem": "2024-08-23T00:00:00+00:00", "signals": 1}
    g = out["since_signal"]
    if g is not None:  # the sample data gave the backtest enough signals
        assert g["live"] > 365 and g["position"] in ("below", "within", "above")  # signal was in 2024
    seen = out["seen"]
    assert seen["position"] in ("below", "within", "above", None) and seen["at"]
    assert client.get(f"/api/runs/{run['id']}").json()["comparison"] == seen
    client.post(f"/api/strategies/{sid}/forward-test/stop", headers=H)
    assert client.delete(f"/api/runs/{run['id']}", headers=H).status_code == 200
    store = StateStore(ws / "data" / "state.db")
    assert store.get_value(f"compare:{run['id']}") is None
    store.close()


def test_copy_stays_factual():
    js = (STATIC / "dashboard.js").read_text(encoding="utf-8")
    body = js[js.index("function signalAndFeed"):js.index("const WINDOW_ROWS")]
    assert "rangeDot(run)" in js and not FORBIDDEN.search(body)
    css = (STATIC / "app.css").read_text(encoding="utf-8")
    dot = css[css.index(".range-dot {"):css.index(".range-dot.is-above")]
    assert "--gain" not in dot and "--loss" not in dot
