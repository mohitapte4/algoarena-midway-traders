"""HW 8: the model seat's features, artifact loading, fallback and drift monitor."""

from __future__ import annotations

import datetime as dt
import json
import logging
import pathlib

import numpy as np
import pandas as pd
import pytest

from team import ml_trader
from team.ml_features import (EQUITIES, FEATURES, LONG_RET, SymbolFeatures, link_value,
                              session_features)
from team.ml_trader import MLTrader, QUANTITY, load_artifact

logging.disable(logging.CRITICAL)

TODAY = dt.date(2026, 11, 28)


def synthetic_session(n_ticks: int = 300, seed: int = 3) -> pd.DataFrame:
    """A random-walk session in the week-8 history's layout, with a few
    one-sided books and idle ticks."""
    rng = np.random.default_rng(seed)
    rows = []
    for k, symbol in enumerate(EQUITIES):
        mark = 100.0 + 20 * k
        for t in range(n_ticks):
            mark *= float(np.exp(rng.normal(0, 4e-4)))
            half = mark * rng.uniform(4e-4, 1e-3)
            bid, ask = round(mark - half, 2), round(mark + half, 2)
            bq, aq = float(rng.integers(5, 60)), float(rng.integers(5, 60))
            if rng.random() < 0.02:
                bid, bq = np.nan, np.nan                       # one-sided book
            rows.append({"tick": t, "symbol": symbol, "mark": mark, "bid1": bid,
                         "bid_qty1": bq, "ask1": ask, "ask_qty1": aq,
                         "volume": float(rng.integers(0, 30)) if rng.random() < 0.1 else 0.0})
    return pd.DataFrame(rows)


def replay(df: pd.DataFrame, ticks: set[int]) -> dict[tuple[int, str], list[float]]:
    """SymbolFeatures, one tick at a time, all symbols updated before reading."""
    states = {s: SymbolFeatures() for s in EQUITIES}
    out = {}
    for t, g in df.sort_values(["tick", "symbol"]).groupby("tick", sort=True):
        for r in g.itertuples(index=False):
            states[r.symbol].update(r.mark, r.bid1, r.bid_qty1, r.ask1, r.ask_qty1, r.volume)
        if t in ticks:
            for s in EQUITIES:
                out[(t, s)] = states[s].vector(t, link_value(s, states))
    return out


# ── features: live (O(1)) and offline compute the same numbers ─────────────

def test_live_features_reproduce_the_training_features():
    df = synthetic_session()
    offline = session_features(df).set_index(["tick", "symbol"])
    ticks = set(range(LONG_RET + 1, 300, 7))
    live = replay(df, ticks)
    for key, vec in live.items():
        assert vec is not None, key
        np.testing.assert_allclose(vec, offline.loc[key, FEATURES].to_numpy(dtype=float),
                                   rtol=1e-6, atol=1e-9, err_msg=str(key))


def test_features_never_read_a_later_tick():
    """Change everything after tick T; nothing at or before T may move."""
    df = synthetic_session()
    T = 180
    before = session_features(df).set_index(["tick", "symbol"]).sort_index()
    poisoned = df.copy()
    later = poisoned["tick"] > T
    poisoned.loc[later, "mark"] *= 1.5
    poisoned.loc[later, ["bid1", "ask1"]] *= 0.7
    poisoned.loc[later, "volume"] += 1000
    after = session_features(poisoned).set_index(["tick", "symbol"]).sort_index()
    upto = before.index.get_level_values("tick") <= T
    pd.testing.assert_frame_equal(before.loc[upto, FEATURES], after.loc[upto, FEATURES])
    assert not before.loc[~upto, "ret_1"].equals(after.loc[~upto, "ret_1"])


def test_the_link_feature_is_the_signed_leader_move():
    df = synthetic_session()
    feats = session_features(df).set_index(["tick", "symbol"])
    marks = df.pivot(index="tick", columns="symbol", values="mark")
    t = 200
    assert feats.loc[(t, "GOOGL"), "link"] == pytest.approx(
        np.log(marks.loc[t, "AMD"] / marks.loc[t - 6, "AMD"]))
    assert feats.loc[(t, "AMZN"), "link"] == pytest.approx(
        -np.log(marks.loc[t, "NFLX"] / marks.loc[t - 8, "NFLX"]))
    assert feats.loc[(t, "AAPL"), "link"] == 0.0


def test_features_wait_for_full_windows():
    st = SymbolFeatures()
    for i in range(LONG_RET):
        st.update(100 + i * 0.01, 99.9, 10, 100.1, 10, 0)
        assert st.vector(i) is None
    st.update(101.0, 100.9, 10, 101.1, 10, 0)
    assert len(st.vector(LONG_RET)) == len(FEATURES)


# ── the artifact and the fallback ───────────────────────────────────────────

def write_meta(path: pathlib.Path, **over) -> None:
    meta = {"version": 1, "features": FEATURES, "created_utc": "2026-11-27T22:00:00+00:00",
            "label": {"horizon_ticks": 60, "round_trip": 0.0012}, "oos_hit_rate": 0.55}
    meta.update(over)
    path.with_suffix(".json").write_text(json.dumps(meta))


def test_a_missing_artifact_falls_back_to_the_momentum_rule(tmp_path):
    t = MLTrader(model_path=tmp_path / "signal_v1.joblib", today=TODAY)
    assert t.model is None and "no model" in t.fallback


def test_a_mismatched_feature_list_falls_back(tmp_path):
    path = tmp_path / "signal_v1.joblib"
    path.write_bytes(b"not a model")
    write_meta(path, features=FEATURES[:-1])
    model, _, why = load_artifact(path, TODAY)
    assert model is None and "feature list" in why


def test_a_stale_artifact_falls_back(tmp_path):
    path = tmp_path / "signal_v1.joblib"
    path.write_bytes(b"not a model")
    write_meta(path, created_utc="2026-09-01T00:00:00+00:00")
    model, _, why = load_artifact(path, TODAY)
    assert model is None and why.startswith("stale")


def test_an_unloadable_artifact_falls_back(tmp_path):
    path = tmp_path / "signal_v1.joblib"
    path.write_bytes(b"not a model")
    write_meta(path)
    model, _, why = load_artifact(path, TODAY)
    assert model is None and "could not load" in why


def feed(t: MLTrader, symbol: str, marks, start: float = 0.0) -> None:
    for i, m in enumerate(marks):
        t.on_tick_row(symbol, m, m - 0.05, 20, m + 0.05, 20, now=start + i)


def test_the_fallback_follows_the_60_tick_momentum(tmp_path):
    t = MLTrader(model_path=tmp_path / "none.joblib", today=TODAY)
    feed(t, "AAPL", [100 * 1.0002 ** i for i in range(121)])      # +2.4% over 121 ticks
    assert t._target["AAPL"] == QUANTITY
    feed(t, "MSFT", [100.0] * 121)                                  # no move: no trade
    assert t._target["MSFT"] == 0


class ConstantModel:
    """Stands in for a fitted pipeline: always the same class."""

    n_features_in_ = len(FEATURES)

    def __init__(self, cls: int) -> None:
        self.cls = cls

    def predict_proba(self, X):
        p = np.full((len(X), 3), 0.1)
        p[:, self.cls] = 0.8
        return p


def model_trader(tmp_path, monkeypatch, cls: int) -> tuple[MLTrader, list]:
    import joblib
    path = tmp_path / "signal_v1.joblib"
    joblib.dump(ConstantModel(cls), path)
    write_meta(path)
    loads = []
    real = joblib.load
    monkeypatch.setattr(joblib, "load", lambda p: loads.append(p) or real(p))
    return MLTrader(model_path=path, today=TODAY), loads


def test_the_model_is_loaded_once_and_never_on_a_tick(tmp_path, monkeypatch):
    t, loads = model_trader(tmp_path, monkeypatch, cls=2)
    assert t.model is not None and len(loads) == 1
    feed(t, "AAPL", [100.0 + 0.01 * i for i in range(250)])
    assert len(loads) == 1
    assert t._target["AAPL"] == QUANTITY                   # class 2 is "up"
    assert t.predict_time.count == t.decisions > 0


def test_a_down_call_targets_a_short(tmp_path, monkeypatch):
    t, _ = model_trader(tmp_path, monkeypatch, cls=0)
    feed(t, "AAPL", [100.0] * 121)
    assert t._target["AAPL"] == -QUANTITY


def test_the_drift_monitor_scores_each_call_a_horizon_later(tmp_path, monkeypatch):
    t, _ = model_trader(tmp_path, monkeypatch, cls=2)           # always "up"
    feed(t, "AAPL", [100 * 1.0001 ** i for i in range(60 * 70)])   # it is always right
    assert len(t.hits) >= ml_trader.DRIFT_MIN and t.hit_rate == 1.0
    assert not t._drift_alarm
    feed(t, "MSFT", [100 * 0.9999 ** i for i in range(60 * 150)])  # always wrong here
    assert t.hit_rate < 0.6 and t._drift_alarm


# ── the committed artifact ──────────────────────────────────────────────────

def test_the_committed_artifact_loads_and_predicts():
    path = ml_trader.MODEL_PATH
    if not path.exists():
        pytest.skip("models/signal_v1.joblib not built")
    meta = json.loads(path.with_suffix(".json").read_text())
    sklearn = pytest.importorskip("sklearn")
    if sklearn.__version__ != meta.get("sklearn"):
        pytest.skip(f"artifact pickled with scikit-learn {meta.get('sklearn')}")
    model, meta, why = load_artifact(path, dt.date.fromisoformat(meta["created_utc"][:10]))
    assert why is None and meta["features"] == FEATURES
    proba = model.predict_proba(np.zeros((1, len(FEATURES))))
    assert proba.shape == (1, 3) and proba.sum() == pytest.approx(1.0)
