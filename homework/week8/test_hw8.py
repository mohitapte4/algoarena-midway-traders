"""The look-ahead audit, as tests. Run from this folder after build_dataset.py:

    python -m pytest test_hw8.py -q

Tests that need the raw week-8 history read it from $W8_HISTORY (default
../../../data/week08_history) and are skipped if it is not there.
"""

from __future__ import annotations

import json
import os
import pathlib
import sys

import numpy as np
import pandas as pd
import pytest

HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parents[1]))

from build_dataset import COLUMNS, DECISION_TICKS, H  # noqa: E402
from team.ml_features import EQUITIES, FEATURES, session_features  # noqa: E402
from train_walkforward import RUNGS, split_folds  # noqa: E402

DATASET = HERE / "build" / "dataset.parquet"
RAW = pathlib.Path(os.environ.get("W8_HISTORY", HERE.parents[2] / "data" / "week08_history"))


@pytest.fixture(scope="module")
def data():
    if not DATASET.exists():
        pytest.skip("run build_dataset.py first")
    d = pd.read_parquet(DATASET)
    return d.sort_values(["session", "tick", "symbol"]).reset_index(drop=True)


@pytest.fixture(scope="module")
def folds(data):
    return split_folds(len(data), int(data.groupby("session").size().max()))


def raw_session(session: int) -> pd.DataFrame:
    files = list((RAW / "books" / f"session={session:04d}").glob("*.parquet"))
    if not files:
        pytest.skip(f"raw week-8 history not found at {RAW}")
    df = pd.read_parquet(files[0], columns=COLUMNS)
    return df[df["symbol"].isin(EQUITIES)]


# 1. Scaler fit on the full sample
def test_the_scaler_is_fit_on_training_rows_only(data, folds):
    tr, te = folds[0]
    X = data[FEATURES].to_numpy(dtype=float)
    model = RUNGS[0][1]().fit(X[tr], data["y"].to_numpy()[tr])
    scaler = model.named_steps["standardscaler"]
    np.testing.assert_allclose(scaler.mean_, X[tr].mean(0))
    assert not np.allclose(scaler.mean_, X.mean(0))       # the full sample differs


# 2. Label leakage from overlapping windows
def test_no_session_is_on_both_sides_of_a_split(data, folds):
    sess = data["session"].to_numpy()
    embargo = int(data.groupby("session").size().max())
    for tr, te in folds:
        assert not set(sess[tr]) & set(sess[te])
        assert te.min() - tr.max() > embargo            # a whole session in the gap


def test_label_windows_never_overlap_inside_a_session(data):
    steps = data.groupby(["session", "symbol"])["tick"].diff().dropna()
    assert (steps == H).all()                           # next decision at t + H; label ends t+1+H
    assert data["tick"].isin(DECISION_TICKS).all()


def test_the_label_starts_after_the_decision_tick(data):
    rows = data.sample(12, random_state=1)
    for session, g in rows.groupby("session"):
        marks = raw_session(int(session)).pivot(index="tick", columns="symbol", values="mark")
        for r in g.itertuples():
            want = np.log(marks.loc[r.tick + 1 + H, r.symbol] / marks.loc[r.tick + 1, r.symbol])
            assert r.r_fwd == pytest.approx(want)


# 3. Forward-filled data / reading later rows
def test_features_ignore_a_poisoned_future_on_a_real_session(data):
    df = raw_session(int(data["session"].iloc[0]))
    T = 1200
    before = session_features(df).set_index(["tick", "symbol"]).sort_index()
    poisoned = df.copy()
    later = poisoned["tick"] > T
    poisoned.loc[later, ["mark", "bid1", "ask1"]] *= 1.3
    poisoned.loc[later, ["bid_qty1", "ask_qty1", "volume"]] = np.nan
    after = session_features(poisoned).set_index(["tick", "symbol"]).sort_index()
    upto = before.index.get_level_values("tick") <= T
    pd.testing.assert_frame_equal(before.loc[upto, FEATURES], after.loc[upto, FEATURES])


# 4. Survivorship in the symbol list
def test_the_symbol_list_is_fixed_before_looking_at_outcomes(data):
    per = data.groupby("session")["symbol"].agg(lambda s: tuple(sorted(set(s))))
    assert (per == tuple(sorted(EQUITIES))).all()
    assert (data.groupby("session").size() == len(EQUITIES) * len(DECISION_TICKS)).all()
    assert not data["symbol"].isin(["ARENA10", "LUNA"]).any()   # the index and the IPO


# 5. The shuffled-label control collapses to the baseline
def test_shuffled_labels_score_like_a_coin():
    path = HERE / "results" / "leakage.json"
    if not path.exists():
        pytest.skip("run train_walkforward.py first")
    control = json.loads(path.read_text())["shuffled_label_control"]
    assert abs(control["roc_auc"] - 0.5) < 0.01
