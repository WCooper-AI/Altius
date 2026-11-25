"""Per-strategy choice of which forward-test messages are sent (``alerts.events``)."""
import pandas as pd
import pytest
import yaml
from fastapi.testclient import TestClient

from tradealerts import watch
from tradealerts.config import load_config
from tradealerts.runner import process_strategy
from tradealerts.sample import synthetic_bars
from tradealerts.state import StateStore
from tradealerts.strategy import ALERT_EVENTS, StrategyError, load_strategy, strategy_from_dict
from tradealerts.web import create_app

H = {"X-Requested-With": "tradealerts"}

BASE = {
    "name": "Kinds",
    "market": {"symbol": "TEST", "label": "Test", "timeframe": "1h"},
    "direction": "long",
    "entry": {"left": {"indicator": "rsi", "period": 14}, "op": "crosses_above", "right": 35},
    "exit": {"stop": {"atr": 2}, "target": {"r_multiple": 1.5}, "max_bars": 24},
    "risk": {"account_size": 1000, "risk_per_trade_pct": 1},
}


class Rec:
    name = "rec"

    def __init__(self):
        self.sent = []

    def send(self, msg):
        self.sent.append(msg)


def _with(events):
    return {**BASE, "alerts": {"enabled": True, "events": events}}


def test_blank_means_every_kind():
    s = strategy_from_dict(BASE)
    assert s.alert_events == () and all(s.sends(k) for k in ALERT_EVENTS)
    assert strategy_from_dict(_with([])).alert_events == ()


def test_picked_kinds_only_and_duplicates_dropped():
    s = strategy_from_dict(_with(["closed", "drawdown", "closed"]))
    assert s.alert_events == ("closed", "drawdown")
    assert s.sends("closed") and s.sends("drawdown") and not s.sends("signal")


@pytest.mark.parametrize("bad", [["nope"], "closed", [1]])
def test_bad_kinds_are_refused(bad):
    with pytest.raises(StrategyError, match="alerts.events"):
        strategy_from_dict(_with(bad))


def test_watch_checks_log_but_skip_unpicked_kinds(tmp_path):
    store, rec = StateStore(tmp_path / "s.db"), Rec()
    s = strategy_from_dict(_with(["near_level"]))
    now = pd.Timestamp("2026-11-11", tz="UTC")
    assert watch.check_drawdown(store, s, {"id": 1, "start_balance": 1000}, 800, now, 10, [rec], True)
    assert rec.sent == []
    pos = {"entry_time": "t1", "entry_price": 1.0, "stop": 0.9, "target": 1.2}
    assert watch.check_near(store, s, 1, pos, 1.19, now, 20, [rec], True) == ["target"]
    assert len(rec.sent) == 1 and rec.sent[0].title.startswith("Near target")
    events = {e["kind"]: e for e in store.recent_events(10)}
    assert set(events) == {"drawdown", "near_level"}
    assert not events["drawdown"]["notified"] and events["near_level"]["notified"]


def test_forward_test_sends_only_closed_trades(tmp_path):
    (tmp_path / "strategies").mkdir()
    (tmp_path / "strategies" / "k.yaml").write_text(yaml.safe_dump(_with(["closed"])))
    (tmp_path / "config.yaml").write_text("poll_minutes: 60\n")
    cfg = load_config(tmp_path / "config.yaml")
    strat = load_strategy(cfg.strategies_dir / "k.yaml")
    store, rec = StateStore(cfg.state_db), Rec()
    bars = synthetic_bars(days=40, freq="1h", seed=5)
    for i in range(1, len(bars)):
        process_strategy(cfg, strat, store, [rec], now=bars.index[i] + pd.Timedelta("1h"), loader=lambda c, s: bars)
    kinds = {e["kind"] for e in store.recent_events(500)}
    assert {"signal", "opened", "closed"} <= kinds  # still logged
    assert rec.sent and all("closed" in m.title for m in rec.sent)
    store.close()


def test_meta_lists_kinds_and_save_round_trips(tmp_path):
    (tmp_path / "config.yaml").write_text("poll_minutes: 15\n")
    client = TestClient(create_app(tmp_path / "config.yaml"))
    meta = client.get("/api/meta").json()
    assert [x["kind"] for x in meta["alert_events"]] == list(ALERT_EVENTS)
    r = client.post("/api/strategies", json={"data": _with(["signal", "closed"])}, headers=H)
    assert r.status_code == 201, r.text
    got = client.get(f"/api/strategies/{r.json()['id']}").json()
    assert got["data"]["alerts"]["events"] == ["signal", "closed"]
    bad = client.post("/api/strategies", json={"data": _with(["nope"])}, headers=H)
    assert bad.status_code in (400, 422) and "alerts.events" in bad.json()["detail"]
